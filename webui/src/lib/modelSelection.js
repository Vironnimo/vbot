import { t } from './i18n.js';
import {
  favoritesFirst,
  modelFavoriteFields,
} from './modelFavorites.svelte.js';

const DEFAULT_ACCOUNT_ID = 'default';

// Soft suitability filter threshold for agent-model pickers: models below this
// effective context window (or without tool calling) are hidden by default and
// revealed by the "show all models" toggle with an honest badge. A view
// constant — the backend never hard-filters.
const SUITABLE_MIN_CONTEXT = 32768;

const SUITABILITY_REASON_NO_TOOLS = 'noTools';
const SUITABILITY_REASON_BELOW_MIN_CONTEXT = 'belowMinContext';
const SUITABILITY_REASON_CONTEXT_UNKNOWN = 'contextUnknown';

export function isChatModel(model) {
  const tasks = model?.capabilities?.task_types;
  // Sparse catalogs retain the backend's conservative text-in/text-out default.
  return !Array.isArray(tasks) || tasks.length === 0 || tasks.includes('chat');
}

// Load the initial choices even while a picker is open. Once there are rows,
// hold their order until the last picker closes. A superseded Provider
// declaration must disappear immediately, even when the next read fails.
export function createModelCatalogLoader({
  listModels,
  listConnections,
  applyCatalogs = () => {},
  initialCatalog = null,
}) {
  let requestId = 0;
  let openPickers = 0;
  let pendingCatalogs = null;
  let displayed = initialCatalog;

  function publish(catalogs) {
    displayed = catalogs;
    applyCatalogs(catalogs);
  }

  function clearRetention(unlessConfirmed = new Set()) {
    if (
      !displayed?.models.some(
        (model) => model.zdr === true && !unlessConfirmed.has(model.id),
      )
    )
      return;
    publish({
      ...displayed,
      models: displayed.models.map((model) =>
        model.zdr === true && !unlessConfirmed.has(model.id)
          ? { ...model, zdr: undefined }
          : model,
      ),
    });
  }

  function applyPendingCatalogs() {
    if (!pendingCatalogs) return;
    if (openPickers === 0 || !displayed?.models.length) {
      const catalogs = pendingCatalogs;
      pendingCatalogs = null;
      publish(catalogs);
    } else {
      clearRetention(
        new Set(
          pendingCatalogs.models
            .filter((model) => model.zdr === true)
            .map((model) => model.id),
        ),
      );
    }
  }

  return {
    async load() {
      const currentRequestId = requestId + 1;
      requestId = currentRequestId;

      try {
        const [modelsResult, connectionsResult] = await Promise.all([
          listModels(),
          listConnections(),
        ]);
        if (currentRequestId !== requestId) {
          return null;
        }
        const catalogs = {
          models: Array.isArray(modelsResult?.models)
            ? modelsResult.models
            : [],
          connections: Array.isArray(connectionsResult?.connections)
            ? connectionsResult.connections
            : [],
        };
        pendingCatalogs = catalogs;
        applyPendingCatalogs();
        return catalogs;
      } catch (error) {
        if (currentRequestId !== requestId) {
          return null;
        }
        throw error;
      }
    },
    invalidate() {
      requestId += 1;
      pendingCatalogs = null;
      clearRetention();
    },
    get pickerOpen() {
      return openPickers > 0;
    },
    trackPickerOpen(open) {
      openPickers = Math.max(0, openPickers + (open ? 1 : -1));
      applyPendingCatalogs();
    },
  };
}

function modelSuitability(model, localId) {
  const reasons = [];

  if (model?.capabilities?.tools !== true) {
    reasons.push(SUITABILITY_REASON_NO_TOOLS);
  }

  const wire = model?.wire_profiles?.[localId];
  // An explicit null means this Connection's window is unknown even if the
  // automatic choice has a known limit.
  const effectiveWindow =
    wire && 'effective_context_window' in wire
      ? wire.effective_context_window
      : (model?.effective_context_window ?? model?.context_window ?? null);

  if (effectiveWindow === null || effectiveWindow === undefined) {
    // Unknown context remains selectable with an honest badge; missing catalog
    // facts do not establish that a Model is unsuitable.
    reasons.push(SUITABILITY_REASON_CONTEXT_UNKNOWN);
  } else if (effectiveWindow < SUITABLE_MIN_CONTEXT) {
    reasons.push(SUITABILITY_REASON_BELOW_MIN_CONTEXT);
  }

  return {
    suitable: reasons.every(
      (reason) => reason === SUITABILITY_REASON_CONTEXT_UNKNOWN,
    ),
    reasons,
  };
}

