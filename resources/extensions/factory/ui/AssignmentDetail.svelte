<script>
  import { onMount, untrack } from 'svelte';
  import { t } from '@vbot/extension-sdk/lib/i18n.js';
  import Button from '@vbot/extension-sdk/ui/Button.svelte';
  import ConfirmDialog from '@vbot/extension-sdk/ui/ConfirmDialog.svelte';
  import Dropdown from '@vbot/extension-sdk/ui/Dropdown.svelte';
  import ModelId from '@vbot/extension-sdk/ui/ModelId.svelte';
  import SessionEmbed from '@vbot/extension-sdk/ui/SessionEmbed.svelte';
  import AssignmentBoard from './AssignmentBoard.svelte';
  import AssignmentReview from './AssignmentReview.svelte';
  import {
    assignmentRoute,
    evidenceLinks,
    memberLabel,
    timestamp,
    workStateLabel,
  } from './presentation.js';

  let { model } = $props();
  const assignment = $derived(model.detail?.assignment);
  const participants = $derived(model.detail?.participants ?? []);
  const leader = $derived(
    participants.find((item) => item.id === assignment?.leader_participant_id),
  );
  const selected = $derived(
    participants.find(
      (item) =>
        item.id === (model.participantId || assignment.leader_participant_id),
    ),
  );
  const active = $derived(model.factory.state === 'active');
  const pending = $derived(Boolean(model.pending) || !model.validated);
  const current = $derived(selected?.session);
  const sessions = $derived(
    selected?.sessions?.filter((item) => item.generation_id) ?? [],
  );
  const linkedRuns = $derived(
    [...model.needsAttention, ...model.running, ...model.recentRuns].filter(
      (run, index, list) =>
        run.assignment_id === assignment?.id &&
        list.findIndex((item) => item.id === run.id) === index,
    ),
  );
  let stopTarget = $state(null);
  // The Session may be prepared and published while Chat is still submitting
  // a first message. Keep the same composer until that send is accepted.
  let leaderDraft = $state(untrack(() => !leader?.session));
  const canWrite = $derived(
    Boolean(
      active &&
      selected &&
      selected.id === assignment.leader_participant_id &&
      selected.state === 'active' &&
      ['active', 'done', 'blocked', 'draft'].includes(assignment.state),
    ),
  );
  let selections = $state({});
  let chat = $state.raw(null);
  let summary = $state.raw(null);
  let backTo = $state('');
  let sourceOpen = $state(false);

  const generation = $derived(selections[model.participantId]);
  const binding = $derived(
    generation
      ? sessions.find((item) => item.generation_id === generation)
      : current,
  );
  const writable = $derived(
    Boolean(
      canWrite &&
      binding?.writable &&
      current?.generation_id === binding.generation_id,
    ),
  );

  const name = (item) => memberLabel(model.members, item.member_id);
  const control = (operation) =>
    model.mutate(operation, {
      assignment_id: assignment.id,
      revision: assignment.revision,
    });
  function back() {
    return model.navigate('/factory/' + encodeURIComponent(model.factory.id));
  }
  async function stop() {
    const result = await model.mutate(stopTarget.operation, stopTarget.args);
    if (result) stopTarget = null;
  }

  function showChat() {
    chat?.scrollIntoView?.({ block: 'start' });
    chat?.focus({ preventScroll: true });
  }

  onMount(() => {
    if (model.participantId) showChat();
  });

  function openParticipant(participant, generationId = '') {
    if (!model.participantId) backTo = model.route;
    if (participant === leader?.id && leader.session) leaderDraft = false;
    selections[participant] = generationId;
    void model.navigate(assignmentRoute(assignment.id, { participant }));
    showChat();
  }

  async function returnToAssignment() {
    await model.navigate(backTo || assignmentRoute(assignment.id));
    summary?.scrollIntoView?.({ block: 'start' });
    summary?.focus({ preventScroll: true });
  }
</script>

