<script>
  import { onMount } from 'svelte';
  import Dropdown from '@vbot/extension-sdk/ui/Dropdown.svelte';
  import McpCatalogItem from './McpCatalogItem.svelte';
  import { t } from '@vbot/extension-sdk/lib/i18n.js';
  import Banner from '@vbot/extension-sdk/ui/Banner.svelte';
  import Button from '@vbot/extension-sdk/ui/Button.svelte';
  import EmptyState from '@vbot/extension-sdk/ui/EmptyState.svelte';
  import Modal from '@vbot/extension-sdk/ui/Modal.svelte';
  import StatusChip from '@vbot/extension-sdk/ui/StatusChip.svelte';
  import TextField from '@vbot/extension-sdk/ui/TextField.svelte';
  let { state: panelState, controller, status, client } = $props();
  let capabilityQuery = $state('');
  let agents = $state([]);
  let agentError = $state('');
  let loadingAgents = $state(true);
  let inspector = $derived(panelState.inspector);
  let reading = $derived(Boolean(inspector?.preview?.loading));
  let agent = $derived(inspector?.agent ?? '');
  let categories = $derived([
    { value: 'tool', label: t('mcp.tools'), field: 'tools' },
    { value: 'resource', label: t('mcp.resources'), field: 'resources' },
    {
      value: 'template',
      label: t('mcp.templates'),
      field: 'resource_templates',
    },
    { value: 'prompt', label: t('mcp.serverPrompts'), field: 'prompts' },
  ]);
  let category = $derived(
    categories.find((item) => item.value === inspector?.kind) ?? categories[0],
  );

  // A refresh can move items. Their inputs and preview stay with the item.
  function itemKey(items, item, index) {
    const identity = item.uri ?? item.uriTemplate ?? item.name;
    const repeats = items
      .slice(0, index)
      .filter(
        (other) => (other.uri ?? other.uriTemplate ?? other.name) === identity,
      ).length;
    return `${category.value}:${repeats}:${identity}`;
  }

  function inspect(params = {}) {
    return controller.inspect(inspector.id, {
      agent,
      kind: category.value,
      ...params,
    });
  }

  onMount(() => {
    // The roster supplies addresses only. The server resolves effective
    // access for one selected Agent, including Project overrides.
    void Promise.allSettled([
      client.services.query('agent.list'),
      client.services.query('project.list', { include_scan: true }),
    ]).then(([identities, projects]) => {
      loadingAgents = false;
      agents = [
        ...(identities.value?.agents ?? []).map(({ id, name }) => ({
          value: id,
          label: name || id,
          secondaryLabel: name && name !== id ? id : '',
        })),
        ...(projects.value?.projects ?? []).flatMap((project) =>
          (project.scan?.team ?? []).map((member) => ({
            value: member.agent_id + '@' + project.project_id,
            label: member.agent_id + '@' + project.project_id,
            disabled: member.available === false,
          })),
        ),
      ];
      agentError = identities.reason?.message ?? projects.reason?.message ?? '';
    });
  });
</script>