export function filterModelSelectOptions(
  options,
  { showAll = false, selectedModelValue = '' } = {},
) {
  if (showAll) {
    return options;
  }

  const selection = parseModelSelectionValue(selectedModelValue);
  const exactValue = modelSelectionValue(
    selection.model,
    selection.connectionLocalId,
  );
  const canonicalValue = canonicalModelSelectionValue(exactValue);

  // The currently selected value stays visible even when unsuitable, so an
  // existing configuration is never silently masked by the filter; a favorite
  // is the user's own choice and stays too.
  return options.filter(
    (option) =>
      option.suitable !== false ||
      option.favorite?.listed ||
      option.value === exactValue ||
      option.value === canonicalValue,
  );
}

export function modelFilterFooterLabel({
  showAll = false,
  hiddenCount = 0,
} = {}) {
  if (showAll) {
    return t('models.filter.showSuitable');
  }

  if (hiddenCount <= 0) {
    return '';
  }

  return t('models.filter.showAll', {
    count: hiddenCount,
  });
}

function suitabilityBadgeLabel(reasons) {
  const labels = {
    [SUITABILITY_REASON_NO_TOOLS]: t('models.filter.noTools'),
    [SUITABILITY_REASON_BELOW_MIN_CONTEXT]: t('models.filter.belowMinContext'),
    [SUITABILITY_REASON_CONTEXT_UNKNOWN]: t('models.filter.contextUnknown'),
  };

  return reasons
    .map((reason) => labels[reason])
    .filter(Boolean)
    .join(' · ');
}

// A custom tooltip replaces the dropdown's clipped-label hint. Keep the full
// route and any suitability warnings alongside the Provider's statement.
export function withModelRetention(option, zdr) {
  if (zdr !== true) return option;
  const retentionHint = t('models.zdr');
  return {
    ...option,
    retentionHint,
    tooltip: {
      text: [
        option.label,
        option.secondaryLabel,
        typeof option.tooltip === 'string' && option.tooltip,
      ]
        .filter(Boolean)
        .join('\n'),
      rows: [{ value: retentionHint }],
    },
  };
}

// Every catalog Model option carries its suitability and, when
// at least one of its usable Connections has a verified wire profile
// (model.list `wire_profiles`), a quiet "verified" check naming the latest
// verification date. Inferred and configured Models carry no marker. The
// favorite fields make every Model picker offer the star.
function modelOption(
  model,
  { value = model.id, label = model.id, localId = '' } = {},
) {
  return withModelRetention(
    {
      value,
      label,
      labelLead: modelIdLead(model.id),
      isUnavailable: false,
      ...suitabilityFields(model, localId),
      ...wireProfileFields(model),
      ...modelFavoriteFields(model.id),
    },
    model.zdr,
  );
}

function wireProfileFields(model) {
  const profiles = model?.wire_profiles;
  const verified =
    profiles !== null && typeof profiles === 'object'
      ? Object.values(profiles).filter(
          (profile) => profile?.wire_status === 'verified',
        )
      : [];
  if (verified.length === 0) {
    return {};
  }

  // Dates are ISO (YYYY-MM-DD), so the greatest string is the latest.
  const latest = verified
    .map((profile) => profile.verified_at)
    .filter((date) => typeof date === 'string' && date)
    .sort()
    .at(-1);
  return {
    marker: {
      label: latest
        ? t('models.wire.verifiedOn', { date: latest })
        : t('models.wire.verified'),
    },
  };
}

