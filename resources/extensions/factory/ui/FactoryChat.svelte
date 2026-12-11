<script>
  import { onMount, tick } from 'svelte';
  import { t, activeLocaleTag } from '@vbot/extension-sdk/lib/i18n.js';
  import { formatDateTimeInApplicationZone } from '@vbot/extension-sdk/lib/dateTimePrefs.svelte.js';
  import Button from '@vbot/extension-sdk/ui/Button.svelte';
  import Dropdown from '@vbot/extension-sdk/ui/Dropdown.svelte';
  import SessionEmbed from '@vbot/extension-sdk/ui/SessionEmbed.svelte';
  import MarkdownContent from '@vbot/extension-sdk/ui/MarkdownContent.svelte';
  import { newRequestId, failureText } from './presentation.js';

  let { model, projectId, inactive = false, onSent } = $props();
  let chat = $state(null);
  let topicId = $state('');
  let fresh = $state(false);
  let draftTarget = $state('');
  let draftKey = $state('');
  let historical = $state(false);
  let error = $state('');
  let log = $state(null);
  let request = 0;
  let disposed = false;
  let historyPages = 1;

  const name = $derived(chat?.member_name || t('factory.chat.leader'));
  const binding = $derived(
    historical ? chat?.previous_session_binding : chat?.session_binding,
  );
  const closed = $derived(chat?.topic?.state === 'closed');
  const available = $derived(
    !inactive && !closed && chat?.profile_available !== false,
  );
  const topics = $derived(
    (chat?.topics ?? []).map((topic) => ({
      value: topic.id,
      label: topic.title || topic.id,
      secondaryLabel: topic.created_at
        ? formatDateTimeInApplicationZone(topic.created_at, activeLocaleTag(), {
            dateStyle: 'short',
            timeStyle: 'medium',
          })
        : '',
    })),
  );
  const showPosts = $derived(
    chat?.historical && (historical || (!binding && !draftTarget)),
  );

  async function refresh() {
    const version = ++request;
    const args = {
      project_id: projectId,
      ...(fresh ? { new_topic: true } : topicId ? { topic_id: topicId } : {}),
    };
    try {
      const value = await model.call('conversation.get', args);
      for (let page = 1; page < historyPages && value?.before; page++) {
        const older = await model.call('conversation.get', {
          project_id: projectId,
          topic_id: value.topic.id,
          before: value.before,
        });
        value.posts = [...older.posts, ...value.posts];
        value.before = older.before;
      }
      if (disposed || version !== request) return;
      error = '';
      // The owner can publish a topic before Chat accepts the first input.
      // Keep the draft and its retry identity until the host acknowledges it.
      if (draftTarget) {
        chat = {
          ...chat,
          ...(topicId && topicId === value.topic?.id
            ? { topic: value.topic, posts: value.posts, before: value.before }
            : {}),
          failure: value.failure,
          topics: value.topics,
          profile_available: value.profile_available,
        };
        return;
      }
      const follow =
        !log || log.scrollHeight - log.clientHeight - log.scrollTop < 48;
      chat = value;
      topicId = value.topic?.id || '';
      if (value.draft_target && !value.writable) {
        draftTarget = value.draft_target;
        draftKey ||= topicId || projectId;
      }
      await tick();
      if (follow && log) log.scrollTop = log.scrollHeight;
    } catch (cause) {
      if (!disposed && version === request) error = failureText(cause);
    }
  }

  onMount(() => {
    void refresh();
    const off = model.client.onInvalidation(({ change } = {}) => {
      if (
        !change ||
        ['topics', 'factories', 'members', 'agents'].includes(change.resource)
      )
        void refresh();
    });
    return () => {
      disposed = true;
      off();
    };
  });

  async function resolved({ topic_id, ...address }) {
    if (disposed || !topic_id || !draftTarget) return;
    fresh = false;
    draftTarget = '';
    draftKey = '';
    topicId = topic_id;
    chat = {
      ...chat,
      topic: { id: topicId },
      writable: true,
      session_binding: address,
    };
    await refresh();
    if (!disposed && topicId === topic_id) await onSent?.();
  }

  async function stopDiscussion() {
    const id = topicId;
    if (!id) return;
    try {
      await model.call('conversation.stop', {
        project_id: projectId,
        topic_id: id,
      });
      if (!disposed && topicId === id) await refresh();
    } catch (cause) {
      if (!disposed && topicId === id) error = failureText(cause);
    }
  }

  function selectTopic(id) {
    if (id && id === topicId) return;
    chat = null;
    historical = false;
    topicId = id;
    fresh = !id;
    draftTarget = '';
    draftKey = fresh ? newRequestId() : '';
    historyPages = 1;
    error = '';
    void refresh();
  }
</script>

