import { describe, expect, it, vi } from 'vitest';

import { t } from '../i18n.js';
import {
  buildModelSelectOptions,
  createModelCatalogLoader,
  filterModelSelectOptions,
  modelFilterFooterLabel,
  modelSelectionValue,
  modelShortName,
  modelProviderLimits,
  modelSupportsFastMode,
  parseModelSelectionValue,
  selectModelValue,
} from '../modelSelection.js';

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((resolvePromise, rejectPromise) => {
    resolve = resolvePromise;
    reject = rejectPromise;
  });
  return { promise, resolve, reject };
}

function catalogModel(id, providerId, connections) {
  const model = {
    id,
    provider_id: providerId,
    name: id,
    capabilities: { tools: true },
    context_window: 128000,
    effective_context_window: 128000,
  };
  if (connections) {
    model.connections = connections;
  }
  return model;
}

function usableConnection(id, providerId, label, accounts) {
  const connection = { id, provider_id: providerId, label, usable: true };
  if (accounts) {
    connection.accounts = accounts;
  }
  return connection;
}

function account(id, usable = true) {
  return { id, usable, source: 'data_dir' };
}

const defaultAccount = () => t('settings.providers.accounts.defaultLabel');

it.each([
  ['openai/gpt-6.1-sol', false],
  ['openai/gpt-6.1-sol::subscription', true],
  ['openai/gpt-6.1-sol::subscription:work', true],
  ['openai/gpt-6.1-sol::api-key', false],
  ['openai/missing::subscription', false],
])('offers Fast only on the selected route %s', (selection, expected) => {
  expect(
    modelSupportsFastMode(selection, [
      {
        id: 'openai/gpt-6.1-sol',
        wire_profiles: { subscription: { fast_mode: true }, 'api-key': {} },
      },
    ]),
  ).toBe(expected);
});

function valuesAndLabels(options) {
  return options.slice(1).map(({ value, label }) => [value, label]);
}

describe('createModelCatalogLoader', () => {
  it('applies only the newest overlapping catalog response and drops stale results and failures', async () => {
    const staleModels = deferred();
    const staleConnections = deferred();
    const failingModels = deferred();
    const listModels = vi
      .fn()
      .mockReturnValueOnce(staleModels.promise)
      .mockReturnValueOnce(failingModels.promise)
      .mockResolvedValueOnce({ models: [{ id: 'new/model' }] });
    const listConnections = vi
      .fn()
      .mockReturnValueOnce(staleConnections.promise)
      .mockResolvedValue({ connections: [{ id: 'new:connection' }] });
    const applyCatalogs = vi.fn();
    const loader = createModelCatalogLoader({
      listModels,
      listConnections,
      applyCatalogs,
    });

    const stale = loader.load();
    const failing = loader.load();
    const newest = loader.load();

    await expect(newest).resolves.toEqual({
      models: [{ id: 'new/model' }],
      connections: [{ id: 'new:connection' }],
    });
    staleModels.resolve({ models: [{ id: 'stale/model' }] });
    staleConnections.resolve({ connections: [{ id: 'stale:connection' }] });
    failingModels.reject(new Error('stale failure'));
    await expect(stale).resolves.toBeNull();
    await expect(failing).resolves.toBeNull();
    expect(applyCatalogs).toHaveBeenCalledExactlyOnceWith({
      models: [{ id: 'new/model' }],
      connections: [{ id: 'new:connection' }],
    });
  });

  it('holds the latest catalog until every picker closes and drops invalidated reads and pending swaps', async () => {
    const applyCatalogs = vi.fn();
    const response = deferred();
    const listModels = vi
      .fn()
      .mockResolvedValue({ models: [{ id: 'first', zdr: true }] });
    const loader = createModelCatalogLoader({
      listModels,
      listConnections: async () => ({ connections: [] }),
      applyCatalogs,
    });
    loader.trackPickerOpen(true);
    loader.trackPickerOpen(true);
    await loader.load();
    expect(applyCatalogs).toHaveBeenCalledExactlyOnceWith({
      models: [{ id: 'first', zdr: true }],
      connections: [],
    });
    listModels.mockResolvedValue({ models: [{ id: 'latest' }] });
    await loader.load();
    expect(applyCatalogs).toHaveBeenLastCalledWith({
      models: [{ id: 'first', zdr: undefined }],
      connections: [],
    });
    applyCatalogs.mockClear();
    const failure = new Error('catalog unavailable');
    listModels.mockRejectedValueOnce(failure);
    await expect(loader.load()).rejects.toBe(failure);
    loader.trackPickerOpen(false);
    expect(applyCatalogs).not.toHaveBeenCalled();
    loader.trackPickerOpen(false);
    expect(applyCatalogs).toHaveBeenCalledExactlyOnceWith({
      models: [{ id: 'latest' }],
      connections: [],
    });

    loader.trackPickerOpen(true);
    await loader.load();
    loader.invalidate();
    loader.trackPickerOpen(false);
    expect(applyCatalogs).toHaveBeenCalledTimes(1);

    listModels.mockReturnValueOnce(response.promise);
    const inFlight = loader.load();
    loader.invalidate();
    response.resolve({ models: [{ id: 'disposed' }] });
    await expect(inFlight).resolves.toBeNull();
    expect(applyCatalogs).toHaveBeenCalledTimes(1);
  });
});