function suitabilityFields(model, localId) {
  const { suitable, reasons } = modelSuitability(model, localId);
  // A known-down local endpoint (model.list `reachable: false`, e.g. Ollama
  // not running) badges the option but never hides it — the model stays
  // selectable so agents can be configured ahead of starting the service.
  const unreachableLabel =
    model?.reachable === false ? t('models.filter.unreachable') : '';

  const badge = suitabilityBadgeLabel(reasons);
  const secondaryLabel = [badge, unreachableLabel].filter(Boolean).join(' · ');
  return {
    suitable,
    suitabilityReasons: reasons,
    ...(secondaryLabel ? { secondaryLabel } : {}),
  };
}

function usableModelPin(model, connectionLocalId, connectionsByProvider) {
  const { localId, accountId } = splitConnectionSuffix(connectionLocalId);
  const connection = connectionsAllowedForModel(
    model,
    connectionsByProvider[model.provider_id] ?? [],
  ).find((entry) => connectionLocalIdFromConnectionId(entry.id) === localId);
  if (
    !connection ||
    (accountId &&
      !usableConnectionAccounts(connection, model).some(
        (account) => account.id === accountId,
      ))
  )
    return null;
  return localId;
}

export function buildModelSelectOptions({
  models = [],
  connections = [],
  // Use unpinned Model values when the caller leaves Connection routing to Runtime.
  modelOnly = false,
  selectedModelValue = '',
  inheritedValue = '',
  emptyLabel = '',
} = {}) {
  models = models.filter(isChatModel);
  const connectionsByProvider = usableConnectionsByProvider(connections);
  const selectedModel = parseModelSelectionValue(selectedModelValue);
  const selectedConnectionId = connectionIdFromModel(
    selectedModel.model,
    selectedModel.connectionLocalId,
  );
  const selectedValue = modelSelectionValue(
    selectedModel.model,
    selectedModel.connectionLocalId,
  );
  const selectedCatalogModel = models.find(
    (model) => model.id === selectedModel.model,
  );
  const canonicalSelectedValue = selectedCatalogModel?.available_accounts
    ? selectedValue
    : canonicalModelSelectionValue(selectedValue);
  const selectedModelOption =
    selectedModel.model &&
    !selectedModel.connectionLocalId &&
    selectedCatalogModel
      ? modelOption(selectedCatalogModel)
      : null;
  const inherited = parseModelSelectionValue(inheritedValue);
  const fallback =
    inherited.model && models.find((model) => model.id === inherited.model);
  // Check the actual inherited route. A missing :default Account cannot
  // inherit a confirmation from another Account on the same Connection.
  const confirmed =
    fallback?.zdr === true &&
    (inherited.connectionLocalId
      ? Boolean(
          usableModelPin(
            fallback,
            inherited.connectionLocalId,
            connectionsByProvider,
          ),
        )
      : modelOnly ||
        connectionsAllowedForModel(
          fallback,
          connectionsByProvider[fallback.provider_id] ?? [],
        ).length > 0);
  const emptyOption = withModelRetention(
    {
      value: '',
      label: emptyLabel,
      isUnavailable: false,
    },
    confirmed,
  );
  const catalogOptions = models.flatMap((model) => {
    if (modelOnly) {
      const option = modelOption(model);
      // The Session picker offers automatic routing, but a saved route can
      // still pin a usable Connection or Account. Keep that exact selection
      // alongside the ordinary option that lets the user release the pin.
      if (model.id !== selectedModel.model || !selectedModel.connectionLocalId)
        return [option];
      const localId = usableModelPin(
        model,
        selectedModel.connectionLocalId,
        connectionsByProvider,
      );
      if (!localId) return [option];
      return [
        modelOption(model, {
          localId,
          value: selectedValue,
          label: `${model.id} (${connectionDisplayLabel(selectedConnectionId, connections)})`,
        }),
        modelOption(model, {
          label: `${model.id} (${t('chat.sessionSettings.automaticConnection')})`,
        }),
      ];
    }
    const providerConnections = connectionsAllowedForModel(
      model,
      connectionsByProvider[model.provider_id] ?? [],
    );

    const showConnectionLabel =
      providerConnections.length > 1 || selectedModelOption?.value === model.id;
    return providerConnections.flatMap((connection) =>
      connectionModelOptions(
        model,
        connection,
        showConnectionLabel,
        canonicalSelectedValue,
      ),
    );
  });

  if (
    !selectedValue ||
    catalogOptions.some(
      (option) =>
        option.value === selectedValue ||
        (option.value === canonicalSelectedValue && !option.soleAccountValue),
    ) ||
    selectedModelOption
  ) {
    return selectedModelOption &&
      !catalogOptions.some(
        (option) => option.value === selectedModelOption.value,
      )
      ? [
          emptyOption,
          ...favoritesFirst([selectedModelOption, ...catalogOptions]),
        ]
      : [emptyOption, ...favoritesFirst(catalogOptions)];
  }

  return [
    emptyOption,
    {
      value: selectedValue,
      label: unavailableModelOptionLabel(
        selectedModel.model,
        selectedConnectionId,
        connections,
      ),
      isUnavailable: true,
    },
    ...favoritesFirst(catalogOptions),
  ];
}