<section class="chat" aria-label={t('factory.chat.title', { name })}>
  <header>
    <div class="chat-heading">
      <h2>{t('factory.chat.title', { name })}</h2>
      {#if topics.length > 1 || (topics.length && !topicId)}
        <Dropdown
          ariaLabel={t('factory.chat.history')}
          panelMinWidth={320}
          options={topicId
            ? topics
            : [{ value: '', label: t('factory.chat.new') }, ...topics]}
          value={topicId}
          onOpenChange={model.pickerOpen}
          onValueChange={selectTopic}
        />
      {:else if chat?.topic?.title}<span>{chat.topic.title}</span>{/if}
    </div>
    <div class="actions">
      {#if (chat?.historical || chat?.previous_session_binding) && (chat?.session_binding || draftTarget)}
        <Button variant="tertiary" onClick={() => (historical = !historical)}
          >{historical
            ? t('factory.chat.title', { name })
            : t('factory.chat.historical')}</Button
        >
      {/if}
      {#if !historical && chat?.topic?.state === 'open' && !inactive && (chat?.replying || chat.posts?.at(-1)?.author === 'user')}
        <Button variant="danger" onClick={stopDiscussion}
          >{t('factory.chat.stop')}</Button
        >
      {/if}
      {#if !binding && !chat?.session_binding && showPosts && chat?.session}
        <Button
          variant="tertiary"
          onClick={() => model.client.openSession(chat.session)}
          >{t('factory.chat.openSession')}</Button
        >
      {/if}
      {#if chat?.topic}
        <Button variant="tertiary" onClick={() => selectTopic('')}
          >{t('factory.chat.new')}</Button
        >
      {/if}
    </div>
  </header>

  {#if showPosts}
    <div class="history">
      <p role="status">{t('factory.chat.historical')}</p>
      <div class="messages md-chat" role="log" bind:this={log}>
        {#if chat?.before}
          <Button
            variant="tertiary"
            onClick={() => {
              historyPages++;
              void refresh();
            }}>{t('factory.chat.earlier')}</Button
          >
        {/if}
        {#each chat?.posts || [] as post (post.id)}
          <div class:user={post.author === 'user'} class="bubble">
            {#if post.author_name && post.author !== 'member:' + chat.topic?.direct_member_id}
              <small class="bubble-author">{post.author_name}</small>
            {/if}
            {#if post.evidence}<strong class="bubble-outcome"
                >{t('factory.chat.outcome')}</strong
              >{/if}
            {#if post.author === 'user'}
              <p>{post.text}</p>
            {:else}
              <MarkdownContent class="msg-markdown" source={post.text} />
            {/if}
            {#if post.evidence}
              <MarkdownContent
                class="msg-markdown"
                source={String(post.evidence)}
              />
            {/if}
          </div>
        {/each}
      </div>
    </div>
  {/if}
  {#if !historical && draftTarget && available}
    <div class="native">
      <SessionEmbed
        client={model.client}
        writable
        {draftTarget}
        {draftKey}
        presentation="compact"
        onResolved={resolved}
      />
    </div>
  {:else if binding}
    <div class="native">
      <SessionEmbed
        client={model.client}
        groupId={binding.group_id}
        participantId={binding.participant_id}
        generationId={binding.generation_id}
        writable={!historical && available && chat?.writable === true}
        presentation="compact"
      />
    </div>
  {/if}

  {#if closed}
    <p role="status">{t('factory.chat.stopped')}</p>
  {:else if !binding && chat?.replying}
    <p role="status">{t('factory.chat.replying', { name })}</p>
  {/if}
  {#if chat?.failure === 'delivery_uncertain'}
    <p role="alert">{t('factory.chat.deliveryUncertain')}</p>
  {/if}
  {#if chat?.profile_available === false}
    <p role="status">{t('factory.chat.profileUnavailable')}</p>
  {/if}
  {#if error}
    <p role="alert">
      {error}
      <Button variant="tertiary" onClick={refresh}>{t('common.retry')}</Button>
    </p>
  {/if}
</section>

<style>
  .chat {
    flex: 1;
    min-height: 0;
    border: 1px solid var(--border);
    border-radius: 12px;
    background: var(--surface);
    min-width: 0;
    display: flex;
    flex-direction: column;
  }
  header {
    display: flex;
    align-items: center;
    gap: 12px;
    justify-content: space-between;
    padding: 12px 16px;
    flex-shrink: 0;
  }
  header {
    border-bottom: 1px solid var(--border);
  }
  .chat-heading {
    min-width: 0;
    display: grid;
    gap: 2px;
  }
  h2 {
    font-size: 15px;
    margin: 0;
  }
  header,
  .actions {
    flex-wrap: wrap;
  }
  .actions {
    display: flex;
    align-items: center;
    gap: 6px;
  }
  header span {
    color: var(--text-med);
    font-size: 12px;
    overflow-wrap: anywhere;
  }
  .messages {
    flex: 1;
    min-height: 0;
    overflow-y: auto;
    padding: 16px 20px;
    display: flex;
    flex-direction: column;
    gap: 16px;
  }
  .bubble {
    align-self: flex-start;
    width: 100%;
    min-width: 0;
    overflow-wrap: anywhere;
  }
  .bubble-author {
    display: block;
    margin-bottom: 4px;
    color: var(--text-med);
  }
  .bubble-outcome {
    display: block;
    margin-bottom: 4px;
  }
  .user {
    align-self: flex-end;
    width: auto;
    max-width: 85%;
    background: var(--bg);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 8px 14px;
    font-size: var(--fs-chat-prose, 14.5px);
    line-height: 1.5;
  }
  .user p {
    white-space: pre-wrap;
    margin: 0;
  }
  .native,
  .history {
    flex: 1;
    min-height: 0;
    min-width: 0;
    overflow: auto;
  }
  .history {
    display: flex;
    flex-direction: column;
  }
  .chat-heading :global(.dropdown) {
    max-width: min(20rem, 55vw);
  }
  p[role] {
    margin: 8px 16px;
    font-size: 13px;
    flex-shrink: 0;
  }
</style>
