<script>
  import Dropdown from '../Dropdown.svelte';
  import TextField from '../ui/TextField.svelte';
  import TextArea from '../ui/TextArea.svelte';
  import { t } from '$lib/i18n.js';
  import { isPlainObject } from '$lib/values.js';
  import Toggle from '../ui/Toggle.svelte';
  import ChannelPlatformSettings from './ChannelPlatformSettings.svelte';

  let {
    schema = {},
    value = {},
    present = true,
    disabled: locked = false,
    onChange,
  } = $props();
  const uid = $props.id();
  const properties = $derived(Object.entries(schema.properties ?? {}));
  // Spreading an unfinished JSON string into a field edit would replace
  // the settings with one property per character. Keep the JSON editable.
  const disabled = $derived(locked || !isPlainObject(value));
  // Keep the spelling of a focused number or JSON draft, even when the
  // parsed value is already valid. A null key is the whole object.
  let draft = $state(null);

  function jsonValue(key, text) {
    draft = { key, text };
    try {
      const parsed = JSON.parse(text);
      return key === null && !isPlainObject(parsed) ? text : parsed;
    } catch {
      return text;
    }
  }

  function jsonText(key, current, fallback) {
    if (draft?.key === key) return draft.text;
    return typeof current === 'string'
      ? current
      : JSON.stringify(current ?? fallback, null, 2);
  }

  function setField(key, next) {
    const updated = { ...value };
    if (next === undefined) delete updated[key];
    else updated[key] = next;
    onChange(updated);
  }

  function setNumber(key, text) {
    draft = { key, text };
    const number = Number(text.replace(',', '.'));
    setField(
      key,
      !text.trim() ? undefined : Number.isFinite(number) ? number : text,
    );
  }
</script>

{#each properties as [key, field] (key)}
  {@const label = field.title || key}
  {@const required = present && (schema.required?.includes(key) ?? false)}
  {#if field.type === 'object'}
    <fieldset {disabled}>
      <legend>{label}</legend>
      <ChannelPlatformSettings
        schema={field}
        present={required || Object.hasOwn(value, key)}
        value={value[key] ?? {}}
        {disabled}
        onChange={(next) => setField(key, next)}
      />
    </fieldset>
  {:else}
    <div class="s-row">
      <div class="s-row-info">
        <label class="s-row-label" for={`${uid}-${key}`}>{label}</label>
        {#if field.description}
          <div class="s-row-desc">{field.description}</div>
        {/if}
      </div>
      <div class="s-row-control">
        {#if Array.isArray(field.enum)}
          <Dropdown
            id={`${uid}-${key}`}
            value={JSON.stringify(value[key]) ?? ''}
            options={field.enum.map((item) => ({
              value: JSON.stringify(item),
              label: String(item),
            }))}
            ariaLabel={label}
            {disabled}
            onValueChange={(next) => setField(key, JSON.parse(next))}
          />
        {:else if field.type === 'array' || !['string', 'number', 'integer', 'boolean'].includes(field.type)}
          <TextArea
            id={`${uid}-${key}`}
            value={jsonText(
              key,
              value[key],
              field.type === 'array' ? [] : null,
            )}
            ariaLabel={label}
            code
            rows={3}
            {disabled}
            onInput={(next) => setField(key, jsonValue(key, next))}
            onblur={() => (draft = null)}
          />
        {:else if field.type === 'boolean'}
          <Toggle
            id={`${uid}-${key}`}
            checked={value[key] === true}
            ariaLabel={label}
            {disabled}
            onChange={(next) => setField(key, next)}
          />
        {:else if field.type === 'number' || field.type === 'integer'}
          <TextField
            id={`${uid}-${key}`}
            value={draft?.key === key ? draft.text : String(value[key] ?? '')}
            inputmode="decimal"
            ariaLabel={label}
            {required}
            {disabled}
            onInput={(next) => setNumber(key, next)}
            onblur={() => (draft = null)}
          />
        {:else}
          <TextField
            id={`${uid}-${key}`}
            value={Array.isArray(value[key])
              ? value[key].join(', ')
              : String(value[key] ?? '')}
            ariaLabel={label}
            {required}
            {disabled}
            onInput={(next) => setField(key, next)}
          />
        {/if}
      </div>
    </div>
  {/if}
{/each}

{#if schema.type === 'object' && (properties.length > 0 || schema.additionalProperties !== false)}
  <details>
    <summary>{t('settings.title')} (JSON)</summary>
    <TextArea
      value={jsonText(null, value, {})}
      ariaLabel={`${t('settings.title')} (JSON)`}
      code
      rows={5}
      disabled={locked}
      onInput={(next) => onChange(jsonValue(null, next))}
      onblur={() => (draft = null)}
    />
  </details>
{/if}
