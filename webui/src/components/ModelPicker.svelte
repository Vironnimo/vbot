<script>
  import { t } from '$lib/i18n.js';
  import {
    buildModelSelectOptions,
    filterModelSelectOptions,
    modelFilterFooterLabel,
    modelIdParts,
    parseModelSelectionValue,
    selectModelValue,
  } from '$lib/modelSelection.js';
  import SearchableDropdown from './SearchableDropdown.svelte';

  let {
    catalog,
    models: suppliedModels,
    connections: suppliedConnections,
    modelOnly: automatic,
    value = '',
    emptyOptionLabel,
    inheritedValue = '',
    // A Task Model or a setup flow can supply already scoped options.
    options,
    showAll = $bindable(false),
    showModelName = false,
    selectionKnown = true,
    triggerTooltip = '',
    onOpenChange,
    ...dropdown
  } = $props();

  let picker = $state(null);
  let models = $derived(suppliedModels ?? catalog?.models ?? []);
  let connections = $derived(suppliedConnections ?? catalog?.connections ?? []);
  let modelOnly = $derived(automatic ?? catalog?.modelOnly ?? false);
  export function open(params) {
    return picker?.open(params);
  }

  let allOptions = $derived.by(() => {
    if (options) return options;
    if (catalog === null || catalog?.ready === false) {
      // While the catalog is loading, keep the selection without declaring
      // it unavailable or inferring anything about the route.
      const { model } = parseModelSelectionValue(value);
      const known =
        emptyOptionLabel == null
          ? []
          : [{ value: '', label: emptyOptionLabel }];
      if (model)
        known.push({
          value,
          label: model,
          labelLead: modelIdParts(model).lead,
        });
      return known;
    }
    const [empty, ...choices] = buildModelSelectOptions({
      models,
      connections,
      modelOnly,
      selectedModelValue: value,
      inheritedValue,
      emptyLabel: emptyOptionLabel,
    });
    return emptyOptionLabel == null ? choices : [empty, ...choices];
  });
  let selected = $derived(
    options ? value : selectModelValue(value, allOptions),
  );
  let visible = $derived(
    filterModelSelectOptions(allOptions, {
      showAll,
      selectedModelValue: selected,
    }),
  );
  let footer = $derived(
    modelFilterFooterLabel({
      showAll,
      hiddenCount: allOptions.length - visible.length,
    }),
  );

  // Compact triggers use the Model name. Keep the searchable Provider path
  // and exact Connection / Account selection on the list itself.
  let rows = $derived.by(() => {
    if (!showModelName) return visible;
    const names = new Map(models.map((model) => [model.id, model.name]));
    return visible.map((option) => {
      const { model } = parseModelSelectionValue(option.value);
      return {
        ...option,
        triggerLabel: names.get(model) || model,
        disabled: option.isUnavailable,
      };
    });
  });
  let hint = $derived.by(() => {
    const choice =
      selectionKnown && visible.find((row) => row.value === selected);
    if (!choice?.retentionHint) return triggerTooltip;
    if (!triggerTooltip) return choice.tooltip;
    const base =
      typeof triggerTooltip === 'string'
        ? { text: triggerTooltip }
        : triggerTooltip;
    return {
      ...base,
      rows: [...(base.rows ?? []), { value: choice.retentionHint }],
    };
  });
</script>

<SearchableDropdown
  bind:this={picker}
  searchPlaceholder={t('agents.form.modelSearchPlaceholder')}
  emptyLabel={t('agents.form.modelSearchEmpty')}
  {...dropdown}
  value={selected}
  options={rows}
  triggerTooltip={hint}
  footerActionLabel={footer}
  onFooterAction={() => (showAll = !showAll)}
  onOpenChange={(open) => {
    catalog?.trackPickerOpen?.(open);
    onOpenChange?.(open);
  }}
/>
