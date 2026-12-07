// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, tick, unmount } from 'svelte';
import { fromStore, writable } from 'svelte/store';
import { init, t } from '../../../lib/i18n.js';

const listNewTools = vi.fn();
const applyNewTools = vi.fn();
const acknowledgeNewTools = vi.fn();
vi.mock(
  'svelte',
  async () => import('../../../../node_modules/svelte/src/index-client.js'),
);
vi.mock(
  'svelte/store',
  async () =>
    import('../../../../node_modules/svelte/src/store/index-client.js'),
);
vi.mock('$lib/api.js', () => ({
  listNewTools: (...args) => listNewTools(...args),
  applyNewTools: (...args) => applyNewTools(...args),
  acknowledgeNewTools: (...args) => acknowledgeNewTools(...args),
}));
const { default: NewToolsDialog } = await import('../NewToolsDialog.svelte');
const { holdOpenDialog } = await import('../../ui/modalFocus.js');

init('en');
const OFFER = {
  tools: [
    {
      name: 'weather',
      description: 'Look up the weather. Returns a forecast.',
      family_label: null,
      extension: 'weather',
    },
  ],
  agents: [
    { id: 'alice', name: 'Alice', mode: 'all', enabled: true },
    { id: 'bob', name: 'Bob', mode: 'selected', enabled: false },
  ],
};
let component;

async function settle() {
  for (let index = 0; index < 4; index += 1) {
    await Promise.resolve();
    await tick();
  }
  flushSync();
}

function dialog() {
  return document.querySelector('[role="dialog"]');
}

function agentBox(name) {
  return [...dialog().querySelectorAll('[role="checkbox"]')].find((box) =>
    box.textContent.includes(name),
  );
}

beforeEach(() => {
  listNewTools.mockReset().mockResolvedValue(structuredClone(OFFER));
  acknowledgeNewTools.mockReset().mockResolvedValue({ updated: [] });
  applyNewTools.mockReset().mockResolvedValue({ updated: [] });
});

afterEach(async () => {
  if (component) await unmount(component);
  component = null;
  document.body.innerHTML = '';
});

describe('NewToolsDialog', () => {
  it('preselects the Agents with all Tools and saves the chosen ones', async () => {
    component = mount(NewToolsDialog, { target: document.body });
    await settle();

    expect(dialog().textContent).toContain(
      t('newTools.titleOne', { name: 'weather' }),
    );
    // The Agent's text is its first sentence; the rest is for Agents.
    expect(dialog().textContent).toContain('Look up the weather.');
    expect(dialog().textContent).not.toContain('Returns a forecast.');
    expect(agentBox('Alice').getAttribute('aria-checked')).toBe('true');
    expect(agentBox('Bob').getAttribute('aria-checked')).toBe('false');

    agentBox('Alice').click();
    agentBox('Bob').click();
    flushSync();
    listNewTools.mockResolvedValue({ tools: [], agents: [] });
    [...dialog().querySelectorAll('button')]
      .find((button) => button.textContent.trim() === t('common.save'))
      .click();
    await settle();

    expect(applyNewTools).toHaveBeenCalledExactlyOnceWith(['weather'], ['bob']);
    expect(dialog()).toBeNull();
  });

  it('keeps the starting choice when closed', async () => {
    component = mount(NewToolsDialog, { target: document.body });
    await settle();
    agentBox('Bob').click();
    flushSync();

    dialog().parentElement.click();
    await settle();
    expect(dialog()).not.toBeNull();
    expect(acknowledgeNewTools).not.toHaveBeenCalled();
    listNewTools.mockResolvedValue({ tools: [], agents: [] });

    dialog()
      .querySelector(`button[aria-label="${t('common.close')}"]`)
      .click();
    await settle();

    expect(acknowledgeNewTools).toHaveBeenCalledExactlyOnceWith(['weather']);
    expect(applyNewTools).not.toHaveBeenCalled();
    expect(dialog()).toBeNull();
  });

  it('keeps a failed save editable and lets the user dismiss a failed acknowledgement', async () => {
    const onToast = vi.fn();
    const refresh = fromStore(writable(0));
    component = mount(NewToolsDialog, {
      target: document.body,
      props: {
        onToast,
        get refreshToken() {
          return refresh.current;
        },
      },
    });
    await settle();
    applyNewTools.mockRejectedValue(new Error('save failed'));
    acknowledgeNewTools.mockRejectedValue(new Error('acknowledgement failed'));
    agentBox('Bob').click();
    [...dialog().querySelectorAll('button')]
      .find((button) => button.textContent.trim() === t('common.save'))
      .click();
    await settle();
    expect(dialog().querySelector('[role="alert"]').textContent).toContain(
      'save failed',
    );
    expect(agentBox('Bob').getAttribute('aria-checked')).toBe('true');
    dialog()
      .querySelector(`button[aria-label="${t('common.close')}"]`)
      .click();
    await settle();
    expect(dialog()).toBeNull();
    expect(onToast).toHaveBeenCalledWith({
      title: 'acknowledgement failed',
      variant: 'error',
    });
    listNewTools.mockResolvedValue({
      ...OFFER,
      tools: [...OFFER.tools, { name: 'another' }],
    });
    refresh.current++;
    await settle();
    expect(dialog().textContent).toContain('another');
    // Another client resolved the only new arrival; the old dismissal still applies.
    listNewTools.mockResolvedValue(OFFER);
    refresh.current++;
    await settle();
    expect(dialog()).toBeNull();
  });

  it('waits while the user has another dialog open', async () => {
    const release = holdOpenDialog();
    component = mount(NewToolsDialog, { target: document.body });
    await settle();
    expect(listNewTools).toHaveBeenCalled();
    expect(dialog()).toBeNull();

    release();
    await settle();
    expect(dialog()).not.toBeNull();
  });
});
