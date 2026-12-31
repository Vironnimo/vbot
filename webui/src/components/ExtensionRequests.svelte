<script module>
  const loadDialog = () => import('./ExtensionRequestDialog.svelte');
</script>

<script>
  import { onMount } from 'svelte';
  import { listExtensionRequests } from '$lib/api.js';
  import { PENDING_INPUTS_RESOURCE } from '$lib/extensionInputs.js';
  import { t } from '$lib/i18n.js';
  import LazyContent from './ui/LazyContent.svelte';

  let { subscribeInvalidations = null, onNoticeChange = null } = $props();
  let requests = $state([]);
  let selected = $state(null);
  let error = $state('');
  let readFailed = $state(false);
  let stopped = false;
  // One read runs at a time; a request arriving meanwhile runs once more
  // afterwards, so the last read always follows the newest change.
  let loading = false;
  let loadQueued = false;
  let answeredDuringRead = [];

  // Unanswered requests stay in the app-wide toast stack, without a close.
  let waiting = $derived(requests.length);
  $effect(() => {
    if (!waiting && readFailed) {
      onNoticeChange?.({
        id: 'extension-requests',
        variant: 'warn',
        message: t('extensions.inputReadFailed'),
        actions: [{ label: t('common.retry'), onClick: refresh }],
      });
      return;
    }
    onNoticeChange?.(
      waiting
        ? {
            id: 'extension-requests',
            variant: 'warn',
            message:
              waiting === 1
                ? t('extensions.inputWaitingOne')
                : t('extensions.inputWaiting', { count: waiting }),
            actions: [
              {
                label: t('extensions.reviewInput'),
                variant: 'primary',
                onClick: () => review(requests[0]),
              },
            ],
          }
        : null,
    );
  });

  // An Extension publishes a pending-inputs change whenever its list gains or
  // loses an entry, so the list is read only then. A global invalidation (reconnect, Extension reload, enable or disable) reads it too;
  // other Extension changes cannot alter it.
  function onInvalidation({ owner, change }) {
    if (
      (owner == null && !change) ||
      change?.resource === PENDING_INPUTS_RESOURCE
    )
      void refresh();
  }

  async function refresh() {
    loadQueued = true;
    if (loading) return;
    loading = true;
    try {
      while (loadQueued && !stopped) {
        loadQueued = false;
        try {
          const result = await listExtensionRequests();
          if (stopped) return;
          // Preserve newly discovered requests, but never reopen one answered
          // after this read began. A later read may reuse the same id.
          requests = result.requests.filter(
            (item) =>
              !answeredDuringRead.some((done) => sameRequest(item, done)),
          );
          readFailed = false;
          if (selected && !requests.some((item) => sameRequest(item, selected)))
            selected = null;
        } catch (failure) {
          if (stopped) return;
          readFailed = true;
          if (selected) error = failure.message;
        } finally {
          answeredDuringRead = [];
        }
      }
    } finally {
      loading = false;
    }
  }

  $effect(() => subscribeInvalidations?.(onInvalidation));

  onMount(() => {
    void refresh();
    return () => {
      stopped = true;
    };
  });

  function sameRequest(current, request) {
    return (
      current != null &&
      current.extension === request.extension &&
      current.id === request.id
    );
  }

  function review(request) {
    selected = request;
    error = '';
  }

  function answered(request) {
    if (loading)
      answeredDuringRead.push({ extension: request.extension, id: request.id });
    requests = requests.filter((item) => !sameRequest(item, request));
    if (sameRequest(selected, request)) selected = null;
  }
</script>

{#if selected}
  {#key selected}
    <LazyContent load={loadDialog}>
      {#snippet children(Dialog)}
        <Dialog
          {selected}
          bind:error
          onClose={() => (selected = null)}
          onAnswered={answered}
        />
      {/snippet}
    </LazyContent>
  {/key}
{/if}
