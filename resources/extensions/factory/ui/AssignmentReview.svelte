<script>
  import { t } from '@vbot/extension-sdk/lib/i18n.js';
  import Banner from '@vbot/extension-sdk/ui/Banner.svelte';
  import Button from '@vbot/extension-sdk/ui/Button.svelte';
  import Dropdown from '@vbot/extension-sdk/ui/Dropdown.svelte';
  import MarkdownContent from '@vbot/extension-sdk/ui/MarkdownContent.svelte';
  import TextArea from '@vbot/extension-sdk/ui/TextArea.svelte';
  import {
    assignmentRoute,
    webUrl,
    timestamp,
    workStateLabel,
  } from './presentation.js';

  let { model, openParticipant } = $props();
  const assignment = $derived(model.detail.assignment);
  const decisions = $derived(model.detail.decisions);
  const results = $derived(model.detail.results);
  const latest = $derived(results[0]);
  const open = $derived(decisions.filter((item) => item.state === 'open'));
  const focus = $derived(
    model.decisionId
      ? decisions.find((item) => item.id === model.decisionId)
      : open.find((item) => item.required) || open[0],
  );
  let revision = $state(0);
  let feedback = $state(null);
  const chosen = $derived(
    feedback?.result_revision ?? (revision || focus?.result_revision),
  );
  const result = $derived(
    chosen
      ? results.find((item) => item.revision === chosen)
      : feedback || focus
        ? null
        : latest,
  );
  const selected = $derived(focus && !revision && !feedback ? focus : null);
  const alternatives = $derived(
    feedback?.options ??
      (selected?.options?.length ? selected.options : (result?.options ?? [])),
  );
  const available = $derived(
    model.validated &&
      !model.pending &&
      model.factory.state !== 'archived' &&
      assignment.state !== 'stopped',
  );
  const pending = $derived(selected?.state === 'open');
  const feedbackDecision = $derived(
    pending || selected?.state === 'superseded' ? selected : null,
  );
  const decisionKey = (id) => 'decision:' + assignment.id + ':' + id;
  const draftKey = $derived(
    feedback
      ? decisionKey(
          feedback.decision_id || 'result:' + feedback.result_revision,
        )
      : '',
  );
  const target = $derived({
    assignment_id: assignment.id,
    decision_id: feedbackDecision?.id || '',
    result_revision: feedbackDecision?.result_revision ?? result?.revision,
    brief_revision: feedbackDecision?.brief_revision ?? result?.brief_revision,
  });

  function selectDecision(id) {
    feedback = null;
    revision = 0;
    void model.navigate(assignmentRoute(assignment.id, { decision: id }));
  }

  function choose(option) {
    return model.submit(decisionKey(selected.id), 'decision.respond', {
      ...target,
      action: 'choose',
      option_id: option.id,
    });
  }

  async function sendFeedback() {
    const text = model.draft(draftKey).trim();
    if (!text || !feedback) return;
    const sent = feedback;
    const response = await model.submit(draftKey, 'decision.respond', {
      assignment_id: assignment.id,
      decision_id: feedback.decision_id,
      result_revision: feedback.result_revision,
      brief_revision: feedback.brief_revision,
      ...(feedback.option_id ? { option_id: feedback.option_id } : {}),
      action: 'request_changes',
      feedback: text,
    });
    if (response && feedback === sent && !model.draft(draftKey))
      feedback = null;
  }
</script>