{#if panelState.inspector}
  <Modal
    title={t('mcp.inspectTitle', {
      name: panelState.inspector.id,
    })}
    description={t('mcp.accessHelp')}
    size="lg"
    onClose={controller.closeInspector}
    class="mcp-modal"
  >
    {#snippet body()}
      <div class="modal-body mcp-inspector">
        <div class="mcp-inspector__access">
          <Dropdown
            ariaLabel={t('mcp.inspectAgent')}
            options={[{ value: '', label: t('mcp.pickAgent') }, ...agents]}
            value={agent}
            placeholder={loadingAgents
              ? t('common.loading')
              : agents.length
                ? t('mcp.pickAgent')
                : t('mcp.noAgents')}
            disabled={!agents.length || reading}
            onValueChange={(value) =>
              inspect({
                agent: value,
                query: inspector.query,
                offset: inspector.offset,
              })}
          />
          {#if inspector.data?.agent_access}
            <StatusChip
              variant={inspector.data.agent_access.allowed ? 'success' : 'warn'}
            >
              {inspector.data.agent_access.allowed
                ? t('mcp.accessAllowed', { agent })
                : t('mcp.accessDenied', { agent })}
            </StatusChip>
          {/if}
        </div>
        {#if agentError}<Banner variant="warn">{agentError}</Banner>{/if}
        <Dropdown
          ariaLabel={t('mcp.inspectKind')}
          options={categories.map(({ value, label, field }) => ({
            value,
            label,
            secondaryLabel: String(inspector.data?.counts?.[field] ?? ''),
          }))}
          value={category.value}
          disabled={reading}
          onValueChange={(kind) => {
            capabilityQuery = '';
            void inspect({ kind });
          }}
        />
        <form
          class="mcp-capability-search"
          onsubmit={(event) => {
            event.preventDefault();
            if (!reading)
              void inspect({
                query: capabilityQuery,
              });
          }}
        >
          <TextField
            ariaLabel={t('mcp.searchItems', { category: category.label })}
            placeholder={t('mcp.searchItems', { category: category.label })}
            value={capabilityQuery}
            onInput={(value) => {
              capabilityQuery = value;
            }}
          />
          <Button type="submit" variant="secondary" disabled={reading}
            >{t('common.search')}</Button
          >
          <Button
            variant="secondary"
            disabled={reading}
            onClick={() => {
              capabilityQuery = '';
              void inspect();
            }}>{t('mcp.showAll')}</Button
          >
        </form>
        {#if panelState.inspector.loading}
          <Banner variant="neutral" role="status">{t('common.loading')}</Banner>
        {:else if panelState.inspector.error}
          <Banner variant="error" role="alert">
            {panelState.inspector.error}
            <Button
              variant="secondary"
              onClick={() =>
                inspect({
                  query: panelState.inspector.query,
                  offset: panelState.inspector.offset,
                })}>{t('common.retry')}</Button
            >
          </Banner>
        {:else if panelState.inspector.data}
          {@const catalog = panelState.inspector.data}
          {@const items = catalog[category.field] ?? []}
          {@const current =
            panelState.connections.find((item) => item.id === catalog.id) ??
            catalog}
          <div class="mcp-heading">
            {#if catalog.catalog_available}
              <h4>
                {t('mcp.availableItems', {
                  category: category.label,
                  count: catalog.total,
                })}
              </h4>
            {/if}
            <span class="mcp-inspector__state">
              <StatusChip variant={status(current)?.variant ?? 'neutral'}
                >{status(current)?.label ?? t('mcp.disabledState')}</StatusChip
              >
            </span>
          </div>
          {#if !catalog.catalog_available}
            <EmptyState
              density="compact"
              title={t('mcp.catalogMissing')}
              description={t('mcp.catalogMissingHint')}
            />
          {:else}
            {#if current.state !== 'connected'}
              <Banner variant="warn">{t('mcp.catalogStale')}</Banner>
            {/if}
            {#if !items.length}
              <EmptyState
                density="compact"
                title={t('mcp.noItemsFound')}
                description={t('mcp.noItemsFoundHint')}
              />
            {:else if category.value === 'tool'}
              <ul class="mcp-capability-list">
                {#each items as tool (tool.target)}
                  <li>
                    <strong>{tool.name}</strong>
                    {#if tool.allowed === false}
                      <StatusChip variant="warn"
                        >{t('mcp.toolDenied')}</StatusChip
                      >
                    {/if}
                    <p>
                      {tool.description.slice(0, 160)}{tool.description.length >
                      160
                        ? '…'
                        : ''}
                    </p>
                    {#if tool.description.length > 160}
                      <details>
                        <summary>{t('mcp.fullDescription')}</summary>
                        <p class="mcp-guidance">{tool.description}</p>
                      </details>
                    {/if}
                    {#if tool.inputSchema}
                      <details>
                        <summary>{t('mcp.toolSchema')}</summary>
                        <pre class="mcp-guidance">{JSON.stringify(
                            tool.inputSchema,
                            null,
                            2,
                          )}</pre>
                      </details>
                    {/if}
                  </li>
                {/each}
              </ul>
            {:else}
              <p>{t('mcp.readHelp')}</p>
              <ul class="mcp-capability-list">
                {#each items as item, index (itemKey(items, item, index))}
                  <McpCatalogItem
                    kind={category.value}
                    {item}
                    itemKey={itemKey(items, item, index)}
                    {inspector}
                    enabled={current.configuration.enabled}
                    {controller}
                  />
                {/each}
              </ul>
            {/if}
            {#if catalog.previous_offset != null || catalog.next_offset != null}
              <div class="mcp-actions">
                <Button
                  variant="secondary"
                  disabled={reading || catalog.previous_offset == null}
                  onClick={() =>
                    inspect({
                      query: panelState.inspector.query,
                      offset: catalog.previous_offset,
                    })}>{t('common.previous')}</Button
                >
                <Button
                  variant="secondary"
                  disabled={reading || catalog.next_offset == null}
                  onClick={() =>
                    inspect({
                      query: panelState.inspector.query,
                      offset: catalog.next_offset,
                    })}>{t('common.next')}</Button
                >
              </div>
            {/if}
            {#if catalog.instructions}
              <details>
                <summary>{t('mcp.serverGuidance')}</summary>
                <p class="mcp-guidance">{catalog.instructions}</p>
              </details>
            {/if}
          {/if}
        {/if}
      </div>
    {/snippet}
  </Modal>
{/if}