export function selectModelValue(modelValue, options) {
  const selection = parseModelSelectionValue(modelValue);

  if (!selection.model) {
    return '';
  }

  const exactValue = modelSelectionValue(
    selection.model,
    selection.connectionLocalId,
  );

  // Fallback rows and Project mappings share a catalog built without a selection.
  const match = options.find(
    (option) =>
      option.value === exactValue || option.soleAccountValue === exactValue,
  );
  if (match) {
    return match.value;
  }

  const canonicalValue = canonicalModelSelectionValue(exactValue);

  if (
    canonicalValue !== exactValue &&
    options.some(
      (option) => option.value === canonicalValue && !option.soleAccountValue,
    )
  ) {
    return canonicalValue;
  }

  if (selection.connectionLocalId) {
    return exactValue;
  }

  return selection.model;
}

export function modelSelectionValue(model, connectionLocalId) {
  if (!model) {
    return '';
  }

  if (!connectionLocalId) {
    return model;
  }

  return `${model}::${connectionLocalId}`;
}

export function parseModelSelectionValue(selectedValue) {
  if (!selectedValue) {
    return { model: '', connectionLocalId: '' };
  }

  const separatorIndex = selectedValue.lastIndexOf('::');

  if (separatorIndex === -1) {
    return { model: selectedValue, connectionLocalId: '' };
  }

  return {
    model: selectedValue.slice(0, separatorIndex),
    connectionLocalId: selectedValue.slice(separatorIndex + 2),
  };
}

/** Match a selected or already resolved Model route to a passive observation. */
export function modelProviderLimits(
  selectedValue,
  { providers, models, observations, resolved },
) {
  const { model, connectionLocalId } = parseModelSelectionValue(selectedValue);
  const providerId = model.split('/')[0];
  if (!providerId) return null;
  const provider = providers.find((entry) => entry.id === providerId);
  const { localId, accountId } = splitConnectionSuffix(connectionLocalId);
  const connections = provider?.connections ?? [];
  const catalogModel = models?.find(
    (entry) => entry.id === model && isChatModel(entry),
  );
  // A loaded catalog can rule out the selection even when the Connection
  // remains usable for other Models. A Run's resolved route is authoritative.
  if (!resolved && models && !catalogModel)
    return { name: provider?.name ?? providerId, observation: undefined };
  const usable = connections.filter((entry) => entry.usable);
  const allowed = connectionsAllowedForModel(catalogModel, usable);
  const connection = localId
    ? allowed.find((entry) => entry.id === `${providerId}:${localId}`)
    : catalogModel || usable.length === 1
      ? allowed[0]
      : null;
  // A running reference omits the default Account. An unqualified selection
  // instead uses the first usable Account in the Connection's catalog order.
  const accounts = usableConnectionAccounts(connection, catalogModel);
  const account = resolved
    ? accountId || DEFAULT_ACCOUNT_ID
    : accounts.find((entry) => !accountId || entry.id === accountId)?.id;
  const connectionId = resolved ? `${providerId}:${localId}` : connection?.id;
  const observation = observations.find(
    (entry) => entry.connection === connectionId && entry.account === account,
  );
  return {
    name: provider?.name ?? observation?.display_name ?? providerId,
    observation,
  };
}

function modelRoute(selectedValue, models) {
  const { model, connectionLocalId } = parseModelSelectionValue(selectedValue);
  const entry = models.find((candidate) => candidate.id === model);
  const pinned = Boolean(connectionLocalId);
  const wire = pinned
    ? entry?.wire_profiles?.[connectionLocalId.split(':')[0]]
    : undefined;
  return { entry, pinned, wire };
}

