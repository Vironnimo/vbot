// @vitest-environment jsdom

import { describe, expect, it, vi } from 'vitest';

import {
  api,
  buttonByText,
  chooseRowAction,
  confirmDialog,
  flushSync,
  rowCount,
  session,
  setupSessionListDrawerSuite,
  waitForCondition,
  viewTab,
} from './SessionListDrawer.support.js';
import { t } from '../../lib/i18n.js';

// The `sessions.delete` menu label has no catalog entry yet.
const DELETE_ITEM = t('sessions.delete');

function typeRename(value) {
  const input = document.querySelector('.session-row__edit-input');
  input.value = value;
  input.dispatchEvent(new Event('input', { bubbles: true }));
  return input;
}

function keydown(target, key, init = {}) {
  target.dispatchEvent(
    new KeyboardEvent('keydown', { key, bubbles: true, ...init }),
  );
}

// Each row mutation: its API mock, how to complete it from the row menu of
// `agent`'s Session, and the callback calls it reports once the server
// answers.
const MUTATIONS = {
  rename: {
    mock: () => api.renameSession,
    complete(agent) {
      chooseRowAction(t('sessions.rename'), `${agent} Session`);
      keydown(typeRename('Updated title'), 'Enter');
    },
    reports: () => ({}),
  },
  delete: {
    mock: () => api.deleteSession,
    complete(agent) {
      chooseRowAction(DELETE_ITEM, `${agent} Session`);
      confirmDialog(t('common.delete'));
    },
    reports: (agent) => ({
      onSessionDeleted: [
        [
          {
            deletedSessionId: `session-${agent}`,
            nextSessionId: 'landing-session',
            agentAddress: agent,
          },
        ],
      ],
    }),
  },
  policy: {
    mock: () => api.setSessionCompactionPolicy,
    complete(agent) {
      chooseRowAction(t('sessions.compactionPolicy'), `${agent} Session`);
      buttonByText(t('common.save')).click();
    },
    reports: (agent, effective) => ({
      onCompactionPolicyChange: [[agent, `session-${agent}`, effective]],
    }),
  },
};