{#snippet field(label, text)}
  {#if text}
    <div class="field">
      <h4>{label}</h4>
      <MarkdownContent source={text} class="msg-markdown" />
    </div>
  {/if}
{/snippet}

{#snippet evidence(item)}
  {@render field(t('factory.result.evidence'), item.evidence)}
  {#if item.preview}
    {#if webUrl(item.preview)}
      <div class="action-row">
        <Button onClick={() => model.openExternal(item.preview)}
          >{t('factory.result.preview')}</Button
        >
        <span class="factory-mono">{item.preview}</span>
      </div>
    {:else}
      <p class="factory-mono">{item.preview}</p>
    {/if}
  {/if}
{/snippet}

{#snippet findings(item)}
  {@render field(t('factory.result.changes'), item.changes)}
  {@render field(t('factory.result.feedback'), item.feedback)}
  {@render field(t('factory.result.choice'), item.choice)}
  {@render field(t('factory.result.rationale'), item.rationale)}
  {@render field(t('factory.result.tradeoffs'), item.tradeoffs)}
  {@render field(t('factory.result.assumptions'), item.assumptions)}
  {@render field(t('factory.result.dissent'), item.dissent)}
  {@render field(t('factory.result.gaps'), item.gaps)}
  {@render evidence(item)}
  {#if item.origin?.run_id}
    <div class="action-row">
      <span class="factory-mono">{item.origin.run_id}</span>
      {#if model.detail.participants
        .find((person) => person.id === item.origin.participant_id)
        ?.sessions?.some((session) => session.generation_id === item.origin.generation_id)}
        <Button
          onClick={() =>
            openParticipant(
              item.origin.participant_id,
              item.origin.generation_id,
            )}
        >
          {t('factory.chat.openSession')}
        </Button>
      {/if}
    </div>
  {/if}
{/snippet}

{#snippet mergeTarget(item)}
  <dl>
    <dt>{t('factory.merge.repository')}</dt>
    <dd>{item.repository}</dd>
    <dt>{t('factory.merge.source')}</dt>
    <dd>{item.source_ref} <br />{item.source_sha}</dd>
    <dt>{t('factory.merge.target')}</dt>
    <dd>{item.target_ref} <br />{item.target_sha}</dd>
  </dl>
{/snippet}

{#snippet alternativesList(items, chooseEnabled, resultRevision)}
  <div class="options">
    {#each items as item (item.id)}
      <article>
        <header class="action-row">
          <h4>{item.title}</h4>
          {#if resultRevision}
            <span class="factory-subtle"
              >{t('factory.result.version', { revision: resultRevision })}</span
            >
          {/if}
        </header>
        {#if item.description}
          <MarkdownContent source={item.description} class="msg-markdown" />
        {/if}
        {@render field(t('factory.result.tradeoffs'), item.tradeoffs)}
        {@render evidence(item)}
        {#if item.repository}
          <strong>{t('factory.merge.manual')}</strong>
          {@render mergeTarget(item)}
        {:else if chooseEnabled}
          <div class="choice">
            <Button
              disabled={!available}
              onClick={() => choose(item)}
              ariaLabel={t('factory.decision.chooseOption', {
                title: item.title,
              })}>{t('factory.decision.choose')}</Button
            >
          </div>
        {/if}
      </article>
    {/each}
  </div>
{/snippet}

<div class="review md-chat">
  {#if model.decisionId && !focus}
    <Banner variant="warn">{t('factory.decision.missing')}</Banner>
  {/if}
  {#if result}
    <section>
      <header class="action-row">
        <h3>{t('factory.chat.outcome')}</h3>
        {#if results.length > 1}
          <Dropdown
            id="factory-result-revision"
            ariaLabel={t('factory.result.revision')}
            options={results.map((item) => ({
              value: String(item.revision),
              label: t('factory.result.version', { revision: item.revision }),
            }))}
            value={String(result.revision)}
            onValueChange={(value) => {
              feedback = null;
              revision = Number(value);
            }}
          />
        {:else}
          <span class="factory-subtle"
            >{t('factory.result.version', { revision: result.revision })}</span
          >
        {/if}
        <span class="factory-subtle">{timestamp(result.created_at)}</span>
      </header>
      <MarkdownContent class="msg-markdown" source={result.outcome} />
      {@render field(t('factory.result.recommendation'), result.recommendation)}
      {#if latest.revision !== result.revision}
        <div class="action-row">
          <span>{t('factory.result.newer', { revision: latest.revision })}</span
          >
          <Button onClick={() => selectDecision('')}
            >{t('factory.result.showLatest')}</Button
          >
        </div>
      {/if}
    </section>
  {:else if assignment.outcome}
    <section>
      <h3>{t('factory.chat.outcome')}</h3>
      <MarkdownContent class="msg-markdown" source={assignment.outcome} />
    </section>
  {/if}

  {#if result || selected || feedback}
    <section>
      {#if selected}
        <header class="action-row">
          <h3>
            {selected.required
              ? t('factory.decision.title')
              : t('factory.decision.optional')}
          </h3>
          {#if !pending}
            <span class="factory-badge">{workStateLabel(selected.state)}</span>
          {/if}
          <span class="factory-subtle"
            >{t('factory.assignment.briefRevision', {
              revision: selected.brief_revision,
            })}</span
          >
        </header>
        <strong>{selected.question}</strong>
        {#if selected.recommendation !== result?.recommendation}
          {@render field(
            t('factory.result.recommendation'),
            selected.recommendation,
          )}
        {/if}
        {@render field(t('factory.decision.assumption'), selected.assumption)}
        {@render field(t('factory.decision.affected'), selected.affected_work)}
        {@render field(t('factory.decision.continuing'), selected.continuing)}
      {/if}

      {#if alternatives.length}
        {#key selected?.id || result?.revision}
          {@render alternativesList(alternatives, pending, result?.revision)}
        {/key}
      {/if}
      {#if feedback}
        <form
          class="factory-form"
          onsubmit={(event) => {
            event.preventDefault();
            void sendFeedback();
          }}
        >
          {#if feedback.question}
            <strong>{feedback.question}</strong>
          {/if}
          {#if feedback.options.length}
            <Dropdown
              id="factory-feedback-option"
              ariaLabel={t('factory.result.scope')}
              options={[
                { value: '', label: t('factory.result.all') },
                ...feedback.options.map((item) => ({
                  value: item.id,
                  label: item.title,
                })),
              ]}
              value={feedback.option_id}
              onValueChange={(value) => (feedback.option_id = value)}
            />
          {/if}
          <label for="factory-feedback"
            >{t('factory.result.whatToChange')}</label
          >
          <TextArea
            id="factory-feedback"
            rows={3}
            autoGrow
            maxlength="4000"
            value={model.draft(draftKey)}
            onInput={(text) => model.editDraft(draftKey, text)}
          />
          <div class="action-row">
            <Button
              type="submit"
              variant="primary"
              disabled={!available || !model.draft(draftKey).trim()}
            >
              {t('factory.result.send')}
            </Button>
            <Button
              variant="tertiary"
              disabled={Boolean(model.pending)}
              onClick={() => (feedback = null)}>{t('common.cancel')}</Button
            >
          </div>
        </form>
      {:else if (result || pending) && assignment.state !== 'stopped'}
        <div class="action-row">
          <Button
            disabled={!available}
            onClick={() =>
              (feedback = {
                ...target,
                option_id: '',
                options: feedbackDecision?.options ?? result?.options ?? [],
                question: feedbackDecision?.question,
              })}>{t('factory.result.request')}</Button
          >
        </div>
      {/if}

      {#if result}
        <details>
          <summary>{t('factory.result.details')}</summary>
          {@render findings(result)}
        </details>
        {#if results.length > 1}
          {@const other =
            result.revision === latest.revision ? results[1] : latest}
          <details>
            <summary
              >{t('factory.result.compare', {
                revision: other.revision,
              })}</summary
            >
            <MarkdownContent source={other.outcome} class="msg-markdown" />
            {@render field(
              t('factory.result.recommendation'),
              other.recommendation,
            )}
            {@render alternativesList(
              other.options ?? [],
              false,
              other.revision,
            )}
            {@render findings(other)}
          </details>
        {/if}
      {/if}
    </section>
  {/if}

  {#if decisions.length || model.detail.responses?.length}
    <section>
      <h3>{t('factory.decision.history')}</h3>
      {#each decisions as item (item.id)}
        <div class="action-row">
          <Button
            variant="tertiary"
            aria-pressed={selected?.id === item.id}
            onClick={() => selectDecision(item.id)}
          >
            {item.question}
          </Button>
          <span class="factory-badge"
            >{item.state === 'open'
              ? item.required
                ? t('factory.decision.title')
                : t('factory.decision.optional')
              : workStateLabel(item.state)}</span
          >
        </div>
      {/each}
      {#each model.detail.responses ?? [] as response (response.id)}
        {@const decision = decisions.find(
          (item) => item.id === response.decision_id,
        )}
        {@const base = results.find(
          (item) => item.revision === response.result_revision,
        )}
        {@const option = (decision?.options ?? base?.options)?.find(
          (item) => item.id === response.option_id,
        )}
        <div class="response">
          <div class="action-row">
            <strong
              >{response.action === 'choose'
                ? t('factory.decision.chosen')
                : t('factory.result.requested')}</strong
            >
            <span class="factory-subtle">{timestamp(response.created_at)}</span>
            <span class="factory-badge">{workStateLabel(response.state)}</span>
          </div>
          <p>{response.choice || option?.title || ''} {response.feedback}</p>
          <span class="factory-subtle">
            {response.result_revision
              ? t('factory.result.version', {
                  revision: response.result_revision,
                })
              : t('factory.assignment.briefRevision', {
                  revision: response.brief_revision,
                })}
            {#if response.addressed_by}
              · {t('factory.result.addressedBy', {
                revision: response.addressed_by,
              })}
            {/if}
          </span>
        </div>
      {/each}
    </section>
  {/if}
</div>

<style>
  .review,
  section {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 14px;
  }
  section {
    padding: 16px;
    background: var(--surface);
    border-radius: var(--r-lg);
    gap: 12px;
  }
  h3,
  h4,
  p {
    margin: 0;
  }
  h3,
  summary {
    font-weight: 600;
    font-size: 15px;
  }
  h4 {
    font-size: 14px;
    font-weight: 600;
  }
  summary {
    cursor: pointer;
  }
  .action-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
  }
  .action-row :global(button) {
    max-width: 100%;
    height: auto;
    white-space: normal;
    text-align: left;
  }
  .field {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 4px;
  }
  .options {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(min(100%, 14rem), 1fr));
    gap: 10px;
  }
  article {
    display: flex;
    flex-direction: column;
    gap: 10px;
    padding: 14px;
    background: var(--surface-2);
    border-radius: var(--r-md);
    min-width: 0;
  }
  .choice {
    margin-top: auto;
  }
  dl {
    margin: 0;
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 4px;
  }
  dt {
    font-size: 13px;
    font-weight: 600;
  }
  dd {
    margin: 0 0 4px;
    white-space: pre-wrap;
    font: 12px/1.5 var(--font-mono);
    color: var(--text-med);
  }
  .response,
  details {
    border-top: 1px solid var(--border);
    padding-top: 12px;
  }
  .response p {
    margin-block: 5px;
    white-space: pre-wrap;
  }
  details[open] > :global(* + *) {
    margin-top: 12px;
  }
</style>
