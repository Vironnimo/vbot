// @vitest-environment jsdom
import { expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { init, t } from '../../../lib/i18n.js';
import { createSessionSearch } from '../../../lib/chatState/sessionSearch.svelte.js';
import { waitForCondition } from '../../__tests__/render.support.js';
vi.mock(
  'svelte',
  async () => import('../../../../node_modules/svelte/src/index-client.js'),
);
const { default: Panel } = await import('../ChatSearchPanel.svelte');

function sessionSearch(searchChat, hits = []) {
  const search = createSessionSearch({
    operations: { searchChat },
    errorMessage: String,
  });
  search.open({
    agentId: 'a',
    sessionId: 's',
    historyGeneration: 'generation',
    timelineItems: hits.map((hit) => ({
      type: 'message',
      id: String(hit.sequence),
      message: {
        id: hit.message_id,
        role: hit.role,
        history_sequence: hit.sequence,
      },
    })),
  });
  return search;
}

it('focuses the query, searches on Enter and steps through hits without consuming IME confirmation', async () => {
  init('en');
  const hit = { sequence: 3, snippet: 'match', ranges: [[0, 5]], role: 'user' };
  const search = {
    hits: [hit],
    selected: null,
    query: 'match',
    complete: true,
    refresh: vi.fn(),
  };
  const onChoose = vi.fn().mockResolvedValue(true);
  const panel = mount(Panel, {
    target: document.body,
    props: {
      search,
      onChoose,
      onClose: vi.fn(),
      agentName: 'Agent',
      narrow: false,
    },
  });
  try {
    flushSync();
    const field = document.querySelector('input');
    expect(document.activeElement).toBe(field);
    const press = (key, isComposing = false) =>
      field.dispatchEvent(
        new KeyboardEvent('keydown', {
          key,
          isComposing,
          bubbles: true,
          cancelable: true,
        }),
      );
    press('Enter', true);
    expect(search.refresh).not.toHaveBeenCalled();
    press('Enter');
    expect(search.refresh).toHaveBeenCalledWith(true);
    press('ArrowDown');
    press('ArrowUp');
    expect(onChoose.mock.calls).toEqual([[hit], [hit]]);
    expect(document.querySelector('.result mark').textContent).toBe('match');
  } finally {
    await unmount(panel);
  }
});

it.each([false, true])(
  'offers older matches even after an empty page (narrow=%s)',
  async (narrow) => {
    init('en');
    const newer = {
      sequence: 7,
      message_id: 'repeated',
      snippet: 'newer',
      role: 'user',
      ranges: [],
    };
    const older = { ...newer, sequence: 2, snippet: 'older' };
    const first = { scope: 'one', key: 10 };
    const second = { scope: 'one', key: 3 };
    const searchChat = vi
      .fn()
      .mockResolvedValueOnce({ hits: [], complete: false, next_cursor: first })
      .mockResolvedValueOnce({
        hits: [newer],
        complete: false,
        next_cursor: second,
      })
      .mockResolvedValueOnce({ hits: [older], complete: true });
    const search = sessionSearch(searchChat, [newer, older]);
    const onChoose = (hit) => search.select(hit, () => true);
    const panel = mount(Panel, {
      target: document.body,
      props: { search, narrow, onChoose, onClose: vi.fn(), agentName: 'Agent' },
    });
    const more = () => document.querySelector('.more button');
    const enter = () =>
      document.querySelector('input').dispatchEvent(
        new KeyboardEvent('keydown', {
          key: 'Enter',
          bubbles: true,
          cancelable: true,
        }),
      );
    try {
      search.setQuery('🌱');
      await search.refresh(true);
      flushSync();
      expect(document.querySelector('[role=status]').textContent).toContain(
        t('chat.search.incomplete'),
      );
      more().click();
      await waitForCondition(() => document.querySelector('.result'));
      document.querySelector('.result').click();
      await waitForCondition(() => search.target?.itemId === '7');
      if (narrow) {
        document.querySelector('.back').click();
        flushSync();
      }
      enter();
      await waitForCondition(() => search.complete);
      const params = {
        agent_id: 'a',
        session_id: 's',
        query: '🌱',
        limit: 200,
      };
      expect(searchChat.mock.calls).toEqual([
        [params],
        [{ ...params, cursor: first }],
        [{ ...params, cursor: second }],
      ]);
      expect(more()).toBeNull();
      const buttons = document.querySelectorAll('.result');
      expect(buttons).toHaveLength(2);
      buttons[1].click();
      await waitForCondition(() => search.target?.itemId === '2');
    } finally {
      search.close();
      await unmount(panel);
    }
  },
);

it('discards superseded pages and restarts a search after its cursor was invalidated', async () => {
  const pending = Promise.withResolvers();
  const page = {
    hits: [{ sequence: 5 }],
    complete: false,
    next_cursor: { key: 4 },
  };
  const searchChat = vi
    .fn()
    .mockResolvedValueOnce(page)
    .mockReturnValueOnce(pending.promise)
    .mockResolvedValueOnce({ ...page, hits: [{ sequence: 7 }] })
    .mockRejectedValueOnce({ code: 'invalid_request' })
    .mockResolvedValueOnce({ hits: [{ sequence: 1 }], complete: true });
  const search = sessionSearch(searchChat);
  try {
    search.setQuery('first');
    await search.refresh(true);
    const previous = search.loadMore();
    search.loadMore();
    expect(searchChat).toHaveBeenCalledTimes(2);
    search.setQuery('second');
    await search.refresh(true);
    pending.resolve({ hits: [{ sequence: 2 }], complete: true });
    await previous;
    expect(search.hits).toEqual([{ sequence: 7 }]);
    await search.loadMore();
    expect(searchChat.mock.lastCall[0]).not.toHaveProperty('cursor');
    expect(search.hits).toEqual([{ sequence: 1 }]);
    expect(search.canContinue).toBe(false);
  } finally {
    search.close();
  }
});