<header class="assignment-header">
  <Button variant="tertiary" onClick={back}>{t('factory.run.back')}</Button>
  <h2>{assignment?.title || t('factory.assignment.new')}</h2>
  {#if assignment}
    <span class="factory-badge factory-badge--{assignment.state}"
      >{workStateLabel(assignment.state)}</span
    >
    {#if assignment.next_member_id && assignment.next_participant_id && assignment.state === 'active'}
      <Button
        variant="tertiary"
        onClick={() => openParticipant(assignment.next_participant_id)}
      >
        {t('factory.assignment.next', {
          name: memberLabel(model.members, assignment.next_member_id),
        })}
      </Button>
    {/if}
    <div class="assignment-actions">
      <span class="chat-link">
        <Button onClick={showChat}>{t('factory.chat.openSession')}</Button>
      </span>
      {#if ['paused', 'blocked', 'done'].includes(assignment.state)}
        <Button
          disabled={pending || !active}
          onClick={() => control('assignment.resume')}
        >
          {t('factory.assignment.resume')}
        </Button>
      {:else if assignment.state === 'active'}
        <Button disabled={pending} onClick={() => control('assignment.pause')}>
          {t('factory.assignment.pause')}
        </Button>
      {/if}
      {#if !['draft', 'stopped'].includes(assignment.state)}
        <Button
          variant="danger"
          disabled={pending}
          onClick={() =>
            (stopTarget = {
              operation: 'assignment.stop',
              name: assignment.title,
              args: {
                assignment_id: assignment.id,
                revision: assignment.revision,
              },
            })}>{t('factory.assignment.stop')}</Button
        >
      {/if}
    </div>
  {/if}
</header>

{#if !assignment}
  {#if active}
    <div class="new-assignment">
      <p>{t('factory.assignment.newHelp')}</p>
      <div class="session-area">
        <SessionEmbed
          client={model.client}
          writable
          draftTarget={JSON.stringify({
            project_id: model.factory.project_id,
            new_assignment: true,
          })}
          draftKey={model.factory.id}
          onResolved={model.resolveAssignment}
          presentation="compact"
        />
      </div>
    </div>
  {:else}
    <p>{t('factory.error.factoryPaused')}</p>
  {/if}
{:else}
  <div class="assignment-work">
    <article
      class="assignment-summary"
      tabindex="-1"
      bind:this={summary}
      use:evidenceLinks={model.openExternal}
    >
      {#if assignment.waiting_reason}
        <p class="waiting">{assignment.waiting_reason}</p>
      {/if}
      {#key model.decisionId}
        <AssignmentReview {model} {openParticipant} />
      {/key}
      <section>
        <h3>{t('factory.assignment.participants')}</h3>
        <ul>
          {#each participants as item (item.id)}
            <li>
              <div class="person">
                <strong>{name(item)}</strong>
                <span class="factory-badge factory-badge--{item.state}"
                  >{workStateLabel(item.state)}</span
                >
                <div class="assignment-actions">
                  <Button
                    variant={selected?.id === item.id
                      ? 'secondary'
                      : 'tertiary'}
                    aria-pressed={selected?.id === item.id}
                    onClick={() => openParticipant(item.id)}
                    >{t('factory.chat.openSession')}</Button
                  >
                  {#if item.id !== assignment.leader_participant_id && item.state === 'active' && !['done', 'stopped'].includes(assignment.state)}
                    <Button
                      variant="danger"
                      disabled={pending}
                      onClick={() =>
                        (stopTarget = {
                          operation: 'participant.stop',
                          name: name(item),
                          args: {
                            assignment_id: assignment.id,
                            participant_id: item.id,
                          },
                        })}>{t('factory.assignment.stopParticipant')}</Button
                    >
                  {/if}
                </div>
              </div>
              {#if item.purpose}<p class="factory-help">{item.purpose}</p>{/if}
              {#if item.model || item.session?.model || item.thinking_effort}
                <div class="person factory-subtle">
                  {#if item.model}
                    <span
                      >{t('factory.assignment.requested')}
                      <ModelId id={item.model} /></span
                    >
                  {/if}
                  {#if item.thinking_effort}
                    <span
                      >{t('factory.assignment.reasoning', {
                        level: item.thinking_effort,
                      })}</span
                    >
                  {/if}
                  {#if item.session?.model}
                    <span
                      >{t('factory.assignment.observed')}
                      <ModelId id={item.session.model} /></span
                    >
                  {:else}
                    <span>{t('factory.board.unknownModel')}</span>
                  {/if}
                </div>
              {/if}
              {#if item.outcome}<p>{item.outcome}</p>{/if}
            </li>
          {/each}
        </ul>
      </section>

      <AssignmentBoard {model} {openParticipant} />

      {#if assignment.source?.job_run_id}
        <section>
          <Button
            onClick={() =>
              model.navigate(
                '/job-run/' + encodeURIComponent(assignment.source.job_run_id),
              )}
          >
            {t('factory.assignment.sourceJob')}
          </Button>
        </section>
      {/if}
      {#if linkedRuns.length}
        <section>
          <h3>{t('factory.tabs.jobs')}</h3>
          {#each linkedRuns as run (run.id)}
            <div class="person">
              <Button
                variant="tertiary"
                onClick={() =>
                  model.navigate('/job-run/' + encodeURIComponent(run.id))}
              >
                {run.job_name || run.job_id}
              </Button>
              <span class="factory-subtle">{workStateLabel(run.state)}</span>
            </div>
          {/each}
        </section>
      {/if}

      <section>
        <details open={!assignment.result_revision}>
          <summary>{t('factory.assignment.brief')}</summary>
          {#if assignment.source?.text && assignment.source.text !== assignment.brief}
            <p class="factory-subtle">{t('factory.assignment.original')}</p>
            <p class="brief">{assignment.source.text}</p>
          {/if}
          {#if assignment.source?.gap}
            <p class="factory-help">{assignment.source.gap}</p>
          {/if}
          {#each assignment.source?.attachments ?? [] as file, index (index)}
            <p class="factory-mono">{file.filename || file.path}</p>
          {/each}
          {#each model.detail.briefs ?? [] as brief (brief.revision)}
            <p class="factory-subtle">
              {t('factory.assignment.briefRevision', {
                revision: brief.revision,
              })}
            </p>
            <p class="brief">{brief.brief}</p>
          {:else}
            <p class="brief">{assignment.brief}</p>
          {/each}
        </details>
        {#if assignment.origin === 'chat' && assignment.source?.generation_id}
          <details class="original-session" bind:open={sourceOpen}>
            <summary>{t('factory.assignment.originalSession')}</summary>
            {#if sourceOpen}
              <SessionEmbed
                client={model.client}
                groupId={assignment.source.group_id}
                participantId={assignment.source.participant_id}
                generationId={assignment.source.generation_id}
                presentation="conversation"
              />
            {/if}
          </details>
        {/if}
      </section>
    </article>

    <section class="assignment-chat" tabindex="-1" bind:this={chat}>
      <header class="person">
        <h3>
          {selected && selected.id !== assignment.leader_participant_id
            ? t('factory.assignment.participantSession', {
                name: name(selected),
              })
            : t('factory.assignment.leaderChat')}
        </h3>
        {#if model.participantId}
          <Button variant="tertiary" onClick={returnToAssignment}>
            {t('factory.assignment.back')}
          </Button>
        {/if}
        {#if canWrite && current && leaderDraft}
          <Button onClick={() => (leaderDraft = false)}
            >{t('factory.chat.openSession')}</Button
          >
        {:else if canWrite && current && !current.writable && !generation}
          <Button onClick={() => (leaderDraft = true)}
            >{t('factory.assignment.messageLeader')}</Button
          >
        {/if}
        {#if sessions.length > 1 && !(canWrite && leaderDraft)}
          <Dropdown
            ariaLabel={t('factory.chat.history')}
            options={sessions.map((item) => ({
              value: item.generation_id,
              label: item.run_id || item.generation_id,
            }))}
            value={binding?.generation_id || ''}
            onValueChange={(value) => (selections[model.participantId] = value)}
          />
        {/if}
      </header>
      {#if selected && model.participantId}
        <p class="factory-subtle">
          {selected.purpose} · {timestamp(selected.updated_at)}
        </p>
      {/if}
      <div class="session-area">
        {#if canWrite && leaderDraft}
          <SessionEmbed
            client={model.client}
            writable
            draftTarget={JSON.stringify({
              project_id: model.factory.project_id,
              assignment_id: assignment.id,
            })}
            draftKey={assignment.id}
            presentation="compact"
            onResolved={async () => {
              await model.refresh();
              leaderDraft = false;
            }}
          />
        {:else if binding?.generation_id}
          <SessionEmbed
            client={model.client}
            groupId={binding.group_id}
            participantId={binding.participant_id}
            generationId={binding.generation_id}
            {writable}
            presentation={selected.id === assignment.leader_participant_id
              ? 'compact'
              : 'full'}
          />
        {:else}
          <p role="status">
            {selected
              ? t('factory.assignment.pendingSession')
              : t('factory.assignment.missingParticipant')}
          </p>
        {/if}
      </div>
    </section>
  </div>
{/if}

{#if stopTarget}
  <ConfirmDialog
    title={t('factory.assignment.confirm', { name: stopTarget.name })}
    body={stopTarget.operation === 'assignment.stop'
      ? t('factory.assignment.stopHelp')
      : t('factory.assignment.stopParticipantHelp')}
    confirmLabel={stopTarget.operation === 'assignment.stop'
      ? t('factory.assignment.stop')
      : t('factory.assignment.stopParticipant')}
    busy={Boolean(model.pending)}
    error={model.error}
    onConfirm={stop}
    onCancel={() => (stopTarget = null)}
  />
{/if}

<style>
  .assignment-header,
  .assignment-actions,
  .person {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
    min-width: 0;
    overflow-wrap: anywhere;
  }
  .assignment-header {
    margin-bottom: 14px;
  }
  .assignment-actions {
    margin-left: auto;
  }
  h2,
  h3,
  p {
    margin: 0;
  }
  h2 {
    font-size: 18px;
  }
  h3,
  summary {
    font-size: 15px;
    font-weight: 600;
  }
  summary {
    cursor: pointer;
  }
  .assignment-work {
    min-height: 0;
    flex: 1;
    display: grid;
    grid-template-columns: minmax(0, 1.3fr) minmax(340px, 1fr);
    gap: 20px;
    overflow-wrap: anywhere;
  }
  .assignment-summary {
    overflow-y: auto;
    min-width: 0;
    padding-right: 4px;
  }
  section,
  .new-assignment {
    background: var(--surface);
    border-radius: var(--r-lg);
    padding: 16px;
  }
  section:not(.assignment-chat) {
    margin-top: 14px;
  }
  .assignment-chat,
  .new-assignment {
    display: flex;
    flex-direction: column;
    gap: 10px;
    min-height: 0;
    min-width: 0;
    padding: 0;
    border: 1px solid var(--border);
  }
  .assignment-chat header,
  .new-assignment > p {
    padding: 12px 16px;
    border-bottom: 1px solid var(--border);
  }
  .assignment-chat p {
    padding-inline: 16px;
  }
  .new-assignment {
    flex: 1;
  }
  .chat-link {
    display: none;
  }
  .session-area {
    min-height: 0;
    flex: 1;
    overflow: auto;
  }
  .waiting {
    margin: 0 0 14px;
    padding: 10px 14px;
    color: var(--amber);
    background: var(--amber-dim);
    border-radius: var(--r-md);
  }
  ul {
    list-style: none;
    padding: 0;
    margin: 0;
  }
  li {
    display: grid;
    gap: 6px;
    padding-block: 8px;
  }
  li + li {
    border-top: 1px solid var(--border);
  }
  details p {
    margin-top: 10px;
  }
  .original-session {
    margin-top: 14px;
  }
  .original-session[open] {
    height: clamp(22rem, 55dvh, 38rem);
    overflow: auto;
  }
  .brief {
    white-space: pre-wrap;
    line-height: 1.55;
  }
  @media (max-width: 900px) {
    .chat-link {
      display: block;
    }
    .assignment-work {
      grid-template-columns: minmax(0, 1fr);
    }
    .assignment-summary {
      overflow: visible;
      padding-right: 0;
    }
    .assignment-chat,
    .new-assignment {
      height: clamp(28rem, 72dvh, 46rem);
    }
  }
</style>
