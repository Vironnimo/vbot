import { describe, expect, it } from 'vitest';

import { t } from '../i18n.js';

import {
  accountDisplayName,
  accountSourceTooltip,
  accountUnusableReason,
  applyChannelPanelList,
  buildAgentDefaultsPayload,
  buildChannelCreatePayload,
  buildChannelUpdatePayload,
  buildChatWidthOptions,
  buildChatWorkingModeOptions,
  buildClientPresenceRows,
  buildLanguageOptions,
  buildProviderConnectPayload,
  buildProviderDisconnectPayload,
  buildSessionTitleSettingsPayload,
  buildSubAgentSettingsPayload,
  buildTranscriptionAudioSettingsPayload,
  buildWebSearchProviderOptions,
  buildWebSearchSettingsPayload,
  connectionReachability,
  connectionSupportsAddAccount,
  createAppearanceUpdatePayload,
  createChannelFormValues,
  createChannelPanelState,
  createSkillDirectoriesUpdatePayload,
  deriveAccountCredentialKey,
  describeAccountSource,
  formatBuildIdentity,
  formatModelCount,
  formatServerHost,
  getAddProviderCandidates,
  getAddableConnections,
  getConfiguredConnections,
  getConnectedProviderItems,
  getConnectionAccounts,
  getDefaultSkillDirectoryValue,
  getPersistedChatWidth,
  getPersistedChatWorkingMode,
  getSkillDirectories,
  getUsableProviderItems,
  getWebSearchSettings,
  isAppearanceSaveDisabled,
  isConnectionEnabled,
  isValidAccountId,
  normalizeAccountId,
  normalizeAgentDefaultsSettings,
  normalizeAgentAccessDefaultSettings,
  buildAgentAccessDefaultPayload,
  planAgentAccessDefaultsApply,
  normalizeSessionTitleSettings,
  normalizeSubAgentSettings,
  normalizeTranscriptionAudio,
} from '../settingsView.js';

function providerSettings(items) {
  return { providers: { items } };
}

const ids = (items) => items.map((item) => item.id);

