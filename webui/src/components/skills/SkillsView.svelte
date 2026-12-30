<script>
  import '../../styles/settings.css';
  import '$lib/i18n/installViews.js';
  import SecondaryPane from '../ui/SecondaryPane.svelte';
  import { getAbortSignal, tick, untrack } from 'svelte';
  import { inspectSkill } from '$lib/api.js';
  import { createSkillInventory } from './inventory.svelte.js';
  import { createSkillInspection } from './inspection.svelte.js';
  import { t } from '$lib/i18n.js';
  import { createStandaloneNavigation } from '$lib/navigation.svelte.js';
  import { isImeComposing } from '$lib/keyboard.js';
  import Dropdown from '../Dropdown.svelte';
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';
  import ContextMenu from '../ui/ContextMenu.svelte';
  import { contextMenuAnchor } from '../ui/contextMenu.js';
  import TextField from '../ui/TextField.svelte';
  import AgentSkillsPanel from './AgentSkillsPanel.svelte';
  import LibrarianSection from './LibrarianSection.svelte';
  import SkillAddMenu from './SkillAddMenu.svelte';
  import SkillArchiveList from './SkillArchiveList.svelte';
  import SkillCollectionNav from './SkillCollectionNav.svelte';
  import SkillDialogs from './SkillDialogs.svelte';
  import SkillDirectoryEditor from './SkillDirectoryEditor.svelte';
  import SkillInstallDialog from './SkillInstallDialog.svelte';
  import SkillLibraryList from './SkillLibraryList.svelte';
  import SkillOverview from './SkillOverview.svelte';
  import SkillPage from './SkillPage.svelte';
  import SkillSelectionPanel from './SkillSelectionPanel.svelte';
  import { createSkillActions } from './actions.svelte.js';
  import {
    projectSkillView,
    projectionSkillRows,
    skillAccessOf,
  } from './skillAccess.js';
  import {
    agentRowMenu,
    archivedRowMenu,
    libraryRowMenu,
    projectRowMenu,
  } from './skillMenus.js';
  import { filterArchivedSkills } from './skillRecords.js';
  import {
    ARCHIVED_COLLECTION,
    filterSkills,
    LIBRARY_SCOPES,
    matchesSkillScope,
    OVERVIEW,
    SKILL_PAGE_SIZE,
    skillCollectionText,
    skillCollections,
  } from './skillsView.js';
  import './skills.css';

  // The Skills manager: collection navigation (library filters, archived
  // Skills, Agents, Projects) beside one content area. The content shows the
  // collection page (the package list, the archived packages, or an Agent's /
  // Project's Skill selection) or, in its place, the page of one package;
  // returning restores the collection page's scroll position, filters and
  // focused row. The server owns precedence and write scopes; skill.inventory
  // projects the effective access this view presents and edits.
  //
  // Its place: `[collection]` for a collection page, `[collection, skillId]`
  // for a package page, `['directories']` for the Skill folders. Filters,
  // search and content tabs are not places.

  const noop = () => {};

  let {
    navigation = createStandaloneNavigation(),
    settings = null,
    onSettingsCommit = noop,
    onToast = noop,
    // Opens a Session in Chat (a Librarian pass opens the Librarian's).
    onOpenSession = noop,
    skillsRefreshToken = 0,
    agentsRefreshToken = 0,
    projectsRefreshToken = 0,
  } = $props();

  const catalog = createSkillInventory(
    () => [skillsRefreshToken, agentsRefreshToken, projectsRefreshToken],
    reconcileCollection,
  );
  const { loadInventory, loadUsage } = catalog;
  const {
    inventory,
    inventoryWithUsage,
    archived,
    unavailableArchives,
    agents,
    projects,
    staleShared,
    policyDiagnostics,
    loading,
    loaded,
    loadError,
    usageError,
    overviewVersion,
  } = $derived(catalog);
  const inspection = createSkillInspection(loadInventory);

  let scope = $state(OVERVIEW);
  let returnScope = OVERVIEW;
  let statusFilter = $state('all');
  let searchQuery = $state('');
  let page = $state(0);
  let selectedId = $state(null);
  let contentTab = $state('instructions');

  let showDirectories = $state(false);
  let directoryError = $state('');
  let showInstall = $state(false);
  let installScope = $state('global');

  let viewElement = $state();
  let collectionTitle = $state();
  let skillPage = $state();
  let list = $state();
  let addMenu = $state();
  let resultsElement = $state();
  let directoryEditor = $state();

  let pendingInstallSelection = null;
  // The collection page's scroll offset when a package page replaced it.
  let returnScrollTop = null;
  let overviewOpener = null;
  // The package opened last from the library, marked when returning.
  let lastOpenedId = $state(null);
  // The open row context menu (components/ui/ContextMenu.svelte), or null.
  let menu = $state(null);
  // The content tab the next opened package page starts on, when a link
  // asked for one (the Librarian's changes open a Skill's history).
  let pendingContentTab = null;

  const actions = createSkillActions({
    get inventory() {
      return inventory;
    },
    get agents() {
      return agents;
    },
    get inspected() {
      return inspection.inspected;
    },
    get onToast() {
      return onToast;
    },
    get loadInventory() {
      return loadInventory;
    },
  });

  let collections = $derived(
    skillCollections(
      inventory,
      agents,
      projects,
      unavailableArchives.length ? null : archived,
    ),
  );
  let collection = $derived(collections.find((item) => item.key === scope));
  let collectionText = $derived(skillCollectionText(collection));
  let isLibrary = $derived(LIBRARY_SCOPES.includes(scope));
  let isOverview = $derived(scope === OVERVIEW);
  let isArchive = $derived(scope === ARCHIVED_COLLECTION);
  let scopeAgent = $derived(
    collection?.section === 'agents'
      ? agents.find((agent) => agent.id === collection.id)
      : null,
  );
  let scopeProject = $derived(
    collection?.section === 'projects'
      ? projects.find((project) => project.project_id === collection.id)
      : null,
  );
  let projectView = $derived(
    scopeProject
      ? projectSkillView(projectionSkillRows(scopeProject, inventory))
      : null,
  );
  let filtered = $derived(
    isLibrary
      ? filterSkills(inventory, searchQuery, scope, statusFilter, agents)
      : [],
  );
  let filteredArchived = $derived(
    isArchive ? filterArchivedSkills(archived, searchQuery, agents) : [],
  );
  let pageCount = $derived(
    Math.max(1, Math.ceil(filtered.length / SKILL_PAGE_SIZE)),
  );
  let currentPage = $derived(Math.min(page, pageCount - 1));
  let visibleSkills = $derived(
    filtered.slice(
      currentPage * SKILL_PAGE_SIZE,
      (currentPage + 1) * SKILL_PAGE_SIZE,
    ),
  );
  let selected = $derived(
    inventoryWithUsage.find((entry) => entry.id === selectedId) ?? null,
  );
  let statusOptions = $derived([
    { value: 'all', label: t('skills.filter.all') },
    { value: 'attention', label: t('skills.filter.attention') },
    { value: 'disabled', label: t('skills.status.disabled') },
    { value: 'available', label: t('skills.status.available') },
  ]);

  function clearSelection() {
    pendingInstallSelection = null;
    selectedId = null;
    inspection.clear();
  }

  function changeScope(next) {
    menu = null;
    overviewOpener = null;
    scope = next;
    page = 0;
    lastOpenedId = null;
    returnScrollTop = null;
    clearSelection();
  }

  // Place -> shown page. Package pages wait for the first inventory; an
  // unknown collection or package corrects the entry to what is shown.
  let placeApplied = Promise.resolve();
  $effect(() => {
    const [collectionKey = '', skillId = ''] = navigation.place;
    // A remembered inventory can open a known page, but its omissions
    // cannot invalidate a link to a package or collection added since.
    const ready = catalog.fresh;
    const signal = getAbortSignal();
    untrack(() => {
      placeApplied = applyPlace(collectionKey, skillId, ready, signal);
    });
  });

  async function applyPlace(collectionKey, skillId, ready, signal) {
    const revision = navigation.revision;
    const stale = () =>
      signal.aborted || revision !== navigation.revision || !navigation.active;
    if (!collectionKey) {
      navigation.replace([OVERVIEW]);
      return;
    }
    if (collectionKey !== scope) {
      if (
        collectionKey !== 'directories' &&
        ready &&
        !collections.some((item) => item.key === collectionKey)
      ) {
        navigation.replace([OVERVIEW]);
        return;
      }
      const leavingDirectories = scope === 'directories';
      if (collectionKey === 'directories') {
        returnScope = scope;
        showDirectories = true;
      }
      changeScope(collectionKey);
      if (collectionKey === 'directories') {
        await tick();
        directoryEditor?.focusNewDirectory();
      } else if (leavingDirectories) {
        await tick();
        addMenu?.focus();
      }
    }
    if (stale()) return;
    if (!skillId) {
      if (selectedId !== null) await returnToCollection(selected);
      return;
    }
    if (selectedId === skillId) return;
    const entry = inventory.find((item) => item.id === skillId);
    if (entry) return openSkill(entry);
    if (!ready) return;

    // Only a saved link can predate source-bound global ids. Let the server
    // resolve it, then open the current inventory entry through normal navigation.
    if (
      navigation.origin !== 'view' &&
      (scopeAgent ||
        [OVERVIEW, 'all', 'global', 'bundled'].includes(collectionKey)) &&
      /^[0-9a-f]{64}$/.test(skillId)
    ) {
      const result = await inspectSkill(skillId, { signal }).catch(() => null);
      if (stale()) return;
      const id = result?.canonical_id;
      const target = id && inventory.find((item) => item.id === id);
      if (
        target &&
        ['global', 'bundled'].includes(target.origin) &&
        (isOverview ||
          matchesSkillScope(target, collectionKey) ||
          scopeAgent?.skills?.some((row) => row.package_id === id))
      ) {
        navigation.replace([collectionKey, id]);
        return;
      }
    }
    navigation.replace([collectionKey]);
  }

  // Opening a package page is a step; its back controls go up to the
  // collection page.
  function showSkill(entry) {
    navigation.navigate([scope, entry.id]);
  }

  function openFromOverview(entry, tab) {
    overviewOpener = document.activeElement;
    if (tab === 'history') openHistory(entry);
    else showSkill(entry);
  }

  function openCollection(next) {
    changeSearch('');
    changeStatus('all');
    selectCollection(next);
  }

  function leaveSkill() {
    navigation.up([scope]);
  }

  // Choosing the collection whose package page is open returns to it.
  function selectCollection(next) {
    if (next === scope && selected) leaveSkill();
    else navigation.navigate([next]);
  }

  function changeSearch(next) {
    searchQuery = next;
    page = 0;
    lastOpenedId = null;
  }

  function changeStatus(next) {
    statusFilter = next;
    page = 0;
    lastOpenedId = null;
  }

  function changePage(next) {
    page = next;
    lastOpenedId = null;
    list?.scrollToTop();
  }

  function collectionScroller() {
    return resultsElement?.querySelector('.skills-list, .skills-panel-scroll');
  }

  // The row that opened `entry` on the collection page, if it is still there.
  function collectionRow(entry) {
    if (isOverview)
      return resultsElement?.contains(overviewOpener) ? overviewOpener : null;
    const attribute = isLibrary ? 'skillId' : 'itemKey';
    const value = isLibrary ? entry.id : entry.name;
    return [
      ...(resultsElement?.querySelectorAll(
        isLibrary ? '[data-skill-id]' : '[data-item-key]',
      ) ?? []),
    ].find((element) => element.dataset[attribute] === value);
  }

  // Back from a package page: the collection page reappears as it was left.
  async function returnToCollection(entry = selected) {
    const scrollTop = returnScrollTop;
    returnScrollTop = null;
    clearSelection();
    await tick();
    const scroller = collectionScroller();
    if (scroller && scrollTop !== null) scroller.scrollTop = scrollTop;
    const row = entry ? collectionRow(entry) : null;
    (row ?? collectionTitle)?.focus({ preventScroll: true });
  }

  function isTextEntry(target) {
    return Boolean(
      target?.closest?.('input, textarea, select') || target?.isContentEditable,
    );
  }

  // Escape leaves a package page unless something else consumed it (a
  // dialog, menu or picker) or focus is in a text field.
  function handleWindowKeydown(event) {
    if (
      event.key !== 'Escape' ||
      !selected ||
      event.defaultPrevented ||
      isImeComposing(event) ||
      isTextEntry(event.target)
    )
      return;
    if (event.target !== document.body && !viewElement?.contains(event.target))
      return;
    event.preventDefault();
    leaveSkill();
  }

  async function openSkill(entry, focus = true) {
    pendingInstallSelection = null;
    if (!selected) returnScrollTop = collectionScroller()?.scrollTop ?? null;
    if (isLibrary) lastOpenedId = entry.id;
    selectedId = entry.id;
    const request = inspection.inspect(entry, !focus);
    if (focus) {
      contentTab = pendingContentTab ?? 'instructions';
      pendingContentTab = null;
      await tick();
      skillPage?.focus();
    }
    await request;
  }

  function openPackage(item) {
    const entry = packageOf(item);
    if (entry) showSkill(entry);
  }

  function openHistory(entry) {
    pendingContentTab = 'history';
    showSkill(entry);
  }

  // The archived packages, searched for one name.
  function openArchived(name) {
    changeSearch(name);
    navigation.navigate([ARCHIVED_COLLECTION]);
  }

  function reconcileCollection(alreadyInspectedId) {
    if (scope !== 'directories' && !collection) {
      navigation.replace([OVERVIEW]);
      return;
    }
    const installedEntry =
      pendingInstallSelection &&
      inventory.find(
        (entry) =>
          entry.name === pendingInstallSelection.name &&
          entry.editable_scope === pendingInstallSelection.scope,
      );
    if (installedEntry) {
      pendingInstallSelection = null;
      const index = filtered.findIndex(
        (entry) => entry.id === installedEntry.id,
      );
      page = Math.max(0, Math.floor(index / SKILL_PAGE_SIZE));
      // The install itself was the step; its package page takes that place.
      navigation.replace([scope, installedEntry.id]);
    } else if (selectedId) {
      const entry = inventory.find((item) => item.id === selectedId);
      if (!entry) navigation.replace([scope]);
      // The dialog owns its draft separately. Refresh the underlying page
      // even while it is open so Cancel cannot restore obsolete text.
      else if (entry.id !== alreadyInspectedId) void openSkill(entry, false);
    }
  }

  function ownScope() {
    return scopeAgent ? `agent:${scopeAgent.id}` : actions.GLOBAL_SCOPE;
  }

  function openInstall() {
    installScope = ownScope();
    showInstall = true;
  }

  function openDirectories() {
    navigation.navigate(['directories']);
  }

  function closeDirectories() {
    navigation.up([
      collections.some((item) => item.key === returnScope)
        ? returnScope
        : OVERVIEW,
    ]);
  }

  async function installed(results) {
    const [result] = results;
    showInstall = false;
    const collection =
      results.length > 1 || result.scope === actions.GLOBAL_SCOPE
        ? result.scope
        : 'all';
    navigation.navigate([collection]);
    await tick();
    searchQuery = '';
    statusFilter = 'all';
    // A later resource event can supersede our refresh; the winning inventory
    // response still fulfills this selection unless the user navigates away.
    pendingInstallSelection =
      results.length === 1 ? { name: result.name, scope: result.scope } : null;
    onToast({
      title:
        results.length > 1
          ? t('skills.install.batchDone', { count: results.length })
          : result.operation === 'unchanged'
            ? t('skills.install.unchanged')
            : t('skills.install.success', { name: result.name }),
      variant: 'success',
    });
    for (const entry of results)
      if (entry.warnings?.length)
        onToast({
          title: [entry.name, ...entry.warnings].join('\n'),
          variant: 'warn',
        });
    await loadInventory();
  }

  async function editSkill(entry) {
    showSkill(entry);
    await tick();
    await placeApplied;
    if (selectedId === entry.id && inspection.canEdit(entry))
      await actions.startEdit(entry);
  }

  const menuActions = {
    open: (entry) => showSkill(entry),
    edit: (entry) => void editSkill(entry),
    copyName: (name) => void actions.copyName(name),
    setDisabled: (entry, disabled) => actions.setDisabled(entry, disabled),
    remove: (entry) => actions.requestDelete(entry),
    restore: (item) => void actions.restoreArchived(item),
    purge: (item) => actions.requestPurge(item),
  };

  function packageOf(item) {
    return inventory.find((entry) => entry.id === item.packageId) ?? null;
  }

  function openMenu(event, value) {
    menu = { ...contextMenuAnchor(event), ...value };
  }

  function openLibraryMenu(entry, event) {
    openMenu(event, libraryRowMenu(entry, menuActions));
  }

  function openArchivedMenu(item, event) {
    openMenu(event, archivedRowMenu(item, menuActions));
  }

  function openAgentMenu(item, event, toggle) {
    const agent = scopeAgent;
    openMenu(
      event,
      agentRowMenu(
        item,
        {
          agentName: collection?.label ?? '',
          entry: packageOf(item),
          toggle: (on) => {
            if (
              scopeAgent?.id === agent.id &&
              scopeAgent.incarnation === agent.incarnation
            )
              toggle(on);
          },
        },
        menuActions,
      ),
    );
  }

  function openProjectMenu(_groupId, item, event) {
    const projectId = scopeProject.project_id;
    openMenu(
      event,
      projectRowMenu(
        item,
        {
          projectName: collection?.label ?? '',
          entry: packageOf(item),
          toggle: (on) => {
            // Preserve other names changed while the menu was open.
            if (scopeProject?.project_id === projectId)
              actions.updateProjectSkills(scopeProject, [item.name], on);
          },
        },
        menuActions,
      ),
    );
  }

  function setProjectGroup(_groupId, on) {
    const group = projectView?.groups[0];
    if (group)
      void actions.updateProjectSkills(
        scopeProject,
        group.items.map((item) => item.name),
        on,
      );
  }
