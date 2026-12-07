// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, tick, unmount } from 'svelte';

import { init, t } from '../../lib/i18n.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';

const api = vi.hoisted(() => ({ listSessions: vi.fn() }));
vi.mock(
  'svelte',
  async () => import('../../../node_modules/svelte/src/index-client.js'),
);
vi.mock('$lib/api.js', async (importOriginal) => ({
  ...(await importOriginal()),
  listSessions: api.listSessions,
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
    onShowAll: vi.fn(),
    ...overrides,
  });
  component = mount(RecentSessions, { target: document.body, props });
  await settle();
  return props;
}

const rows = () => [...document.querySelectorAll('.sidebar-sessions__row')];

describe('RecentSessions', () => {
  it("lists the roster's conversations newest first, names their Agent and marks the shown one", async () => {
    api.listSessions.mockResolvedValue({
      sessions: [
        {
          id: 'a-1',
          agent_address: 'alpha',
          title: 'Older topic',
          last_active_at: '2026-12-05T10:00:00Z',
        },
        {
          id: 'b-1',
          agent_address: 'project:p1/beta',
          title: 'Newer topic',
          last_active_at: '2026-12-06T10:00:00Z',
          local_unread_count: 1,
        },
      ],
    });
    const props = await mountRecents();

    expect(api.listSessions).toHaveBeenCalledWith(
      ['alpha', 'project:p1/beta'],
      expect.objectContaining({
        splitPinned: false,
        includeSubagents: false,
        includeCron: false,
        includeChannels: false,
      }),
    );
    expect(rows().map((row) => row.textContent.trim())).toEqual([
      expect.stringMatching(/Newer topic\s*Beta/),
      expect.stringMatching(/Older topic\s*Alpha/),
    ]);
    expect(rows()[0].querySelector('.tab-indicator--unread')).not.toBeNull();
    expect(rows()[1].getAttribute('aria-current')).toBe('page');

    rows()[0].click();
    expect(props.onOpenSession).toHaveBeenCalledWith(
      expect.objectContaining({ id: 'b-1', agent_address: 'project:p1/beta' }),
    );

    props.chatShown = false;
    flushSync();
    expect(rows()[1].hasAttribute('aria-current')).toBe(false);
  });

  it('starts a Session, opens all Sessions and reloads with the Session list', async () => {
    api.listSessions.mockResolvedValue({ sessions: [] });
    const props = await mountRecents();
    const named = (label) =>
      [...document.querySelectorAll('button')].find((button) =>
        button.textContent.includes(label),
      );

    named(t('navigation.newSession')).click();
    named(t('navigation.allSessions')).click();
    expect(props.onNewSession).toHaveBeenCalledOnce();
    expect(props.onShowAll).toHaveBeenCalledOnce();

    props.source = { ...props.source, reloadToken: 1 };
    await settle();
    expect(api.listSessions).toHaveBeenCalledTimes(2);
  });

  it('says so when the Sessions cannot be read', async () => {
    api.listSessions.mockRejectedValue(new Error('offline'));
    await mountRecents();

    expect(document.querySelector('[role="alert"]').textContent).toContain(
      t('navigation.recentSessionsError'),
    );
  });
});
