<script>
  import { describeClaudeCodeLogin } from '$lib/claudeCodeLogin.js';
  import { contextCompactionState, isRunActive } from '$lib/chatState.js';
  import { sessionGenerationKey } from '$lib/chatState/sessionState.js';
  import { parseAgentAddress } from '$lib/agentAddress.js';
  import { t } from '$lib/i18n.js';
  import ContextUsageRing from '../ContextUsageRing.svelte';
  import Banner from '../../ui/Banner.svelte';
  import Button from '../../ui/Button.svelte';
  import QueuedMessages from '../../QueuedMessages.svelte';
  import { steering } from '$lib/chatState/pendingMessages.js';
  import ChatComposer from '../../ChatComposer.svelte';
  import ComposerGoal from '../ComposerGoal.svelte';
  import ComposerPlan from '../ComposerPlan.svelte';
  import ComposerSessionSettings from '../ComposerSessionSettings.svelte';
  import SecretGiveForm from '../SecretGiveForm.svelte';
  import SecretRequests from '../SecretRequests.svelte';
  import TelegramSetupRequest from '../TelegramSetupRequest.svelte';
  import ChatPendingApprovals from '../ChatPendingApprovals.svelte';
  import { sessionApprovalRequests } from '$lib/permissionApprovals.js';
  import { keepClearOfToasts } from '$lib/toastClearance.js';
  import { agentNeedsModel } from '$lib/onboarding.js';

  let {
    active,
    interactive,
    boundSession,
    readOnly,
    composerAvailable,
    chatState,
    input,
    activity,
    actions,
    target,
    navigation,
    layout,
    sessionSettings,
    contributionContext,
    agentSecretsRefreshToken,
    channelsRefreshToken,
    projects,
    projectsLoaded,
    subscribeAgentRenames,
    getUIContext,
    hasConnectedProvider,
    onConnectProvider,
    onPickModel,
    approvalRequests,
  } = $props();
  const session = $derived(target.activeSessionState);
  const composerEnabledHere = $derived(
    composerAvailable && !input.liveCallSession,
  );
  // The draft footer's Agent picker: the draft moves to the chosen Agent,
  // which becomes the active one. Its text, attachments and Project follow;
  // Model and effort become the new Agent's (user decision).
  let composer = $state(null);
  const moveDraftToAgent = (agentAddress) => {
    const from = target.activeDraft();
    const view = sessionSettings.view;
    if (!from || view?.kind !== 'draft' || agentAddress === from.agentAddress) {
      return;
    }
    const projectId = view.project.value ?? null;
    return navigation.handleNewSessionWith(agentAddress, (to) => {
      composer?.moveDraft(from.key, to.key);
      sessionSettings.moveDraft(from, to, projectId);
    });
  };

  // Provider availability is the first prerequisite for every current Agent.
  // Do not infer it from Models: App supplies Settings' authoritative usable-
  // connection state. A model-less Identity Agent becomes the second step once
  // at least one Provider is connected; Project Agents resolve their Model
  // through Project defaults, and override stand-ins carry no Model field.
  let providerSetupMissing = $derived(
    Boolean(target.activeAgent) && hasConnectedProvider === false,
  );
  let agentModelMissing = $derived(
    Boolean(target.activeAgent) &&
      !target.projectAgentActive &&
      !target.activeAgent?.__overrideAddress &&
      hasConnectedProvider === true &&
      agentNeedsModel(target.activeAgent),
  );
  let displayedAgentAddress = $derived(
    parseAgentAddress(session?.agentId ?? ''),
  );
  const displayedApprovals = $derived(
    sessionApprovalRequests(
      approvalRequests,
      session?.agentId,
      session?.sessionId,
    ),
  );
</script>

