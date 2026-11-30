// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createRawSnippet, flushSync, mount, unmount } from 'svelte';
import { t } from '../../../lib/i18n.js';

vi.mock('svelte', async () => {
  return import('../../../../node_modules/svelte/src/index-client.js');
});

const { default: SecondaryPane } = await import('../SecondaryPane.svelte');

const children = createRawSnippet(() => ({ render: () => '<p>List</p>' }));

describe('SecondaryPane', () => {
  const mounted = [];

  beforeEach(() => {
    localStorage.clear();
    document.body.innerHTML = '';
  });

  afterEach(() => {
    for (const component of mounted.splice(0)) unmount(component);
    document.body.innerHTML = '';
  });

  function render(props) {
    const target = document.createElement('div');
    document.body.append(target);
    mounted.push(
      mount(SecondaryPane, { target, props: { children, ...props } }),
    );
    flushSync();
    const pane = target.querySelector('.secondary-pane');
    const handle = target.querySelector(
      `[role="separator"][aria-label="${t('common.resizeSidebar')}"]`,
    );
    return {
      pane,
      handle,
      width: () => pane.style.getPropertyValue('--secondary-pane-width'),
      press(key, shiftKey = false) {
        handle.dispatchEvent(
          new KeyboardEvent('keydown', { key, shiftKey, bubbles: true }),
        );
        flushSync();
      },
    };
  }

  it('resizes within its bounds and remembers each view width on its own', () => {
    const agents = render({ paneKey: 'agents', class: 'agent-list-pane' });
    const settings = render({ paneKey: 'settings', tag: 'nav' });
    expect(agents.pane.tagName).toBe('ASIDE');
    expect(agents.pane.classList.contains('agent-list-pane')).toBe(true);
    expect(settings.pane.tagName).toBe('NAV');
    expect(agents.width()).toBe('216px');

    agents.press('ArrowRight', true);
    expect(agents.width()).toBe('256px');
    agents.press('End');
    agents.press('ArrowRight');
    expect(agents.width()).toBe('480px');
    expect(agents.handle.getAttribute('aria-valuenow')).toBe('480');
    agents.press('ArrowLeft');
    expect(localStorage.getItem('vbot.secondaryPane.agents')).toBe('472');
    expect(settings.width()).toBe('216px');

    // The pointer drags the pane's right edge.
    agents.pane.getBoundingClientRect = () => ({ left: 100 });
    agents.handle.dispatchEvent(
      new PointerEvent('pointerdown', { button: 0, bubbles: true }),
    );
    agents.handle.dispatchEvent(
      new PointerEvent('pointermove', { clientX: 400, bubbles: true }),
    );
    flushSync();
    expect(agents.width()).toBe('300px');
    expect(localStorage.getItem('vbot.secondaryPane.agents')).toBe('472');
    agents.handle.dispatchEvent(
      new PointerEvent('pointerup', { bubbles: true }),
    );
    expect(localStorage.getItem('vbot.secondaryPane.agents')).toBe('300');

    expect(render({ paneKey: 'agents' }).width()).toBe('300px');
    agents.handle.dispatchEvent(new MouseEvent('dblclick', { bubbles: true }));
    flushSync();
    expect(agents.width()).toBe('216px');
    expect(localStorage.getItem('vbot.secondaryPane.agents')).toBe('216');
  });

  it('follows widths its storage receives later and writes there instead of the browser', () => {
    let stored = null;
    let notify = () => {};
    const storage = {
      read: vi.fn(() => stored),
      write: vi.fn(),
      subscribe: (listener) => {
        notify = listener;
        return () => {};
      },
    };
    const pane = render({ paneKey: 'swarm', storage });
    expect(pane.width()).toBe('216px');

    stored = 320;
    notify();
    flushSync();
    expect(pane.width()).toBe('320px');
    pane.press('ArrowRight');
    expect(storage.write).toHaveBeenCalledWith('vbot.secondaryPane.swarm', 328);
    expect(localStorage.length).toBe(0);
  });
});
