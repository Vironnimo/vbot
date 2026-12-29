import { onDestroy, untrack } from 'svelte';
import { SvelteMap } from 'svelte/reactivity';

import { parseAgentAddress } from '$lib/agentAddress.js';
import { t } from '$lib/i18n.js';
import {
  createModelCatalogLoader,
  modelSupportsFastMode,
} from '$lib/modelSelection.js';
import { takeSessionInvalidations } from '$lib/sessionInvalidation.js';
import { isRunActive } from '$lib/chatState.js';
import { normalizeExecution } from '$lib/computers.svelte.js';
import {
  getSessionPermissions,
  updateAgent,
  setOverride,
  setSessionApprovals,
  setSessionPermissions,
} from '$lib/api.js';
import {
  createAutosaveParticipant,
  useAutosaveContext,
} from '$lib/autosave.js';

// The Session settings the composer footer shows for the displayed
// conversation: the Project it works in, and the Model and thinking effort it
// uses. Explicit choices also become the Agent's start values for new Sessions.
//
// - A draft holds its choices per draft key, so each Chat area keeps them
//   across navigation like the draft text. Its first message sends them as
//   the new Session's `working_project_id` and `agent_overrides`; the next
//   draft starts from the remembered values.
// - An existing Session reads its Project, overrides, goal and plan from its
//   `session.get` row and writes a Model or effort change through
//   `session.set_agent_overrides` with `remember`. Opening a Session only reads
//   its choices. Autosave serializes edits, retains failed saves, and flushes
//   before a message starts a Run.
//
// Defaults come from the Agent: an Identity Agent's `agent.list` row, or the
// Team member's effective values from `project.show`.
export function createSessionSettings(context) {
  let unsaved = $state({});
  let saving = $state({});
  const saves = new SvelteMap();
  const autosave = useAutosaveContext();
  const epochFor = (key) => context.sessionForKey(key)?.generationEpoch ?? 0;
  onDestroy(() => {
    for (const save of saves.values()) save.unregister();
  });

  // A failed save can outlive its Session. Retire it before the replacement
  // can flush it, even if this Chat area is displaying another Session.
  $effect.pre(() => {
    for (const [key, owner] of saves) {
      if (owner.current()) continue;
      owner.unregister();
      saves.delete(key);
      delete unsaved[key];
      delete saving[key];
      delete overrideWrites[key];
    }
  });

  function saveFor(key) {
    if (saves.has(key)) return saves.get(key).participant;
    // The owner follows an Agent rename even while its write is in flight.
    const epoch = epochFor(key);
    const owner = { key, current: () => epochFor(owner.key) === epoch };
    const participant = createAutosaveParticipant({
      getSnapshot: () => (owner.current() ? unsaved[owner.key] : undefined),
      hasChanges: () => owner.current() && Boolean(unsaved[owner.key]),
      save: async () => {
        if (!owner.current()) return false;
        const entry = unsaved[owner.key];
        if (!entry) return true;
        saving = { ...saving, [owner.key]: true };
        try {
          const { shown } = entry;
          const { sessionAccess, agentAccess, ...changes } = entry.changes;
          if (sessionAccess) {
            try {
              await setSessionPermissions({
                agentId: shown.agentAddress,
                sessionId: shown.sessionId,
                ...sessionAccess,
              });
            } catch (error) {
              if (!owner.current()) return false;
              // A lost reply may follow a successful write. Consent to remove
              // inherited limits cannot be replayed after a parent restores them.
              if (
                sessionAccess.expectedCeiling ||
                error.code === 'settings_conflict'
              )
                acknowledge(owner.key, { sessionAccess, agentAccess });
              context.onError(error.message, shown.key);
              rowRevision += 1;
              return false;
            }
            if (!owner.current()) return false;
            acknowledge(owner.key, { sessionAccess });
            rowRevision += 1;
          }
          if (agentAccess) {
            const saved = await writeDefaults(
              shown,
              { permission_profile: agentAccess.profile },
              () => acknowledge(owner.key, { agentAccess }),
              owner.current,
            );
            if (!saved || !owner.current()) return false;
          }
          if (Object.keys(changes).length) {
            const saved =
              shown.kind === 'draft'
                ? await writeDefaults(shown, changes, () =>
                    acknowledge(owner.key, changes),
                  )
                : await writeOverrides(shown, changes, owner.current);
            if (!saved) return false;
          }
          return true;
        } finally {
          if (owner.current()) delete saving[owner.key];
        }
      },
    });
    owner.participant = participant;
    owner.unregister = autosave.register(participant);
    saves.set(key, owner);
    return participant;
  }

  function remember(shown, changes) {
    if (shown.kind === 'session' && shown.epoch !== epochFor(shown.key))
      return false;
    unsaved = {
      ...unsaved,
      [shown.key]: {
        shown,
        changes: { ...(unsaved[shown.key]?.changes ?? {}), ...changes },
      },
    };
    return saveFor(shown.key).runSave();
  }

  function acknowledge(key, changes) {
    const entry = unsaved[key];
    if (!entry) return;
    const remaining = { ...entry.changes };
    for (const [field, value] of Object.entries(changes)) {
      if (remaining[field] === value) delete remaining[field];
    }
    const next = { ...unsaved };
    if (Object.keys(remaining).length)
      next[key] = { shown: entry.shown, changes: remaining };
    else delete next[key];
    unsaved = next;
  }

  async function writeDefaults(
    shown,
    changes,
    onWritten,
    current = () => true,
  ) {
    const { agentId, projectId } = parseAgentAddress(shown.agentAddress);
    try {
      if (projectId) {
        for (const [field, value] of Object.entries(changes)) {
          await setOverride(projectId, agentId, field, value);
        }
      } else {
        const { workingProjectId, ...settings } = changes;
        await updateAgent({
          id: agentId,
          ...settings,
          ...(workingProjectId !== undefined
            ? { root_project_id: workingProjectId }
            : {}),
        });
      }
      if (!current()) return false;
      onWritten();
      await context.refreshAgentDefaults(shown.agentAddress);
      return true;
    } catch (error) {
      if (!current()) return false;
      context.onError(
        `${t('chat.sessionSettings.saveError')} ${error?.message ?? ''}`.trim(),
        shown.key,
      );
      return false;
    }
  }
  // draft key -> { workingProjectId?, model, thinking_effort, fast_mode, execution? }. An absent
  // `workingProjectId` is the Agent's default Project; `null` the Workspace.
  let drafts = $state({});
  let draftAccessRead = $state.raw(null);
  // Session key -> { isPersonalChat, workingProjectId, projectKnown, overrides, goal, plan, fastMode,
  // execution? } as last read or written. Missing execution remains unknown
  // until a Session read succeeds; only a successfully read legacy row gets
  // the server default.
  let rows = $state({});
  function rowFor(key, epoch) {
    const cached = rows[key];
    return (cached?.epoch ?? 0) === epoch ? cached : null;
  }

  let catalog = $state.raw(null);
  let catalogFailed = $state(false);
  let requestedCatalogToken = null;
  const catalogLoader = createModelCatalogLoader({
    listModels: context.listModels,
    listConnections: context.listConnections,
    applyCatalogs(next) {
      catalog = next;
      catalogFailed = false;
    },
  });
  onDestroy(catalogLoader.invalidate);

  // Bumped when a Session invalidation names the displayed Session.
  let rowRevision = $state(0);
  let lastInvalidationId = null;
  let requestedRowKey = '';
  let rowRequestVersion = 0;
  // Reads cannot establish ordering while a write runs; its completion rereads
  // the row. Autosave serializes writes and owns the optimistic choices.
  const overrideWrites = {};

  function writesFor(key) {
    return (overrideWrites[key] ??= {
      key,
      revision: 0,
      active: 0,
    });
  }

  // What the footer is about: a draft or an existing Session, else nothing.
  let current = $derived.by(() => {
    if (!context.target.activeAgent) {
      return null;
    }
    const draft = context.target.activeDraft();
    if (draft) {
      return {
        kind: 'draft',
        key: draft.key,
        agentAddress: draft.agentAddress,
        sessionId: '',
      };
    }
    const { agentAddress, sessionId } = context.target.activeAddressing();
    if (!agentAddress || !sessionId) {
      return null;
    }
    return {
      kind: 'session',
      key: `${agentAddress}::${sessionId}`,
      epoch: context.target.activeSessionState?.generationEpoch ?? 0,
      agentAddress,
      sessionId,
    };
  });

  let view = $derived.by(() => {
    const shown = current;
    if (!shown) {
      return null;
    }
    const defaults = agentDefaults(shown.agentAddress);
    const { projectId: teamProjectId } = parseAgentAddress(shown.agentAddress);
    const revision = `${context.agentsRefreshToken}:${context.sessionsRefreshToken}:${rowRevision}:${shown.epoch ?? 0}`;
    const base = {
      key: shown.key,
      kind: shown.kind,
      agentAddress: shown.agentAddress,
      sessionId: shown.sessionId,
      agentName: context.target.activeAgent?.name,
      reportAgentAccess: (request) => {
        draftAccessRead = request
          ? { key: shown.key, revision, request }
          : null;
      },
      selectAccess: (profile, sessionOnly, expectedCeiling, rules) => {
        if (shown.kind === 'draft')
          updateDraft(shown.key, { permissionProfile: profile || undefined });
        const changes = {};
        if (shown.sessionId)
          changes.sessionAccess = { profile, expectedCeiling, rules };
        if (profile && !sessionOnly) changes.agentAccess = { profile };
        return Object.keys(changes).length ? remember(shown, changes) : true;
      },
      // Whether Runs refuse approval requests without asking: true, false,
      // or null for the Settings default. A Session saves at once.
      selectApprovals: async (refuse) => {
        if (shown.kind === 'draft') {
          updateDraft(shown.key, { refuseApprovals: refuse ?? undefined });
          return;
        }
        await setSessionApprovals({
          agentId: shown.agentAddress,
          sessionId: shown.sessionId,
          refuseApprovals: refuse,
        });
      },
      catalog,
      catalogFailed,
      defaultModel: defaults.model,
      defaultThinkingEffort: defaults.thinkingEffort,
      saving: saving[shown.key] === true,
      pending: Boolean(unsaved[shown.key]),
      save: () => saveFor(shown.key).runSave('manual'),
      retryExecution: () => {
        rowRevision += 1;
      },
      // Changes when the server may have changed the Agent or this Session,
      // so a reader of other server state about them reads it again.
      revision,
    };
    const teamProject = teamProjectId
      ? { editable: false, known: true, team: true, value: teamProjectId }
      : null;
    if (shown.kind === 'draft') {
      const draft = drafts[shown.key] ?? {};
      const project = teamProject ?? {
        editable: true,
        known: true,
        team: false,
        value:
          draft.workingProjectId !== undefined
            ? draft.workingProjectId
            : defaults.rootProjectId,
        defaultValue: defaults.rootProjectId,
      };
      return {
        ...base,
        project,
        permissionProfile: draft.permissionProfile,
        refuseApprovals: draft.refuseApprovals ?? null,
        sshDirectory: draft.sshDirectory ?? null,
        // Until its first send, a draft can move to another Agent that can
        // work in its Project.
        agent: {
          value: shown.agentAddress,
          choices: context.target.draftAgentChoices(project.value ?? null),
        },
        model: draft.model || defaults.model,
        thinkingEffort: draft.thinking_effort ?? defaults.thinkingEffort,
        fastMode: draft.fast_mode === true,
        execution: normalizeExecution(draft.execution),
        executionLocked: Boolean(
          draft.sshDirectory || projectUsesSsh(project.value),
        ),
      };
    }
    const row = rowFor(shown.key, shown.epoch);
    const usesSsh = Boolean(
      row?.sshDirectory ||
      projectUsesSsh(teamProjectId || row?.workingProjectId),
    );
    const changes = unsaved[shown.key]?.changes ?? {};
    const stored = row?.overrides ?? {};
    const override = (field) =>
      Object.hasOwn(changes, field)
        ? (changes[field] ?? '')
        : text(stored[field]) ||
          (field === 'model' ? defaults.model : defaults.thinkingEffort);
    return {
      ...base,
      isPersonalChat: row?.isPersonalChat === true,
      usesSsh,
      sshDirectory: row?.sshDirectory ?? null,
      project: teamProject ?? {
        editable: false,
        known: row?.projectKnown === true,
        team: false,
        value: row?.workingProjectId ?? null,
      },
      modelKnown: Boolean(row?.overrides) || Object.hasOwn(changes, 'model'),
      model: override('model'),
      thinkingEffort: override('thinking_effort'),
      fastMode: changes.fast_mode ?? row?.fastMode ?? false,
      execution: changes.execution ?? row?.execution ?? null,
      executionLocked:
        usesSsh ||
        !row?.execution ||
        isRunActive(context.target.activeSessionState) ||
        (context.target.activeSessionState?.queue?.length ?? 0) > 0,
      goal: row?.goal ?? null,
      plan: row?.plan ?? null,
    };
  });

  function projectUsesSsh(projectId) {
    return Boolean(
      projectId &&
      context.projects.find((project) => project.project_id === projectId)
        ?.ssh_directory,
    );
  }

  function agentDefaults(agentAddress) {
    const { agentId, projectId } = parseAgentAddress(agentAddress);
    if (projectId) {
      const member =
        projectId === context.selectedProjectId
          ? context.target.projectTeam.find(
              (candidate) => candidate.agent_id === agentId,
            )
          : null;
      return {
        model: text(member?.effective?.model?.value),
        thinkingEffort: text(member?.effective?.thinking_effort?.value),
        rootProjectId: projectId,
      };
    }
    const agent = context.target.agentById(agentId);
    return {
      model: text(agent?.model),
      thinkingEffort: text(agent?.thinking_effort),
      rootProjectId: text(agent?.root_project_id) || null,
    };
  }

  // Wait for the first timeline unless the user requests the picker.
  // Discovery can supersede the very first read while it is still open.
  $effect(() => {
    const token = context.modelsRefreshToken;
    if (requestedCatalogToken === token) return;
    if (requestedCatalogToken !== null) {
      requestedCatalogToken = null;
      catalogLoader.invalidate();
    }
    if (!context.active || !current) return;
    if (
      !catalogLoader.pickerOpen &&
      current.kind === 'session' &&
      !context.target.activeSessionState?.historyLoaded &&
      !context.historyError
    )
      return;
    untrack(() => void loadCatalog().catch(() => {}));
  });

  async function loadCatalog() {
    requestedCatalogToken = context.modelsRefreshToken;
    try {
      await catalogLoader.load();
      // /model stays open across catalog invalidations. Share the footer's
      // current choices so a revoked declaration disappears in both places.
      return {
        get models() {
          return catalog?.models ?? [];
        },
        get connections() {
          return catalog?.connections ?? [];
        },
      };
    } catch (error) {
      if (!catalog) catalogFailed = true;
      throw error;
    }
  }

  $effect(() => {
    const entries = context.sessionInvalidations;
    untrack(() => {
      const { targets, lastId, overflowed } = takeSessionInvalidations(
        entries,
        lastInvalidationId,
      );
      lastInvalidationId = lastId;
      const shown = current;
      if (
        shown?.kind === 'session' &&
        (overflowed || targets.some((target) => namesSession(target, shown)))
      ) {
        rowRevision += 1;
      }
    });
  });

  function namesSession(target, shown) {
    if (target.all) {
      return true;
    }
    if (target.renamedAgent) {
      return (
        target.renamedAgent.oldAgentId === shown.agentAddress ||
        target.renamedAgent.newAgentId === shown.agentAddress
      );
    }
    // Run completion and read acknowledgement leave the settings unchanged.
    if (target.runId || target.readRunId) {
      return false;
    }
    return (
      target.agentAddress === shown.agentAddress &&
      target.sessionId === shown.sessionId
    );
  }

  $effect(() => {
    const shown = current;
    // A default edit also captures settings of legacy Sessions on the server.
    // Reread those rows before treating a changed start value as their choice.
    const defaults = shown ? agentDefaults(shown.agentAddress) : null;
    const requestKey =
      shown?.kind === 'session'
        ? `${shown.key}::${shown.epoch}::${context.sessionsRefreshToken}::${rowRevision}::${JSON.stringify([defaults.model, defaults.thinkingEffort])}`
        : '';
    untrack(() => {
      if (!requestKey) {
        if (requestedRowKey) {
          requestedRowKey = '';
          rowRequestVersion += 1;
        }
        return;
      }
      if (requestKey === requestedRowKey) {
        return;
      }
      requestedRowKey = requestKey;
      void loadRow(requestKey, shown, ++rowRequestVersion);
    });
  });

  async function loadRow(requestKey, shown, requestVersion) {
    const writes = writesFor(shown.key);
    const revisionAtStart = writes.revision;
    const writingAtStart = writes.active > 0;
    try {
      const result = await context.chatController.getSession(
        shown.agentAddress,
        shown.sessionId,
      );
      // A read overlapping a write may predate its commit even if the RPC
      // reply has not arrived yet. The last write schedules a replacement.
      if (
        requestKey !== requestedRowKey ||
        requestVersion !== rowRequestVersion ||
        shown.epoch !== epochFor(shown.key) ||
        writingAtStart ||
        revisionAtStart !== writes.revision
      ) {
        return;
      }
      const session = result?.session;
      if (!isRecord(session)) {
        return;
      }
      context.chatController.applySessionCompactionPolicy(
        shown.agentAddress,
        shown.sessionId,
        session.compaction_policy_effective,
      );
      rows = {
        ...rows,
        [shown.key]: {
          epoch: shown.epoch,
          isPersonalChat: session.is_personal_chat === true,
          workingProjectId: text(session.working_project_id) || null,
          sshDirectory: session.ssh_directory ?? null,
          projectKnown: true,
          overrides: isRecord(session.agent_overrides)
            ? session.agent_overrides
            : {},
          goal: isRecord(session.goal) ? session.goal : null,
          plan: isRecord(session.plan) ? session.plan : null,
          fastMode: session.fast_mode === true,
          execution: normalizeExecution(session.execution),
        },
      };
    } catch {
      // Best effort: the footer keeps what it showed.
    }
  }

  function updateDraft(key, changes) {
    drafts = { ...drafts, [key]: { ...(drafts[key] ?? {}), ...changes } };
  }

  // `changes` maps override fields to a value, or '' to clear it.
  async function writeOverrides(shown, changes, currentGeneration) {
    const key = shown.key;
    const writes = writesFor(key);
    const { fast_mode: fastMode, execution, ...overrides } = changes;
    const request = Object.fromEntries(
      Object.entries(overrides).map(([field, value]) => [field, value || null]),
    );
    // A Model change can also turn off Fast. A failed second write must
    // never replay the first one over a newer Model choice in another view.
    function accept(submitted, patch) {
      rows = {
        ...rows,
        [writes.key]: {
          ...rowFor(writes.key, shown.epoch),
          epoch: shown.epoch,
          ...patch,
        },
      };
      acknowledge(writes.key, submitted);
    }
    writes.revision += 1;
    writes.active += 1;
    try {
      if (Object.keys(request).length) {
        const result = await context.chatController.setSessionAgentOverrides(
          shown.agentAddress,
          shown.sessionId,
          request,
          {
            remember: true,
            expectedGenerationId: context.sessionForKey(writes.key)
              ?.historyGeneration,
          },
        );
        if (!currentGeneration()) return false;
        accept(overrides, { overrides: result.agent_overrides });
        await context.refreshAgentDefaults(shown.agentAddress);
        if (!currentGeneration()) return false;
      }
      if (fastMode !== undefined) {
        await context.chatController.setSessionFastMode(
          shown.agentAddress,
          shown.sessionId,
          fastMode,
        );
        if (!currentGeneration()) return false;
        accept({ fast_mode: fastMode }, { fastMode });
      }
      if (execution !== undefined) {
        const result = await context.chatController.setSessionExecution(
          shown.agentAddress,
          shown.sessionId,
          execution,
        );
        if (!currentGeneration()) return false;
        accept(
          { execution },
          { execution: normalizeExecution(result.execution) },
        );
      }
      return true;
    } catch (error) {
      if (!currentGeneration()) return false;
      context.onError(
        `${t('chat.sessionSettings.saveError')} ${error?.message ?? ''}`.trim(),
        writes.key,
      );
      return false;
    } finally {
      writes.revision += 1;
      writes.active -= 1;
      if (
        currentGeneration() &&
        writes.active === 0 &&
        current?.key === writes.key
      ) {
        // Recover any initial/invalidation read dropped while writing.
        rowRevision += 1;
      }
    }
  }

  function selectOverrides(changes) {
    const shown = current;
    if (!shown) {
      return;
    }
    if (shown.kind === 'draft') {
      updateDraft(shown.key, changes);
      const defaults = { ...changes };
      delete defaults.fast_mode;
      delete defaults.execution;
      if (Object.keys(defaults).length) remember(shown, defaults);
      return;
    }
    remember(shown, changes);
  }

  // An Identity Agent rename keeps its Sessions' and drafts' settings under
  // the new id.
  function renameAgent(rename) {
    unsaved = Object.fromEntries(
      Object.entries(unsaved).map(([key, entry]) => {
        const renamed = rename.key(key);
        if (renamed === key) return [key, entry];
        return [
          renamed,
          {
            ...entry,
            shown: {
              ...entry.shown,
              key: renamed,
              agentAddress: rename.toAgent,
            },
          },
        ];
      }),
    );
    drafts = rename.keys(drafts);
    rows = rename.keys(rows);
    saving = rename.keys(saving);
    for (const [key, save] of saves) {
      const renamed = rename.key(key);
      if (renamed !== key) {
        save.key = renamed;
        saves.delete(key);
        saves.set(renamed, save);
      }
    }
    for (const key of Object.keys(overrideWrites)) {
      const renamed = rename.key(key);
      if (renamed !== key) {
        const writes = overrideWrites[key];
        writes.key = renamed;
        overrideWrites[renamed] = writes;
        delete overrideWrites[key];
      }
    }
  }

  return {
    flush: (key) =>
      saves.get(key)?.participant.flush() ?? Promise.resolve(true),
    hasPending: (key) => saves.get(key)?.participant.hasPending() ?? false,
    renameAgent,
    get view() {
      return view;
    },
    loadCatalog,
    setModelPickerOpen(open) {
      catalogLoader.trackPickerOpen(open);
      if (open) void loadCatalog().catch(() => {});
    },
    // The draft's Project: '' picks the Workspace, else a Project id.
    selectProject(value) {
      const shown = current;
      if (shown?.kind !== 'draft' || view?.project.editable !== true) {
        return;
      }
      updateDraft(shown.key, {
        workingProjectId: value || null,
        sshDirectory: undefined,
        ...(projectUsesSsh(value) ? { execution: undefined } : {}),
      });
      remember(shown, { workingProjectId: value || null });
    },
    selectSshDirectory(directory) {
      const shown = current;
      if (shown?.kind !== 'draft' || view?.project.editable !== true) return;
      updateDraft(shown.key, {
        workingProjectId: null,
        sshDirectory: {
          host: directory.host.trim(),
          path: directory.path.trim(),
        },
        execution: undefined,
      });
    },
    // A draft started in a Project of the by-Project Session list (null: the
    // Workspace). Unlike `selectProject`, the Agent's default Project stays.
    startDraftIn(draft, workingProjectId) {
      if (!draft?.key || parseAgentAddress(draft.agentAddress).projectId) {
        return;
      }
      updateDraft(draft.key, {
        workingProjectId: workingProjectId || null,
        sshDirectory: undefined,
        ...(projectUsesSsh(workingProjectId) ? { execution: undefined } : {}),
      });
    },
    // The draft moved to another Agent's draft: it keeps working in
    // `workingProjectId`, with the new Agent's Model and effort.
    moveDraft(fromDraft, toDraft, workingProjectId) {
      if (!fromDraft?.key || !toDraft?.key || fromDraft.key === toDraft.key) {
        return;
      }
      const next = { ...drafts };
      const execution = next[fromDraft.key]?.execution;
      const sshDirectory = next[fromDraft.key]?.sshDirectory;
      delete next[fromDraft.key];
      next[toDraft.key] = {
        ...(parseAgentAddress(toDraft.agentAddress).projectId
          ? {}
          : { workingProjectId: workingProjectId || null, sshDirectory }),
        ...(execution ? { execution } : {}),
      };
      drafts = next;
    },
    // The effort is a separate preference. A temporary switch to a Model
    // with fewer levels or no Reasoning must leave it available on return.
    selectModel(value) {
      const changes = { model: value };
      if (view?.fastMode && !modelSupportsFastMode(value, catalog?.models)) {
        changes.fast_mode = false;
      }
      selectOverrides(changes);
    },
    selectFastMode(enabled) {
      if (!modelSupportsFastMode(view?.model, catalog?.models)) return;
      selectOverrides({ fast_mode: enabled });
    },
    selectThinkingEffort(value) {
      selectOverrides({ thinking_effort: value });
    },
    selectExecution(execution) {
      if (view?.executionLocked) return;
      selectOverrides({ execution: normalizeExecution(execution) });
    },
    // Where the displayed conversation's commands, Skills and files come
    // from: its Session, or the Project its draft chose (none: the Agent's
    // default Project).
    readScope({ pinDefaultProject = false } = {}) {
      const shown = current;
      if (shown?.kind === 'session') {
        return { sessionId: shown.sessionId };
      }
      const draft = shown ? drafts[shown.key] : null;
      if (draft?.sshDirectory) {
        return { workingProjectId: null, sshDirectory: draft.sshDirectory };
      }
      const projectId = draft?.workingProjectId;
      // Files and the first send must agree even if the Agent's default
      // changes on the server before this draft's roster refreshes.
      if (
        pinDefaultProject &&
        projectId === undefined &&
        shown &&
        !parseAgentAddress(shown.agentAddress).projectId
      ) {
        return {
          workingProjectId: agentDefaults(shown.agentAddress).rootProjectId,
        };
      }
      return projectId === undefined ? {} : { workingProjectId: projectId };
    },
    // The draft with what its new Session should start with.
    draftWithSettings(draft) {
      const settings = drafts[draft.key] ?? {};
      const defaults = agentDefaults(draft.agentAddress);
      const effort = settings.thinking_effort ?? defaults.thinkingEffort;
      const workingProjectId =
        settings.workingProjectId !== undefined
          ? settings.workingProjectId
          : defaults.rootProjectId;
      const sshDirectory = settings.sshDirectory;
      const remote = sshDirectory || projectUsesSsh(workingProjectId);
      return {
        ...draft,
        permissionProfile: settings.permissionProfile,
        refuseApprovals: settings.refuseApprovals,
        accessRead:
          draftAccessRead?.key === draft.key &&
          draftAccessRead.revision === view?.revision
            ? draftAccessRead.request
            : null,
        fastMode: settings.fast_mode === true,
        ...(settings.execution && !remote
          ? { execution: settings.execution }
          : {}),
        ...(sshDirectory ? { sshDirectory } : {}),
        ...(!parseAgentAddress(draft.agentAddress).projectId
          ? { workingProjectId }
          : {}),
        agentOverrides: {
          // A reset explicitly leaves resolution to the server, even when
          // the roster still shows the previous default.
          model: (settings.model ?? defaults.model) || undefined,
          ...(effort ? { thinking_effort: effort } : {}),
        },
      };
    },
    async resolveDraftAccess(draft) {
      const { accessRead, ...submission } = draft;
      if (submission.permissionProfile) return submission;
      try {
        const summary = await (accessRead ??
          getSessionPermissions({
            agentId: draft.agentAddress,
            workingProjectId: draft.workingProjectId,
          }));
        if (summary && !summary.session_only) {
          submission.permissionProfile = summary.agent_profile;
          submission.permissionRules = summary.agent_rules;
        }
        return submission;
      } catch (error) {
        context.onError(error.message, draft.key);
        return null;
      }
    },
    // The created Session starts from the submitted choices until its own
    // row answers. Only consume those choices; later draft edits still belong
    // to the next draft, not to the Session this older submission created.
    draftSent(draft, sessionState) {
      if (draftAccessRead?.key === draft.key) draftAccessRead = null;
      const settings = drafts[draft.key] ?? {};
      const { projectId: teamProjectId } = parseAgentAddress(
        draft.agentAddress,
      );
      rows = {
        ...rows,
        [sessionState.key]: {
          workingProjectId:
            teamProjectId ||
            (draft.workingProjectId !== undefined
              ? draft.workingProjectId
              : agentDefaults(draft.agentAddress).rootProjectId),
          projectKnown: true,
          sshDirectory: draft.sshDirectory ?? null,
          fastMode: draft.fastMode === true,
          execution: normalizeExecution(draft.execution),
          overrides: Object.fromEntries(
            [
              ['model', draft.agentOverrides?.model],
              ['thinking_effort', draft.agentOverrides?.thinking_effort],
            ].filter(([, value]) => value),
          ),
        },
      };
      const submitted = {
        permissionProfile: draft.permissionProfile,
        refuseApprovals: draft.refuseApprovals,
        workingProjectId: draft.workingProjectId,
        sshDirectory: draft.sshDirectory,
        fast_mode: draft.fastMode,
        execution: draft.execution,
        ...draft.agentOverrides,
      };
      const remaining = { ...settings };
      if (remaining.permissionProfile === submitted.permissionProfile)
        delete remaining.permissionProfile;
      const next = { ...drafts };
      if (
        Object.entries(remaining).every(
          ([field, value]) =>
            value === submitted[field] || (!value && !submitted[field]),
        )
      )
        delete next[draft.key];
      else next[draft.key] = remaining;
      drafts = next;
    },
    // `/model <value|reset>` updates the Agent's Model and captures it on
    // an existing Session. The next send can precede the roster refresh.
    // Keep a newer local choice if one was made while the command ran.
    modelCommandApplied({ agentAddress, draft, model, sessionKey = '' }) {
      if (draft) {
        const selected = drafts[draft.key];
        if (
          !selected?.model ||
          selected.model === draft.agentOverrides?.model
        ) {
          updateDraft(draft.key, {
            model,
            ...(selected?.fast_mode &&
            !modelSupportsFastMode(model, catalog?.models)
              ? { fast_mode: false }
              : {}),
          });
        }
      }
      if (sessionKey) {
        if (current?.key === sessionKey) {
          rowRevision += 1;
        }
      }
      context.refreshAgentDefaults(agentAddress);
    },
  };
}

function text(value) {
  return typeof value === 'string' ? value.trim() : '';
}

function isRecord(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}