/** Whether the selected Model route offers the Session's Fast mode. */
export function modelSupportsFastMode(selectedValue, models = []) {
  const { entry, pinned, wire } = modelRoute(selectedValue, models);
  return (pinned ? wire : entry)?.fast_mode === true;
}

/** Levels rendered differently from the saved preference on this Connection. */
export function modelEffortMap(selectedValue, models = []) {
  const { entry, wire } = modelRoute(selectedValue, models);
  return wire?.effort_map ?? entry?.capabilities?.effort_map ?? {};
}

/**
 * A stored Model value's parts for display: the Model id and, when the value
 * pins a Connection, that Connection's label (with its account).
 */
export function modelSelectionParts(selectedValue, connections = []) {
  const { model, connectionLocalId } = parseModelSelectionValue(
    typeof selectedValue === 'string' ? selectedValue.trim() : '',
  );
  const connectionId = connectionIdFromModel(model, connectionLocalId);
  return {
    model,
    connection: connectionId
      ? connectionDisplayLabel(connectionId, connections)
      : '',
  };
}

// A Model id splits into its provider path and the Model's own name, e.g.
// `openrouter/nvidia/` and `nemotron-3-nano`; displays mute the first part
// so the name stands out. An id without a provider path is all name.
export function modelIdParts(modelId) {
  const id = typeof modelId === 'string' ? modelId : '';
  const cut = id.lastIndexOf('/') + 1;
  return { lead: id.slice(0, cut), name: id.slice(cut) };
}

function modelIdLead(modelId) {
  return modelIdParts(modelId).lead;
}

export function modelShortName(modelValue) {
  const value = typeof modelValue === 'string' ? modelValue.trim() : '';
  const { model } = parseModelSelectionValue(value);
  const segments = model.split('/').filter(Boolean);

  return segments.at(-1) ?? '';
}

function connectionModelOptions(
  model,
  connection,
  showConnectionLabel,
  selectedValue,
) {
  const localId = connectionLocalIdFromConnectionId(connection.id);
  const usableAccounts = usableConnectionAccounts(connection, model);
  const automatic = modelOption(model, {
    localId,
    value: modelSelectionValue(model.id, localId),
    label: modelOptionLabel(model, connection, showConnectionLabel),
  });

  if (usableAccounts.length === 1) {
    // Keep an existing pin exact, but leave new selections on automatic routing.
    const pin = `${automatic.value}:${usableAccounts[0].id}`;
    // If only a named Account remains, the automatic route no longer stands
    // for an explicit :default pin. Keep that missing pin unavailable.
    if (model.available_accounts || usableAccounts[0].id !== DEFAULT_ACCOUNT_ID)
      automatic.soleAccountValue = pin;
    if (selectedValue === pin) automatic.value = pin;
  }
  if (usableAccounts.length <= 1) {
    return [automatic];
  }

  const pins = usableAccounts.map((account) =>
    modelOption(model, {
      localId,
      value:
        !model.available_accounts && account.id === DEFAULT_ACCOUNT_ID
          ? automatic.value
          : `${automatic.value}:${account.id}`,
      label: accountModelOptionLabel(
        model,
        connection,
        account.id,
        showConnectionLabel,
      ),
    }),
  );
  return model.available_accounts ? [automatic, ...pins] : pins;
}

function usableConnectionAccounts(connection, model) {
  if (!Array.isArray(connection?.accounts)) {
    return [];
  }

  const accounts = connection.accounts.filter(
    (account) =>
      account?.usable === true &&
      typeof account.id === 'string' &&
      account.id.length > 0,
  );

  const allowed =
    model?.available_accounts?.[
      connectionLocalIdFromConnectionId(connection.id)
    ];
  return allowed
    ? allowed
        .map((id) => accounts.find((account) => account.id === id))
        .filter(Boolean)
    : accounts;
}

function canonicalModelSelectionValue(value) {
  const selection = parseModelSelectionValue(value);

  if (!selection.connectionLocalId) {
    return value;
  }

  const { localId, accountId } = splitConnectionSuffix(
    selection.connectionLocalId,
  );

  if (accountId !== DEFAULT_ACCOUNT_ID) {
    return value;
  }

  return modelSelectionValue(selection.model, localId);
}

