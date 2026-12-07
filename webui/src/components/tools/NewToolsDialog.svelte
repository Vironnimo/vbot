<script>
  // Asks which of the user's Agents get Tools vBot has not offered yet: a
  // built-in Tool of an update, the Tools of an installed or enabled
  // Extension, an added MCP connection (webui/settings.md -> New Tools).
  // Agents whose Tool access covers all Tools start selected, the others
  // unselected. The dialog waits while the user has another dialog open, so
  // it never interrupts a sign-in or a form. Closing it keeps the starting
  // choice, which changes no Agent, and marks the Tools as offered.

  import { onMount, untrack } from 'svelte';
  import { SvelteSet } from 'svelte/reactivity';

  import {
    acknowledgeNewTools,
    applyNewTools,
    listNewTools,
  } from '$lib/api.js';
  import { t } from '$lib/i18n.js';
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';
  import Checkbox from '../ui/Checkbox.svelte';
  import Modal from '../ui/Modal.svelte';
  import { hasOpenDialog, subscribeOpenDialogs } from '../ui/modalFocus.js';

  let {
    // Any change reads the new Tools again (their own changes and the
    // Agents').
    refreshToken = 0,
    // While true, nothing is read or shown (first-run setup).
    paused = false,
    onToast = () => {},
  } = $props();

  const titleId = 'new-tools-title';
  let offer = $state(null);
  const chosen = new SvelteSet();
  // The Agents whose starting choice is already set; a later read keeps the
  // user's choice for them.
  const seen = new SvelteSet();
  // Set once the dialog appears; its own Modal then counts as an open dialog.
  let shown = $state(false);
  let busy = $state(false);
  let error = $state('');
  let stopped = false;
  let reading = false;
  let readQueued = false;
  let dismissed = [];

  let visible = $derived(!paused && offer !== null && shown);
  let single = $derived(offer?.tools.length === 1);
  let title = $derived(
    !offer
      ? ''
      : single
        ? t('newTools.titleOne', { name: offer.tools[0].name })
        : t('newTools.titleMany', { count: offer.tools.length }),
  );

  $effect(() => {
    if (!paused) untrack(appear);
  });
  $effect(() => {
    void refreshToken;
    if (!paused) untrack(() => void read());
  });

  onMount(() => {
    const unsubscribe = subscribeOpenDialogs(appear);
    return () => {
      stopped = true;
      unsubscribe();
    };
  });

  // Shows a waiting offer unless the user has another dialog open.
  function appear() {
    if (!shown && !paused && offer !== null && !hasOpenDialog()) shown = true;
  }

  // One read runs at a time; a change arriving meanwhile reads once more.
  async function read() {
    readQueued = true;
    if (reading) return;
    reading = true;
    try {
      while (readQueued && !stopped) {
        readQueued = false;
        try {
          show(await listNewTools());
        } catch {
          // The next change reads again; nothing to offer meanwhile.
        }
      }
    } finally {
      reading = false;
    }
  }

  function show(result) {
    if (stopped || busy) return;
    if (!result?.tools?.length) {
      dismissed = [];
      hide();
      return;
    }
    if (result.tools.every((tool) => dismissed.includes(tool.name))) {
      hide();
      return;
    }
    for (const agent of result.agents) {
      if (seen.has(agent.id)) continue;
      seen.add(agent.id);
      if (agent.enabled) chosen.add(agent.id);
    }
    offer = result;
    appear();
  }

  function modeText(agent) {
    if (agent.mode === 'all') return t('newTools.modeAll');
    if (agent.mode === 'none') return t('newTools.modeNone');
    return t('newTools.modeSelected');
  }

  function toolSource(tool) {
    return tool.extension
      ? t('newTools.fromExtension', { name: tool.extension })
      : t('newTools.builtIn');
  }

  // The description's first sentence; the Tool's full text is for Agents.
  function summary(tool) {
    const text = (tool.description ?? '').trim();
    const end = text.search(/[.!?](\s|$)/);
    return end >= 0 ? text.slice(0, end + 1) : text;
  }

  function hide() {
    shown = false;
    offer = null;
    error = '';
    seen.clear();
    chosen.clear();
  }

  async function decide(closeOnly) {
    if (busy || !offer) return;
    const tools = offer.tools.map((tool) => tool.name);
    busy = true;
    error = '';
    try {
      if (closeOnly) await acknowledgeNewTools(tools);
      else
        await applyNewTools(
          tools,
          offer.agents
            .filter((agent) => chosen.has(agent.id))
            .map((agent) => agent.id),
        );
      if (!stopped) hide();
    } catch (failure) {
      if (stopped) return;
      if (closeOnly) {
        dismissed = tools;
        hide();
        onToast({ title: failure.message, variant: 'error' });
      } else error = failure.message;
    } finally {
      busy = false;
    }
    if (!stopped) void read();
  }