describe('providers and accounts', () => {
  it('derives connected providers and add candidates from connection state', () => {
    const apiKeyConfigured = {
      id: 'openai:api-key',
      type: 'api_key',
      configured: true,
      accounts: [{ id: 'default', usable: true, source: 'data_dir' }],
    };
    const oauthConnectable = {
      id: 'openai:subscription',
      type: 'oauth',
      configured: false,
      connectable: true,
      accounts: [],
    };
    const apiKeyMissing = {
      id: 'anthropic:api-key',
      type: 'api_key',
      configured: false,
      accounts: [],
    };
    // A static OAuth token cannot be added from the UI.
    const oauthStatic = {
      id: 'minimax:oauth',
      type: 'oauth',
      configured: false,
      connectable: false,
      accounts: [],
    };
    const settings = providerSettings([
      { id: 'openai', connections: [apiKeyConfigured, oauthConnectable] },
      { id: 'anthropic', connections: [apiKeyMissing] },
      { id: 'minimax', connections: [oauthStatic] },
    ]);

    expect(ids(getConnectedProviderItems(settings))).toEqual(['openai']);
    expect(ids(getAddableConnections(settings.providers.items[0]))).toEqual([
      'openai:subscription',
    ]);
    expect(ids(getAddProviderCandidates(settings))).toEqual(['anthropic']);

    // A usable account configures a connection without the configured flag.
    const accountOnly = {
      id: 'work',
      type: 'api_key',
      accounts: [{ id: 'work', usable: true, source: 'data_dir' }],
    };
    const unusableAccount = {
      id: 'unusable',
      type: 'api_key',
      accounts: [{ id: 'default', usable: false, source: 'data_dir' }],
    };
    expect(
      ids(
        getConfiguredConnections({
          connections: [accountOnly, unusableAccount, { accounts: [] }],
        }),
      ),
    ).toEqual(['work']);
  });

  it('keeps keyless providers addable until added and unusable while disabled', () => {
    const freshLocal = {
      id: 'ollama:local',
      type: 'none',
      added: false,
      configured: true,
      enabled: false,
      usable: false,
      accounts: [{ id: 'default', usable: true, source: 'none' }],
    };
    const fresh = providerSettings([
      { id: 'ollama', connections: [freshLocal] },
    ]);

    expect(getConnectedProviderItems(fresh)).toEqual([]);
    expect(getAddableConnections(fresh.providers.items[0])).toEqual([
      freshLocal,
    ]);
    expect(ids(getAddProviderCandidates(fresh))).toEqual(['ollama']);

    const disabledAddition = providerSettings([
      { id: 'ollama', connections: [{ ...freshLocal, added: true }] },
    ]);
    expect(ids(getConnectedProviderItems(disabledAddition))).toEqual([
      'ollama',
    ]);
    expect(getAddProviderCandidates(disabledAddition)).toEqual([]);
    expect(getUsableProviderItems(disabledAddition)).toEqual([]);
  });

  it('reads the enabled and reachability flags only when the server states them', () => {
    expect(isConnectionEnabled({ enabled: false })).toBe(false);
    expect(isConnectionEnabled({ enabled: true })).toBe(true);
    // An absent field never hides a keyed connection.
    expect(isConnectionEnabled({ id: 'openai:api-key' })).toBe(true);

    expect(connectionReachability({ reachable: false })).toBe(false);
    expect(connectionReachability({ reachable: true })).toBe(true);
    expect(connectionReachability({ id: 'openai:api-key' })).toBeNull();
  });

  it('extracts accounts and validates account ids', () => {
    const connection = {
      accounts: [
        { id: 'default', usable: true, source: 'process_env' },
        { id: 'work', usable: false, source: 'data_dir' },
        { id: '', usable: true },
        { usable: true },
      ],
    };
    expect(ids(getConnectionAccounts(connection))).toEqual(['default', 'work']);
    expect(getConnectionAccounts({})).toEqual([]);
    expect(getConnectionAccounts(null)).toEqual([]);

    for (const valid of ['default', 'work_2', '9lives', 'a'.repeat(32)]) {
      expect(isValidAccountId(valid), valid).toBe(true);
    }
    for (const invalid of [
      '',
      '_leading',
      'Upper',
      'with-dash',
      'a'.repeat(33),
      42,
    ]) {
      expect(isValidAccountId(invalid), String(invalid)).toBe(false);
    }

    expect(normalizeAccountId(' work ')).toBe('work');
    expect(normalizeAccountId('   ')).toBe('default');
    expect(normalizeAccountId(undefined)).toBe('default');
  });

  it('labels accounts and builds account-aware provider payloads', () => {
    expect(accountDisplayName({ id: 'default' })).toBe(
      t('settings.providers.accounts.defaultLabel'),
    );
    expect(accountDisplayName({ id: 'work' })).toBe('work');
    expect(describeAccountSource({ source: 'process_env' })).toBe(
      t('settings.providers.accounts.source.processEnv'),
    );
    expect(describeAccountSource({ source: 'data_dir' })).toBe(
      t('settings.providers.accounts.source.dataDir'),
    );
    expect(describeAccountSource({ source: 'oauth' })).toBe(
      t('settings.providers.accounts.source.oauth'),
    );
    expect(describeAccountSource({})).toBe('');
    // The tooltip names the variable that holds an API key; OAuth has none.
    expect(
      accountSourceTooltip({
        source: 'process_env',
        credential_key: 'OPENAI_API_KEY__WORK',
      }),
    ).toEqual({
      text: t('settings.providers.accounts.sourceHint.processEnv'),
      rows: [
        {
          label: t('settings.providers.accounts.variable'),
          value: 'OPENAI_API_KEY__WORK',
          mono: true,
        },
      ],
    });
    expect(accountSourceTooltip({ source: 'oauth' })).toBe(
      t('settings.providers.accounts.sourceHint.oauth'),
    );
    expect(accountSourceTooltip({ source: 'none' })).toBe('');
    expect(accountUnusableReason({ source: 'oauth' })).toBe(
      t('settings.providers.accounts.notUsableOAuth'),
    );
    expect(accountUnusableReason({ source: 'data_dir' })).toBe(
      t('settings.providers.accounts.notUsableKey'),
    );

    expect(connectionSupportsAddAccount({ type: 'api_key' })).toBe(true);
    expect(
      connectionSupportsAddAccount({ type: 'oauth', connectable: true }),
    ).toBe(true);
    expect(
      connectionSupportsAddAccount({ type: 'oauth', connectable: false }),
    ).toBe(false);

    expect(deriveAccountCredentialKey('OPENAI_API_KEY', 'default')).toBe(
      'OPENAI_API_KEY',
    );
    expect(deriveAccountCredentialKey('OPENAI_API_KEY', '')).toBe(
      'OPENAI_API_KEY',
    );
    expect(deriveAccountCredentialKey('OPENAI_API_KEY', 'work')).toBe(
      'OPENAI_API_KEY__WORK',
    );

    expect(
      buildProviderConnectPayload('openai', 'openai:subscription', 'work'),
    ).toEqual({
      provider_id: 'openai',
      connection_id: 'openai:subscription',
      account: 'work',
    });
    expect(
      buildProviderConnectPayload('openai', 'openai:subscription').account,
    ).toBe('default');
    expect(
      buildProviderDisconnectPayload('openai', 'openai:subscription', ''),
    ).toEqual({
      provider_id: 'openai',
      connection_id: 'openai:subscription',
      account: 'default',
    });
  });

  it('formats the Model count of a collapsed Provider row', () => {
    expect(formatModelCount(1)).toBe(t('settings.providers.modelCountOne'));
    expect(formatModelCount(2)).toBe(
      t('settings.providers.modelCount', { count: 2 }),
    );
    expect(formatModelCount(undefined)).toBe('');
  });
});

