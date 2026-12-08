<script>
  // One wake phrase of the catalog: whether it is listened for and, while
  // active, its sensitivity and what a detection does. Closed, the card is
  // its name and switch, plus what needs attention (a problem, an overlap, a
  // missing download); its settings open under the disclosure button. The
  // Voice panel owns the draft and the saving; this card only renders and
  // reports edits.
  import { t } from '$lib/i18n.js';
  import Toggle from '../ui/Toggle.svelte';
  import Badge from '../ui/Badge.svelte';
  import Button from '../ui/Button.svelte';
  import Dropdown from '../Dropdown.svelte';
  import SessionPicker from '../sessions/SessionPicker.svelte';
  import { errorMessage } from './voiceLabels.js';
  import {
    ACTION_CHOICE_COMMAND,
    ACTION_CHOICE_LIVE_START,
    ACTION_CHOICE_LIVE_TOGGLE,
    voiceActionChoice,
    voiceActionForChoice,
  } from '$lib/wakewordSettings.js';
  import {
    defaultChoiceValue,
    defaultOptionLabel,
    markDefaultOption,
  } from '$lib/defaultChoice.js';

  const noop = () => {};

  let {
    // Catalog descriptor: {id, label, source, removable}.
    model,
    active = false,
    // Draft sensitivity; null until the Desktop reports one.
    sensitivity = null,
    // `{min_sensitivity, max_sensitivity}` from the status; null values
    // disable the slider.
    limits = null,
    // Draft action of this phrase.
    action = null,
    agentOptions = [],
    projects = [],
    // What a phrase without an Agent or Session behavior of its own uses: the
    // server's default Agent (null when none is set) and the default Session
    // behavior with its fixed Session. Their options show as "(default)".
    defaultAgentId = null,
    defaultSessionBehavior = 'active',
    defaultSessionId = null,
    // The Desktop can send commands to a fixed Session.
    fixedSessionSupported = false,
    // Problem code the Desktop reports for this phrase.
    problem = null,
    // Labels of active phrases that can fire on the same words but do
    // something else.
    conflicts = [],
    toggleDisabled = false,
    sensitivityDisabled = false,
    routingDisabled = false,
    // Calibration: `null` hides the button (the phrase is not calibratable
    // now), otherwise whether it is disabled.
    calibrateDisabled = null,
    calibrateDisabledReason = null,
    removeDisabled = false,
    onToggle = noop,
    onSensitivityInput = noop,
    onSensitivityCommit = noop,
    onActionChange = noop,
    onCalibrate = noop,
    onRemove = noop,
    onDownload = noop,
    downloading = false,
    // Snippet rendering the running calibration of this phrase.
    calibration = null,
  } = $props();

  const uid = $props.id();
  let open = $state(false);
  let tuningOpen = $state(false);
  // A running calibration shows itself.
  $effect(() => {
    if (calibration) {
      open = true;
      tuningOpen = true;
    }
  });

  // The header's text toggles the settings too; its controls keep their own
  // clicks.
  function handleHeaderClick(event) {
    if (
      event.target.closest('button, a, input, select, textarea') ||
      window.getSelection()?.toString()
    )
      return;
    open = !open;
  }

  const ACTION_OPTIONS = [
    {
      value: ACTION_CHOICE_COMMAND,
      label: t('settings.voice.actionCommand'),
    },
    {
      value: ACTION_CHOICE_LIVE_TOGGLE,
      label: t('settings.voice.actionLiveToggle'),
    },
    {
      value: ACTION_CHOICE_LIVE_START,
      label: t('settings.voice.actionLiveStart'),
    },
  ];
  const SESSION_OPTIONS = [
    {
      value: 'active',
      label: t('settings.voice.sessionBehaviorActive'),
    },
    {
      value: 'new',
      label: t('settings.voice.sessionBehaviorNew'),
    },
  ];
  const FIXED_SESSION_OPTION = {
    value: 'fixed',
    label: t('sessionPicker.choice'),
  };
  // "Fixed Session" chosen while no Session is picked yet: nothing is saved
  // until one is.
  let fixedPending = $state(false);

  let sliderId = $derived(`voice-sensitivity-${model.id}`);
  let minSensitivity = $derived(limits?.min_sensitivity ?? null);
  let maxSensitivity = $derived(limits?.max_sensitivity ?? null);
  let sliderAvailable = $derived(
    minSensitivity !== null && maxSensitivity !== null && sensitivity !== null,
  );
  let sliderValue = $derived(
    sliderAvailable
      ? Math.min(maxSensitivity, Math.max(minSensitivity, sensitivity))
      : 0.5,
  );
  let actionChoice = $derived(voiceActionChoice(action));
  let command = $derived(actionChoice === ACTION_CHOICE_COMMAND);
  let sessionChoices = $derived(
    markDefaultOption(
      fixedSessionSupported
        ? [...SESSION_OPTIONS, FIXED_SESSION_OPTION]
        : SESSION_OPTIONS,
      { defaultValue: defaultSessionBehavior },
    ),
  );
  let ownSessionBehavior = $derived(action?.session_behavior ?? null);
  let pending = $derived(fixedPending && ownSessionBehavior !== 'fixed');
  let sessionValue = $derived(
    pending
      ? 'fixed'
      : defaultChoiceValue(ownSessionBehavior, {
          defaultValue: defaultSessionBehavior,
        }),
  );
  // The fixed Session this phrase sends to: its own, else the default's.
  let fixedSession = $derived.by(() => {
    if (pending) return { show: true, id: null };
    if (ownSessionBehavior === 'fixed')
      return { show: true, id: action.session_id };
    if (!ownSessionBehavior && defaultSessionBehavior === 'fixed')
      return { show: true, id: defaultSessionId };
    return { show: false, id: null };
  });
  let sessionAgentId = $derived(action?.agent_id || defaultAgentId || '');
  let agentChoices = $derived([
    ...markDefaultOption(agentOptions, {
      defaultValue: defaultAgentId,
      // The default Agent is unset or no longer on this server.
      fallbackLabel: defaultOptionLabel(
        defaultAgentId || t('settings.voice.noDefaultAgent'),
      ),
    }),
    ...(action?.agent_id &&
    action.agent_id !== defaultAgentId &&
    !agentOptions.some((option) => option.value === action.agent_id)
      ? [
          {
            value: action.agent_id,
            label: action.agent_id,
            secondaryLabel: t('settings.voice.agentUnavailable'),
            disabled: true,
          },
        ]
      : []),
  ]);
  let agentValue = $derived(
    defaultChoiceValue(action?.agent_id, { defaultValue: defaultAgentId }),
  );

  function changeChoice(choice) {
    onActionChange(voiceActionForChoice(choice, action));
  }

  function changeAgent(agentId) {
    onActionChange({ ...action, type: 'command', agent_id: agentId || null });
  }

  function changeSession(behavior) {
    if (behavior === 'fixed') {
      fixedPending = ownSessionBehavior !== 'fixed';
      return;
    }
    fixedPending = false;
    onActionChange({
      ...action,
      type: 'command',
      session_behavior: behavior || null,
      session_id: null,
    });
  }

  function pickSession(sessionId) {
    fixedPending = false;
    // Picking the default's own Session follows the default again.
    const followsDefault =
      defaultSessionBehavior === 'fixed' && sessionId === defaultSessionId;
    onActionChange({
      ...action,
      type: 'command',
      session_behavior: followsDefault ? null : 'fixed',
      session_id: followsDefault ? null : sessionId,
    });
  }

  function handleSensitivityInput(event) {
    const value = Number.parseFloat(event.currentTarget.value);
    if (Number.isFinite(value)) onSensitivityInput(value);
  }