describe('SessionListDrawer row actions', () => {
  const drawer = setupSessionListDrawerSuite();

  it('opens the same row menu from its menu button and a right click, outside the clipped drawer', async () => {
    drawer.mount();
    await waitForCondition(() => rowCount() === 1);
    const menuItems = () =>
      [...document.querySelectorAll('.context-menu [role="menuitem"]')].map(
        (item) => item.textContent.trim(),
      );
    const expectedItems = [
      t('sessions.pin'),
      t('sessions.rename'),
      t('sessions.compactionPolicy'),
      DELETE_ITEM,
    ];

    const trigger = document.querySelector('.session-row__menu-trigger');
    expect(trigger.getAttribute('aria-haspopup')).toBe('menu');
    trigger.click();
    flushSync();
    const menu = document.querySelector('.context-menu');
    expect(menu.parentElement).toBe(document.body);
    expect(document.querySelector('.session-drawer').contains(menu)).toBe(
      false,
    );
    expect(trigger.getAttribute('aria-expanded')).toBe('true');
    expect(menuItems()).toEqual(expectedItems);

    keydown(menu, 'Escape');
    flushSync();
    expect(document.querySelector('.context-menu')).toBeNull();
    expect(trigger.getAttribute('aria-expanded')).toBe('false');

    const rightClick = new MouseEvent('contextmenu', {
      bubbles: true,
      cancelable: true,
      clientX: 40,
      clientY: 20,
    });
    document.querySelector('.session-row__name').dispatchEvent(rightClick);
    flushSync();
    // The drawer handled it, so neither the browser's nor the Desktop
    // context menu opens.
    expect(rightClick.defaultPrevented).toBe(true);
    expect(trigger.getAttribute('aria-expanded')).toBe('true');
    expect(menuItems()).toEqual(expectedItems);
  });

  it('pins and unpins a row of the Agent that owns it, and reports a failure', async () => {
    api.listSessions.mockResolvedValue({
      pinned: [
        session('kept', {
          agent_address: 'builder@vbot',
          pinned_at: '2026-05-10T00:00:00+00:00',
        }),
      ],
      sessions: [session('open', { agent_address: 'alpha' })],
    });
    drawer.mount();
    await waitForCondition(() => rowCount() === 2);
    const loadsBefore = api.listSessions.mock.calls.length;

    chooseRowAction(t('sessions.unpin'), 'kept');
    expect(api.setSessionPinned).toHaveBeenLastCalledWith(
      'builder@vbot',
      'kept',
      false,
    );
    await waitForCondition(
      () => api.listSessions.mock.calls.length === loadsBefore + 1,
    );

    api.setSessionPinned.mockRejectedValueOnce(new Error('Pin refused'));
    chooseRowAction(t('sessions.pin'), 'open');
    expect(api.setSessionPinned).toHaveBeenLastCalledWith(
      'alpha',
      'open',
      true,
    );
    await waitForCondition(() =>
      document
        .querySelector('.session-drawer')
        .textContent.includes('Pin refused'),
    );
  });

  it('renames inline from the shown name: IME keys stay with the composition, Escape cancels and Enter saves', async () => {
    api.listSessions.mockResolvedValue({
      sessions: [
        {
          id: 'session-1',
          auto_title: 'Weekly sync',
          created_at: '2026-05-09T00:00:00+00:00',
        },
      ],
    });
    drawer.mount();
    await waitForCondition(() => rowCount() === 1);
    const loadsBefore = api.listSessions.mock.calls.length;

    // The field starts from the automatic name; saving it untouched keeps
    // the name automatic and sends nothing.
    chooseRowAction(t('sessions.rename'));
    const seeded = document.querySelector('.session-row__edit-input');
    expect(seeded.value).toBe('Weekly sync');
    keydown(seeded, 'Enter');
    flushSync();
    expect(document.querySelector('.session-row__edit-input')).toBeNull();

    chooseRowAction(t('sessions.rename'));
    typeRename('Abandoned');
    keydown(document.querySelector('.session-row__edit-input'), 'Escape');
    flushSync();
    expect(document.querySelector('.session-row__edit-input')).toBeNull();

    chooseRowAction(t('sessions.rename'));
    const title = '甲'.repeat(199) + '𠮷';
    keydown(typeRename(title + 'x'), 'Enter');
    flushSync();
    expect(document.querySelector('.session-row__edit-error')).not.toBeNull();
    const input = typeRename(title);
    expect(input.hasAttribute('maxlength')).toBe(false);
    // An Enter or Escape that confirms or cancels an IME candidate stays with
    // the composition instead of committing or abandoning the rename.
    for (const key of ['Enter', 'Escape']) {
      keydown(input, key, { isComposing: true });
    }
    flushSync();
    await Promise.resolve();
    expect(api.renameSession).not.toHaveBeenCalled();
    expect(document.querySelector('.session-row__edit-input')).toBe(input);

    keydown(input, 'Enter');
    flushSync();
    await waitForCondition(() => api.renameSession.mock.calls.length === 1);
    expect(api.renameSession).toHaveBeenCalledWith('alpha', 'session-1', title);
    // A successful rename re-fetches so the row shows the server-stored title.
    await waitForCondition(
      () => api.listSessions.mock.calls.length === loadsBefore + 1,
    );
  });

  it.each(['success', 'failure'])(
    'keeps a newer rename editor when an older save ends in %s',
    async (outcome) => {
      api.listSessions.mockResolvedValue({
        sessions: [session('first'), session('second')],
      });
      const pending = Promise.withResolvers();
      api.renameSession.mockReturnValueOnce(pending.promise);
      drawer.mount({ currentSessionId: 'first' });
      await waitForCondition(() => rowCount() === 2);

      chooseRowAction(t('sessions.rename'), 'first');
      keydown(typeRename('First updated'), 'Enter');
      flushSync();
      expect(api.renameSession).toHaveBeenCalledWith(
        'alpha',
        'first',
        'First updated',
      );
      chooseRowAction(t('sessions.rename'), 'second');
      const input = document.querySelector('.session-row__edit-input');
      expect(input.value).toBe('second');

      if (outcome === 'success') pending.resolve({});
      else pending.reject(new Error('First rename failed'));
      await waitForCondition(() => !input.disabled);
      expect(document.querySelector('.session-row__edit-input')).toBe(input);
      expect(input.value).toBe('second');
      expect(document.querySelector('.session-row__edit-error')).toBeNull();
      if (outcome === 'failure') {
        expect(
          document.querySelector('.session-drawer__state--error').textContent,
        ).toContain('First rename failed');
      }

      keydown(typeRename('Second updated'), 'Enter');
      await waitForCondition(() => api.renameSession.mock.calls.length === 2);
      expect(api.renameSession).toHaveBeenLastCalledWith(
        'alpha',
        'second',
        'Second updated',
      );
    },
  );

  it('deletes a Session only after the confirm dialog is accepted', async () => {
    const onSessionDeleted = vi.fn();
    drawer.mount({ onSessionDeleted });
    await waitForCondition(() => rowCount() === 1);
    const loadsBefore = api.listSessions.mock.calls.length;

    chooseRowAction(DELETE_ITEM);
    confirmDialog(t('common.cancel'));
    flushSync();
    expect(document.querySelector('.modal-footer')).toBeNull();
    expect(api.deleteSession).not.toHaveBeenCalled();

    chooseRowAction(DELETE_ITEM);
    expect(api.deleteSession).not.toHaveBeenCalled();
    confirmDialog(t('common.delete'));
    flushSync();

    // The callback fires only after the delete request resolved.
    await waitForCondition(() => onSessionDeleted.mock.calls.length === 1);
    expect(api.deleteSession).toHaveBeenCalledWith('alpha', 'session-1', {
      permanent: false,
    });
    expect(onSessionDeleted).toHaveBeenCalledWith({
      deletedSessionId: 'session-1',
      nextSessionId: 'session-2',
      agentAddress: 'alpha',
    });
    // A successful delete re-fetches so the removed row disappears.
    await waitForCondition(
      () => api.listSessions.mock.calls.length === loadsBefore + 1,
    );

    // The dialog's permanent option skips the Archive and says so. The row
    // accepts the next delete once the first one settled.
    await waitForCondition(() => {
      chooseRowAction(DELETE_ITEM);
      return document.querySelector('[role="dialog"]');
    });
    const dialog = document.querySelector('[role="dialog"]');
    expect(dialog.textContent).toContain(
      t('sessions.delete_confirm_title', { name: t('sessions.newSession') }),
    );
    expect(dialog.textContent).toContain(t('archive.deleteNotice.kept'));
    [...dialog.querySelectorAll('[role="checkbox"]')]
      .find((box) =>
        box.textContent.includes(t('archive.deleteOption.permanent')),
      )
      .click();
    flushSync();
    expect(dialog.textContent).not.toContain(t('archive.deleteNotice.kept'));
    expect(dialog.textContent).toContain(
      t('sessions.delete_permanent_confirm_title', {
        name: t('sessions.newSession'),
      }),
    );
    confirmDialog(t('archive.deletePermanently'));
    await waitForCondition(() => onSessionDeleted.mock.calls.length === 2);
    expect(api.deleteSession).toHaveBeenLastCalledWith('alpha', 'session-1', {
      permanent: true,
    });
  });

  it.each([
    {
      name: 'a busy Session',
      error: Object.assign(
        new Error(
          'cannot delete session with an active or queued run: session-1',
        ),
        { code: 'session_busy' },
      ),
      shown: [t('sessions.delete_busy')],
      hidden: ['cannot delete session'],
    },
    {
      // The refusal names what uses the Session by the names the user knows,
      // not by the internal references of the server message.
      name: 'a Session that automations use',
      error: Object.assign(
        new Error(
          'cannot delete Session referenced by bootstrap:boot-1, cron:cron-1',
        ),
        {
          code: 'session_in_use',
          details: {
            data: {
              references: [
                { kind: 'bootstrap', id: 'boot-1', name: 'Weekly review' },
                { kind: 'cron', id: 'cron-1', name: 'Daily report' },
              ],
            },
          },
        },
      ),
      shown: ['Weekly review', 'Daily report'],
      hidden: ['bootstrap:boot-1', 'cron:cron-1'],
    },
  ])(
    'surfaces a refused delete of $name as an inline error',
    async ({ error, shown, hidden }) => {
      api.deleteSession.mockRejectedValueOnce(error);
      drawer.mount();
      await waitForCondition(() => rowCount() === 1);

      chooseRowAction(DELETE_ITEM);
      confirmDialog(t('common.delete'));
      flushSync();

      await waitForCondition(
        () => document.querySelector('.session-drawer__state--error') !== null,
      );
      const text = document.querySelector(
        '.session-drawer__state--error',
      ).textContent;
      for (const part of shown) {
        expect(text).toContain(part);
      }
      for (const part of hidden) {
        expect(text).not.toContain(part);
      }
    },
  );

  it.each([
    [
      'absolute trigger',
      t('compaction.trigger.tokens'),
      ['0', '', '1.5'],
      '20000',
      { trigger: { type: 'input_tokens', tokens: 20000 } },
    ],
    [
      'context ratio',
      t('compaction.trigger.threshold'),
      ['0', '1.2', ''],
      '0,6',
      { trigger: { type: 'context_ratio', threshold: 0.6 } },
    ],
    [
      'tail tokens',
      t('compaction.strategy.tailTokens'),
      ['-1', '0.5', ''],
      '3000',
      {
        strategy: {
          type: 'summary_tail',
          tail_tokens: 3000,
          summary_model: null,
        },
      },
    ],
  ])(
    'keeps invalid %s pending until corrected',
    async (_field, label, invalidValues, valid, expected) => {
      const policy = {
        enabled: true,
        trigger: { type: 'context_ratio', threshold: 0.8 },
        strategy: {
          type: 'summary_tail',
          tail_tokens: 15000,
          summary_model: null,
        },
        ...expected,
      };
      api.listSessions.mockResolvedValue({
        sessions: [
          session('session-1', { compaction_policy_override: policy }),
        ],
      });
      drawer.mount();
      await waitForCondition(() => rowCount() === 1);
      chooseRowAction(t('sessions.compactionPolicy'));
      const input = document.querySelector(`input[aria-label="${label}"]`);
      function enter(text) {
        input.value = text;
        input.dispatchEvent(new Event('input', { bubbles: true }));
        flushSync();
        buttonByText(t('common.save')).click();
      }
      for (const invalid of invalidValues) {
        enter(invalid);
        expect(input.value).toBe(invalid);
        expect(input.getAttribute('aria-invalid')).toBe('true');
        expect(api.setSessionCompactionPolicy).not.toHaveBeenCalled();
      }
      enter(valid);
      expect(api.setSessionCompactionPolicy).toHaveBeenCalledWith(
        'alpha',
        'session-1',
        policy,
      );
    },
  );

  it.each([
    ['inherit', null],
    ['clear', ''],
    ['set', '15000'],
  ])(
    'hands a saved Session Compaction Policy to Chat (%s)',
    async (_mode, cap) => {
      const effective = {
        enabled: false,
        trigger: { type: 'context_ratio', threshold: 0.8 },
        strategy: { type: 'summary_tail', tail_tokens: 15000 },
      };
      api.setSessionCompactionPolicy.mockResolvedValue({
        override: null,
        effective,
      });
      const onCompactionPolicyChange = vi.fn();
      drawer.mount({ onCompactionPolicyChange });
      await waitForCondition(() => rowCount() === 1);

      chooseRowAction(t('sessions.compactionPolicy'));
      if (cap !== null) {
        document
          .querySelector(`[aria-label="${t('sessions.compactionOverride')}"]`)
          .click();
        flushSync();
        const input = document.querySelector(
          `input[aria-label="${t('compaction.trigger.maxTokens')}"]`,
        );
        function typeLimit(text) {
          input.value = text;
          input.dispatchEvent(new Event('input', { bubbles: true }));
          flushSync();
        }
        typeLimit('20000');
        for (const invalid of ['-1', '0', '0.5', '-', '9007199254740993']) {
          typeLimit(invalid);
          expect(input.getAttribute('aria-invalid')).toBe('true');
          expect(input.value).toBe(invalid);
          buttonByText(t('common.save')).click();
          expect(api.setSessionCompactionPolicy).not.toHaveBeenCalled();
        }
        typeLimit(cap);
        expect(input.hasAttribute('aria-invalid')).toBe(false);
      }
      buttonByText(t('common.save')).click();

      await vi.waitFor(() =>
        expect(onCompactionPolicyChange).toHaveBeenCalledWith(
          'alpha',
          'session-1',
          effective,
        ),
      );
      expect(api.setSessionCompactionPolicy).toHaveBeenCalledWith(
        'alpha',
        'session-1',
        cap === null
          ? null
          : expect.objectContaining({
              trigger: {
                type: 'context_ratio',
                threshold: 0.8,
                ...(cap ? { tokens: Number(cap) } : {}),
              },
            }),
      );
    },
  );

  it.each([
    ['rename', 'Agent selection', 'alpha', 'beta'],
    ['delete', 'Agent selection', 'alpha', 'beta'],
    ['policy', 'Agent selection', 'alpha', 'beta'],
    ['rename', 'All agents filter', 'beta', 'alpha'],
    ['delete', 'All agents filter', 'beta', 'alpha'],
  ])(
    'refreshes the current list after a pending %s and a change to %s',
    async (operation, transition, mutationAgent, displayedAgent) => {
      const changeAgent = transition === 'Agent selection';
      const mutation = MUTATIONS[operation];
      let finishMutation;
      mutation
        .mock()
        .mockImplementationOnce(
          () => new Promise((resolve) => (finishMutation = resolve)),
        );
      api.listSessions.mockImplementation(async (requested, query) => {
        const addresses = Array.isArray(requested) ? requested : [requested];
        // Mirror the server contract: a required Session must belong to one
        // of the requested Agents, including during post-mutation refreshes.
        if (!addresses.includes(query.requiredSession?.agentId)) {
          throw new Error('required Session is outside the requested Agents');
        }
        const requestNumber = api.listSessions.mock.calls.length;
        return {
          sessions: addresses.map((address) => ({
            id: `session-${address}`,
            agent_address: address,
            title: `${address} Session ${requestNumber}`,
          })),
        };
      });
      const callbacks = {
        onSessionDeleted: vi.fn(),
        onCompactionPolicyChange: vi.fn(),
      };
      const props = drawer.mount({
        agentId: 'alpha',
        currentSessionId: 'session-alpha',
        agents: [{ address: 'alpha' }, { address: 'beta' }],
        initialFilters: { view: changeAgent ? 'agent' : 'all' },
        ...callbacks,
      });
      await waitForCondition(() => rowCount() === (changeAgent ? 1 : 2));

      mutation.complete(mutationAgent);
      flushSync();
      await waitForCondition(() => mutation.mock().mock.calls.length === 1);

      if (changeAgent) {
        props.agentId = displayedAgent;
        props.currentSessionId = `session-${displayedAgent}`;
      } else {
        viewTab('agent').click();
      }
      flushSync();
      const firstName = () =>
        document.querySelector('.session-row__name')?.textContent ?? '';
      await waitForCondition(() =>
        firstName().includes(`${displayedAgent} Session 2`),
      );
      const effective = { enabled: false };
      finishMutation({ next_session_id: 'landing-session', effective });
      flushSync();

      // The final server snapshot must reach the new list without reverting
      // its Agent scope or reporting a mismatched required-Session error.
      await waitForCondition(() =>
        firstName().includes(`${displayedAgent} Session 3`),
      );
      expect(rowCount()).toBe(1);
      expect(document.querySelector('[role="alert"]')).toBeNull();
      expect(api.listSessions.mock.calls.at(-1)[0]).toBe(displayedAgent);
      expect(mutation.mock().mock.calls[0].slice(0, 2)).toEqual([
        mutationAgent,
        `session-${mutationAgent}`,
      ]);
      expect({
        onSessionDeleted: callbacks.onSessionDeleted.mock.calls,
        onCompactionPolicyChange: callbacks.onCompactionPolicyChange.mock.calls,
      }).toEqual({
        onSessionDeleted: [],
        onCompactionPolicyChange: [],
        ...mutation.reports(mutationAgent, effective),
      });
    },
  );
});
