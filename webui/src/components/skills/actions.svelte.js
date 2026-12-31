import { t } from '$lib/i18n.js';
import { reflectionUndoErrorText } from '$lib/chatTimelinePresentation.js';
import {
  agentDisplayName,
  createSkillDocument,
  selectedSkillScope,
  skillDestination,
  skillDeleteConfirmText,
} from './skillsView.js';
import {
  accessPatch,
  projectSkillPatch,
  skillAccessOf,
} from './skillAccess.js';
import {
  createSkill as createSkillRequest,
  inspectSkill,
  updateSkill,
  setSkillDisabled,
  setSkillPinned,
  revertSkillRevisions,
  undoLibrarianPass,
  undoLearningSkills,
  restoreSkill,
  purgeSkill,
  shareSkill,
  updateAgent,
  setProject,
  deleteSkill as deleteSkillRequest,
} from '$lib/api.js';
import { writeClipboardText } from '$lib/clipboard.js';

// Every write of the Skills manager. Each request is immediate, runs one at a
// time (`busy`), reloads the inventory afterwards and reports failures as
// toasts. Delete, revert and permanent delete ask first. `context` supplies
// the projection agents, the inspected package (null when the caller shows
// none), `onToast` and `loadInventory`. The Skills manager and the Agent
// editor's Skills section both use it.
export function createSkillActions(context) {
  const GLOBAL_SCOPE = 'global';

  let busy = $state(false);

  // Create dialog: a target scope (global pool or an Agent's private home)
  // plus the name/description/instructions draft.
  let showCreateModal = $state(false);
  let createDestination = $state({ scope: GLOBAL_SCOPE });
  let newName = $state('');
  let newDescription = $state('');
  let newContent = $state('');

  // Edit dialog: which package (scope + name) is open with which content.
  let editing = $state(null);
  let editContent = $state('');

  // The package awaiting delete confirmation (null = dialog closed), with
  // the confirmation text that says who loses it.
  let deleteTarget = $state(null);

  // Capture the exact user selection across refreshes. Only an individual
  // revision can ask to include a later edit. Group undo stays bound to
  // the displayed Librarian pass or Reflection's set of Skill changes.
  let revertTarget = $state(null);

  // The archived package awaiting permanent-delete confirmation.
  let purgeTarget = $state(null);

  let createDisabled = $derived(
    busy ||
      !createScope ||
      !newName.trim() ||
      !newDescription.trim() ||
      !newContent.trim(),
  );

  let scopeOptions = $derived([
    {
      value: GLOBAL_SCOPE,
      label: t('settings.skills.scopeGlobal'),
    },
    ...context.agents.map((agent) => ({
      value: `agent:${agent.id}`,
      incarnation: agent.incarnation,
      label: t('settings.skills.scopeAgent', {
        name: agent.name || agent.id,
      }),
    })),
  ]);
  let createScope = $derived(
    selectedSkillScope(createDestination, scopeOptions),
  );

  // `recover(error)` may take over a failure instead of the error toast.
  async function run(request, failure, success = null, recover = null) {
    if (busy) return false;
    busy = true;
    try {
      await request();
      if (success) context.onToast({ title: success(), variant: 'success' });
      await context.loadInventory();
      return true;
    } catch (error) {
      if (recover?.(error)) return false;
      context.onToast({
        title: `${failure()} ${error.message}`,
        variant: 'error',
      });
      return false;
    } finally {
      busy = false;
    }
  }

  function openCreateModal(scope = GLOBAL_SCOPE) {
    createDestination = skillDestination(scope, scopeOptions);
    newName = '';
    newDescription = '';
    newContent = '';
    showCreateModal = true;
  }

  function closeCreateModal() {
    showCreateModal = false;
    newName = '';
    newDescription = '';
    newContent = '';
  }

  async function createSkill() {
    if (createDisabled) return;
    await run(
      async () => {
        await createSkillRequest({
          ...createDestination,
          name: newName.trim(),
          content: createSkillDocument(newName, newDescription, newContent),
        });
        closeCreateModal();
      },
      () => t('settings.skills.createError'),
      () => t('settings.skills.created'),
    );
  }

  // Opens the editor with the package's SKILL.md: the inspected text when the
  // caller shows this package, otherwise read from the server first.
  async function startEdit(entry) {
    if (busy || !entry.editable_scope) return;
    const { ownerBinding } = entry;
    let inspected =
      context.inspected?.id === entry.id ? context.inspected : null;
    if (inspected?.content == null) {
      busy = true;
      try {
        inspected = await inspectSkill(entry.id, ownerBinding);
      } catch (error) {
        context.onToast({
          title: `${t('skills.readError')} ${error.message}`,
          variant: 'error',
        });
        return;
      } finally {
        busy = false;
      }
    }
    editing = {
      scope: entry.editable_scope,
      name: entry.name,
      shared: entry.shared,
      ownerBinding,
      contentRevision: inspected.content_revision,
    };
    editContent = inspected.content;
  }

  function closeEditModal() {
    editing = null;
    editContent = '';
  }

  async function saveEdit() {
    if (!editing) return;
    const target = editing;
    const content = editContent;
    await run(
      async () => {
        const saved = await updateSkill({
          scope: target.scope,
          name: target.name,
          content,
          expected_content_revision: target.contentRevision,
          ...target.ownerBinding,
        });
        // The response saved this snapshot, not text entered while it ran or
        // a different editing visit to the same package.
        if (editing !== target) return;
        if (editContent === content) closeEditModal();
        else if (saved?.content_revision)
          target.contentRevision = saved.content_revision;
      },
      () => t('settings.skills.contentSaveError'),
      () => t('settings.skills.saved'),
    );
  }

  async function copyName(name) {
    try {
      await writeClipboardText(name);
      context.onToast({
        title: t('skills.menu.nameCopied', { name }),
        variant: 'success',
      });
    } catch {
      context.onToast({ title: t('skills.menu.copyFailed'), variant: 'error' });
    }
  }

  // Report the actual Project winner after refreshing. Precedence and
  // exclusions can change between the displayed preview and the mutation.
  async function setDisabled(entry, disabled) {
    const name =
      entry.project_id && entry.source_label ? entry.source_label : entry.name;
    const success = () =>
      disabled
        ? t('skills.disabledToast', { name })
        : t('skills.enabledToast', { name });
    const changed = await run(
      () => setSkillDisabled(entry.id, disabled, entry.ownerBinding),
      () => t('skills.toggleError'),
      entry.project_id ? null : success,
    );
    if (!changed || !entry.project_id) return changed;
    let title = success();
    const refreshed = context.inventory.find((item) => item.id === entry.id);
    const selection = refreshed?.projectSelection;
    if (refreshed?.disabled === disabled && selection) {
      if (selection.active === false)
        title += ' ' + t('skills.projectExcludedToast', { name: entry.name });
      else if (
        refreshed.status !== 'last_scanned' &&
        selection.currentPath &&
        selection.package_id !== entry.id
      )
        title +=
          ' ' + t('skills.projectActiveToast', { path: selection.currentPath });
    }
    context.onToast({ title, variant: 'success' });
    return true;
  }

  // Saves an Agent's next allowlist pair; only changed fields are sent.
  function updateAgentAccess(agent, next) {
    const patch = accessPatch(skillAccessOf(agent), next);
    if (!Object.keys(patch).length) return Promise.resolve(true);
    return run(
      () =>
        updateAgent({
          id: agent.id,
          expected_incarnation: agent.incarnation,
          ...patch,
        }),
      () => t('skills.accessError'),
    );
  }

  // Replaces the receivers of a private package; none stops sharing.
  function setSharing(entry, receivers, identities) {
    return run(
      () =>
        shareSkill(
          entry.owner_id,
          entry.name,
          receivers.length > 0,
          receivers,
          {
            expected_incarnations: identities,
          },
        ),
      () => t('skills.shareError'),
    );
  }

  // Activates or deactivates Project Skills in a Project.
  function updateProjectSkills(project, names, active) {
    const patch = projectSkillPatch(project, names, active);
    if (!Object.keys(patch).length) return Promise.resolve(true);
    return run(
      () => setProject(project.project_id, patch),
      () => t('skills.projectError'),
    );
  }

  // Pins keep background reviews from changing an editable package.
  function setPinned(entry, pinned) {
    if (!entry.editable_scope) return Promise.resolve(false);
    return run(
      () =>
        setSkillPinned(
          entry.editable_scope,
          entry.name,
          pinned,
          entry.ownerBinding,
        ),
      () => t('skills.pin.error'),
      () =>
        pinned
          ? t('skills.pin.pinnedToast', { name: entry.name })
          : t('skills.pin.unpinnedToast', { name: entry.name }),
    );
  }

  function requestRevert(
    { editable_scope: scope, name, ownerBinding },
    revision,
  ) {
    if (busy || !scope) return;
    revertTarget = {
      scope,
      name,
      revisions: [revision.id],
      expected_incarnation:
        revision.expected_incarnation ?? ownerBinding?.expected_incarnation,
      merged: revision.reason === 'absorbed',
      created: revision.kind === 'create',
      later: null,
    };
  }

  function requestRevertPass(agentId, pass) {
    if (
      busy ||
      !agentId ||
      !pass?.started_at ||
      (pass.ambiguous_start && !pass.pass_id)
    )
      return;
    revertTarget = {
      group: 'librarian',
      name: agentDisplayName(agentId, context.agents),
      agentId,
      startedAt: pass.started_at,
      passId: pass.pass_id,
    };
  }

  function requestRevertReflection(group) {
    if (busy || !group.can_undo || !group.expected) return;
    revertTarget = {
      group: 'reflection',
      name: agentDisplayName(group.agent_id, context.agents),
      agentId: group.agent_id,
      runId: group.run_id,
      expected: group.expected,
      at: group.at,
    };
  }

  function cancelRevert() {
    revertTarget = null;
  }

  // A revision that a later one changed again reverts only together with it:
  // the server names that revision, and the dialog asks to include it.
  function laterRevision(error, revisions) {
    const later = error?.details?.data?.later;
    return error?.code === 'domain_error' &&
      Number.isInteger(later) &&
      !revisions.includes(later)
      ? later
      : null;
  }

  async function confirmRevert() {
    const target = revertTarget;
    revertTarget = null;
    if (!target) return;
    if (target.group) {
      const reflection = target.group === 'reflection';
      return run(
        () =>
          reflection
            ? undoLearningSkills(target.agentId, target.runId, target.expected)
            : undoLibrarianPass(target.agentId, target),
        () => t('skills.revert.error'),
        () =>
          reflection
            ? t('skills.activity.reflectionDone')
            : t('skills.revert.passDone'),
        (error) => {
          context.onToast({
            title: reflectionUndoErrorText({
              conflict:
                error?.code === 'learning_undo_conflict'
                  ? error?.details?.data
                  : null,
              message: error?.message || t('skills.revert.error'),
            }),
            variant: 'error',
          });
          // A failed compensation can leave changes behind; reload them too.
          void context.loadInventory();
          return true;
        },
      );
    }
    await run(
      () =>
        revertSkillRevisions(target.scope, target.revisions, {
          expected_incarnation: target.expected_incarnation,
        }),
      () => t('skills.revert.error'),
      () =>
        target.revisions.length === 1
          ? t('skills.revert.doneOne', { revision: target.revisions[0] })
          : t('skills.revert.doneMany', {
              revisions: target.revisions.join(', '),
            }),
      (error) => {
        if (error?.code === 'skill_revert_pending') {
          const revisions = error.details?.data?.revisions;
          if (
            !Array.isArray(revisions) ||
            !revisions.length ||
            !revisions.every(Number.isSafeInteger)
          )
            return false;
          revertTarget = {
            ...target,
            pending: true,
            revisions: [...revisions].sort((a, b) => a - b),
          };
          context.onToast({ title: error.message, variant: 'error' });
          return true;
        }
        const later = laterRevision(error, target.revisions);
        if (later === null) return false;
        const skill = error.details.data.skill;
        revertTarget = {
          ...target,
          name: typeof skill === 'string' && skill ? skill : target.name,
          revisions: [...target.revisions, later].sort((a, b) => a - b),
          later,
        };
        return true;
      },
    );
  }

  // Puts an archived package back under its name in its scope.
  function restoreArchived(item) {
    return run(
      () => restoreSkill(item.scope, item.archive_id),
      () => t('skills.archived.restoreError'),
      () => t('skills.archived.restored', { name: item.name }),
    );
  }

  function requestPurge(item) {
    if (busy) return;
    purgeTarget = {
      scope: item.scope,
      archiveId: item.archive_id,
      name: item.name,
    };
  }

  function cancelPurge() {
    purgeTarget = null;
  }

  async function confirmPurge() {
    const target = purgeTarget;
    purgeTarget = null;
    if (!target) return;
    await run(
      () => purgeSkill(target.scope, target.archiveId),
      () => t('skills.archived.purgeError'),
      () => t('skills.archived.purged', { name: target.name }),
    );
  }

  function requestDelete(entry) {
    if (busy || !entry.editable_scope) return;
    deleteTarget = {
      scope: entry.editable_scope,
      name: entry.name,
      message: skillDeleteConfirmText(entry, context.agents),
      ownerBinding: entry.ownerBinding,
    };
  }

  function cancelDelete() {
    deleteTarget = null;
  }

  async function confirmDelete() {
    const target = deleteTarget;
    deleteTarget = null;
    if (!target) return;
    await run(
      async () => {
        await deleteSkillRequest(
          target.scope,
          target.name,
          target.ownerBinding,
        );
        if (editing?.name === target.name && editing?.scope === target.scope)
          closeEditModal();
      },
      () => t('settings.skills.deleteError'),
      () => t('settings.skills.deleted'),
    );
  }

  return {
    GLOBAL_SCOPE,
    get busy() {
      return busy;
    },
    get showCreateModal() {
      return showCreateModal;
    },
    get createScope() {
      return createScope;
    },
    set createScope(value) {
      createDestination = skillDestination(value, scopeOptions);
    },
    get newName() {
      return newName;
    },
    set newName(value) {
      newName = value;
    },
    get newDescription() {
      return newDescription;
    },
    set newDescription(value) {
      newDescription = value;
    },
    get newContent() {
      return newContent;
    },
    set newContent(value) {
      newContent = value;
    },
    get editing() {
      return editing;
    },
    get editContent() {
      return editContent;
    },
    set editContent(value) {
      editContent = value;
    },
    get deleteTarget() {
      return deleteTarget;
    },
    get revertTarget() {
      return revertTarget;
    },
    get purgeTarget() {
      return purgeTarget;
    },
    get createDisabled() {
      return createDisabled;
    },
    get scopeOptions() {
      return scopeOptions;
    },
    openCreateModal,
    closeCreateModal,
    createSkill,
    startEdit,
    closeEditModal,
    saveEdit,
    copyName,
    setDisabled,
    updateAgentAccess,
    setSharing,
    updateProjectSkills,
    requestDelete,
    cancelDelete,
    confirmDelete,
    setPinned,
    requestRevert,
    requestRevertPass,
    requestRevertReflection,
    cancelRevert,
    confirmRevert,
    restoreArchived,
    requestPurge,
    cancelPurge,
    confirmPurge,
  };
}
