import { describe, expect, it, vi } from 'vitest';

import {
  createAutosaveCoordinator,
  createAutosaveParticipant,
  createDebouncedAutosave,
  DEFAULT_AUTOSAVE_DEBOUNCE_MS,
} from '../autosave.js';

function deferred() {
  let resolve;
  const promise = new Promise((next) => {
    resolve = next;
  });
  return { promise, resolve };
}

describe('autosave coordination', () => {
  it('flushes only registered participants with pending changes', async () => {
    let pending = true;
    const pendingParticipant = {
      hasPending: () => pending,
      flush: vi.fn(async () => {
        pending = false;
        return true;
      }),
    };
    const cleanParticipant = {
      hasPending: () => false,
      flush: vi.fn().mockResolvedValue(true),
    };
    const coordinator = createAutosaveCoordinator();
    const unregister = coordinator.register(pendingParticipant);
    coordinator.register(cleanParticipant);

    expect(coordinator.hasPending()).toBe(true);
    await expect(coordinator.flushPending()).resolves.toBe(true);
    expect(pendingParticipant.flush).toHaveBeenCalledOnce();
    expect(cleanParticipant.flush).not.toHaveBeenCalled();

    unregister();
    expect(coordinator.hasPending()).toBe(false);
  });

  it('flushes a participant that becomes dirty during another save', async () => {
    let firstPending = true;
    let secondPending = false;
    const coordinator = createAutosaveCoordinator();
    coordinator.register({
      hasPending: () => firstPending,
      flush: vi.fn(async () => {
        firstPending = false;
        secondPending = true;
        return true;
      }),
    });
    const secondFlush = vi.fn(async () => {
      secondPending = false;
      return true;
    });
    coordinator.register({
      hasPending: () => secondPending,
      flush: secondFlush,
    });

    await expect(coordinator.flushPending()).resolves.toBe(true);
    expect(secondFlush).toHaveBeenCalledOnce();
  });

  it.each([10, 11])(
    'checks for pending edits after the last allowed pass with %i edits',
    async (edits) => {
      let saved = 0;
      const participant = createAutosaveParticipant({
        getSnapshot: () => saved,
        hasChanges: () => saved < edits,
        save: () => {
          saved++;
          return true;
        },
      });
      expect(await participant.flush()).toBe(edits === 10);
      expect(saved).toBe(10);

      const coordinator = createAutosaveCoordinator();
      let pending = edits;
      coordinator.register({
        hasPending: () => pending > 0,
        flush: () => {
          pending--;
          return true;
        },
      });
      expect(await coordinator.flushPending()).toBe(edits === 10);
      expect(pending).toBe(edits - 10);
    },
  );

  it('waits for an in-flight save and persists edits made during that save', async () => {
    const firstSave = deferred();
    const draft = { value: 'first' };
    let baseline = '';
    const savedValues = [];
    const save = vi
      .fn()
      .mockImplementationOnce(() => firstSave.promise)
      .mockImplementationOnce(() => true);
    const participant = createAutosaveParticipant({
      cancelPending: vi.fn(),
      getSnapshot: () => ({ ...draft }),
      hasChanges: () => draft.value !== baseline,
      save: async (reason) => {
        const value = draft.value;
        savedValues.push(value);
        const succeeded = await save(reason);
        if (succeeded) baseline = value;
        return succeeded;
      },
    });

    const initialSave = participant.runSave();
    draft.value = 'latest';
    const flush = participant.flush();
    firstSave.resolve(true);

    await expect(initialSave).resolves.toBe(true);
    await expect(flush).resolves.toBe(true);
    expect(savedValues).toEqual(['first', 'latest']);
    expect(save).toHaveBeenNthCalledWith(1, 'auto');
    expect(save).toHaveBeenNthCalledWith(2, 'transition');
  });

  it.each(['second', ''])(
    'holds a released save again when the user changes the draft to %j',
    async (latest) => {
      const running = deferred();
      const draft = { value: 'first' };
      let baseline = '';
      const save = vi
        .fn()
        .mockImplementationOnce(() => running.promise)
        .mockImplementation(async () => true);
      const coordinator = createAutosaveCoordinator();
      const participant = createAutosaveParticipant({
        getSnapshot: () => ({ ...draft }),
        hasChanges: () => draft.value !== baseline,
        save: async (reason) => {
          const value = draft.value;
          const succeeded = await save(reason);
          if (succeeded) baseline = value;
          return succeeded;
        },
      });
      coordinator.register(participant);
      void participant.runSave();
      expect(coordinator.hasPending()).toBe(true);

      coordinator.releaseRunningSaves();
      expect(coordinator.hasPending()).toBe(false);
      await expect(coordinator.flushPending()).resolves.toBe(true);

      // A newer edit still waits for the released save: writes stay serialized.
      draft.value = latest;
      expect(coordinator.hasPending()).toBe(true);
      let flushed = false;
      const flush = coordinator.flushPending().then((result) => {
        flushed = true;
        return result;
      });
      await Promise.resolve();
      expect(flushed).toBe(false);
      running.resolve(true);
      await expect(flush).resolves.toBe(true);
      expect(save.mock.calls).toEqual([['auto'], ['transition']]);
      expect(baseline).toBe(latest);
    },
  );

  it('reports a failed transition save without accepting the snapshot', async () => {
    const save = vi.fn().mockResolvedValue(false);
    const participant = createAutosaveParticipant({
      cancelPending: vi.fn(),
      getSnapshot: () => ({ value: 'draft' }),
      hasChanges: () => true,
      save,
    });

    await expect(participant.flush()).resolves.toBe(false);
    await expect(participant.runSave()).resolves.toBe(false);
    expect(save).toHaveBeenCalledOnce();
    expect(participant.hasPending()).toBe(true);
  });

  it('flushes a previously saved draft against a changed persisted baseline', async () => {
    let draft = 'first';
    let baseline = 'initial';
    const save = vi.fn(async () => {
      baseline = draft;
      return true;
    });
    const participant = createAutosaveParticipant({
      getSnapshot: () => draft,
      hasChanges: () => draft !== baseline,
      save,
    });
    await participant.runSave();
    baseline = draft = 'external change';
    draft = 'first';
    expect(participant.hasPending()).toBe(true);
    await expect(participant.flush()).resolves.toBe(true);
    expect(save).toHaveBeenCalledTimes(2);
    expect(baseline).toBe('first');
  });
});