</script>

<svelte:window onkeydown={handleWindowKeydown} />

<section
  class="skills-view view active"
  aria-labelledby={selected ? 'skill-page-title' : 'skills-title'}
  bind:this={viewElement}
>
  <SecondaryPane
    paneKey="skills"
    class="skills-nav"
    aria-label={t('skills.collections')}
  >
    <div class="secondary-pane__header">
      <span class="secondary-pane__title">{t('skills.title')}</span>
    </div>
    <!-- Collections and their counts appear with the first inventory, never
      as a column of zeros that then jumps. -->
    {#if loaded}
      <SkillCollectionNav {collections} {scope} onSelect={selectCollection} />
    {/if}
  </SecondaryPane>

  <div class="skills-main">
    {#if !isOverview || selected}{@render mobileNav()}{/if}

    {#if loadError}
      <Banner variant="error" role="alert"
        >{loadError}<Button variant="secondary" onClick={loadInventory}
          >{t('common.retry')}</Button
        ></Banner
      >
    {/if}
    {#if usageError}
      <Banner variant="warn" role="alert">
        {t('skills.usageError')}<Button
          variant="secondary"
          onClick={() => loadUsage()}>{t('common.retry')}</Button
        >
      </Banner>
    {/if}

    {#if selected}
      <SkillPage
        bind:this={skillPage}
        entry={selected}
        collectionLabel={collection?.label || t('skills.title')}
        inspected={inspection.inspected}
        inspectLoading={inspection.loading}
        inspectError={inspection.error}
        {contentTab}
        {agents}
        {projects}
        {inventory}
        busy={actions.busy}
        onBack={leaveSkill}
        onRetry={() => openSkill(selected, false)}
        onTab={(next) => (contentTab = next)}
        onEdit={actions.startEdit}
        onDelete={actions.requestDelete}
        onSetDisabled={actions.setDisabled}
        onSetPinned={actions.setPinned}
        onRevert={actions.requestRevert}
        onAgentAccess={actions.updateAgentAccess}
        onShare={actions.setSharing}
        onProjectSkills={actions.updateProjectSkills}
      />
    {/if}

    <!-- The collection page stays mounted behind a package page, so its
         filters and list survive the round trip. -->
    <div class="skills-collection-page" hidden={Boolean(selected)}>
      <header
        class="view-header skills-header"
        class:skills-header--overview={isOverview}
      >
        <div class="view-header__intro">
          <h2
            id="skills-title"
            class="view-header__title"
            tabindex="-1"
            bind:this={collectionTitle}
          >
            {scope === 'directories'
              ? t('skills.folders.title')
              : collection?.label || t('skills.title')}
          </h2>
          {#if !isOverview}<p class="view-header__subtitle">
              {scope === 'directories'
                ? t('skills.locationsSubtitle')
                : collectionText.subtitle}
            </p>{/if}
        </div>
        {#if isOverview}
          {#if !selected}{@render mobileNav()}{/if}
          {@render addSkills()}
        {:else if scope === 'directories'}
          <Button variant="secondary" onClick={closeDirectories}
            >← {t('common.back')}</Button
          >
        {/if}
      </header>

      {#if staleShared.length || policyDiagnostics.length}
        <details class="skills-notice">
          <summary
            >{t('skills.policyAttention', {
              count: staleShared.length + policyDiagnostics.length,
            })}</summary
          >
          {#if staleShared.length}<p>
              {staleShared.length === 1
                ? t('skills.staleSharedOne')
                : t('skills.staleShared', { count: staleShared.length })}
            </p>{/if}
          <ul>
            {#each staleShared as item, index (index)}<li>
                {item.agent_id} / {item.name}
              </li>{/each}{#each policyDiagnostics as line, index (index)}<li>
                {line}
              </li>{/each}
          </ul>
        </details>
      {/if}

      <div class="skills-directories" hidden={scope !== 'directories'}>
        {#if showDirectories}
          {#if directoryError}<Banner variant="error">{directoryError}</Banner
            >{/if}
          <SkillDirectoryEditor
            bind:this={directoryEditor}
            {settings}
            onCommit={(nextSettings) => {
              onSettingsCommit(nextSettings);
              void loadInventory();
            }}
            onError={(message) => (directoryError = message)}
          />
        {/if}
      </div>
      {#if scope !== 'directories'}
        {#if !isOverview}
          <div class="skills-toolbar">
            {@render addSkills()}
            <div class="skills-search">
              <svg
                viewBox="0 0 16 16"
                width="16"
                height="16"
                fill="none"
                stroke="currentColor"
                aria-hidden="true"
                ><circle cx="7" cy="7" r="4.5" /><path
                  d="m10.5 10.5 3 3"
                /></svg
              >
              <TextField
                type="search"
                value={searchQuery}
                onInput={changeSearch}
                placeholder={isLibrary || isArchive
                  ? t('skills.searchLibrary')
                  : t('skills.panel.filterPlaceholder')}
                ariaLabel={isLibrary || isArchive
                  ? t('skills.searchLibrary')
                  : t('skills.panel.filter')}
              />
            </div>
            {#if isLibrary}
              <Dropdown
                value={statusFilter}
                options={statusOptions}
                ariaLabel={t('skills.filter.label')}
                onValueChange={changeStatus}
              />
            {/if}
          </div>
        {/if}
        <section
          class="skills-results"
          aria-label={t('skills.results')}
          aria-busy={actions.busy}
          bind:this={resultsElement}
        >
          {#if isOverview}
            {#if loaded}
              <SkillOverview
                inventory={inventoryWithUsage}
                schedule={settings?.librarian}
                archiveIncomplete={unavailableArchives.length > 0}
                {archived}
                {agents}
                {projects}
                {actions}
                {onOpenSession}
                refreshToken={overviewVersion}
                usagePending={catalog.usagePending}
                {usageError}
                onOpenSkill={openFromOverview}
                onOpenArchive={openArchived}
                onOpenCollection={openCollection}
              />
            {:else if loading}
              <p>{t('skills.loading')}</p>
            {/if}
          {:else if isLibrary}
            <SkillLibraryList
              bind:this={list}
              entries={visibleSkills}
              total={filtered.length}
              currentId={lastOpenedId}
              {loading}
              {loaded}
              filtersActive={Boolean(searchQuery) || statusFilter !== 'all'}
              emptyTitle={collectionText.empty}
              emptyHelp={collectionText.emptyHelp}
              {agents}
              {projects}
              page={currentPage}
              {pageCount}
              busy={actions.busy}
              onOpen={showSkill}
              onEdit={menuActions.edit}
              onDelete={menuActions.remove}
              onSetDisabled={menuActions.setDisabled}
              onContextMenu={openLibraryMenu}
              onPage={changePage}
              onClearFilters={() => {
                searchQuery = '';
                changeStatus('all');
              }}
            />
          {:else if isArchive}
            <SkillArchiveList
              {unavailableArchives}
              items={filteredArchived}
              {loading}
              {loaded}
              filtersActive={Boolean(searchQuery)}
              emptyTitle={collectionText.empty}
              emptyHelp={collectionText.emptyHelp}
              {agents}
              busy={actions.busy}
              onMenu={openArchivedMenu}
              onRestore={menuActions.restore}
              onPurge={menuActions.purge}
              onClearFilters={() => changeSearch('')}
            />
          {:else if scopeAgent}
            <div class="skills-panel-scroll">
              {#key scopeAgent.incarnation}
                <LibrarianSection
                  agent={scopeAgent}
                  {inventory}
                  {archived}
                  busy={actions.busy}
                  onOpenHistory={openHistory}
                  onOpenArchived={openArchived}
                  onRevertPass={actions.requestRevertPass}
                  {onOpenSession}
                  {onToast}
                />
              {/key}
              <AgentSkillsPanel
                agent={scopeAgent}
                access={skillAccessOf(scopeAgent)}
                {inventory}
                {agents}
                {projects}
                query={searchQuery}
                onChange={(next) => actions.updateAgentAccess(scopeAgent, next)}
                onOpen={openPackage}
                onContextMenu={openAgentMenu}
              />
            </div>
          {:else if projectView}
            <div class="skills-panel-scroll">
              <SkillSelectionPanel
                groups={projectView.groups}
                active={projectView.active}
                total={projectView.total}
                query={searchQuery}
                onToggle={(_groupId, name, on) =>
                  actions.updateProjectSkills(scopeProject, [name], on)}
                onSetAll={setProjectGroup}
                onSetItems={(items, on) =>
                  actions.updateProjectSkills(
                    scopeProject,
                    items.map((item) => item.name),
                    on,
                  )}
                onOpen={openPackage}
                onContextMenu={openProjectMenu}
                emptyTitle={collectionText.empty}
                emptyHelp={collectionText.emptyHelp}
              />
            </div>
          {/if}
        </section>
      {/if}
    </div>
  </div>
</section>

{#if showInstall}
  <SkillInstallDialog
    initialScope={installScope}
    scopeOptions={actions.scopeOptions}
    onClose={() => (showInstall = false)}
    onInstalled={installed}
  />
{/if}

<SkillDialogs {actions} />
<ContextMenu {menu} onClose={() => (menu = null)} />

{#snippet addSkills()}
  <SkillAddMenu
    bind:this={addMenu}
    disabled={actions.busy}
    onInstall={openInstall}
    onCreate={() => actions.openCreateModal(ownScope())}
    onFolders={openDirectories}
  />
{/snippet}

{#snippet mobileNav()}
  <div class="skills-mobile-nav">
    {#if loaded}
      <SkillCollectionNav
        variant="dropdown"
        {collections}
        {scope}
        onSelect={selectCollection}
      />
    {/if}
  </div>
{/snippet}
