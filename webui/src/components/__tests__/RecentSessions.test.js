// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, tick, unmount } from 'svelte';

import { init, t } from '../../lib/i18n.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';

const api = vi.hoisted(() => ({
  listSessions: vi.fn(),
  deleteSession: vi.fn(),
}));
vi.mock(
  'svelte',
  async () => import('../../../node_modules/svelte/src/index-client.js'),
);
vi.mock('$lib/api.js', async (importOriginal) => ({
  ...(await importOriginal()),
  ...api,
}));
const { default: RecentSessions } =
  await import('../sessions/RecentSessions.svelte');

const ROSTER = [
  { address: 'alpha', name: 'Alpha' },
  { address: 'project:p1/beta', name: 'Beta' },
];

let component = null;

beforeEach(() => {
  document.body.innerHTML = '';
  init('en');
  api.listSessions.mockReset();
  api.deleteSession.mockReset();
});

afterEach(async () => {
  if (component) await unmount(component);
  component = null;
});

async function settle() {
  for (let step = 0; step < 4; step += 1) {
    await tick();
    flushSync();
  }
}

async function mountRecents(overrides = {}) {
  const props = reactiveProps({
    source: {
      roster: ROSTER,
      reloadToken: 0,
      invalidations: null,
      liveActivity: null,
      sessionActivity: null,
      shownSession: { agentAddress: 'alpha', sessionId: 'a-1' },
      newSessionDisabled: false,
    },
    chatShown: true,
    onOpenSession: vi.fn(),
    onNewSession: vi.fn(),
    ...overrides,
  });
  component = mount(RecentSessions, { target: document.body, props });
  await settle();
  return props;
}

const rows = () => [...document.querySelectorAll('.sidebar-sessions__row')];

