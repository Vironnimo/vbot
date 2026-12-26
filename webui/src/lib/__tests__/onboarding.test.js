import { describe, expect, it } from 'vitest';
import setupConnections from '../../../../tests/fixtures/setup_connections.json';

import {
  agentNeedsModel,
  connectedProviderId,
  isOperational,
  pickDefaultOnboardingModel,
  providerModalScope,
  onboardingProviders,
} from '../onboarding.js';

// A connection as it appears in a `settings.get` provider item.
function apiKey(id, { configured = false } = {}) {
  return {
    id,
    type: 'api_key',
    label: 'API Key',
    configured,
    enabled: true,
    usable: configured,
    credential_key: id.replace(/[:-]/g, '_').toUpperCase(),
    accounts: configured
      ? [{ id: 'default', usable: true, source: 'data_dir' }]
      : [],
  };
}

function keyless(id, { enabled = false } = {}) {
  return {
    id,
    type: 'none',
    label: 'Local',
    configured: true,
    enabled,
    usable: enabled,
    accounts: [{ id: 'default', usable: true, source: 'none' }],
  };
}

function deviceFlow(id, { label = 'Sign in' } = {}) {
  return {
    id,
    type: 'oauth',
    label,
    configured: false,
    enabled: true,
    usable: false,
    connectable: true,
    accounts: [],
  };
}

// Sample Providers on a fresh install, none usable. Ollama is keyless and
// therefore configured, but its local connection stays disabled until opt-in.
function freshInstallSettings() {
  return {
    providers: {
      items: [
        {
          id: 'openrouter',
          name: 'OpenRouter',
          connections: [apiKey('openrouter:api-key')],
        },
        {
          id: 'openai',
          name: 'OpenAI',
          connections: [
            apiKey('openai:api-key'),
            deviceFlow('openai:subscription', { label: 'ChatGPT Plus/Pro' }),
          ],
        },
        {
          id: 'github-copilot',
          name: 'GitHub Copilot',
          connections: [
            deviceFlow('github-copilot:oauth', {
              label: 'Sign in with GitHub',
            }),
          ],
        },
        {
          id: 'anthropic',
          name: 'Anthropic',
          connections: [apiKey('anthropic:api-key')],
        },
        {
          id: 'mistral',
          name: 'Mistral AI',
          connections: [apiKey('mistral:api-key')],
        },
        {
          id: 'minimax',
          name: 'MiniMax',
          connections: [apiKey('minimax:api-key')],
        },
        {
          id: 'opencode-go',
          name: 'OpenCode Go',
          connections: [apiKey('opencode-go:api-key')],
        },
        {
          id: 'ollama',
          name: 'Ollama',
          connections: [keyless('ollama:local'), apiKey('ollama:cloud')],
        },
      ],
    },
  };
}

describe('isOperational', () => {
  it.each(setupConnections)(
    'checks sign-in readiness for %j',
    (connection, ready) => {
      const settings = {
        providers: { items: [{ id: 'test', connections: [connection] }] },
      };
      expect(isOperational(settings)).toBe(ready);
      expect(onboardingProviders(settings)[0].connected).toBe(ready);
    },
  );

  it('is true only once any connection carries usable credentials', () => {
    expect(isOperational(freshInstallSettings())).toBe(false);
    expect(isOperational(undefined)).toBe(false);
    expect(isOperational({ providers: { items: [] } })).toBe(false);

    const settings = freshInstallSettings();
    settings.providers.items[0].connections[0].configured = true;
    settings.providers.items[0].connections[0].usable = true;
    expect(isOperational(settings)).toBe(true);
  });
});

describe('agentNeedsModel', () => {
  it('flags an empty or whitespace model until one is assigned', () => {
    expect(agentNeedsModel({ model: '' })).toBe(true);
    expect(agentNeedsModel({ model: '   ' })).toBe(true);
    expect(agentNeedsModel({})).toBe(true);
    expect(agentNeedsModel(null)).toBe(true);
    expect(agentNeedsModel({ model: 'openrouter/some-model' })).toBe(false);
  });
});

describe('providerModalScope', () => {
  it('skips a redundant choice for a single method and is null when nothing is addable', () => {
    const provider = freshInstallSettings().providers.items[0];
    expect(providerModalScope(provider).scopedConnection.id).toBe(
      'openrouter:api-key',
    );
    expect(providerModalScope(null)).toBeNull();
    expect(providerModalScope({ connections: [] })).toBeNull();
  });

  it('lets the user choose when a Provider supports API key and sign-in', () => {
    const provider = freshInstallSettings().providers.items[1];
    expect(providerModalScope(provider).scopedConnection).toBeNull();
    provider.connections[0] = apiKey('openai:api-key', { configured: true });
    expect(providerModalScope(provider).scopedConnection.id).toBe(
      'openai:subscription',
    );
  });
});

describe('connectedProviderId', () => {
  it('names the first connected Provider but keeps a chosen one while it stays usable', () => {
    const settings = freshInstallSettings();
    expect(connectedProviderId(settings)).toBe('');
    settings.providers.items[0].connections[0].configured = true;
    settings.providers.items[0].connections[0].usable = true;
    expect(connectedProviderId(settings)).toBe('openrouter');

    settings.providers.items[1].connections[0].usable = true;
    expect(connectedProviderId(settings, 'openai')).toBe('openai');
    expect(connectedProviderId(settings, 'removed')).toBe('openrouter');
  });
});