describe('general and appearance', () => {
  it.each([
    [
      'a release with its short commit',
      {
        version: '0.4.3',
        revision: 'c'.repeat(40),
        branch: null,
        release: true,
      },
      () => `0.4.3 · ${t('settings.general.versionRelease')} · cccccccc`,
    ],
    [
      'a branch build without a known commit',
      { version: '0.4.4', revision: null, branch: 'main', release: false },
      () => '0.4.4 · main',
    ],
    ['an unknown build', undefined, () => t('common.unknown')],
  ])('names %s', (_label, build, expected) => {
    expect(formatBuildIdentity(build)).toBe(expected());
  });

  it('formats the server host and lists connected clients with the own row flagged', () => {
    expect(
      formatServerHost({ listen_host: '127.0.0.1', listen_port: 8420 }),
    ).toBe('127.0.0.1:8420');
    expect(formatServerHost({ listen_host: '::', listen_port: 80 })).toBe(
      '[::]:80',
    );
    expect(formatServerHost({ listen_host: '[::1]', listen_port: 8420 })).toBe(
      '[::1]:8420',
    );

    const roster = [
      {
        id: 'reg-1',
        connection_id: 'tab-self',
        accessor: 'browser',
        browser: 'Chrome',
        os: 'Windows',
        connected_at: '2026-06-20T10:00:00+00:00',
        status: 'connected',
      },
      { id: 'reg-2', connection_id: 'tab-other', status: 'connected' },
    ];
    const rows = buildClientPresenceRows(roster, 'tab-self');

    expect(rows[0]).toEqual({
      id: 'reg-1',
      connectionId: 'tab-self',
      accessor: 'browser',
      browser: 'Chrome',
      os: 'Windows',
      connectedAt: '2026-06-20T10:00:00+00:00',
      status: 'connected',
      isOwn: true,
    });
    expect(rows.map((row) => row.isOwn)).toEqual([true, false]);
    // An empty own id matches nothing, not the rows without a connection id.
    expect(
      buildClientPresenceRows([...roster, {}], '').map((row) => row.isOwn),
    ).toEqual([false, false, false]);
  });

  it('tolerates a malformed client roster', () => {
    expect(buildClientPresenceRows(null, 'tab-self')).toEqual([]);
    expect(buildClientPresenceRows([{}], 'tab-self')).toEqual([
      {
        id: '',
        connectionId: '',
        accessor: '',
        browser: '',
        os: '',
        connectedAt: '',
        status: '',
        isOwn: false,
      },
    ]);
  });

  it('reads appearance preferences and saves them as one section', () => {
    expect(
      buildLanguageOptions({ language: 'en', available_languages: ['en'] }),
    ).toEqual([{ id: 'en', label: 'English' }]);
    expect(
      buildLanguageOptions({ language: 'xx', available_languages: ['xx'] }),
    ).toEqual([{ id: 'xx', label: 'xx' }]);
    expect(buildChatWidthOptions()).toContainEqual({
      id: 'wide',
      label: 'Wide',
    });
    expect(buildChatWorkingModeOptions()).toContainEqual({
      id: 'compact',
      label: 'Compact',
    });

    expect(getPersistedChatWidth({ appearance: { chat_width: 'full' } })).toBe(
      'full',
    );
    // Missing or unknown values fall back to the defaults.
    expect(getPersistedChatWidth({ appearance: { chat_width: 'huge' } })).toBe(
      'comfortable',
    );
    expect(getPersistedChatWidth(null)).toBe('comfortable');
    expect(
      getPersistedChatWorkingMode({
        appearance: { chat_working_mode: 'compact' },
      }),
    ).toBe('compact');
    expect(getPersistedChatWorkingMode(null)).toBe('normal');

    const unchanged = {
      loading: false,
      saving: false,
      selectedLanguageId: 'en',
      selectedChatWidth: 'comfortable',
      selectedChatWorkingMode: 'normal',
      persistedLanguageId: 'en',
      persistedChatWidth: 'comfortable',
      persistedChatWorkingMode: 'normal',
    };
    expect(isAppearanceSaveDisabled(unchanged)).toBe(true);
    expect(
      isAppearanceSaveDisabled({ ...unchanged, selectedChatWidth: 'wide' }),
    ).toBe(false);

    expect(
      createAppearanceUpdatePayload({
        language: 'fr',
        chatWidth: 'wide',
        chatWorkingMode: 'compact',
      }),
    ).toEqual({
      appearance: {
        language: 'fr',
        chat_width: 'wide',
        chat_working_mode: 'compact',
      },
    });
  });

  it('reads and saves trimmed skill directories', () => {
    const settings = {
      skills: {
        default_directory: 'C:/Users/test/.vbot/skills',
        directories: ['C:/skills/shared'],
      },
    };

    expect(getDefaultSkillDirectoryValue(settings)).toBe(
      'C:/Users/test/.vbot/skills',
    );
    expect(getSkillDirectories(settings)).toEqual(['C:/skills/shared']);
    expect(createSkillDirectoriesUpdatePayload([' C:/skills ', ''])).toEqual({
      skills: { directories: ['C:/skills'] },
    });
  });

  it('normalizes transcription audio to a preset or a validated custom profile', () => {
    expect(normalizeTranscriptionAudio({})).toEqual({
      profile: 'compatibility',
      format: 'wav',
      sample_rate_hz: 16000,
    });
    expect(
      buildTranscriptionAudioSettingsPayload({
        profile: 'custom',
        format: 'flac',
        sample_rate_hz: 24000,
      }),
    ).toEqual({
      speech: {
        transcription_audio: {
          profile: 'custom',
          format: 'flac',
          sample_rate_hz: 24000,
        },
      },
    });
  });
});