describe('RecentSessions', () => {
  it("lists the roster's pins, then its conversations newest first, and marks status and the shown one", async () => {
    api.listSessions.mockResolvedValue({
      pinned: [
        {
          id: 'a-1',
          agent_address: 'alpha',
          title: 'Older topic',
          pinned_at: '2026-12-07T10:00:00Z',
          last_active_at: '2026-12-05T10:00:00Z',
          local_unread_count: 1,
          unread_marker: {
            status: 'completed',
            completed_at: '2026-12-05T10:00:00Z',
          },
        },
      ],
      sessions: [
        {
          id: 'b-1',
          agent_address: 'project:p1/beta',
          title: 'Newer topic',
          last_active_at: '2026-12-06T10:00:00Z',
          local_unread_count: 1,
          unread_marker: {
            status: 'failed',
            completed_at: '2026-12-06T10:00:00Z',
          },
        },
      ],
    });
    const props = await mountRecents();

    expect(api.listSessions).toHaveBeenCalledWith(
      ['alpha', 'project:p1/beta'],
      expect.objectContaining({
        splitPinned: true,
        includeSubagents: false,
        includeCron: false,
        includeChannels: false,
      }),
    );
    expect(rows().map((row) => row.textContent.trim())).toEqual([
      'Older topic',
      'Newer topic',
    ]);
    expect(
      rows().map((row) => row.querySelector('[aria-label="Pinned"]') !== null),
    ).toEqual([true, false]);
    expect(rows()[1].querySelector('.tab-indicator--unread')).not.toBeNull();
    expect(rows()[0].querySelector('.tab-indicator')).toBeNull();
    expect(rows()[0].getAttribute('aria-current')).toBe('page');

    rows()[1].click();
    expect(props.onOpenSession).toHaveBeenCalledWith(
      expect.objectContaining({ id: 'b-1', agent_address: 'project:p1/beta' }),
    );

    props.chatShown = false;
    flushSync();
    expect(rows()[0].hasAttribute('aria-current')).toBe(false);
    expect(rows()[0].querySelector('.tab-indicator--unread')).not.toBeNull();

    props.source.liveActivity = [
      {
        agent_address: 'alpha',
        session_id: 'a-1',
        notification_revision: 2,
        unread_marker: null,
      },
    ];
    flushSync();
    expect(rows()[0].querySelector('.tab-indicator--unread')).toBeNull();
    expect(rows()[1].querySelector('.tab-indicator--unread')).not.toBeNull();
  });

  it('offers Session actions by keyboard and archives the addressed row without selecting it', async () => {
    const row = { id: 'b-1', agent_address: ROSTER[1].address, title: 'Topic' };
    api.listSessions
      .mockResolvedValueOnce({ sessions: [row] })
      .mockResolvedValue({ sessions: [] });
    api.deleteSession.mockResolvedValue({ next_session_id: 'b-2' });
    const props = await mountRecents({ onOpenInSplit: vi.fn() });
    props.source.otherAreaLabel = t('split.openInSplit');
    props.source.onSessionDeleted = vi.fn();

    const key = new KeyboardEvent('keydown', {
      key: 'F10',
      shiftKey: true,
      bubbles: true,
      cancelable: true,
    });
    rows()[0].focus();
    rows()[0].dispatchEvent(key);
    flushSync();
    expect(key.defaultPrevented).toBe(true);
    const items = [
      ...document.querySelectorAll('.context-menu [role="menuitem"]'),
    ];
    expect(items.map((item) => item.textContent.trim())).toEqual([
      t('split.openInSplit'),
      t('sessions.pin'),
      t('sessions.rename'),
      t('sessions.compactionPolicy'),
      t('sessions.delete'),
    ]);
    items.at(-1).click();
    flushSync();
    await vi.dynamicImportSettled();
    await settle();
    expect(api.deleteSession).not.toHaveBeenCalled();
    const buttons = [...document.querySelectorAll('[role="dialog"] button')];
    buttons
      .find((item) => item.textContent.trim() === t('common.delete'))
      .click();
    await settle();
    expect(api.deleteSession).toHaveBeenCalledWith(row.agent_address, row.id, {
      permanent: false,
    });
    expect(props.source.onSessionDeleted).toHaveBeenCalledWith({
      agentAddress: row.agent_address,
      deletedSessionId: row.id,
      nextSessionId: 'b-2',
    });
    expect(rows()).toHaveLength(0);
    expect(props.onOpenSession).not.toHaveBeenCalled();
  });

  it('shows ten Sessions, pages through more and back, and reloads with the Session list', async () => {
    const listed = Array.from({ length: 105 }, (_, index) => ({
      id: `s-${index}`,
      agent_address: 'alpha',
      title: `Topic ${index}`,
      last_active_at: new Date(
        Date.UTC(2026, 11, 1, 0, 30 - index),
      ).toISOString(),
    }));
    const pinned = [];
    api.listSessions.mockImplementation(
      async (_addresses, { limit, cursor }) => {
        if (limit > 100) throw new Error('session.list limit exceeded');
        const start = cursor
          ? listed.findIndex((row) => row.id === cursor.session_id) + 1
          : 0;
        const sessions = listed.slice(start, start + limit);
        return {
          pinned: cursor ? [] : pinned,
          sessions,
          next_cursor:
            start + limit < listed.length
              ? { session_id: sessions.at(-1).id }
              : null,
        };
      },
    );
    const props = await mountRecents();
    const named = (label) =>
      [...document.querySelectorAll('button')].find(
        (button) => button.textContent.trim() === label,
      );

    expect(rows()).toHaveLength(10);
    expect(named(t('navigation.recentSessionsLess'))).toBeUndefined();

    api.listSessions.mockRejectedValueOnce(new Error('offline'));
    named(t('navigation.recentSessionsMore')).click();
    await settle();
    expect(rows()).toHaveLength(10);
    expect(document.querySelector('[role="alert"]')).not.toBeNull();
    const requestedPage = api.listSessions.mock.lastCall[1];
    expect(requestedPage.cursor).toEqual({ session_id: 's-9' });
    named(t('common.retry')).click();
    await settle();
    expect(api.listSessions.mock.lastCall[1]).toEqual(requestedPage);
    expect(document.querySelector('[role="alert"]')).toBeNull();
    for (let count = 20; count <= 100; count += 10) {
      expect(rows()).toHaveLength(count);
      named(t('navigation.recentSessionsMore')).click();
      await settle();
    }
    expect(rows().map((row) => row.textContent.trim())).toEqual(
      listed.map((row) => row.title),
    );
    expect(named(t('navigation.recentSessionsMore'))).toBeUndefined();

    // Reloading the expanded list also needs more than one RPC page.
    listed[0].title = 'Changed';
    props.source = { ...props.source, reloadToken: 1 };
    await settle();
    expect(rows()[0].textContent.trim()).toBe('Changed');
    expect(rows()).toHaveLength(105);

    named(t('navigation.recentSessionsLess')).click();
    flushSync();
    expect(rows()).toHaveLength(10);
    expect(named(t('navigation.recentSessionsMore'))).not.toBeUndefined();

    document
      .querySelector(`[aria-label="${t('navigation.newSession')}"]`)
      .click();
    expect(props.onNewSession).toHaveBeenCalledOnce();

    const reads = api.listSessions.mock.calls.length;
    const refresh = Promise.withResolvers();
    api.listSessions.mockReturnValueOnce(refresh.promise);
    props.source = { ...props.source, reloadToken: 2 };
    await settle();
    expect(api.listSessions).toHaveBeenCalledTimes(reads + 1);
    // Reveal cached rows while the ten-row refresh is still in flight.
    named(t('navigation.recentSessionsMore')).click();
    await settle();
    expect(rows()).toHaveLength(20);
    refresh.resolve({
      sessions: listed.slice(0, 10),
      next_cursor: { session_id: 's-9' },
    });
    await settle();
    expect(api.listSessions.mock.lastCall[1].cursor).toEqual({
      session_id: 's-9',
    });
    expect(rows()).toHaveLength(20);
    expect(named(t('navigation.recentSessionsMore'))).not.toBeUndefined();

    // Pins show on top of the Sessions, not in place of them.
    pinned.push({
      id: 'pin',
      agent_address: 'alpha',
      title: 'Kept',
      pinned_at: '2026-11-01T00:00:00Z',
    });
    props.source = { ...props.source, reloadToken: 3 };
    await settle();
    expect(rows()).toHaveLength(21);
    expect(rows()[0].textContent.trim()).toBe('Kept');

    api.listSessions.mockRejectedValueOnce(new Error('roster unavailable'));
    props.source = { ...props.source, roster: [ROSTER[1]] };
    await settle();
    expect(rows()).toHaveLength(0);
    expect(document.querySelector('[role="alert"]')).not.toBeNull();
  });

  it('says so when the Sessions cannot be read', async () => {
    api.listSessions.mockRejectedValue(new Error('offline'));
    await mountRecents();

    expect(document.querySelector('[role="alert"]').textContent).toContain(
      t('navigation.recentSessionsError'),
    );
  });
});
