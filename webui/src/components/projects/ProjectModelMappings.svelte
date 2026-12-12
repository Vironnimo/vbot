<script>
  // Maps the Model names repository Agent files ask for to configured vBot
  // Models; an unmapped name uses the Project default.
  import { t } from '$lib/i18n.js';
  import {
    buildModelSelectOptions,
    selectModelValue,
  } from '$lib/modelSelection.js';
  import { defaultOptionLabel } from '$lib/defaultChoice.js';
  import Button from '../ui/Button.svelte';
  import TextField from '../ui/TextField.svelte';
  import SearchableDropdown from '../SearchableDropdown.svelte';

  let { projectsState, projectsController } = $props();
  let wish = $state('');
  let target = $state('');

  let modelOptions = $derived(
    buildModelSelectOptions({
      models: projectsState.availableModels,
      connections: projectsState.availableConnections,
      selectedModelValue: '',
      // An unmapped name uses the Project default Model, shown by name once set.
      emptyLabel: projectsState.editForm.default_model
        ? defaultOptionLabel(projectsState.editForm.default_model)
        : t('projects.sources.modelUnmapped'),
    }),
  );
  let mappings = $derived(
    Object.entries(projectsState.editForm.model_mappings),
  );
  function mapModel(name, value) {
    const next = { ...projectsState.editForm.model_mappings };
    if (value) next[name] = value;
    else delete next[name];
    projectsController.updateEditField('model_mappings', next);
  }
</script>

<div class="s-group">
  <details class="s-disclosure projects-model-mappings">
    <summary>
      {t('projects.sources.modelMappings')}
      <span class="s-disclosure__meta">
        {mappings.length === 0
          ? t('projects.sources.modelMappingsNone')
          : mappings.length === 1
            ? t('projects.sources.modelMappingsOne')
            : t('projects.sources.modelMappingsMany', {
                count: mappings.length,
              })}
      </span>
    </summary>
    <div class="s-group__rows">
      <p class="s-group__note projects-model-mappings__note">
        {t('projects.sources.modelHelp')}
      </p>
      {#each mappings as [name, value] (name)}
        <div class="s-row">
          <div class="s-row-info">
            <span class="s-row-label">{name}</span>
          </div>
          <div class="s-row-control projects-model-mappings__control">
            <SearchableDropdown
              value={selectModelValue(value, modelOptions)}
              options={modelOptions}
              ariaLabel={name}
              onValueChange={(next) => mapModel(name, next)}
            />
            <Button variant="tertiary" onClick={() => mapModel(name, '')}
              >{t('common.remove')}</Button
            >
          </div>
        </div>
      {/each}
      <div class="s-row">
        <div class="s-row-info">
          <TextField
            value={wish}
            aria-label={t('projects.sources.modelWish')}
            placeholder={t('projects.sources.modelWish')}
            onInput={(value) => (wish = value)}
          />
        </div>
        <div class="s-row-control projects-model-mappings__control">
          <SearchableDropdown
            value={selectModelValue(target, modelOptions)}
            options={modelOptions.filter((option) => option.value)}
            ariaLabel={t('projects.sources.modelTarget')}
            onValueChange={(value) => (target = value)}
          />
          <Button
            disabled={!wish.trim() || !target}
            onClick={() => {
              mapModel(wish.trim(), target);
              wish = '';
              target = '';
            }}>{t('projects.sources.addMapping')}</Button
          >
        </div>
      </div>
    </div>
  </details>
</div>