describe('debounced autosave', () => {
  it('schedules one save after the common 800 ms idle interval, restarting it on every scheduleRun', async () => {
    vi.useFakeTimers();
    const save = vi.fn().mockResolvedValue(true);
    const debounced = createDebouncedAutosave({
      getSnapshot: () => ({ value: 'draft' }),
      hasChanges: () => true,
      save,
    });

    expect(DEFAULT_AUTOSAVE_DEBOUNCE_MS).toBe(800);
    debounced.scheduleRun();
    await vi.advanceTimersByTimeAsync(500);
    debounced.scheduleRun();
    await vi.advanceTimersByTimeAsync(500);
    expect(save).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(300);
    expect(save).toHaveBeenCalledTimes(1);

    vi.useRealTimers();
  });

  it('cancels a pending run explicitly or when a participant flush saves first', async () => {
    vi.useFakeTimers();
    let dirty = true;
    const save = vi.fn(async () => {
      dirty = false;
      return true;
    });
    const debounced = createDebouncedAutosave({
      getSnapshot: () => ({ value: 'draft' }),
      hasChanges: () => dirty,
      save,
      debounceMs: 50,
    });

    debounced.scheduleRun();
    debounced.cancelPendingTimer();
    await vi.advanceTimersByTimeAsync(60);
    expect(save).not.toHaveBeenCalled();

    debounced.scheduleRun();
    await debounced.participant.flush();
    expect(save).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(60);
    expect(save).toHaveBeenCalledTimes(1);

    vi.useRealTimers();
  });
});