describe('buildModelSelectOptions', () => {
  it('keeps one unpinned option per connection without account data', () => {
    const catalog = {
      models: [catalogModel('constructor/chat', 'constructor')],
      connections: [
        usableConnection('constructor:default', 'constructor', 'API Key'),
      ],
      emptyLabel: 'None',
    };
    const options = buildModelSelectOptions(catalog);
    expect(
      valuesAndLabels(
        buildModelSelectOptions({
          ...catalog,
          selectedModelValue: 'constructor/chat',
        }),
      ),
    ).toEqual([
      ['constructor/chat', 'constructor/chat'],
      ['constructor/chat::default', 'constructor/chat (API Key)'],
    ]);

    expect(options).toEqual([
      { value: '', label: 'None', isUnavailable: false },
      {
        value: 'constructor/chat::default',
        label: 'constructor/chat',
        labelLead: 'constructor/',
        isUnavailable: false,
        suitable: true,
        suitabilityReasons: [],
      },
    ]);
  });

  it.each([
    [
      'only one usable account',
      [
        usableConnection('openai:api-key', 'openai', 'API Key', [
          account('default'),
          account('work', false),
        ]),
      ],
      () => [['openai/gpt-5.2::api-key', 'openai/gpt-5.2']],
    ],
    [
      'several usable accounts',
      [
        usableConnection('openai:api-key', 'openai', 'API Key', [
          account('default'),
          account('work'),
        ]),
      ],
      () => [
        ['openai/gpt-5.2::api-key', `openai/gpt-5.2 (${defaultAccount()})`],
        ['openai/gpt-5.2::api-key:work', 'openai/gpt-5.2 (work)'],
      ],
    ],
    [
      'several connections of one provider',
      [
        usableConnection('openai:api-key', 'openai', 'API Key', [
          account('default'),
          account('work'),
        ]),
        usableConnection('openai:subscription', 'openai', 'Subscription'),
      ],
      () => [
        [
          'openai/gpt-5.2::api-key',
          `openai/gpt-5.2 (API Key – ${defaultAccount()})`,
        ],
        ['openai/gpt-5.2::api-key:work', 'openai/gpt-5.2 (API Key – work)'],
        ['openai/gpt-5.2::subscription', 'openai/gpt-5.2 (Subscription)'],
      ],
    ],
  ])('labels account options for %s', (_label, connections, expected) => {
    const options = buildModelSelectOptions({
      models: [catalogModel('openai/gpt-5.2', 'openai')],
      connections,
    });

    expect(valuesAndLabels(options)).toEqual(expected());
  });

  it('offers distinct workspace Account choices and preserves saved pins', () => {
    const id = 'opencode-zen/test';
    const route = `${id}::api-key`;
    const workPin = `${route}:work`;
    const defaultPin = `${route}:default`;
    const singleAccount = (accountId, selected = `${route}:${accountId}`) =>
      buildModelSelectOptions({
        models: [catalogModel(id, 'opencode-zen')],
        selectedModelValue: selected,
        connections: [
          usableConnection('opencode-zen:api-key', 'opencode-zen', 'API Key', [
            account(accountId),
          ]),
        ],
      });
    expect(valuesAndLabels(singleAccount('work'))).toEqual([[workPin, id]]);
    expect(valuesAndLabels(singleAccount('default'))).toEqual([[route, id]]);
    const missingDefault = singleAccount('work', defaultPin);
    expect(missingDefault[1]).toMatchObject({
      value: defaultPin,
      isUnavailable: true,
    });
    expect(selectModelValue(defaultPin, missingDefault)).toBe(defaultPin);
    expect(selectModelValue(defaultPin, singleAccount('work', ''))).toBe(
      defaultPin,
    );

    const optionsFor = (accounts, selectedModelValue = '') =>
      buildModelSelectOptions({
        models: [
          {
            ...catalogModel(id, 'opencode-zen'),
            available_accounts: { 'api-key': accounts },
          },
        ],
        selectedModelValue,
        connections: [
          usableConnection('opencode-zen:api-key', 'opencode-zen', 'API Key', [
            account('default'),
            account('work'),
          ]),
          usableConnection('opencode-zen:account', 'opencode-zen', 'Login', [
            account('default'),
          ]),
        ],
      });

    const shared = optionsFor(['work']);
    expect(valuesAndLabels(shared)).toEqual([[route, id]]);
    expect(selectModelValue(workPin, shared)).toBe(route);
    expect(selectModelValue(defaultPin, shared)).toBe(defaultPin);

    const unavailable = optionsFor(['work'], defaultPin);
    expect(unavailable[1]).toMatchObject({
      value: defaultPin,
      isUnavailable: true,
    });
    expect(unavailable.slice(2).map((option) => option.value)).toEqual([route]);

    for (const [accountId, pin] of [
      ['default', defaultPin],
      ['work', workPin],
    ]) {
      const saved = optionsFor([accountId], pin);
      expect(valuesAndLabels(saved)).toEqual([[pin, id]]);
      expect(saved[1].isUnavailable).toBe(false);
      expect(selectModelValue(pin, saved)).toBe(pin);
    }

    const permitted = optionsFor(['default', 'work'], defaultPin);
    expect(valuesAndLabels(permitted)).toEqual([
      [route, id],
      [defaultPin, `${id} (${defaultAccount()})`],
      [workPin, `${id} (work)`],
    ]);
    expect(selectModelValue(defaultPin, permitted)).toBe(defaultPin);
  });

  it('offers a connection-restricted model only on its allowed usable connections', () => {
    const apiKey = usableConnection('openai:api-key', 'openai', 'API Key');
    const subscription = usableConnection(
      'openai:subscription',
      'openai',
      'Subscription',
    );

    expect(
      valuesAndLabels(
        buildModelSelectOptions({
          models: [catalogModel('openai/gpt-5.4', 'openai', ['subscription'])],
          connections: [apiKey, subscription],
        }),
      ),
    ).toEqual([['openai/gpt-5.4::subscription', 'openai/gpt-5.4']]);
    expect(
      buildModelSelectOptions({
        models: [catalogModel('openai/gpt-5.2', 'openai', ['api-key'])],
        connections: [subscription],
      }),
    ).toHaveLength(1);
  });

  it.each([
    [
      'an account pin',
      'openai/gpt-5.2::api-key:work',
      null,
      'openai/gpt-5.2::api-key:work',
    ],
    [
      'an explicit default-account pin',
      'openai/gpt-5.2::api-key:default',
      null,
      'openai/gpt-5.2::api-key',
    ],
    [
      'an unknown account pin',
      'openai/gpt-5.2::api-key:old',
      { model: 'openai/gpt-5.2', connection: 'API Key – old' },
      'openai/gpt-5.2::api-key:old',
    ],
    [
      'a now-forbidden connection',
      'openai/gpt-5.4::api-key',
      { model: 'openai/gpt-5.4', connection: 'API Key' },
      'openai/gpt-5.4::api-key',
    ],
  ])(
    'resolves a saved selection with %s',
    (_label, selected, unavailable, value) => {
      const catalog = {
        models: [
          catalogModel('openai/gpt-5.2', 'openai'),
          catalogModel('openai/gpt-5.4', 'openai', ['subscription']),
        ],
        connections: [
          usableConnection('openai:api-key', 'openai', 'API Key', [
            account('default'),
            account('work'),
          ]),
          usableConnection('openai:subscription', 'openai', 'Subscription'),
        ],
      };

      const options = buildModelSelectOptions({
        ...catalog,
        selectedModelValue: selected,
      });

      expect(options.filter((option) => option.isUnavailable)).toEqual(
        unavailable
          ? [
              {
                value: selected,
                label: t(
                  'agents.form.modelUnavailableConnectionOption',
                  unavailable,
                ),
                isUnavailable: true,
              },
            ]
          : [],
      );
      expect(selectModelValue(selected, buildModelSelectOptions(catalog))).toBe(
        value,
      );

      const sessionOptions = buildModelSelectOptions({
        ...catalog,
        selectedModelValue: selected,
        modelOnly: true,
      });
      expect(selectModelValue(selected, sessionOptions)).toBe(selected);
      expect(
        sessionOptions.find((option) => option.value === selected),
      ).toMatchObject({ isUnavailable: Boolean(unavailable) });
      expect(sessionOptions.map((option) => option.value)).toContain(
        parseModelSelectionValue(selected).model,
      );
    },
  );

  it('classifies suitability by tool calling and effective window and badges unreachable models', () => {
    const model = (id, fields) => ({
      id,
      capabilities: { tools: true },
      ...fields,
    });
    const noTools = t('models.filter.noTools');
    const belowMinContext = t('models.filter.belowMinContext');
    const unreachable = t('models.filter.unreachable');

    const options = buildModelSelectOptions({
      modelOnly: true,
      models: [
        model('big', {
          context_window: 200000,
          effective_context_window: 200000,
        }),
        model('no-tools', {
          capabilities: { tools: false },
          effective_context_window: 200000,
        }),
        model('small-effective', {
          context_window: 262144,
          effective_context_window: 16384,
        }),
        model('exactly-32k', { effective_context_window: 32768 }),
        model('unknown', {
          context_window: null,
          effective_context_window: null,
        }),
        model('small-raw', { context_window: 8192 }),
        model('down', { effective_context_window: 32768, reachable: false }),
        model('tiny-down', {
          capabilities: { tools: false },
          effective_context_window: 8192,
          reachable: false,
        }),
      ],
    });

    expect(
      options
        .slice(1)
        .map((option) => [
          option.value,
          option.suitable,
          option.suitabilityReasons,
          option.secondaryLabel,
        ]),
    ).toEqual([
      ['big', true, [], undefined],
      ['no-tools', false, ['noTools'], noTools],
      ['small-effective', false, ['belowMinContext'], belowMinContext],
      ['exactly-32k', true, [], undefined],
      ['unknown', true, ['contextUnknown'], t('models.filter.contextUnknown')],
      ['small-raw', false, ['belowMinContext'], belowMinContext],
      ['down', true, [], unreachable],
      [
        'tiny-down',
        false,
        ['noTools', 'belowMinContext'],
        `${noTools} · ${belowMinContext} · ${unreachable}`,
      ],
    ]);
    expect(
      filterModelSelectOptions(options).map((option) => option.value),
    ).toEqual(['', 'big', 'exactly-32k', 'unknown', 'down']);

    const catalog = {
      models: [
        {
          ...catalogModel('demo/chat', 'demo'),
          effective_context_window: 8192,
          wire_profiles: {
            oauth: {},
            'api-key': { effective_context_window: 131072 },
            other: { effective_context_window: null },
          },
        },
      ],
      connections: ['oauth', 'api-key', 'other'].map((id) =>
        usableConnection(`demo:${id}`, 'demo', id),
      ),
    };
    const routes = buildModelSelectOptions(catalog);
    expect(routes.slice(1).map((option) => option.suitabilityReasons)).toEqual([
      ['belowMinContext'],
      [],
      ['contextUnknown'],
    ]);
    const [, pinned, automatic] = buildModelSelectOptions({
      ...catalog,
      modelOnly: true,
      selectedModelValue: 'demo/chat::api-key',
    });
    expect(pinned.suitable).toBe(true);
    expect(pinned.secondaryLabel).toBeUndefined();
    expect(automatic.suitable).toBe(false);
  });

  it('keeps ZDR in confirmed Model tooltips with the full route and suitability warnings', () => {
    const catalog = {
      models: [
        {
          ...catalogModel('demo/chat', 'demo'),
          zdr: true,
          effective_context_window: 8192,
        },
        { ...catalogModel('demo/unknown', 'demo'), zdr: 'true' },
        catalogModel('other/chat', 'other'),
      ],
      connections: [
        usableConnection('demo:key', 'demo', 'Key', [
          account('one'),
          account('two'),
        ]),
        usableConnection('other:key', 'other', 'Key'),
      ],
      selectedModelValue: 'demo/chat::key:unavailable',
    };
    const options = buildModelSelectOptions(catalog);
    const confirmed = options.filter((option) => option.tooltip);
    expect(confirmed.map((option) => option.value)).toEqual([
      'demo/chat::key:one',
      'demo/chat::key:two',
    ]);
    for (const option of confirmed) {
      expect(option.tooltip.text).toContain(option.label);
      expect(option.tooltip.text).toContain(t('models.filter.belowMinContext'));
      expect(option.tooltip.rows).toEqual([{ value: t('models.zdr') }]);
    }
    catalog.models[0].available_accounts = { key: ['one', 'two'] };
    const inherited = (inheritedValue) =>
      buildModelSelectOptions({
        ...catalog,
        selectedModelValue: '',
        inheritedValue,
        emptyLabel: 'Default',
      })[0];
    expect(inherited('demo/chat::key:one').retentionHint).toBe(t('models.zdr'));
    expect(inherited('demo/chat::key:default').retentionHint).toBeUndefined();
  });

  it('marks a Model with the latest verification of its usable Connections', () => {
    const withProfiles = (id, profiles) => ({
      ...catalogModel(id, 'demo'),
      wire_profiles: Object.fromEntries(
        Object.entries(profiles).map(([connection, [wireStatus, date]]) => [
          connection,
          { wire_status: wireStatus, verified_at: date },
        ]),
      ),
    });
    const models = [
      withProfiles('demo/verified', {
        'api-key': ['verified', '2026-09-30'],
        oauth: ['verified', '2026-08-15'],
      }),
      withProfiles('demo/undated', {
        'api-key': ['verified', null],
        oauth: ['inferred', null],
      }),
      withProfiles('demo/configured', { 'api-key': ['configured', null] }),
      withProfiles('demo/inferred', {
        'api-key': ['inferred', null],
        oauth: ['inferred', null],
      }),
      catalogModel('demo/unreported', 'demo'),
    ];
    const verified = {
      label: t('models.wire.verifiedOn', { date: '2026-09-30' }),
    };
    const undated = { label: t('models.wire.verified') };
    const markers = (options) =>
      options.slice(1).map((option) => [option.value, option.marker]);

    expect(
      markers(
        buildModelSelectOptions({
          models,
          connections: [
            usableConnection('demo:api-key', 'demo', 'API key'),
            usableConnection('demo:oauth', 'demo', 'Subscription'),
          ],
        }),
      ),
    ).toEqual([
      ['demo/verified::api-key', verified],
      ['demo/verified::oauth', verified],
      ['demo/undated::api-key', undated],
      ['demo/undated::oauth', undated],
      ['demo/configured::api-key', undefined],
      ['demo/configured::oauth', undefined],
      ['demo/inferred::api-key', undefined],
      ['demo/inferred::oauth', undefined],
      ['demo/unreported::api-key', undefined],
      ['demo/unreported::oauth', undefined],
    ]);
    expect(verified.label).toBe('Wire profile verified on 2026-09-30');
    expect(
      markers(buildModelSelectOptions({ models, modelOnly: true })),
    ).toEqual([
      ['demo/verified', verified],
      ['demo/undated', undated],
      ['demo/configured', undefined],
      ['demo/inferred', undefined],
      ['demo/unreported', undefined],
    ]);
  });

  it('reuses suitability and keeps one exact selected value without connection pins', () => {
    const embeddingModel = {
      id: 'demo/embedding',
      capabilities: { task_types: ['text_embedding'] },
    };
    const options = buildModelSelectOptions({
      models: [
        catalogModel('demo/model', 'demo'),
        { id: 'demo/no-tools' },
        embeddingModel,
      ],
      modelOnly: true,
      selectedModelValue: 'demo/model',
    });
    expect(options.map((option) => option.value)).toEqual([
      '',
      'demo/model',
      'demo/no-tools',
    ]);
    expect(
      filterModelSelectOptions(options).map((option) => option.value),
    ).toEqual(['', 'demo/model']);
    expect(filterModelSelectOptions(options, { showAll: true })).toEqual(
      options,
    );
    const unavailable = buildModelSelectOptions({
      models: [embeddingModel],
      modelOnly: true,
      selectedModelValue: 'demo/embedding',
    });
    expect(unavailable[1]).toMatchObject({
      value: 'demo/embedding',
      isUnavailable: true,
    });
  });
});