describe('agent defaults, sub-agents and session titles', () => {
  it('normalizes persisted Agent defaults', () => {
    expect(normalizeAgentDefaultsSettings({})).toEqual({
      model: '',
      fallback_models: [],
      temperature: null,
      top_p: null,
      thinking_effort: null,
    });
    expect(
      normalizeAgentDefaultsSettings({
        defaults: {
          agent: {
            model: ' openai/gpt-5.2 ',
            fallback_models: [' openai/gpt-5.1 ', ''],
            temperature: '0.6',
            top_p: 0.9,
            thinking_effort: ' high ',
          },
        },
      }),
    ).toEqual({
      model: 'openai/gpt-5.2',
      fallback_models: ['openai/gpt-5.1'],
      temperature: 0.6,
      top_p: 0.9,
      thinking_effort: 'high',
    });
    // A stored "" (the retired Provider default) reads as unset.
    expect(
      normalizeAgentDefaultsSettings({
        defaults: { agent: { thinking_effort: '' } },
      }).thinking_effort,
    ).toBeNull();
  });

  it('builds the Agent defaults payload with cleared fields as null', () => {
    expect(
      buildAgentDefaultsPayload({
        model: ' openai/gpt-5.2 ',
        fallback_models: ['openai/gpt-5.1'],
        // Comma decimal separator typed in comma-decimal locales.
        temperature: '0,7',
        top_p: '0.95',
        thinking_effort: 'low',
      }),
    ).toEqual({
      defaults: {
        agent: {
          model: 'openai/gpt-5.2',
          fallback_models: ['openai/gpt-5.1'],
          temperature: 0.7,
          top_p: 0.95,
          thinking_effort: 'low',
        },
      },
    });
    expect(
      buildAgentDefaultsPayload({
        model: '',
        fallback_models: [],
        temperature: '',
        top_p: '',
        thinking_effort: '',
      }),
    ).toEqual({
      defaults: {
        agent: {
          model: null,
          fallback_models: null,
          temperature: null,
          top_p: null,
          thinking_effort: null,
        },
      },
    });
  });

  it('normalizes sub-agent limits to positive integers', () => {
    expect(normalizeSubAgentSettings({})).toEqual({
      max_subagent_depth: 2,
      max_active_subagents: 10,
      max_active_subagents_total: 50,
    });
    expect(
      normalizeSubAgentSettings({
        subagents: {
          max_subagent_depth: '6',
          max_active_subagents: 0,
          max_active_subagents_total: -1,
        },
      }),
    ).toEqual({
      max_subagent_depth: 6,
      max_active_subagents: 10,
      max_active_subagents_total: 50,
    });
    expect(
      buildSubAgentSettingsPayload({
        max_subagent_depth: '7',
        max_active_subagents: '9',
        max_active_subagents_total: '30',
      }),
    ).toEqual({
      subagents: {
        max_subagent_depth: 7,
        max_active_subagents: 9,
        max_active_subagents_total: 30,
      },
    });
  });

  it('normalizes session title settings and builds the complete section', () => {
    expect(normalizeSessionTitleSettings({})).toEqual({
      enabled: false,
      model: '',
    });
    expect(
      buildSessionTitleSettingsPayload({
        enabled: true,
        model: 'openai/gpt-4.1-mini::api-key',
      }),
    ).toEqual({
      session_titles: { enabled: true, model: 'openai/gpt-4.1-mini::api-key' },
    });
  });

  it('reads the shared Tool access and Skills and saves both as whole values', () => {
    const access = normalizeAgentAccessDefaultSettings({
      defaults: {
        agent: {
          tool_access: { mode: 'selected', allowed: ['read', 'bash'] },
          allowed_skills: ['*'],
        },
      },
    });
    expect(access).toEqual({
      tool_access: { mode: 'selected', allowed: ['read', 'bash'] },
      allowed_skills: ['*'],
    });
    expect(
      buildAgentAccessDefaultPayload({ ...access, allowed_skills: [] }),
    ).toEqual({
      defaults: {
        agent: {
          tool_access: { mode: 'selected', allowed: ['read', 'bash'] },
          allowed_skills: [],
        },
      },
    });
  });
});