</script>

<div
  class="voice-model-card"
  class:voice-model-card--active={active}
  class:voice-model-card--calibrating={Boolean(active && calibration)}
  data-model-id={model.id}
>
  <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions (pointer shortcut for the header; the details button is the keyboard control) -->
  <div
    class="voice-model-card__header s-entity__head--toggle"
    onclick={handleHeaderClick}
  >
    <div class="voice-model-card__identity">
      <span class="voice-model-card__name">{model.label}</span>
      <!-- Built-in phrases are the norm; only an imported one is marked. -->
      {#if model.source === 'imported'}
        <Badge variant="neutral">{t('settings.voice.modelImported')}</Badge>
      {/if}
      {#if active && problem}
        <Badge variant="warn" class="voice-model-card__problem-badge">
          {t('settings.voice.phraseNotReady')}
        </Badge>
      {/if}
    </div>
    <div class="voice-model-card__end">
      <Toggle
        size="sm"
        checked={active}
        onChange={onToggle}
        disabled={toggleDisabled}
        ariaLabel={t('settings.voice.modelToggleAria', {
          name: model.label,
        })}
      />
      <Button
        variant="tertiary"
        icon
        class="s-disclosure-btn"
        aria-controls={`${uid}-settings`}
        aria-expanded={open}
        ariaLabel={t('settings.voice.phraseSettingsAria', {
          name: model.label,
        })}
        onClick={() => (open = !open)}
      >
        <span
          class="disclosure-chevron"
          class:disclosure-chevron--open={open}
          aria-hidden="true"
        ></span>
      </Button>
    </div>
  </div>

  {#if active}
    {#if problem}
      <p class="voice-model-card__notice" role="status">
        {errorMessage(problem)}
      </p>
    {/if}
    {#if conflicts.length > 0}
      <p
        class="voice-model-card__notice voice-model-card__notice--warn"
        role="note"
      >
        {t('settings.voice.overlapWarning', {
          name: model.label,
          others: conflicts.map((label) => `“${label}”`).join(', '),
        })}
      </p>
    {/if}
  {/if}
  {#if model.installed === false}
    <div class="voice-model-card__actions">
      <span class="voice-model-card__help"
        >{t('settings.voice.downloadNeeded')}</span
      >
      <Button
        variant="secondary"
        disabled={removeDisabled}
        loading={downloading}
        onClick={onDownload}>{t('settings.voice.downloadWakeword')}</Button
      >
    </div>
  {/if}

  <div id={`${uid}-settings`} class="voice-model-card__settings" hidden={!open}>
    {#if active}
      <div class="voice-model-card__tuning">
        <div class="voice-model-card__action">
          <span aria-hidden="true">
            {t('settings.voice.modelAction')}
          </span>
          <Dropdown
            value={actionChoice}
            options={ACTION_OPTIONS}
            ariaLabel={t('settings.voice.modelActionAria', {
              name: model.label,
            })}
            onValueChange={changeChoice}
            disabled={routingDisabled}
          />
        </div>
        {#if command}
          <div class="voice-model-card__action">
            <span aria-hidden="true">
              {t('settings.voice.phraseAgent')}
            </span>
            <Dropdown
              value={agentValue}
              options={agentChoices}
              ariaLabel={t('settings.voice.phraseAgentAria', {
                name: model.label,
              })}
              onValueChange={changeAgent}
              disabled={routingDisabled}
            />
          </div>
          <div class="voice-model-card__action">
            <span aria-hidden="true">
              {t('settings.voice.phraseSession')}
            </span>
            <Dropdown
              value={sessionValue}
              options={sessionChoices}
              ariaLabel={t('settings.voice.phraseSessionAria', {
                name: model.label,
              })}
              onValueChange={changeSession}
              disabled={routingDisabled}
            />
          </div>
          {#if open && fixedSession.show}
            <div class="voice-model-card__action">
              <span aria-hidden="true">{t('sessionPicker.label')}</span>
              <SessionPicker
                {projects}
                id={`${uid}-fixed-session`}
                agentId={sessionAgentId}
                value={fixedSession.id}
                disabled={routingDisabled}
                ariaLabel={t('settings.voice.phraseFixedSessionAria', {
                  name: model.label,
                })}
                onValueChange={pickSession}
              />
            </div>
          {/if}
        {/if}
      </div>

      <details bind:open={tuningOpen} class="voice-model-card__details">
        <summary>{t('settings.voice.detectionSettings')}</summary>
        <div class="voice-model-card__sensitivity">
          <label for={sliderId}>
            {t('settings.voice.sensitivity')}
          </label>
          <span
            >{sliderAvailable ? `${Math.round(sliderValue * 100)}%` : '–'}</span
          >
        </div>
        <input
          id={sliderId}
          type="range"
          min={minSensitivity ?? 0}
          max={maxSensitivity ?? 1}
          step="0.01"
          value={sliderValue}
          oninput={handleSensitivityInput}
          onchange={onSensitivityCommit}
          disabled={sensitivityDisabled || !sliderAvailable}
        />
        <p class="voice-model-card__help">
          {t('settings.voice.sensitivityHelp')}
        </p>

        {#if calibration}
          {@render calibration()}
        {:else if calibrateDisabled !== null}
          <div class="voice-model-card__actions">
            <span class="voice-model-card__help">
              {t('settings.voice.calibrationOptional')}
            </span>
            <Button
              variant="tertiary"
              disabled={calibrateDisabled}
              disabledReason={calibrateDisabledReason}
              ariaLabel={t('settings.voice.calibrateAria', {
                name: model.label,
              })}
              onClick={onCalibrate}
            >
              {t('settings.voice.calibrate')}
            </Button>
          </div>
        {/if}
      </details>
    {/if}
    <div class="voice-model-card__actions">
      <Button
        variant="tertiary"
        disabled={removeDisabled}
        onClick={onRemove}
        ariaLabel={t('settings.voice.removeSelectionAria', {
          name: model.label,
        })}
      >
        {t('settings.voice.removeSelection')}
      </Button>
    </div>
  </div>
</div>