describe('model suitability filter', () => {
  it('hides unsuitable options unless everything is shown or one is the current selection', () => {
    const suitableOption = {
      value: 'openai/gpt-5.2::api-key',
      suitable: true,
      suitabilityReasons: [],
    };
    const unsuitableOption = {
      value: 'ollama/tiny::local',
      suitable: false,
      suitabilityReasons: ['belowMinContext'],
    };
    const emptyOption = { value: '', label: 'None', isUnavailable: false };
    const options = [emptyOption, suitableOption, unsuitableOption];

    expect(filterModelSelectOptions(options)).toEqual([
      emptyOption,
      suitableOption,
    ]);
    expect(filterModelSelectOptions(options, { showAll: true })).toEqual(
      options,
    );
    for (const selectedModelValue of [
      'ollama/tiny::local',
      'ollama/tiny::local:default',
    ]) {
      expect(filterModelSelectOptions(options, { selectedModelValue })).toEqual(
        options,
      );
    }
  });

  it('labels the footer toggle with the hidden count or the way back', () => {
    expect(modelFilterFooterLabel({ showAll: false, hiddenCount: 3 })).toBe(
      t('models.filter.showAll', {
        count: 3,
      }),
    );
    expect(modelFilterFooterLabel({ showAll: true })).toBe(
      t('models.filter.showSuitable'),
    );
    expect(modelFilterFooterLabel({ showAll: false, hiddenCount: 0 })).toBe('');
  });
});

