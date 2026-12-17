// First-run projections use the server's Provider catalog and readiness flags.
import {
  getAddableConnections,
  getProviderItems,
  getUsableProviderItems,
  isExternalConnection,
  supportsProviderSetup,
} from './settingsView/providers.js';
import {
  parseModelSelectionValue,
  selectModelValue,
} from './modelSelection.js';

export const ONBOARDING_TARGET_AGENT_ID = 'main';
export const CORE_ONBOARDING_STEPS = ['provider', 'model'];

// Pick a sensible initial Model for onboarding: preserve a matching current
// selection, else prefer favorites, verified wire profiles, then suitable ones.
export function pickDefaultOnboardingModel(
  options,
  { currentModel = '' } = {},
) {
  if (!Array.isArray(options) || options.length === 0) return '';
  const trimmed = typeof currentModel === 'string' ? currentModel.trim() : '';
  if (trimmed) {
    const resolved = selectModelValue(trimmed, options);
    if (options.some((option) => option.value === resolved)) return resolved;
    const parsed = parseModelSelectionValue(trimmed);
    const match = options.find(
      (option) => parseModelSelectionValue(option.value).model === parsed.model,
    );
    if (match) return match.value;
  }
  const preferred =
    options.find((option) => option.favorite?.listed) ??
    options.find((option) => Boolean(option.marker)) ??
    options.find((option) => option.suitable !== false) ??
    options[0];
  return preferred?.value ?? '';
}

// Credentials alone do not make a disabled Connection operational.
export function isOperational(settings) {
  return getUsableProviderItems(settings).length > 0;
}

// External enrollment sets usable before the native login succeeds.
export function isSetupConnectionReady(connection) {
  return (
    connection?.usable === true &&
    (!isExternalConnection(connection) ||
      connection.external_auth?.connected === true)
  );
}

export function readySetupProviders(settings) {
  return getProviderItems(settings).filter((provider) =>
    provider.connections?.some(isSetupConnectionReady),
  );
}

export function setupConnectionChoices(provider) {
  const addable = getAddableConnections(provider);
  return (provider?.connections ?? []).filter(
    (connection) =>
      addable.includes(connection) ||
      (isExternalConnection(connection) &&
        connection.usable === true &&
        !isSetupConnectionReady(connection)),
  );
}

export function agentNeedsModel(agent) {
  const model = typeof agent?.model === 'string' ? agent.model.trim() : '';
  return model.length === 0;
}

export function connectedProviderId(settings, preferredId = '') {
  const usable = readySetupProviders(settings);
  return (
    usable.find((provider) => provider.id === preferredId)?.id ??
    usable[0]?.id ??
    ''
  );
}

// Choose the Provider first. Skip the method chooser only if there is no choice.
export function providerModalScope(provider) {
  const addable = setupConnectionChoices(provider);
  if (!provider || addable.length === 0) return null;
  return {
    scopedProvider: provider,
    scopedConnection: addable.length === 1 ? addable[0] : null,
    providers: [],
  };
}

export function onboardingProviders(settings, search = '') {
  const query = search.trim().toLocaleLowerCase();
  return getProviderItems(settings)
    .map((provider) => {
      const connections = (provider.connections ?? []).filter(
        (connection) =>
          supportsProviderSetup(connection) || connection.usable === true,
      );
      return {
        provider,
        connected: connections.some(isSetupConnectionReady),
        scope: provider.custom ? null : providerModalScope(provider),
        methodTypes: [
          ...new Set(connections.map((connection) => connection.type)),
        ],
        searchText: [
          provider.id,
          provider.name,
          ...connections.map((connection) => connection.label),
        ]
          .join(' ')
          .toLocaleLowerCase(),
      };
    })
    .filter(
      (item) =>
        (item.connected ||
          (!item.provider.custom && item.methodTypes.length > 0)) &&
        item.searchText.includes(query),
    )
    .sort((a, b) =>
      (a.provider.name ?? a.provider.id).localeCompare(
        b.provider.name ?? b.provider.id,
      ),
    );
}
