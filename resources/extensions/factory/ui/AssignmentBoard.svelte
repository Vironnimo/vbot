<script>
  import { t } from '@vbot/extension-sdk/lib/i18n.js';
  import Banner from '@vbot/extension-sdk/ui/Banner.svelte';
  import Button from '@vbot/extension-sdk/ui/Button.svelte';
  import MarkdownContent from '@vbot/extension-sdk/ui/MarkdownContent.svelte';
  import ModelId from '@vbot/extension-sdk/ui/ModelId.svelte';
  import {
    failureText,
    memberLabel,
    timestamp,
    workStateLabel,
  } from './presentation.js';

  let { model, openParticipant } = $props();
  let expanded = $state(false);
  let pages = $state(1);
  let entryPages = $state({});
  let discussions = $state([]);
  let more = $state(false);
  let pending = $state(false);
  let error = $state('');
  let retry = $state(0);

  const person = (id) =>
    model.detail.participants.find((item) => item.id === id);
  const name = (id) =>
    person(id) ? memberLabel(model.members, person(id).member_id) : id;
  const identify = (id) =>
    [name(id), person(id)?.purpose].filter(Boolean).join(' · ');
  function stateLabel(state) {
    switch (state) {
      case 'independent':
        return t('factory.board.independent');
      case 'closed':
        return t('factory.board.closed');
      default:
        return t('factory.board.discussion');
    }
  }

  function kindLabel(kind) {
    switch (kind) {
      case 'proposal':
        return t('factory.board.proposal');
      case 'decline':
        return t('factory.board.declined');
      case 'verification':
        return t('factory.board.verification');
      default:
        return t('factory.board.comment');
    }
  }

  function memberStatus(item) {
    switch (item.status) {
      case 'leader':
        return t('factory.chat.leader');
      case 'participant':
        return t('factory.board.participant');
      case 'invited':
        return t('factory.board.invited');
      case 'submitted':
        return t('factory.board.submitted');
      case 'declined':
        return t('factory.board.declined');
      case 'missing':
        return t('factory.board.missing');
      case 'unavailable':
        return t('factory.board.unavailable');
      case 'overdue':
        return t('factory.board.overdue');
      case 'not_started':
        return t('factory.board.notStarted');
      default:
        return workStateLabel(item.status);
    }
  }

  // Read only the pages the user opened, again from the first cursor after a
  // new assignment snapshot. Old replies cannot revive an earlier roster.
  $effect(() => {
    if (!expanded || !model.validated) return;
    void retry;
    const id = model.detail.assignment.id;
    const count = pages;
    const counts = { ...entryPages };
    const read = (after, discussion) =>
      model.call('board.get', {
        assignment_id: id,
        ...(after ? { after } : {}),
        ...(discussion ? { discussion_id: discussion } : {}),
      });
    let disposed = false;
    async function load() {
      pending = true;
      error = '';
      try {
        const items = [];
        let after = '';
        for (let i = 0; i < count; i++) {
          const page = await read(after);
          if (disposed) return;
          items.push(...page.discussions);
          after = page.next_after;
          if (!after) break;
        }
        for (const item of items) {
          for (
            let index = 1;
            index < counts[item.id] && item.next_after;
            index++
          ) {
            const page = await read(item.next_after, item.id);
            if (disposed) return;
            item.entries.push(...page.discussions[0].entries);
            item.next_after = page.discussions[0].next_after;
          }
        }
        discussions = items;
        more = Boolean(after);
      } catch (cause) {
        if (!disposed) error = failureText(cause);
      } finally {
        if (!disposed) pending = false;
      }
    }
    void load();
    return () => (disposed = true);
  });
</script>