describe('web search and fetch', () => {
  it('normalizes web search settings and builds a trimmed payload', () => {
    expect(getWebSearchSettings({})).toMatchObject({
      provider: 'brave',
      default_count: 12,
      searxng: { base_url: 'http://localhost:8888' },
    });
    expect(
      getWebSearchSettings({
        web_search: {
          provider: 'searxng',
          available_providers: ['brave', 'searxng'],
          default_count: 15,
          searxng: { base_url: ' http://localhost:9999 ' },
        },
      }),
    ).toEqual({
      provider: 'searxng',
      fallback_provider: 'none',
      available_providers: ['brave', 'searxng'],
      default_count: 15,
      searxng: { base_url: 'http://localhost:9999' },
    });
    expect(
      getWebSearchSettings({
        web_search: { provider: 'brave', default_count: '0' },
      }).default_count,
    ).toBe(12);
    expect(
      buildWebSearchSettingsPayload({
        provider: 'searxng',
        default_count: 15,
        searxng: { base_url: ' http://localhost:9999 ' },
      }),
    ).toEqual({
      web_search: {
        provider: 'searxng',
        fallback_provider: 'none',
        default_count: 15,
        searxng: { base_url: 'http://localhost:9999' },
      },
    });
    expect(
      buildWebSearchProviderOptions({
        available_providers: ['brave', 'custom'],
      }),
    ).toEqual([
      { value: 'brave', label: 'Brave Search' },
      { value: 'custom', label: 'custom' },
    ]);
  });
});