{#snippet returnIcon()}
  <svg
    class="tray-icon"
    viewBox="0 0 16 16"
    width="14"
    height="14"
    fill="none"
    stroke="currentColor"
    stroke-width="1.3"
    stroke-linecap="round"
    stroke-linejoin="round"
    aria-hidden="true"
  >
    <path d="M6.5 4 2.5 8l4 4" />
    <path d="M3 8h6.25a4.25 4.25 0 0 1 4.25 4.25V13" />
  </svg>
{/snippet}

{#snippet setupIcon()}
  <svg
    class="tray-icon"
    viewBox="0 0 24 24"
    width="14"
    height="14"
    fill="none"
    stroke="currentColor"
    stroke-width="1.5"
    stroke-linecap="round"
    aria-hidden="true"
  >
    <circle cx="12" cy="12" r="8" />
    <path d="M12 8v5m0 3v.01" />
  </svg>
{/snippet}

<div class="chat-view__footer-stack">
  {#if chatState.historyError || chatState.actionError || chatState.commandsError || session?.actionError || session?.queueSyncError || session?.streamError}
    <div class="chat-view__composer-feedback" aria-live="polite">
      <div class="chat-view__measure chat-view__feedback-inner">
        {#if chatState.historyError}
          <Banner variant="error">
            {t('chat.historyLoadError')}
            {chatState.historyError}
            <Button
              variant="tertiary"
              onClick={() => {
                const { agentAddress, sessionId } = target.activeAddressing();
                void actions.loadHistoryForSession(agentAddress, sessionId);
              }}>{t('common.retry')}</Button
            >
          </Banner>
        {/if}
        {#if chatState.actionError}
          <Banner variant="error">{chatState.actionError}</Banner>
        {/if}
        {#if chatState.commandsError}
          <Banner variant="error">{chatState.commandsError}</Banner>
        {/if}
        {#if session?.actionError}
          <Banner variant="error">{session.actionError}</Banner>
        {/if}
        {#if session?.queueSyncError}
          <Banner variant="error">{session.queueSyncError}</Banner>
        {/if}
        {#if session?.streamError}
          <Banner variant="warn">{session.streamError}</Banner>
        {/if}
      </div>
    </div>
  {/if}
  {#if readOnly}
    <div class="chat-view__monitor-usage">
      <ContextUsageRing
        providerLimits={input.providerLimits}
        contextUsage={session?.contextUsage}
        contextWindow={session?.contextUsage?.context_window}
        usage={session?.usage}
        sessionUsage={session?.sessionUsage}
        runUsage={session?.runUsage}
        compactionPolicy={session?.compactionPolicy}
        showFigures
      />
    </div>
  {:else}
    <div class="chat-view__composer-shell" use:keepClearOfToasts>
      {#if actions.chatToast}
        <div class="chat-view__command-toast" role="status" aria-live="polite">
          <p class="chat-view__command-toast-message">
            {actions.chatToast}
          </p>
        </div>
      {/if}
      <div class="composer-tray">
        <ChatPendingApprovals
          requests={displayedApprovals}
          sessionKey={session?.key ?? ''}
          onOpenSession={navigation.handleNavigateToSubAgentLink}
        />
        {#if !boundSession && navigation.subAgentSessionActive}
          <Banner appearance="tray" aria-live="polite">
            {@render returnIcon()}
            <p>{t('chat.subagentSessionNotice')}</p>
            <Button
              variant="tertiary"
              class="chat-view__subagent-session-return"
              disabled={chatState.loadingHistory}
              onClick={navigation.handleReturnToCurrentSession}
            >
              {navigation.subAgentParentTarget
                ? t('chat.returnToParentSession')
                : t('chat.returnToCurrentSession')}
            </Button>
          </Banner>
        {:else if !boundSession && navigation.reflectionSessionActive}
          <Banner appearance="tray" aria-live="polite">
            {@render returnIcon()}
            <p>{t('chat.reflectionSessionNotice')}</p>
            {#if navigation.reflectionSourceTarget}
              <Button
                variant="tertiary"
                class="chat-view__reflection-session-return"
                disabled={chatState.loadingHistory}
                onClick={navigation.handleReturnToReflectionSource}
              >
                {t('chat.returnToMainSession')}
              </Button>
            {/if}
          </Banner>
        {/if}
        {#if input.claudeLoginNeeded && composerEnabledHere}
          <Banner appearance="tray" aria-live="polite">
            {@render setupIcon()}
            <p>{describeClaudeCodeLogin(input.claudeAuth)}</p>
            <Button variant="tertiary" onClick={input.openClaudeCodeLogin}>
              {t('claudeCodeLogin.open')}
            </Button>
          </Banner>
        {:else if providerSetupMissing}
          <Banner appearance="tray" aria-live="polite">
            {@render setupIcon()}
            <p>{t('chat.noProvider.title')}</p>
            <Button
              variant="tertiary"
              class="chat-view__no-provider-action"
              onClick={onConnectProvider}
            >
              {t('chat.noProvider.action')}
            </Button>
          </Banner>
        {:else if agentModelMissing}
          <Banner appearance="tray" aria-live="polite">
            {@render setupIcon()}
            <p>{t('chat.noModel.title')}</p>
            <Button
              variant="tertiary"
              class="chat-view__no-model-action"
              onClick={onPickModel}
            >
              {t('chat.noModel.action')}
            </Button>
          </Banner>
        {/if}
        <SecretRequests
          agentId={displayedAgentAddress.agentId}
          projectId={displayedAgentAddress.projectId}
          sessionId={session?.sessionId ?? ''}
          refreshToken={agentSecretsRefreshToken}
        />
        {#if active && composerEnabledHere && !input.awaitingSessionAccess && !input.ownedInputBlocked && session?.sessionId}
          {#key input.draftKey}
            <TelegramSetupRequest
              agentId={displayedAgentAddress.agentId}
              projectId={displayedAgentAddress.projectId}
              sessionId={session.sessionId}
              refreshToken={channelsRefreshToken}
            />
          {/key}
        {/if}
        <QueuedMessages
          scopeKey={input.draftKey}
          {subscribeAgentRenames}
          queuedMessages={session?.queue.filter(
            (item) => !steering(session, item),
          ) ?? []}
          onRemoveQueuedMessage={actions.handleRemoveQueuedMessage}
          onSteerQueuedMessage={actions.handleSteerQueuedMessage}
          canSteer={!input.ownedInputBlocked && session?.status === 'running'}
          onEditQueuedMessage={actions.handleEditQueuedMessage}
        />
        {#if composerEnabledHere}
          <ComposerPlan plan={activity.runPlan} scopeKey={input.draftKey} />
        {/if}
        {#if composerEnabledHere && sessionSettings.view?.goal}
          <ComposerGoal
            goal={sessionSettings.view.goal}
            onCommand={actions.handleGoalCommand}
          />
        {/if}
      </div>
      {#if input.liveCallSession}
        <Banner appearance="compact" class="chat-view__footer-banner">
          <p>
            {t('chat.liveCallNotice')}
          </p>
        </Banner>
      {:else if input.ownedInputBlocked}
        <Banner appearance="compact" class="chat-view__footer-banner">
          <p>{t('chat.inputUnavailable')}</p>
        </Banner>
      {:else if composerAvailable}
        <ChatComposer
          providerLimits={input.providerLimits}
          bind:this={composer}
          receiveAndroidShares={active &&
            interactive &&
            !boundSession &&
            !readOnly &&
            !input.ownedInput &&
            Boolean(input.sendMessage)}
          uiContext={contributionContext}
          disabled={input.disabled}
          isRunning={isRunActive(session)}
          cancelling={session?.cancellingRunIds?.includes(
            session?.currentRun?.runId,
          ) ?? false}
          draftKey={input.draftKey}
          placeholder={input.ownedInput
            ? t('chat.ownedMessagePlaceholder')
            : undefined}
          widgetSessionKey={session?.historyGeneration
            ? sessionGenerationKey(
                target.displayedSessionKey(),
                session.historyGeneration,
              )
            : ''}
          historyKey={input.historyKey}
          focusRequest={layout.composerFocusRequest}
          availableSkills={input.ownedInput
            ? chatState.availableSkills.filter(
                (item) => item.type !== 'command',
              )
            : chatState.availableSkills}
          contextUsage={session?.contextUsage}
          compactionState={!input.ownedInput && input.sendMessage && session
            ? contextCompactionState(session)
            : 'unavailable'}
          compactionSubmitting={actions.isCompactionSubmitting(session)}
          onForceCompaction={actions.handleCompactContext}
          contextWindow={session?.contextUsage?.context_window}
          compactionPolicy={session?.compactionPolicy}
          usage={session?.usage}
          sessionUsage={session?.sessionUsage}
          runUsage={session?.runUsage}
          {getUIContext}
          onPreviewMessage={actions.previewMessage}
          onSendMessage={input.sendMessage}
          onCancelRun={actions.handleCancelRun}
          backgroundWorkRunning={activity.backgroundWorkRunning}
          stoppingAll={session?.stoppingAll ?? false}
          onStopAll={actions.handleStopAll}
          onTranscriptionError={actions.handleTranscriptionError}
          onListFiles={input.listFiles}
          onLoadModelCatalog={sessionSettings.loadCatalog}
          onOpenSecretForm={input.sendMessage && !input.ownedInput
            ? input.openSecretForm
            : null}
        >
          {#snippet footer(contributions)}
            {#if !boundSession && !input.ownedInput && sessionSettings.view}
              <ComposerSessionSettings
                bind:this={input.settingsControl}
                {active}
                uiContext={contributions.context}
                commands={contributions.commands}
                view={sessionSettings.view}
                outputSpeed={session?.outputSpeed}
                outputLatency={session?.outputLatency}
                {projects}
                {projectsLoaded}
                onSelectProject={sessionSettings.selectProject}
                onSelectSshDirectory={sessionSettings.selectSshDirectory}
                onSelectAgent={moveDraftToAgent}
                onSelectModel={sessionSettings.selectModel}
                onSelectFastMode={sessionSettings.selectFastMode}
                onSelectThinkingEffort={sessionSettings.selectThinkingEffort}
                onSelectExecution={sessionSettings.selectExecution}
                onModelPickerOpenChange={sessionSettings.setModelPickerOpen}
              />
            {/if}
          {/snippet}
        </ChatComposer>
      {:else}
        <Banner appearance="compact" class="chat-view__footer-banner">
          <p>
            {t('split.sameSession')}
          </p>
        </Banner>
      {/if}
      {#if input.secretForm}
        <SecretGiveForm
          agentId={input.secretForm.agentId}
          projectId={input.secretForm.projectId}
          sessionId={input.secretForm.sessionId}
          onSendCommand={input.secretForm.send}
          onGiven={actions.showChatToast}
          onClose={input.closeSecretForm}
        />
      {/if}
    </div>
  {/if}
</div>