<details class="board" bind:open={expanded}>
  <summary>{t('factory.board.title')}</summary>
  {#if error}
    <Banner variant="error" role="alert">
      {error}
      <Button variant="tertiary" onClick={() => retry++}
        >{t('common.retry')}</Button
      >
    </Banner>
  {:else if pending && !discussions.length}
    <p role="status">{t('factory.loading')}</p>
  {:else if !discussions.length}
    <p class="factory-help">{t('factory.board.empty')}</p>
  {/if}
  {#each discussions as discussion (discussion.id)}
    <details class="discussion md-chat">
      <summary
        >{discussion.purpose}
        <span class="factory-badge">{stateLabel(discussion.state)}</span
        ></summary
      >
      <p class="factory-subtle">
        {t('factory.assignment.briefRevision', {
          revision: discussion.brief_revision,
        })}
        {#if discussion.cutoff}
          · {t('factory.board.cutoff', { time: timestamp(discussion.cutoff) })}
        {/if}
      </p>
      {#if discussion.criteria}<p>{discussion.criteria}</p>{/if}
      {#if discussion.evidence}<p>{discussion.evidence}</p>{/if}
      <ul class="roster">
        {#each discussion.participants as item (item.participant_id)}
          <li>
            <span>{identify(item.participant_id)}</span>
            {#if item.model}<ModelId id={item.model} />{/if}
            <span class="factory-subtle"
              >{memberStatus(item)}
              {#if item.active === 0}
                · {t('factory.board.inactive')}{/if}
            </span>
          </li>
        {/each}
      </ul>
      {#if discussion.state === 'independent'}
        <p>{t('factory.board.private')}</p>
      {/if}
      {#if discussion.duplicate_models?.length}
        <Banner variant="warn"
          >{t('factory.board.duplicates', {
            models: discussion.duplicate_models.join(', '),
          })}</Banner
        >
      {/if}
      {#if discussion.gaps}
        <Banner variant="warn">{discussion.gaps}</Banner>
      {/if}
      {#each discussion.entries as item (item.id)}
        {@const original = discussion.entries.find(
          (entry) => entry.id === item.reply_to,
        )}
        <article>
          <div class="author">
            <strong>{name(item.author_id)}</strong>
            <span class="factory-badge">{kindLabel(item.kind)}</span>
            {#if item.model}
              <ModelId id={item.model} />
            {:else}
              <span class="factory-subtle"
                >{t('factory.board.unknownModel')}</span
              >
            {/if}
            <span class="factory-subtle">{timestamp(item.created_at)}</span>
          </div>
          {#if item.quote}
            <blockquote>
              {name(item.quoted_author_id)} · {item.quote}
            </blockquote>
          {:else if original}
            <blockquote>
              {name(original.author_id)} · {original.text}
            </blockquote>
          {/if}
          <MarkdownContent source={item.text} class="msg-markdown" />
          {#if item.evidence}
            <strong>{t('factory.result.evidence')}</strong>
            <MarkdownContent source={item.evidence} class="msg-markdown" />
          {/if}
          {#if item.mentions?.length}
            <span class="factory-subtle"
              >{t('factory.board.mentions', {
                names: item.mentions.map(name).join(', '),
              })}</span
            >
          {/if}
          <details>
            <summary>{t('factory.board.source')}</summary>
            {#if item.run_id}<p class="factory-mono">{item.run_id}</p>{/if}
            {#if item.model_request_id}<p class="factory-mono">
                {item.model_request_id}
              </p>{/if}
            {#if item.generation_id}
              <p class="factory-mono">{item.generation_id}</p>
              {#if person(item.author_id)?.sessions?.some((session) => session.generation_id === item.generation_id)}
                <Button
                  onClick={() =>
                    openParticipant(item.author_id, item.generation_id)}
                >
                  {t('factory.chat.openSession')}
                </Button>
              {/if}
            {/if}
          </details>
        </article>
      {/each}
      {#if discussion.next_after}
        <Button
          disabled={pending}
          onClick={() =>
            (entryPages[discussion.id] = (entryPages[discussion.id] ?? 1) + 1)}
        >
          {t('factory.board.moreEntries')}
        </Button>
      {/if}
    </details>
  {/each}
  {#if more}
    <Button disabled={pending} onClick={() => pages++}
      >{t('factory.board.more')}</Button
    >
  {/if}
</details>

<style>
  .board {
    margin-top: 14px;
    padding: 16px;
    background: var(--surface);
    border-radius: var(--r-lg);
  }
  summary {
    cursor: pointer;
    font-size: 15px;
    font-weight: 600;
  }
  .discussion,
  article {
    margin-top: 12px;
    padding-top: 12px;
    border-top: 1px solid var(--border);
  }
  .discussion summary {
    font-size: 14px;
  }
  article {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 8px;
    padding-bottom: 8px;
  }
  article summary {
    font-size: 13px;
    font-weight: 500;
    color: var(--text-med);
  }
  p {
    margin: 8px 0;
  }
  .roster {
    list-style: none;
    padding: 0;
  }
  .author,
  li {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
    font-size: 13px;
  }
  blockquote {
    margin: 0;
    padding: 6px 10px;
    background: var(--surface-2);
    color: var(--text-med);
    border-radius: var(--r-sm);
    overflow: hidden;
    display: -webkit-box;
    -webkit-line-clamp: 3;
    -webkit-box-orient: vertical;
  }
</style>