describe('channels', () => {
  const telegram = {
    id: 'tg-assistant',
    platform: 'telegram',
    agent_id: 'assistant',
    token_env_var: 'TELEGRAM_BOT_TOKEN_TG_ASSISTANT',
  };

  it('normalizes the channel list and keeps the selected channel', () => {
    const state = {
      ...createChannelPanelState(),
      loading: true,
      error: 'failed',
      selectedChannelId: 'tg-assistant-b',
    };

    const next = applyChannelPanelList(state, {
      channels: [
        {
          id: 'tg-assistant-b',
          platform: 'telegram',
          agent_id: 'assistant-b',
          dm_scope: 'main',
          allowed_chat_ids: ['12345', -100],
          token_env_var: 'TELEGRAM_BOT_TOKEN_B',
          enabled: false,
          running: 'true',
        },
        {
          id: 'tg-assistant-a',
          platform: 'telegram',
          agent_id: 'assistant-a',
          token_env_var: 'TELEGRAM_BOT_TOKEN_A',
          allowed_chat_ids: [777],
        },
      ],
    });

    expect(next.loading).toBe(false);
    expect(next.error).toBeNull();
    expect(next.selectedChannelId).toBe('tg-assistant-b');
    expect(ids(next.channels)).toEqual(['tg-assistant-a', 'tg-assistant-b']);
    expect(next.channels[1]).toMatchObject({
      dm_scope: 'main',
      allowed_chat_ids: ['12345', '-100'],
      enabled: false,
      running: true,
    });

    // A response without a channel list empties it and drops the selection.
    expect(applyChannelPanelList(next, {})).toMatchObject({
      channels: [],
      selectedChannelId: null,
    });
  });

  it('builds create payloads with defaults, parsed chat ids and coerced booleans', () => {
    expect(buildChannelCreatePayload(telegram)).toEqual({
      ...telegram,
      dm_scope: 'per_conversation',
      allowed_chat_ids: [],
      enabled: true,
    });
    expect(
      buildChannelCreatePayload({
        ...telegram,
        dm_scope: 'main',
        allowed_chat_ids: '12345, -100\n12345',
        enabled: 'false',
      }),
    ).toEqual({
      ...telegram,
      dm_scope: 'main',
      allowed_chat_ids: ['12345', '-100'],
      enabled: false,
    });
  });

  it('applies the platform requirements when creating a channel', () => {
    const base = {
      id: 'chat',
      agent_id: 'assistant',
      allowed_chat_ids: 'self',
    };

    // WhatsApp pairs by QR code: created disabled and without a token.
    const whatsapp = buildChannelCreatePayload({
      ...base,
      platform: 'whatsapp',
    });
    expect(whatsapp.enabled).toBe(false);
    expect(whatsapp.token_env_var).toBeUndefined();

    expect(
      buildChannelCreatePayload({
        ...base,
        platform: 'slack',
        token_env_var: 'BOT',
        app_token_env_var: 'APP',
      }).app_token_env_var,
    ).toBe('APP');
    expect(() =>
      buildChannelCreatePayload({
        ...base,
        platform: 'slack',
        token_env_var: 'BOT',
      }),
    ).toThrow(/app_token_env_var/u);
    expect(() =>
      buildChannelCreatePayload({
        ...base,
        platform: 'mattermost',
        token_env_var: 'BOT',
      }),
    ).toThrow(/server_url/u);
    expect(() =>
      buildChannelCreatePayload({ ...telegram, platform: '../invalid' }),
    ).toThrow(/platform/u);
    expect(
      buildChannelCreatePayload({
        ...base,
        platform: 'matrix',
        settings: { homeserver: 'https://chat.example' },
      }),
    ).toMatchObject({
      platform: 'matrix',
      settings: { homeserver: 'https://chat.example' },
    });
    expect(() =>
      buildChannelCreatePayload({ ...telegram, allowed_chat_ids: [false] }),
    ).toThrow(/allowed_chat_ids/u);
  });

  it('builds update payloads from partial form data', () => {
    expect(
      buildChannelUpdatePayload({ id: 'tg-assistant', enabled: true }),
    ).toEqual({ id: 'tg-assistant', enabled: true });
    // Opaque and large platform ids stay strings, never rounded numbers.
    expect(
      buildChannelUpdatePayload({
        id: 'chat',
        allowed_chat_ids: 'C123, 123456789012345678, self',
      }),
    ).toEqual({
      id: 'chat',
      allowed_chat_ids: ['C123', '123456789012345678', 'self'],
    });
    expect(() => buildChannelUpdatePayload({ id: 'tg-assistant' })).toThrow(
      /At least one channel field/u,
    );
    expect(() =>
      buildChannelUpdatePayload({ id: 'tg-assistant', dm_scope: 'invalid' }),
    ).toThrow(/dm_scope must be one of/u);
    const baseline = {
      id: 'tg-assistant',
      agent_id: 'assistant',
      allowed_chat_ids: 'C123, self',
      token_env_var: 'BOT_TOKEN',
    };
    expect(
      buildChannelUpdatePayload(
        {
          ...baseline,
          allowed_chat_ids: ['C123', 'self'],
          token_env_var: ' NEW_TOKEN ',
        },
        baseline,
      ),
    ).toEqual({ id: 'tg-assistant', token_env_var: 'NEW_TOKEN' });
    expect(buildChannelUpdatePayload(baseline, baseline)).toEqual({
      id: 'tg-assistant',
    });
  });

  it('creates complete email accounts and updates only the edited account fields', () => {
    const account = {
      address: 'bot@example.com',
      username: 'bot@example.com',
      imap_host: 'imap.example.com',
      imap_port: 993,
      smtp_host: 'smtp.example.com',
      smtp_port: 465,
      smtp_security: 'ssl',
      folders: [
        'INBOX',
        'Team ',
        'Team',
        ' Team',
        'Team\u00a0',
        'Invoices, paid',
      ],
      require_sender_authentication: true,
      trusted_authserv_ids: ['mx.example.com'],
    };
    const [saved] = applyChannelPanelList(createChannelPanelState(), {
      channels: [
        {
          id: 'mail',
          platform: 'email',
          agent_id: 'assistant',
          token_env_var: 'MAIL_PASSWORD',
          allowed_chat_ids: ['me@example.com'],
          email: account,
        },
      ],
    }).channels;
    const form = createChannelFormValues(saved);
    // Values the server derives show empty, so they keep following their source.
    expect(form).toMatchObject({
      email_address: 'bot@example.com',
      email_username: '',
      smtp_port: '465',
      smtp_security: '',
      email_folders: 'INBOX\nTeam \nTeam\n Team\nTeam\u00a0\nInvoices, paid',
      email_trusted_authserv_ids: 'mx.example.com',
      mailbox_access: false,
    });
    expect(buildChannelCreatePayload(form).email).toEqual({
      ...account,
      mailbox_access: false,
    });
    const changeFolders = (email_folders) =>
      buildChannelUpdatePayload({ ...form, email_folders }, form).email.folders;
    expect(changeFolders('Team \r\n\r\nArchive\r\n')).toEqual([
      'Team ',
      'Archive',
    ]);
    expect(changeFolders('\n')).toEqual(['INBOX']);
    // Invalid whitespace-only names go to the server for validation, not INBOX.
    expect(changeFolders(' ')).toEqual([' ']);
    expect(
      buildChannelUpdatePayload({ ...form, mailbox_access: true }, form),
    ).toEqual({ id: 'mail', email: { mailbox_access: true } });

    expect(
      buildChannelUpdatePayload({ ...form, smtp_port: '587' }, form),
    ).toEqual({
      id: 'mail',
      email: { smtp_port: 587 },
    });
    expect(
      buildChannelUpdatePayload(
        { ...form, smtp_port: '587', smtp_security: 'ssl' },
        form,
      ),
    ).toEqual({ id: 'mail', email: { smtp_port: 587, smtp_security: 'ssl' } });
    expect(
      buildChannelUpdatePayload(
        { ...form, email_address: 'new@example.com' },
        form,
      ),
    ).toEqual({ id: 'mail', email: { address: 'new@example.com' } });
    expect(
      buildChannelUpdatePayload(
        { ...form, email_trusted_authserv_ids: '' },
        form,
      ),
    ).toEqual({ id: 'mail', email: { trusted_authserv_ids: [] } });
    expect(() =>
      buildChannelUpdatePayload({ ...form, imap_port: '99999' }, form),
    ).toThrow(/imap_port/u);
  });
});

