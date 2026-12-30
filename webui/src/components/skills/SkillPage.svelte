<script>
  // The page of one Skill package, opened in place of its collection: Back
  // and a breadcrumb to return, a header with where it lives, its status and
  // actions (Edit, Turn this skill off / Turn on, Pin, Delete; Edit and
  // Delete stay visible but disabled with the reason on a read-only
  // package), the
  // description as body text (the one place that shows it as content), who
  // created and last changed it and its last use, who gets it (editable),
  // requirement notes, its instructions and, for an editable package, its
  // history.
  import { t } from '$lib/i18n.js';
  import { tooltip } from '$lib/tooltip.js';
  import MarkdownContent from '../chat/MarkdownContent.svelte';
  import Badge from '../ui/Badge.svelte';
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';
  import CopyButton from '../ui/CopyButton.svelte';
  import StatusChip from '../ui/StatusChip.svelte';
  import TabList from '../ui/TabList.svelte';
  import SkillAccessSection from './SkillAccessSection.svelte';
  import SkillHistory from './SkillHistory.svelte';
  import { projectSwitchHint, skillDuplicateNotes } from './skillAccess.js';
  import { skillPageFacts } from './skillRecords.js';
  import {
    skillDiagnosticLines,
    skillInstructionBody,
    skillReadOnlyReason,
    skillSourceDetail,
    skillStatusLabel,
    skillStatusVariant,
  } from './skillsView.js';

  const noop = () => {};

  let {
    entry,
    collectionLabel = '',
    inspected = null,
    inspectLoading = false,
    inspectError = '',
    contentTab = 'instructions',
    agents = [],
    projects = [],
    inventory = [],
    busy = false,
    onBack = noop,
    onRetry = noop,
    onTab = noop,
    onEdit = noop,
    onDelete = noop,
    onSetDisabled = noop,
    onSetPinned = noop,
    onRevert = noop,
    onAgentAccess = noop,
    onShare = noop,
    onProjectSkills = noop,
  } = $props();

  let element = $state();
  let diagnostics = $derived(skillDiagnosticLines(entry));
  let duplicates = $derived(
    skillDuplicateNotes(entry, { inventory, agents, projects }),
  );
  let facts = $derived(skillPageFacts(entry));
  let contentTabs = $derived([
    { id: 'instructions', label: t('skills.instructions') },
    { id: 'original', label: t('skills.original') },
    ...(entry.editable_scope
      ? [{ id: 'history', label: t('skills.history') }]
      : []),
  ]);
  let showHistory = $derived(
    contentTab === 'history' && Boolean(entry.editable_scope),
  );

  export function focus() {
    element?.focus();
  }
</script>

<section
  class="skills-page"
  tabindex="-1"
  bind:this={element}
  aria-labelledby="skill-page-title"