function splitConnectionSuffix(suffix) {
  const separatorIndex = suffix.indexOf(':');

  if (separatorIndex === -1) {
    return { localId: suffix, accountId: '' };
  }

  return {
    localId: suffix.slice(0, separatorIndex),
    accountId: suffix.slice(separatorIndex + 1),
  };
}

function usableConnectionsByProvider(connections) {
  const connectionsByProvider = Object.create(null);

  for (const connection of connections) {
    if (!connection?.usable || !connection.provider_id) {
      continue;
    }

    if (!connectionsByProvider[connection.provider_id]) {
      connectionsByProvider[connection.provider_id] = [];
    }

    connectionsByProvider[connection.provider_id].push(connection);
  }

  return connectionsByProvider;
}

function connectionsAllowedForModel(model, providerConnections) {
  if (model?.available_accounts) {
    return providerConnections.filter(
      (connection) =>
        model.available_accounts[
          connectionLocalIdFromConnectionId(connection.id)
        ]?.length,
    );
  }
  const allowlist = Array.isArray(model?.connections) ? model.connections : [];
  if (allowlist.length === 0) {
    return providerConnections;
  }

  return providerConnections.filter((connection) =>
    allowlist.includes(connectionLocalIdFromConnectionId(connection.id)),
  );
}

function modelOptionLabel(model, connection, showConnectionLabel) {
  if (!showConnectionLabel) {
    return model.id;
  }

  return `${model.id} (${connection.label})`;
}

function accountModelOptionLabel(
  model,
  connection,
  accountId,
  showConnectionLabel,
) {
  const accountName = accountDisplayName(accountId);

  if (!showConnectionLabel) {
    return `${model.id} (${accountName})`;
  }

  return `${model.id} (${connection.label} – ${accountName})`;
}

function accountDisplayName(accountId) {
  if (accountId === DEFAULT_ACCOUNT_ID) {
    return t('settings.providers.accounts.defaultLabel');
  }

  return accountId;
}

function unavailableModelOptionLabel(model, connectionId, connections) {
  if (!connectionId) {
    return t('agents.form.modelUnavailableOption', {
      model,
    });
  }

  return t('agents.form.modelUnavailableConnectionOption', {
    connection: connectionDisplayLabel(connectionId, connections),
    model,
  });
}

function connectionDisplayLabel(connectionId, connections) {
  const { baseConnectionId, accountId } =
    splitAccountFromConnectionId(connectionId);
  const connection = connections.find((item) => item.id === baseConnectionId);
  const baseLabel = connection?.label || baseConnectionId;

  if (!accountId) {
    return baseLabel;
  }

  return `${baseLabel} – ${accountDisplayName(accountId)}`;
}

function splitAccountFromConnectionId(connectionId) {
  const providerSeparatorIndex = connectionId.indexOf(':');

  if (providerSeparatorIndex === -1) {
    return { baseConnectionId: connectionId, accountId: '' };
  }

  const accountSeparatorIndex = connectionId.indexOf(
    ':',
    providerSeparatorIndex + 1,
  );

  if (accountSeparatorIndex === -1) {
    return { baseConnectionId: connectionId, accountId: '' };
  }

  return {
    baseConnectionId: connectionId.slice(0, accountSeparatorIndex),
    accountId: connectionId.slice(accountSeparatorIndex + 1),
  };
}

function connectionLocalIdFromConnectionId(connectionId) {
  if (!connectionId) {
    return '';
  }

  const separatorIndex = connectionId.indexOf(':');
  if (separatorIndex === -1) {
    return connectionId;
  }

  return connectionId.slice(separatorIndex + 1);
}

function connectionIdFromModel(model, connectionLocalId) {
  if (!model || !connectionLocalId) {
    return '';
  }

  const providerSeparatorIndex = model.indexOf('/');
  if (providerSeparatorIndex === -1) {
    return '';
  }

  const providerId = model.slice(0, providerSeparatorIndex);
  if (!providerId) {
    return '';
  }

  return `${providerId}:${connectionLocalId}`;
}
