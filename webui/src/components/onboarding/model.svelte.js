import { onDestroy } from 'svelte';
import {
  getAgent,
  listConnections,
  listModels,
  refreshModelDatabase as refreshModels,
  updateAgent,
} from '$lib/api.js';
import { t } from '$lib/i18n.js';
import {
  AGENT_FORM_MODE_EDIT,
  createAgentFormValues,
  normalizeAgentForm,
} from '$lib/agentForm.js';
import {
  buildModelSelectOptions,
  createModelCatalogLoader,
  filterModelSelectOptions,
  parseModelSelectionValue,
  selectModelValue,
} from '$lib/modelSelection.js';
import {
  connectedProviderId,
  isSetupConnectionReady,
  pickDefaultOnboardingModel,
  readySetupProviders,
} from '$lib/onboarding.js';

// A Model choice belongs to the selected Agent incarnation and must
// remain available in both Settings and the picker's Connection catalog.
export function createOnboardingModel(context) {
  let disposed = false;
  let modelRequest = 0;
  let preferredProviderId = $state('');
  let models = $state.raw([]);
  let connections = $state.raw([]);
  let loadingModels = $state(false);
  let refreshingModels = $state(false);
  let modelsError = $state('');
  // Null follows the Agent and catalog. An empty string is an explicit clear.
  let chosenModel = $state(null);
  // Wait for the initial Agent read before suggesting a Provider and Model.
  let savedAgentModel = $state(null);
  let agentCreatedAt;
  let showAllModels = $state(false);
  let onlyFree = $state(false);
  let assigning = $state(false);
  let assignError = $state('');
  const catalog = createModelCatalogLoader({
    listModels,
    listConnections,
    applyCatalogs(next) {
      if (disposed) return;
      models = next.models;
      connections = next.connections;
      // A pending list may reach the form only when the picker closes.
      if (!loadingModels) reconcileModelChoice();
    },
  });

  let usableProviders = $derived(readySetupProviders(context.settings));
  let connectedProvider = $derived(
    connectedProviderId(
      context.settings,
      preferredProviderId ||
        parseModelSelectionValue(savedAgentModel).model.split('/')[0],
    ),
  );
  let activeProvider = $derived(
    usableProviders.find((provider) => provider.id === connectedProvider),
  );
  let providerModels = $derived(
    savedAgentModel === null
      ? []
      : models.filter((model) => model.provider_id === connectedProvider),
  );
  // Keep the pin when a Model offers just that Account. Setup still
  // requires a usable Connection, even for an existing Agent.
  let preferredRoute = $derived(chosenModel || savedAgentModel);
  let allModelOptions = $derived(
    buildModelSelectOptions({
      models: providerModels,
      selectedModelValue: parseModelSelectionValue(preferredRoute)
        .connectionLocalId
        ? preferredRoute
        : '',
      connections: connections.filter(
        (connection) =>
          connection.provider_id === connectedProvider &&
          isSetupConnectionReady(connection) &&
          activeProvider?.connections.some(
            (item) => item.id === connection.id && isSetupConnectionReady(item),
          ),
      ),
    })
      .filter((option) => option.value && !option.isUnavailable)
      .map((option) => {
        const model = providerModels.find(
          (item) => item.id === parseModelSelectionValue(option.value).model,
        );
        return {
          ...option,
          label: model?.name
            ? option.label.replace(model.id, model.name)
            : option.label,
          labelLead: model?.name ? '' : option.labelLead,
          secondaryLabel: [model?.model_id, option.secondaryLabel]
            .filter(Boolean)
            .join(' · '),
          searchText: `${model?.name ?? ''} ${option.label} ${option.secondaryLabel ?? ''}`,
        };
      }),
  );
  let filterFreeModels = $derived(
    connectedProvider === 'openrouter' && onlyFree,
  );
  let modelOptions = $derived(
    filterFreeModels
      ? allModelOptions.filter((option) =>
          parseModelSelectionValue(option.value).model.endsWith(':free'),
        )
      : allModelOptions,
  );
  // Settings, the Agent and the catalog may arrive in any order.
  // Only suggest a default that the picker currently offers.
  let selectedModelValue = $derived(
    chosenModel ??
      pickDefaultOnboardingModel(
        filterModelSelectOptions(modelOptions, {
          showAll: showAllModels,
          selectedModelValue: preferredRoute,
        }),
        { currentModel: savedAgentModel },
      ),
  );
  let selectedOption = $derived(
    allModelOptions.find((option) => option.value === selectedModelValue),
  );
  // Skip and Optional setup stay available even when a refresh failed.
  // Never save the previous catalog's selection while a read is unresolved.
  let canSaveModel = $derived(
    Boolean(selectedOption) &&
      !loadingModels &&
      !refreshingModels &&
      !modelsError &&
      context.settingsReady,
  );

  onDestroy(() => {
    disposed = true;
    catalog.invalidate();
  });

  function resetChoice() {
    chosenModel = null;
    onlyFree = false;
    showAllModels = false;
    assignError = '';
  }

  function resetTarget() {
    modelRequest += 1;
    catalog.invalidate();
    loadingModels = false;
    modelsError = '';
    models = [];
    connections = [];
    preferredProviderId = '';
    savedAgentModel = null;
    agentCreatedAt = undefined;
    resetChoice();
  }

  function selectModelProvider(providerId) {
    if (providerId !== connectedProvider) {
      resetChoice();
    }
    preferredProviderId = providerId;
  }

  async function loadModels() {
    const request = ++modelRequest;
    const isCurrent = () => !disposed && request === modelRequest;
    loadingModels = true;
    modelsError = '';
    try {
      const agentId = context.agentId;
      const [result, agent] = await Promise.all([
        catalog.load(),
        getAgent(agentId),
      ]);
      if (!result || !isCurrent()) return;
      adoptAgent(agent);
      reconcileModelChoice();
    } catch (error) {
      if (isCurrent())
        modelsError = `${t('onboarding.model.loadError')} ${error.message}`;
    } finally {
      if (isCurrent()) loadingModels = false;
    }
  }

  function adoptAgent(agent) {
    if (agentCreatedAt && agentCreatedAt !== agent.created_at) {
      // The same id can now refer to a different Agent.
      preferredProviderId = '';
      chosenModel = '';
      onlyFree = false;
      showAllModels = false;
      assignError = t('onboarding.model.reviewSelection');
    }
    agentCreatedAt = agent.created_at;
    savedAgentModel = agent.model?.trim() ?? '';
  }

  function reconcileModelChoice() {
    if (
      chosenModel &&
      !allModelOptions.some((option) => option.value === chosenModel)
    ) {
      // An explicit choice can disappear in a refresh held until the menu
      // closes. Require another choice before saving a different Model.
      chosenModel = '';
      assignError = t('onboarding.model.reviewSelection');
    }
  }

  async function refreshModelDatabase() {
    if (refreshingModels || disposed) return;
    refreshingModels = true;
    try {
      await refreshModels();
    } catch {
      // The bundled catalog is still useful when remote discovery fails.
    }
    if (!disposed) {
      await loadModels();
      refreshingModels = false;
    }
  }

  async function saveModel() {
    const model = selectedModelValue;
    const agentId = context.agentId;
    assigning = true;
    assignError = '';
    try {
      const current = await getAgent(agentId);
      if (disposed) return false;
      if (!canSaveModel || model !== selectedModelValue) {
        assignError = t('onboarding.model.reviewSelection');
        return false;
      }
      const currentModel = current.model?.trim() ?? '';
      if (
        (agentCreatedAt && current.created_at !== agentCreatedAt) ||
        (currentModel !== savedAgentModel && currentModel !== model)
      ) {
        adoptAgent(current);
        assignError = t('onboarding.model.reviewSelection');
        return false;
      }
      const baseline = createAgentFormValues(current);
      // An untouched suggestion must not pin an inherited Model or its route.
      const unchanged =
        chosenModel === null &&
        (currentModel === parseModelSelectionValue(model).model ||
          selectModelValue(currentModel, allModelOptions) === model);
      const result = normalizeAgentForm(
        unchanged ? baseline : { ...baseline, model },
        { mode: AGENT_FORM_MODE_EDIT, initialValues: baseline },
      );
      if (!result.isValid) {
        assignError = t('onboarding.model.assignError');
        return false;
      }
      await updateAgent({
        ...result.payload,
        ...(current.created_at && { expected_incarnation: current.created_at }),
      });
      return !disposed;
    } catch (error) {
      if (!disposed)
        assignError = `${t('onboarding.model.assignError')} ${error.message}`;
      return false;
    } finally {
      if (!disposed) assigning = false;
    }
  }

  function toggleFree() {
    if (
      !onlyFree &&
      !parseModelSelectionValue(selectedModelValue).model.endsWith(':free')
    ) {
      chosenModel = '';
    } else if (onlyFree && !selectedModelValue) {
      chosenModel = null;
    }
    onlyFree = !onlyFree;
  }

  return {
    get usableProviders() {
      return usableProviders;
    },
    get connectedProvider() {
      return connectedProvider;
    },
    get activeProvider() {
      return activeProvider;
    },
    get loading() {
      return loadingModels || refreshingModels;
    },
    get loadError() {
      return modelsError;
    },
    get empty() {
      return !allModelOptions.length;
    },
    get options() {
      return modelOptions;
    },
    get value() {
      return selectedModelValue;
    },
    get selectedOption() {
      return selectedOption;
    },
    get showAll() {
      return showAllModels;
    },
    set showAll(value) {
      showAllModels = value;
    },
    get onlyFree() {
      return onlyFree;
    },
    get filterFree() {
      return filterFreeModels;
    },
    get canSave() {
      return canSaveModel;
    },
    get assigning() {
      return assigning;
    },
    get assignError() {
      return assignError;
    },
    resetTarget,
    invalidate: catalog.invalidate,
    load: loadModels,
    refresh: refreshModelDatabase,
    trackPickerOpen: catalog.trackPickerOpen,
    selectProvider: selectModelProvider,
    toggleFree,
    choose(value) {
      preferredProviderId = connectedProvider;
      chosenModel = value;
      assignError = '';
    },
    save: saveModel,
  };
}
