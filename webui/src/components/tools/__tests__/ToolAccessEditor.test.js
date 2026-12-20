// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';

import { init, t } from '../../../lib/i18n.js';
import { HOVER_CARD_SHOW_DELAY_MS } from '../../../lib/tooltip.js';

vi.mock('svelte', async () => {
  return import('../../../../node_modules/svelte/src/index-client.js');
});

const { default: ToolAccessEditor } =
  await import('../ToolAccessEditor.svelte');

const tools = [
  {
    name: 'read',
    description: 'Read a file from disk.',
    family: 'files',
    activation: 'configurable',
    ready: true,
  },
  {
    name: 'write',
    description: 'Write a file to disk.',
    family: 'files',
    activation: 'configurable',
    ready: true,
  },
  {
    name: 'session_search',
    family: 'sessions',
    activation: 'configurable',
    ready: true,
  },
  {
    name: 'session_read',
    family: 'sessions',
    activation: 'follows',
    activation_source: 'session_search',
    ready: true,
  },
  {
    name: 'memory',
    family: null,
    activation: 'memory_mode',
    ready: true,
  },
  {
    name: 'analyze_image',
    family: 'media',
    activation: 'configurable',
    constraints: ['image_fallback_route'],
    ready: true,
  },
  {
    name: 'generate_image',
    family: 'media',
    activation: 'configurable',
    ready: true,
  },
  {
    name: 'ha_get_state',
    family: 'extension:homeassistant:home_assistant',
    family_label: 'Home Assistant',
    activation: 'configurable',
    ready: true,
    extension: 'homeassistant',
  },
  {
    name: 'ha_call_service',
    family: 'extension:homeassistant:home_assistant',
    family_label: 'Home Assistant',
    activation: 'configurable',
    ready: true,
  },
  {
    name: 'mcp_github',
    is_app: true,
    description: 'CLI management instructions',
    summary: 'Repository access',
    family: null,
    activation: 'configurable',
    ready: true,
    extension: 'mcp',
  },
];