describe('model selection value', () => {
  it('matches usage to the selected Model route and the Account an active Run resolved', () => {
    const connections = [
      usableConnection('openai:api-key', 'openai', 'API key', [
        account('default'),
      ]),
      usableConnection('openai:subscription', 'openai', 'ChatGPT', [
        account('work'),
        account('other'),
      ]),
    ];
    const observations = ['work', 'other', 'default'].map((id) => ({
      connection: 'openai:subscription',
      account: id,
    }));
    observations.push({ connection: 'openai:api-key', account: 'default' });
    const inputs = {
      providers: [{ id: 'openai', name: 'OpenAI', connections }],
      observations,
      models: [catalogModel('openai/gpt', 'openai', ['subscription'])],
    };
    expect(modelProviderLimits('openai/gpt', inputs).observation).toBe(
      observations[0],
    );
    expect(
      modelProviderLimits('openai/gpt::subscription:other', inputs).observation,
    ).toBe(observations[1]);
    expect(
      modelProviderLimits('openai/gpt::subscription', {
        ...inputs,
        resolved: true,
      }).observation,
    ).toBe(observations[2]);
    expect(modelProviderLimits('openai/gpt::api-key', inputs)).toEqual({
      name: 'OpenAI',
      observation: undefined,
    });
    const restricted = {
      ...inputs,
      models: [
        {
          ...catalogModel('openai/gpt', 'openai'),
          available_accounts: { subscription: ['work'] },
        },
      ],
    };
    expect(
      modelProviderLimits('openai/gpt::api-key:default', restricted)
        .observation,
    ).toBeUndefined();
    expect(
      modelProviderLimits('openai/gpt::subscription:other', restricted)
        .observation,
    ).toBeUndefined();
    expect(
      modelProviderLimits('openai/gpt::api-key', {
        ...restricted,
        resolved: true,
      }).observation,
    ).toBe(observations[3]);
    const pin = 'openai/gpt::subscription';
    const video = {
      ...inputs.models[0],
      capabilities: { task_types: ['video'] },
    };
    for (const models of [[], [video]]) {
      expect(
        modelProviderLimits(pin, { ...inputs, models }).observation,
      ).toBeUndefined();
      expect(
        modelProviderLimits(pin, { ...inputs, models, resolved: true })
          .observation,
      ).toBe(observations[2]);
    }
    expect(
      modelProviderLimits(pin, { ...inputs, models: undefined }).observation,
    ).toBe(observations[0]);
  });

  it('keeps the account part inside the connection suffix', () => {
    const selection = parseModelSelectionValue('openai/gpt-5.2::api-key:work');

    expect(selection).toEqual({
      model: 'openai/gpt-5.2',
      connectionLocalId: 'api-key:work',
    });
    expect(
      modelSelectionValue(selection.model, selection.connectionLocalId),
    ).toBe('openai/gpt-5.2::api-key:work');
  });

  it('reduces a stored model address to its final model segment', () => {
    expect(modelShortName('openai/gpt-5.5::subscription')).toBe('gpt-5.5');
    expect(
      modelShortName('openrouter/poolside/laguna-xs.2:free::api-key:work'),
    ).toBe('laguna-xs.2:free');
    expect(modelShortName('custom-model')).toBe('custom-model');
    expect(modelShortName('')).toBe('');
  });
});