describe('onboardingProviders', () => {
  it('lists each Provider once, including local and external sign-in methods', () => {
    const settings = freshInstallSettings();
    settings.providers.items.push({
      id: 'lmstudio',
      name: 'LM Studio',
      connections: [keyless('lmstudio:local')],
    });
    const external = {
      id: 'claude-agent:subscription',
      type: 'external',
      label: 'Claude Code login',
      usable: false,
      added: false,
    };
    settings.providers.items.push({
      id: 'claude-agent',
      name: 'Claude Agent',
      connections: [external],
    });
    const items = onboardingProviders(settings);
    expect(items).toHaveLength(10);
    expect(items.filter((item) => item.provider.id === 'openai')).toHaveLength(
      1,
    );
    expect(
      items.find((item) => item.provider.id === 'openai').methodTypes,
    ).toEqual(['api_key', 'oauth']);
    expect(
      items.find((item) => item.provider.id === 'lmstudio').scope
        .scopedConnection.type,
    ).toBe('none');
    expect(
      items.find((item) => item.provider.id === 'github-copilot').scope
        .scopedConnection.type,
    ).toBe('oauth');
    expect(items[0].provider.name).toBe('Anthropic');
    expect(onboardingProviders(settings, 'Claude Code')).toMatchObject([
      {
        connected: false,
        methodTypes: ['external'],
        scope: { scopedConnection: external },
      },
    ]);
    external.added = true;
    expect(onboardingProviders(settings, 'Claude Code')[0].scope).toBeNull();
    external.usable = true;
    external.external_auth = { connected: false };
    expect(connectedProviderId(settings)).toBe('');
    expect(isOperational(settings)).toBe(false);
    expect(onboardingProviders(settings, 'Claude Code')[0]).toMatchObject({
      connected: false,
      scope: { scopedConnection: external },
    });
    expect(
      providerModalScope({
        connections: [apiKey('claude-agent:key'), external],
      }).scopedConnection,
    ).toBeNull();
    external.external_auth.connected = true;
    expect(connectedProviderId(settings)).toBe('claude-agent');
    expect(isOperational(settings)).toBe(true);
    expect(onboardingProviders(settings, 'Claude Code')[0]).toMatchObject({
      connected: true,
      scope: null,
    });
  });

  it('finds Providers by name, id and subscription name regardless of case', () => {
    const settings = freshInstallSettings();
    for (const query of [' OPENAI ', 'ChatGPT']) {
      expect(
        onboardingProviders(settings, query).map((item) => item.provider.id),
      ).toEqual(['openai']);
    }
    expect(onboardingProviders(settings, 'not-present')).toEqual([]);
  });

  it('keeps connected Providers and their remaining methods available', () => {
    const settings = freshInstallSettings();
    settings.providers.items[1].connections[0] = apiKey('openai:api-key', {
      configured: true,
    });
    const [item] = onboardingProviders(settings, 'OpenAI');
    expect(item.connected).toBe(true);
    expect(item.scope.scopedConnection.id).toBe('openai:subscription');
    settings.providers.items[1].connections[1].usable = true;
    expect(onboardingProviders(settings, 'OpenAI')[0].scope).toBeNull();
  });

  it('does not offer unsupported OAuth flows or new custom endpoints', () => {
    const settings = freshInstallSettings();
    settings.providers.items = [
      {
        id: 'unsupported',
        connections: [{ type: 'oauth', connectable: false }],
      },
      { id: 'custom', custom: true, connections: [apiKey('custom:key')] },
    ];
    expect(onboardingProviders(settings)).toEqual([]);
    settings.providers.items[1].connections[0].usable = true;
    expect(onboardingProviders(settings)[0]).toMatchObject({
      connected: true,
      scope: null,
    });
  });
});

describe('pickDefaultOnboardingModel', () => {
  it('preserves a matching saved Model, else prefers favorite, verified, then suitable', () => {
    const options = [
      { value: 'openrouter/a', suitable: true },
      {
        value: 'openrouter/b',
        suitable: true,
        marker: { label: 'Verified' },
      },
      {
        value: 'openrouter/c',
        suitable: true,
        favorite: { listed: true },
      },
    ];
    expect(
      pickDefaultOnboardingModel(options, { currentModel: 'openrouter/a' }),
    ).toBe('openrouter/a');
    expect(pickDefaultOnboardingModel(options)).toBe('openrouter/c');
    expect(pickDefaultOnboardingModel(options.slice(0, 2))).toBe(
      'openrouter/b',
    );
    expect(pickDefaultOnboardingModel([options[0]])).toBe('openrouter/a');
    expect(pickDefaultOnboardingModel([])).toBe('');
    const routes = [
      { value: 'openai/chat::subscription' },
      { value: 'openai/chat::api-key' },
      { value: 'openai/chat::api-key:work' },
    ];
    for (const [currentModel, expected] of [
      ['openai/chat::api-key:work', routes[2].value],
      ['openai/chat::api-key:default', routes[1].value],
      ['openai/chat', routes[0].value],
    ]) {
      expect(pickDefaultOnboardingModel(routes, { currentModel })).toBe(
        expected,
      );
    }
  });
});