it('plans Apply to Agents preview excluding built-ins, extension-owned, and unchanged Agents', () => {
  const target = {
    tool_access: { mode: 'selected', allowed: ['read', 'bash'] },
    allowed_skills: ['*'],
  };
  const plan = planAgentAccessDefaultsApply(
    [
      {
        id: 'same',
        name: 'Same',
        tool_access: { mode: 'selected', allowed: ['bash', 'read'] },
        allowed_skills: ['*'],
      },
      {
        id: 'diff-tools',
        name: 'Diff Tools',
        tool_access: { mode: 'selected', allowed: ['read', 'write'] },
        allowed_skills: ['*'],
      },
      {
        id: 'diff-both',
        name: 'Diff Both',
        tool_access: { mode: 'all' },
        allowed_skills: ['debugging'],
      },
      {
        id: 'librarian',
        name: 'Librarian',
        builtin: 'librarian',
        tool_access: { mode: 'selected', allowed: ['skill'] },
        allowed_skills: ['*'],
      },
      {
        id: 'worker',
        name: 'Worker',
        extension_owner: 'factory',
        tool_access: { mode: 'none' },
        allowed_skills: [],
      },
    ],
    target,
  );
  expect(plan.unchangedCount).toBe(1);
  expect(plan.changes).toEqual([
    {
      id: 'diff-tools',
      name: 'Diff Tools',
      toolsChanged: true,
      skillsChanged: false,
      toolDiff: {
        mode: null,
        allowed: { added: ['bash'], removed: ['write'] },
        denied: { added: [], removed: [] },
        granted: { added: [], removed: [] },
      },
      skillDiff: null,
    },
    {
      id: 'diff-both',
      name: 'Diff Both',
      toolsChanged: true,
      skillsChanged: true,
      toolDiff: {
        mode: {
          from: { mode: 'all', count: 0 },
          to: { mode: 'selected', count: 2 },
        },
        allowed: null,
        denied: { added: [], removed: [] },
        granted: { added: [], removed: [] },
      },
      skillDiff: {
        from: { kind: 'selected', count: 1 },
        to: { kind: 'all', count: 0 },
      },
    },
  ]);
});

it('plans named Tool denial and grant changes even when both policies allow all Tools', () => {
  const agent = {
    id: 'alpha',
    tool_access: {
      mode: 'all',
      denied: ['bash'],
      granted: ['web'],
    },
  };
  const target = {
    tool_access: {
      mode: 'all',
      denied: ['write'],
      granted: ['analyze_image'],
    },
  };

  const { changes } = planAgentAccessDefaultsApply([agent], target);
  expect(changes[0].toolDiff).toEqual({
    mode: null,
    allowed: null,
    denied: { added: ['write'], removed: ['bash'] },
    granted: { added: ['analyze_image'], removed: ['web'] },
  });
});