describe('ToolAccessEditor', () => {
  let mountedComponent;

  beforeEach(() => {
    document.body.innerHTML = '';
    init('en');
    mountedComponent = null;
  });

  afterEach(async () => {
    if (mountedComponent) {
      await unmount(mountedComponent);
      mountedComponent = null;
    }
    document.body.innerHTML = '';
  });

  it.each([
    ['read', 'true', { mode: 'all', denied: ['read'] }],
    ['mcp_github', 'true', { mode: 'all', denied: ['mcp_github'] }],
    // An Extension Tool is part of All mode like every other Tool.
    ['computer', 'true', { mode: 'all', denied: ['computer'] }],
  ])(
    'toggles %s with one binary checkbox while keeping All mode',
    (name, checked, expected) => {
      const onChange = vi.fn();
      mountedComponent = mount(ToolAccessEditor, {
        target: document.body,
        props: {
          value: { mode: 'all' },
          tools: [
            ...tools,
            {
              name: 'computer',
              activation: 'configurable',
              extension: 'computer_use',
              ready: true,
            },
          ],
          onChange,
        },
      });
      flushSync();
      expect(toolChip(name).getAttribute('aria-checked')).toBe(checked);
      toolChip(name).click();
      expect(onChange).toHaveBeenCalledWith(expected);
    },
  );

  it('selects all Tools inside the ceiling', () => {
    const onChange = vi.fn();
    mountedComponent = mount(ToolAccessEditor, {
      target: document.body,
      props: {
        value: { mode: 'none' },
        tools: [...tools, { name: 'computer', extension: 'computer_use' }],
        ceiling: ['read', 'computer'],
        onChange,
      },
    });
    flushSync();
    document.querySelector('[data-select-all]').click();
    const selected = onChange.mock.calls.at(-1)[0];
    expect(selected.mode).toBe('selected');
    expect(selected.allowed).toEqual(
      expect.arrayContaining(['read', 'computer']),
    );
    expect(selected.allowed).toHaveLength(2);
    expect(toolChip('read').disabled).toBe(false);
    // The image override only exists inside the Project ceiling.
    expect(
      document.querySelector('button[aria-label="Available with vision"]'),
    ).toBeNull();
  });

  it('clears all access and permits individual selection from an empty policy', async () => {
    const onChange = vi.fn();
    const props = {
      value: { mode: 'all', granted: ['analyze_image', 'computer'] },
      tools,
      onChange,
    };
    mountedComponent = mount(ToolAccessEditor, {
      target: document.body,
      props,
    });
    flushSync();
    document.querySelector('[data-select-none]').click();
    flushSync();
    expect(onChange).toHaveBeenLastCalledWith({ mode: 'none' });
    await unmount(mountedComponent);
    mountedComponent = mount(ToolAccessEditor, {
      target: document.body,
      props: { ...props, value: { mode: 'none' } },
    });
    flushSync();
    expect(
      [...document.querySelectorAll('[data-tool-name]')].every(
        (tool) =>
          tool.getAttribute('aria-checked') === 'false' && !tool.disabled,
      ),
    ).toBe(true);
    toolChip('read').click();
    expect(onChange.mock.calls.at(-1)[0]).toEqual({
      mode: 'selected',
      allowed: ['read'],
      denied: ['session_read', 'memory'],
    });
    expect(onChange.mock.calls.at(-1)[0].granted).toBeUndefined();
  });

  it('keeps Tool rows compact and shows complete details on hover', () => {
    mountedComponent = mount(ToolAccessEditor, {
      target: document.body,
      props: {
        value: { mode: 'selected', allowed: ['read'] },
        tools,
        memoryPromptMode: 'off',
      },
    });
    flushSync();

    const sessionRead = toolChip('session_read');
    expect(sessionRead.getAttribute('aria-label')).toBe('session_read');
    expect(sessionRead.getAttribute('aria-checked')).toBe('true');
    expect(
      document.getElementById(sessionRead.getAttribute('aria-describedby'))
        .textContent,
    ).toBe(t('toolAccess.automatic'));
    expect(toolChip('read').textContent.trim()).toBe('read');
    const readTip = toolTipWithText('Read a file from disk.');
    expect(readTip.textContent).toContain('Read a file from disk.');
    // Every card names the Tool's source.
    expect(readTip.textContent).toContain(t('toolAccess.source.builtIn'));
    // An Extension Tool names its Extension by id.
    expect(
      toolTipWithText('ha_get_state').querySelector('.tool-access-facts code')
        .textContent,
    ).toBe('homeassistant');
    // A row in the Extensions group names its Extension.
    expect(
      toolChip('mcp_github').querySelector('.tool-catalog-source').textContent,
    ).toBe('mcp');
    const appTip = toolTipWithText('Repository access');
    expect(appTip.textContent).toContain(t('toolAccess.activation.app'));
    expect(appTip.textContent).not.toContain('CLI management instructions');
    expect(readTip.dataset.floatingOpen).toBe('false');

    vi.useFakeTimers();
    toolChip('read')
      .closest('.tool-access-chip-wrap')
      .dispatchEvent(new Event('pointerenter'));
    vi.advanceTimersByTime(HOVER_CARD_SHOW_DELAY_MS);
    vi.useRealTimers();
    expect(readTip.dataset.floatingOpen).toBe('true');

    expect(document.body.textContent).toContain(
      t('toolAccess.activation.memoryOff'),
    );
    expect(buttonByAriaLabel('Available with vision').disabled).toBe(true);
    expect(document.body.textContent).toContain(
      t('toolAccess.family.individual'),
    );
    expect(document.body.textContent).not.toContain('Allow current');
    expect(document.body.textContent).not.toContain('Block current');
  });

  it.each([false, true])(
    'edits the saved vision grant (%s) from the image Tool details',
    (granted) => {
      const onChange = vi.fn();
      const value = {
        mode: 'all',
        granted: granted ? ['analyze_image', 'computer'] : ['computer'],
      };
      mountedComponent = mount(ToolAccessEditor, {
        target: document.body,
        props: { value, tools, onChange },
      });
      flushSync();
      toolChip('analyze_image').focus();
      const control = buttonByAriaLabel('Available with vision');
      expect(control.closest('.tool-access-tip').dataset.floatingOpen).toBe(
        'true',
      );
      expect(control.getAttribute('aria-checked')).toBe(String(granted));
      control.click();
      expect(onChange).toHaveBeenCalledWith({
        mode: 'all',
        granted: granted ? ['computer'] : ['computer', 'analyze_image'],
      });
    },
  );

  it.each([
    { value: { mode: 'none', granted: ['analyze_image'] } },
    { value: { mode: 'all', denied: ['analyze_image'] } },
    { value: { mode: 'selected', allowed: [] } },
    { value: { mode: 'all' }, disabled: true },
  ])('disables the image override with disabled access: %j', (props) => {
    const onChange = vi.fn();
    mountedComponent = mount(ToolAccessEditor, {
      target: document.body,
      props: { ...props, tools, onChange },
    });
    flushSync();
    const control = buttonByAriaLabel('Available with vision');
    expect(control.disabled).toBe(true);
    control.click();
    expect(onChange).not.toHaveBeenCalled();
  });

  it.each([
    ['All Files Tools', ['read'], ['read', 'write']],
    // An Extension-declared family is labelled by its declared name.
    ['All Home Assistant Tools', [], ['ha_call_service', 'ha_get_state']],
    // Extension Tools without a family of their own share one group.
    ['All Extensions Tools', [], ['mcp_github']],
  ])(
    'uses one family checkbox (%s) for every member',
    (familyLabel, allowed, expected) => {
      const onChange = vi.fn();
      mountedComponent = mount(ToolAccessEditor, {
        target: document.body,
        props: { value: { mode: 'selected', allowed }, tools, onChange },
      });
      flushSync();

      buttonByAriaLabel(familyLabel).click();
      expect(onChange).toHaveBeenCalledWith({
        mode: 'selected',
        allowed: expected,
      });
    },
  );

  const liveCallTools = ['send_message', 'end_call'].map((name) => ({
    name,
    family: 'live',
    activation: 'configurable',
    constraints: ['live_call'],
    ready: true,
  }));

  it.each([
    // Only the Live voice Agents list the Live call Tools; a stored one is
    // not a missing Tool elsewhere.
    [false, ['read', 'session_read', 'memory'], ['send_message', 'end_call']],
    // Their policy is their whole Tool set: no automatic Tool is listed.
    [true, ['read', 'send_message', 'end_call'], ['session_read', 'memory']],
  ])(
    'lists the Tools its Agent can use (liveCall: %s)',
    (liveCall, shown, hidden) => {
      mountedComponent = mount(ToolAccessEditor, {
        target: document.body,
        props: {
          value: {
            mode: 'selected',
            allowed: ['read', 'send_message'],
            granted: ['send_message'],
          },
          tools: [...tools, ...liveCallTools],
          liveCall,
        },
      });
      flushSync();
      const names = [...document.querySelectorAll('[data-tool-name]')].map(
        (tool) => tool.dataset.toolName,
      );
      expect(names).toEqual(expect.arrayContaining(shown));
      for (const name of hidden) expect(names).not.toContain(name);
      expect(
        document.body.textContent.includes(t('toolAccess.family.live')),
      ).toBe(liveCall);
    },
  );

  it('filters live by name, description and family without changing hidden permissions', () => {
    const onChange = vi.fn();
    mountedComponent = mount(ToolAccessEditor, {
      target: document.body,
      props: { value: { mode: 'all' }, tools, onChange },
    });
    flushSync();
    const search = document.querySelector('input[type="search"]');
    const visibleTools = (query) => {
      search.value = query;
      search.dispatchEvent(new Event('input', { bubbles: true }));
      flushSync();
      return [...document.querySelectorAll('[data-tool-name]')].map(
        (tool) => tool.dataset.toolName,
      );
    };

    expect(visibleTools('session')).toEqual(['session_read', 'session_search']);
    expect(visibleTools('from disk')).toEqual(['read']);
    // The family checkbox and None only change the visible members.
    buttonByAriaLabel('All Files Tools').click();
    expect(onChange).toHaveBeenLastCalledWith({
      mode: 'all',
      denied: ['read'],
    });
    expect(visibleTools('Home Assistant')).toEqual([
      'ha_call_service',
      'ha_get_state',
    ]);

    document.querySelector('[data-select-none]').click();
    const cleared = onChange.mock.calls.at(-1)[0];
    expect(cleared.mode).toBe('all');
    expect([...cleared.denied].sort()).toEqual([
      'ha_call_service',
      'ha_get_state',
    ]);
    expect(document.querySelector('[role="radiogroup"]')).toBeNull();
  });

  describe('On-demand Tools', () => {
    const loadingTools = [
      ...tools.map((tool) =>
        ['read', 'write'].includes(tool.name)
          ? { ...tool, loaded_by_default: true }
          : tool,
      ),
      { name: 'message_parent', activation: 'session_grant', ready: true },
    ];

    function mountLoading(props) {
      mountedComponent = mount(ToolAccessEditor, {
        target: document.body,
        props: {
          value: { mode: 'all', denied: ['generate_image'] },
          tools: loadingTools,
          ...props,
        },
      });
      flushSync();
    }

    const pins = () => [
      ...document.querySelectorAll('[data-tool-always-loaded]'),
    ];
    const pinNames = (pressed) =>
      pins()
        .filter((pin) => pin.getAttribute('aria-pressed') === String(pressed))
        .map((pin) => pin.dataset.toolAlwaysLoaded);
    const loadingSwitch = () =>
      document.querySelector('.tool-loading-line [role="radiogroup"]');
    const loadingOptions = () => [
      ...loadingSwitch().querySelectorAll('[role="radio"]'),
    ];
    const chooseOnDemand = (label) => {
      const option = loadingOptions().find(
        (item) => item.textContent.trim() === label,
      );
      expect(option).toBeTruthy();
      option.click();
      flushSync();
    };
    const choiceLabel = () =>
      loadingOptions()
        .find((item) => item.getAttribute('aria-checked') === 'true')
        .textContent.trim();
    // The shared default is its own option, marked "(default)".
    const defaultLabel = (on) =>
      t('common.defaultOption', {
        label: t(on ? 'toolAccess.onDemand.on' : 'toolAccess.onDemand.off'),
      });

    it('offers the choice only to editors that enable it', async () => {
      mountLoading({ toolLoadingEditable: false, toolLoading: null });
      expect(loadingSwitch()).toBeNull();
      expect(pins()).toEqual([]);
    });

    // Without its own choice the Agent follows the shared default; an own
    // choice keeps an own list, and the "(default)" option drops only the
    // choice.
    it.each([
      [null, false, 'on', { on_demand: true }],
      [null, true, 'off', { on_demand: false }],
      [
        { on_demand: true, always_loaded: ['read'] },
        false,
        'default',
        { always_loaded: ['read'] },
      ],
    ])(
      'chooses On-demand Tools from %j over a default switched on=%s (%s)',
      (toolLoading, sharedOn, choice, expected) => {
        const onToolLoadingChange = vi.fn();
        mountLoading({
          toolLoadingEditable: true,
          toolLoading,
          toolLoadingDefault: { on_demand: sharedOn, always_loaded: ['read'] },
          onToolLoadingChange,
        });
        expect(choiceLabel()).toBe(
          toolLoading ? t('toolAccess.onDemand.on') : defaultLabel(sharedOn),
        );
        expect(pins().length > 0).toBe(toolLoading?.on_demand ?? sharedOn);
        chooseOnDemand(
          choice === 'default'
            ? defaultLabel(sharedOn)
            : t(`toolAccess.onDemand.${choice}`),
        );
        expect(onToolLoadingChange).toHaveBeenCalledWith(expected);
      },
    );

    // The stored value stays for when Tools are allowed again.
    it('hides the switch and pins without Tool access and keeps the stored value', async () => {
      const onChange = vi.fn();
      const onToolLoadingChange = vi.fn();
      const props = {
        toolLoadingEditable: true,
        toolLoading: { on_demand: true, always_loaded: ['read'] },
        onChange,
        onToolLoadingChange,
      };
      mountLoading(props);
      expect(loadingSwitch()).toBeTruthy();
      document.querySelector('[data-select-none]').click();
      expect(onChange).toHaveBeenLastCalledWith({ mode: 'none' });

      await unmount(mountedComponent);
      mountLoading({ ...props, value: { mode: 'none' } });
      expect(loadingSwitch()).toBeNull();
      expect(pins()).toEqual([]);
      toolChip('read').click();
      expect(onChange.mock.calls.at(-1)[0]).toMatchObject({
        mode: 'selected',
        allowed: ['read'],
      });
      expect(onToolLoadingChange).not.toHaveBeenCalled();
    });

    it('shows the inherited list and writes the whole list on the first change', () => {
      const onToolLoadingChange = vi.fn();
      mountLoading({
        toolLoadingEditable: true,
        toolLoading: null,
        toolLoadingDefault: {
          on_demand: true,
          always_loaded: ['read', 'write', 'mcp_github'],
        },
        onToolLoadingChange,
      });

      expect(pinNames(true)).toEqual(['read', 'write']);
      // An app can still be allowed or denied. An old pin stays in the
      // saved list without becoming a choice or affecting either count.
      for (const name of ['generate_image', 'message_parent', 'mcp_github']) {
        expect(toolChip(name)).toBeTruthy();
        expect(pinNames(false)).not.toContain(name);
      }
      expect(
        document
          .querySelector('[data-tool-loading-summary]')
          .textContent.trim(),
      ).toBe(
        `${t('toolAccess.alwaysLoaded.summary', {
          alwaysLoaded: 2,
          onDemand: pinNames(false).length,
        })} ${t('toolAccess.alwaysLoaded.followsDefault')}`,
      );
      expect(
        [...document.querySelectorAll('button')].some(
          (button) =>
            button.textContent.trim() === t('toolAccess.alwaysLoaded.reset'),
        ),
      ).toBe(false);

      document
        .querySelector('[data-tool-always-loaded="session_search"]')
        .click();
      expect(onToolLoadingChange).toHaveBeenCalledWith({
        always_loaded: ['read', 'write', 'mcp_github', 'session_search'],
      });
    });

    it('resets an own list and keeps it while switched off', () => {
      const onToolLoadingChange = vi.fn();
      const toolLoading = { on_demand: true, always_loaded: ['memory'] };
      mountLoading({
        toolLoadingEditable: true,
        toolLoading,
        // Off is an own choice only over a default switched on.
        toolLoadingDefault: { on_demand: true, always_loaded: [] },
        onToolLoadingChange,
      });
      expect(pinNames(true)).toEqual(['memory']);

      buttonWithText(t('toolAccess.alwaysLoaded.reset')).click();
      expect(onToolLoadingChange).toHaveBeenLastCalledWith({ on_demand: true });
      chooseOnDemand(t('toolAccess.onDemand.off'));
      expect(onToolLoadingChange).toHaveBeenLastCalledWith({
        on_demand: false,
        always_loaded: ['memory'],
      });
    });
  });
});

function toolChip(name) {
  const chip = document.querySelector(`[data-tool-name="${name}"]`);
  expect(chip, name).toBeTruthy();
  return chip;
}

function toolTipWithText(text) {
  const tip = [...document.querySelectorAll('.tool-access-tip')].find(
    (candidate) => candidate.textContent?.includes(text),
  );
  expect(tip, text).toBeTruthy();
  return tip;
}

function buttonByAriaLabel(label) {
  const button = document.querySelector(`button[aria-label="${label}"]`);
  expect(button, label).toBeTruthy();
  return button;
}

function buttonWithText(text) {
  const button = [...document.querySelectorAll('button')].find(
    (candidate) => candidate.textContent.trim() === text,
  );
  expect(button, text).toBeTruthy();
  return button;
}