</script>

{#if visible}
  <Modal
    {title}
    description={offer.agents.length
      ? single
        ? t('newTools.helpOne')
        : t('newTools.helpMany')
      : t('newTools.noAgents')}
    labelledById={titleId}
    size="md"
    closeDisabled={busy}
    onClose={() => decide(true)}
    class="new-tools"
  >
    {#snippet body()}
      <div class="modal-body new-tools__body">
        <ul class="new-tools__tools">
          {#each offer.tools as tool (tool.name)}
            <li class="new-tools__tool">
              <span class="new-tools__tool-head">
                <code class="new-tools__tool-name">{tool.name}</code>
                <span class="new-tools__tool-source">{toolSource(tool)}</span>
              </span>
              {#if summary(tool)}
                <span class="new-tools__tool-summary">{summary(tool)}</span>
              {/if}
            </li>
          {/each}
        </ul>

        {#if offer.agents.length}
          <ul class="new-tools__agents" aria-label={t('newTools.agents')}>
            {#each offer.agents as agent (agent.id)}
              <li>
                <Checkbox
                  checked={chosen.has(agent.id)}
                  disabled={busy}
                  onChange={(checked) => {
                    if (checked) chosen.add(agent.id);
                    else chosen.delete(agent.id);
                  }}
                >
                  <span class="new-tools__agent">
                    <span class="new-tools__agent-name">{agent.name}</span>
                    <span class="new-tools__agent-mode">{modeText(agent)}</span>
                  </span>
                </Checkbox>
              </li>
            {/each}
          </ul>
        {/if}

        {#if error}
          <Banner variant="error" role="alert">{error}</Banner>
        {/if}
      </div>
    {/snippet}

    {#snippet footer()}
      <div class="modal-footer">
        {#if offer.agents.length}
          <Button variant="primary" loading={busy} onClick={() => decide(false)}
            >{t('common.save')}</Button
          >
        {:else}
          <Button variant="primary" loading={busy} onClick={() => decide(true)}
            >{t('common.close')}</Button
          >
        {/if}
      </div>
    {/snippet}
  </Modal>
{/if}

<style>
  .new-tools__body {
    display: grid;
    gap: var(--space-md);
  }

  .new-tools__tools,
  .new-tools__agents {
    list-style: none;
    margin: 0;
    padding: 0;
    display: grid;
    gap: var(--space-sm);
  }

  .new-tools__tools {
    max-height: 30vh;
    overflow-y: auto;
  }

  .new-tools__agents {
    padding-top: var(--space-sm);
    border-top: 1px solid var(--border-subtle);
    max-height: 40vh;
    overflow-y: auto;
  }

  .new-tools__tool {
    display: grid;
    gap: 2px;
  }

  .new-tools__tool-head {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: var(--space-sm);
  }

  .new-tools__tool-name,
  .new-tools__agent-name {
    color: var(--text-hi);
    font-weight: var(--fw-medium);
  }

  .new-tools__tool-source,
  .new-tools__tool-summary,
  .new-tools__agent-mode {
    color: var(--text-lo);
    font-size: var(--fs-body-sm);
  }

  .new-tools__tool-summary {
    display: -webkit-box;
    -webkit-line-clamp: 2;
    line-clamp: 2;
    -webkit-box-orient: vertical;
    overflow: hidden;
  }

  .new-tools__agent {
    display: grid;
    gap: 2px;
    text-align: left;
  }
</style>
