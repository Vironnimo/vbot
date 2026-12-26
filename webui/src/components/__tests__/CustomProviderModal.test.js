// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { waitForCondition } from './render.support.js';

import { ApiClientError } from '../../lib/api/transport.js';
import { init } from '../../lib/i18n.js';
import { rpcBackedApiMock } from './apiMock.support.js';

const rpcMock = vi.fn();

vi.mock('svelte', async () => {
  return import('../../../node_modules/svelte/src/index-client.js');
});

vi.mock('$lib/api.js', () => rpcBackedApiMock(rpcMock));

const { default: CustomProviderModal } =
  await import('../settings/CustomProviderModal.svelte');

describe('CustomProviderModal', () => {
  let mountedComponent;

  beforeEach(() => {
    document.body.innerHTML = '';
    init('en');
    rpcMock.mockReset();
    rpcMock.mockResolvedValue({ provider: { id: 'local-ai' } });
    mountedComponent = null;
  });

  afterEach(async () => {
    if (mountedComponent) {
      await unmount(mountedComponent);
    }
    document.body.innerHTML = '';
  });

  it('creates a keyless Custom Provider with manual Model facts', async () => {
    const onSaved = vi.fn().mockResolvedValue(undefined);
    mountedComponent = mount(CustomProviderModal, {
      target: document.body,
      props: { onSaved },
    });
    flushSync();

    // Save stays enabled; a click on it marks the fields that need fixing.
    button('Save').click();
    await waitForCondition(() =>
      document.getElementById('custom-provider-id-error'),
    );
    expect(document.getElementById('custom-provider-base-url-error')).not.toBe(
      null,
    );
    expect(rpcMock).not.toHaveBeenCalled();

    input('custom-provider-id', 'existing');
    input('custom-provider-name', 'Local AI');
    input('custom-provider-base-url', 'http://127.0.0.1:8080/v1');
    chooseDropdownOption('custom-provider-auth', 'No API key');
    button('Add Model').click();
    flushSync();
    input('custom-model-0-id', '__proto__');
    input('custom-model-0-name', 'Chat Model');
    input('custom-model-0-context', '65536');
    input('custom-model-0-output', '2048');
    input('custom-model-0-tasks', 'chat, text_output');
    input('custom-model-0-voices-0', 'Temporary');
    input('custom-model-0-voices-1', 'Lina, Studio');
    input('custom-model-0-voices-0', '');
    rpcMock.mockRejectedValueOnce(
      new ApiClientError('settings_conflict', 'ID conflict'),
    );
    button('Save').click();
    await waitForCondition(() =>
      document.querySelector('#custom-provider-form [role="alert"]'),
    );
    expect(rpcMock.mock.calls[0][1].expected_revision).toBe('absent');
    expect(onSaved).not.toHaveBeenCalled();
    input('custom-provider-id', 'local-ai');
    button('Save').click();

    await waitForCondition(() => onSaved.mock.calls.length === 1);
    expect(rpcMock).toHaveBeenLastCalledWith('provider.custom_save', {
      expected_revision: 'absent',
      provider: {
        id: 'local-ai',
        name: 'Local AI',
        adapter: 'openai_compatible',
        base_url: 'http://127.0.0.1:8080/v1',
        auth: 'none',
        models_endpoint: '/models',
        defaults: {},
        models: {
          ['__proto__']: {
            name: 'Chat Model',
            context_window: 65536,
            max_output_tokens: 2048,
            capabilities: {
              vision: false,
              tools: true,
              json_mode: false,
              reasoning: false,
              input_modalities: ['text'],
              output_modalities: ['text'],
              task_types: ['chat', 'text_output'],
              supported_parameters: [],
              supported_voices: ['Lina, Studio'],
              task_options: {},
            },
          },
        },
      },
    });
    expect(onSaved).toHaveBeenCalledOnce();
  });

  it('edits without reading or replacing an existing API key', async () => {
    mountedComponent = mount(CustomProviderModal, {
      target: document.body,
      props: {
        provider: {
          id: 'gateway',
          revision: 'rev-1',
          name: 'Gateway',
          adapter: 'openai_compatible',
          base_url: 'https://gateway.example/v1',
          auth: 'api_key',
          models_endpoint: null,
          defaults: { temperature: 0 },
          models: {
            model: {
              name: 'Model',
              context_window: null,
              max_output_tokens: null,
              capabilities: {
                vision: false,
                tools: true,
                json_mode: false,
                reasoning: false,
                input_modalities: ['text'],
                output_modalities: ['text'],
                task_types: ['chat'],
                supported_parameters: [],
                supported_voices: ['Lina, Studio', 'Nord', 'West,,'],
                task_options: {},
              },
            },
          },
        },
      },
    });
    flushSync();

    expect(document.getElementById('custom-provider-id').disabled).toBe(true);
    expect(document.querySelector('input[type="password"]')).toBeNull();
    // Another writer changed the record after the modal opened.
    rpcMock.mockRejectedValueOnce(
      new ApiClientError('settings_conflict', 'Settings changed', {
        details: { code: 'settings_conflict', message: 'Settings changed' },
      }),
    );
    input('custom-provider-name', 'Renamed Gateway');
    button('Save').click();

    await waitForCondition(() =>
      document.body.textContent.includes('was changed elsewhere'),
    );
    const params = rpcMock.mock.calls[0][1];
    expect(params.expected_revision).toBe('rev-1');
    expect(params.api_key).toBeUndefined();
    expect(params.provider.name).toBe('Renamed Gateway');
    expect(params.provider.models_endpoint).toBeNull();
    expect(params.provider.models.model.name).toBe('Model');
    expect(params.provider.models.model.capabilities.supported_voices).toEqual([
      'Lina, Studio',
      'Nord',
      'West,,',
    ]);
    expect(params.provider.defaults).toEqual({ temperature: 0 });
    expect(params.provider).not.toHaveProperty('wire');
    document.querySelector('[aria-controls="custom-model-0-details"]').click();
    flushSync();
    input('custom-model-0-voices-0', 'Lina, Live');
    button('Save').click();
    await waitForCondition(() => rpcMock.mock.calls.length === 2);
    expect(
      rpcMock.mock.calls[1][1].provider.models.model.capabilities
        .supported_voices,
    ).toEqual(['Lina, Live', 'Nord', 'West,,']);
  });

  it('edits the wire profile JSON and shows the entries the server refuses', async () => {
    const wire = { defaults: { reasoning: { dialect: 'thinking_toggle' } } };
    mountedComponent = mount(CustomProviderModal, {
      target: document.body,
      props: {
        provider: {
          id: 'gateway',
          name: 'Gateway',
          adapter: 'openai_compatible',
          base_url: 'https://gateway.example/v1',
          auth: 'none',
          models_endpoint: null,
          defaults: {},
          models: {},
          wire,
        },
      },
    });
    flushSync();

    // A record with a wire block opens the wire profile disclosure.
    expect(
      document
        .querySelector('[aria-controls="custom-provider-wire-block"]')
        .getAttribute('aria-expanded'),
    ).toBe('true');
    expect(document.getElementById('custom-provider-wire-block').hidden).toBe(
      false,
    );
    expect(
      JSON.parse(document.getElementById('custom-provider-wire').value),
    ).toEqual(wire);

    input('custom-provider-wire', '{"defaults": ');
    expect(
      document.getElementById('custom-provider-wire-error').textContent,
    ).toContain('not valid JSON');
    button('Save').click();
    flushSync();
    expect(rpcMock).not.toHaveBeenCalled();

    const issue =
      'wire.connections.api-key: unknown Connection (this Provider has default), ignoring it';
    rpcMock.mockRejectedValueOnce(
      new ApiClientError('invalid_request', 'not saved', {
        details: {
          code: 'invalid_request',
          message: 'not saved',
          data: { wire_issues: [issue] },
        },
      }),
    );
    input('custom-provider-wire', '{"connections": {"api-key": {}}}');
    expect(document.getElementById('custom-provider-wire-error')).toBeNull();
    button('Save').click();

    await waitForCondition(() =>
      document
        .querySelector('.custom-wire__issues')
        ?.textContent.includes(issue),
    );
    expect(rpcMock.mock.calls[0][1].provider.wire).toEqual({
      connections: { 'api-key': {} },
    });

    // Clearing the field removes the profile.
    input('custom-provider-wire', '  ');
    button('Save').click();
    await waitForCondition(() => rpcMock.mock.calls.length === 2);
    expect(rpcMock.mock.calls[1][1].provider).not.toHaveProperty('wire');
  });
});

function input(id, value) {
  const element = document.getElementById(id);
  element.value = value;
  element.dispatchEvent(new Event('input', { bubbles: true }));
  flushSync();
}

function chooseDropdownOption(triggerId, label) {
  document
    .getElementById(triggerId)
    .dispatchEvent(new MouseEvent('click', { bubbles: true }));
  flushSync();
  // The list is portaled to <body>; only the open dropdown renders one.
  const option = [
    ...document.querySelectorAll('.dropdown-primitive__list .dropdown-option'),
  ].find((item) => item.textContent.trim() === label);
  option.dispatchEvent(new MouseEvent('click', { bubbles: true }));
  flushSync();
}

function button(text) {
  return [...document.querySelectorAll('button')].find(
    (element) => element.textContent.trim() === text,
  );
}