>
  <nav class="skills-crumbs" aria-label={t('skills.page.breadcrumb')}>
    <Button
      variant="tertiary"
      icon
      class="skills-crumbs__back"
      ariaLabel={t('skills.page.backTo', { name: collectionLabel })}
      tooltip={t('skills.page.backHint')}
      onClick={onBack}
    >
      <svg
        width="16"
        height="16"
        viewBox="0 0 16 16"
        fill="none"
        stroke="currentColor"
        stroke-width="1.5"
        stroke-linecap="round"
        stroke-linejoin="round"
        aria-hidden="true"><path d="M13 8H3m4.5-4.5L3 8l4.5 4.5" /></svg
      >
    </Button>
    <ol class="skills-crumbs__trail">
      <li>
        <button type="button" class="skills-crumbs__link" onclick={onBack}
          >{collectionLabel}</button
        >
      </li>
      <li class="skills-crumbs__current" aria-current="page">{entry.name}</li>
    </ol>
  </nav>
  <div class="skills-page-scroll">
    <header class="view-header skills-page-header">
      <div class="view-header__intro">
        <h2 id="skill-page-title" class="view-header__title skills-page-title">
          {entry.name}
        </h2>
        <p class="skills-page-meta">
          <span class="skills-page-source"
            >{skillSourceDetail(entry, agents, projects)}</span
          >
          <StatusChip variant={skillStatusVariant(entry)}
            >{skillStatusLabel(entry)}</StatusChip
          >
          {#if !entry.editable_scope}<span
              class="tooltip-anchor"
              use:tooltip={skillReadOnlyReason(entry)}
              ><Badge>{t('skills.readOnly')}</Badge></span
            >{/if}
          {#if entry.pinned}<Badge variant="info">{t('skills.pinned')}</Badge
            >{/if}
        </p>
      </div>
      <div class="view-header__actions">
        <Button
          variant="secondary"
          disabled={!entry.editable_scope ||
            busy ||
            inspectLoading ||
            inspected?.id !== entry.id}
          disabledReason={entry.editable_scope
            ? ''
            : skillReadOnlyReason(entry)}
          onClick={() => onEdit(entry)}>{t('skills.editInstructions')}</Button
        >
        {#if entry.disabled}
          <Button
            variant="secondary"
            disabled={busy}
            tooltip={entry.project_id ? projectSwitchHint(entry) : ''}
            onClick={() => onSetDisabled(entry, false)}
            >{entry.project_id
              ? t('skills.detail.turnOnCopy')
              : t('skills.detail.turnOn')}</Button
          >
        {:else}
          <Button
            variant="secondary"
            disabled={busy}
            tooltip={entry.project_id
              ? projectSwitchHint(entry)
              : t('skills.detail.turnOffHelp')}
            onClick={() => onSetDisabled(entry, true)}
            >{entry.project_id
              ? t('skills.detail.turnOffCopy')
              : t('skills.detail.turnOff')}</Button
          >
        {/if}
        {#if entry.editable_scope}
          <Button
            variant="secondary"
            icon
            class="skills-pin"
            disabled={busy}
            aria-pressed={entry.pinned ? 'true' : 'false'}
            ariaLabel={t('skills.pin.label', { name: entry.name })}
            tooltip={entry.pinned
              ? t('skills.pin.unpinHint')
              : t('skills.pin.pinHint')}
            onClick={() => onSetPinned(entry, !entry.pinned)}
          >
            <svg
              width="16"
              height="16"
              viewBox="0 0 16 16"
              fill="none"
              stroke="currentColor"
              stroke-width="1.3"
              stroke-linejoin="round"
              stroke-linecap="round"
              aria-hidden="true"
              ><path
                class="skills-pin__head"
                d="M10 1.8 14.2 6l-2 .9-2.6 2.6-.5 3.1L3.4 6.9l3.1-.5 2.6-2.6z"
              /><path d="M6.3 9.7 2 14" /></svg
            >
          </Button>
        {/if}
        <Button
          variant="danger"
          icon
          disabled={!entry.editable_scope || busy}
          disabledReason={entry.editable_scope
            ? ''
            : skillReadOnlyReason(entry)}
          ariaLabel={t('skills.deleteNamed', { name: entry.name })}
          tooltip={t('common.delete')}
          onClick={() => onDelete(entry)}
        >
          <svg
            width="16"
            height="16"
            viewBox="0 0 16 16"
            fill="none"
            stroke="currentColor"
            aria-hidden="true"
            ><path d="M2 4h12M6 4V2h4v2M4 4l1 10h6l1-10M7 6v6M9 6v6" /></svg
          >
        </Button>
      </div>
    </header>
    <p
      class="skills-page-description"
      class:skills-page-description--empty={!entry.description}
    >
      {entry.description || t('skills.noDescription')}
    </p>
    {#if facts.length}
      <dl class="skills-page-facts">
        {#each facts as fact (fact.id)}
          <div class="skills-page-fact" data-fact={fact.id}>
            <dt>{fact.label}</dt>
            <dd>{fact.value}</dd>
          </div>
        {/each}
      </dl>
    {/if}
    {#each duplicates as note, index (index)}
      <p class="skills-page-note">{note}</p>
    {/each}
    {#if entry.projectSelection?.active === false}
      <p class="skills-page-note">{projectSwitchHint(entry)}</p>
    {/if}
    {#if entry.disabled}
      <Banner variant="warn" class="skills-page-off"
        >{entry.project_id
          ? t('skills.detail.copyOffBanner')
          : t('skills.detail.offBanner')}</Banner
      >
    {:else if entry.status !== 'last_scanned'}
      <SkillAccessSection
        {entry}
        {agents}
        {projects}
        {inventory}
        {onAgentAccess}
        {onShare}
        {onProjectSkills}
      />
    {/if}
    {#if diagnostics.length}
      <div class="s-group skills-diagnostics">
        <details
          class="s-disclosure"
          open={['invalid', 'unavailable'].includes(entry.status)}
        >
          <summary>
            <span class="s-row-label">{t('skills.diagnosticsLabel')}</span>
            <span class="s-disclosure__meta"
              >{diagnostics.length === 1
                ? t('skills.diagnosticsOne')
                : t('skills.diagnosticsMany', {
                    count: diagnostics.length,
                  })}</span
            >
          </summary>
          <ul class="s-disclosure__body">
            {#each diagnostics as line, index (index)}<li>
                {line}
              </li>{/each}
          </ul>
        </details>
      </div>
    {/if}
    <div class="skills-content-head">
      <TabList
        items={contentTabs}
        value={contentTab}
        idPrefix="skill-content"
        ariaLabel={t('skills.contentView')}
        onChange={onTab}
      />
      {#if inspected && !showHistory}<CopyButton
          text={inspected.content}
          label={t('skills.copyContent')}
        />{/if}
    </div>
    <div
      class="skills-content"
      role="tabpanel"
      id={`skill-content-panel-${contentTab}`}
      aria-labelledby={`skill-content-tab-${contentTab}`}
      tabindex="0"
    >
      {#if showHistory}{#key entry.ownerBinding?.expected_incarnation}<SkillHistory
            {entry}
            {busy}
            onRevert={(revision) => onRevert(entry, revision)}
          />{/key}
      {:else if inspectLoading && !inspected}<Banner variant="neutral"
          >{t('skills.loadingContent')}</Banner
        >
      {:else if inspectError}<Banner variant="error" role="alert"
          >{inspectError}<Button variant="secondary" onClick={onRetry}
            >{t('common.retry')}</Button
          ></Banner
        >
      {:else if inspected}
        {#if contentTab === 'original'}<pre>{inspected.content}</pre>
        {:else}<MarkdownContent
            class="msg-markdown md-document"
            source={skillInstructionBody(inspected.content)}
          />{/if}
      {/if}
    </div>
  </div>
</section>
