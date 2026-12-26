import { getContext, setContext } from 'svelte';
import { SvelteMap, SvelteSet } from 'svelte/reactivity';
import {
  createAppChat,
  createSideChat,
  listFiles,
  startChatRun,
} from './api.js';
import { identityAgentRename, qualifyAgentAddress } from './agentAddress.js';
import { createChatSubmissions } from './chatState/submissions.js';
import { sessionInputParams } from './chatState/controller.js';
import { sessionKey } from './chatState/sessionState.js';
import { t } from './i18n.js';

const APP_CHATS = Symbol('vbot.appChats');

export function getAppChats() {
  return getContext(APP_CHATS);
}

export function provideAppChats(chats) {
  setContext(APP_CHATS, chats);
  return chats;
}

// Same 80 random bits and compact alphabet as a preallocated canonical Session id.
function newSessionId() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  const alphabet = '0123456789abcdefghjkmnpqrstvwxyz';
  return 'ses_' + Array.from(bytes, (byte) => alphabet[byte & 31]).join('');
}

export function newLaunch(source, id = newSessionId()) {
  const launch = $state({
    id,
    address: null,
    admitted: false,
    firstCommand: null,
    pending: null,
    source,
    invalidated: false,
    error: '',
  });
  return launch;
}

// Popups and inline drafts use the same host composer, file scope and
// admission receipt. Only the owner decides how to prepare the Session.
export function bindSessionDraft({
  launch,
  createSession,
  submit,
  onAdmitted,
}) {
  const resolve = () => {
    if (launch.invalidated) throw new Error(t('common.viewLoadError'));
    if (launch.address) return Promise.resolve(launch.address);
    if (!launch.pending) {
      launch.pending = Promise.resolve()
        .then(() => createSession(launch.id, launch.source))
        .then((address) => {
          if (launch.invalidated) throw new Error(t('common.viewLoadError'));
          // The server forks into the source's scope. A rename can overtake
          // the creation response, so install the address with its current owner.
          launch.address = launch.source
            ? { ...address, agent_id: launch.source.agent_id }
            : address;
          return launch.address;
        })
        .finally(() => (launch.pending = null));
    }
    return launch.pending;
  };
  async function sendFirst(content, options) {
    const address = await resolve();
    const agent = qualifyAgentAddress(address.agent_id, address.project_id);
    const draftKey = sessionKey(agent, address.session_id);
    const response = await submit(
      `embed:${draftKey}`,
      sessionInputParams(agent, address.session_id, content, {
        ...options,
        expectedGenerationId: address.generation_id,
      }),
    );
    launch.source = null;
    launch.firstCommand = response?.command_handled ? response : null;
    launch.admitted = true;
    onAdmitted?.(address, response);
    const currentAgent = qualifyAgentAddress(
      address.agent_id,
      address.project_id,
    );
    return {
      address,
      response,
      draftKey: sessionKey(currentAgent, address.session_id),
    };
  }
  // A specialist has no trustworthy file scope before the user sends. At
  // submission its actual Session can resolve typed @mentions normally.
  async function listFilesOnSend(request = {}) {
    const address = await resolve();
    return listFiles(
      qualifyAgentAddress(address.agent_id, address.project_id),
      {
        ...request,
        sessionId: address.session_id,
      },
    );
  }
  return { sendFirst, listFilesOnSend };
}

export function createAppChats(currentView) {
  let popups = $state.raw([]);
  const popup = $derived(popups.at(-1) ?? null);
  // Remember addresses and in-flight creations, never callbacks into retired views.
  const launches = new SvelteMap();
  const submit = createChatSubmissions(startChatRun);

  function dismiss(instance) {
    const index = popups.findIndex((entry) => entry.instance === instance);
    if (index >= 0) popups = popups.slice(0, index);
  }

  function show(config, fromPopup) {
    const view = currentView();
    const instance = Symbol();
    const entry = {
      ...config,
      view,
      instance,
      submit,
      opener: document.activeElement,
    };
    if (!fromPopup) popups = [entry];
    else if (popup?.instance === fromPopup) popups = [...popups, entry];
    return { close: () => dismiss(instance) };
  }

  function openSession(
    {
      address,
      title,
      notice,
      readOnly = false,
      presentation,
      includeInherited = true,
    },
    fromPopup,
  ) {
    return show(
      { address, title, notice, readOnly, presentation, includeInherited },
      fromPopup,
    );
  }

  function openDraft(config, createSession, { reuse, fromPopup, source } = {}) {
    let launch = reuse && launches.get(reuse);
    if (!launch) {
      launch = newLaunch(source);
      if (reuse) launches.set(reuse, launch);
    }
    const { sendFirst, listFilesOnSend } = bindSessionDraft({
      launch,
      createSession,
      submit,
      onAdmitted() {
        if (source && launches.get(reuse) === launch) launches.delete(reuse);
      },
    });
    return show({ ...config, sendFirst, launch, listFilesOnSend }, fromPopup);
  }

  function openSpecialist({ profile, key, createSession, ...config }) {
    const reuse = key ? JSON.stringify([currentView(), profile, key]) : null;
    return openDraft(
      config,
      createSession ?? ((id) => createAppChat(profile, id)),
      { reuse },
    );
  }

  function openSideDraft(
    { address, sourceGenerationId, ...config },
    fromPopup,
  ) {
    // The source generation is unique and follows an Identity Agent rename.
    const reuse = JSON.stringify(['side', sourceGenerationId]);
    // A fresh draft outcome is the server's decision that no live child exists.
    // Keep an unresolved launch id (including a lost create acknowledgement),
    // but never resurrect a previously resolved destination from this cache.
    if (launches.get(reuse)?.address) launches.delete(reuse);
    return openDraft(
      config,
      (id, source) =>
        createSideChat(
          qualifyAgentAddress(source.agent_id, source.project_id),
          source.session_id,
          sourceGenerationId,
          id,
        ),
      {
        reuse,
        fromPopup,
        source: address,
      },
    );
  }

  function close() {
    popups = [];
  }

  function forgetSession({ agentAddress, deletedSessionId }) {
    const matches = (address) =>
      address?.session_id === deletedSessionId &&
      qualifyAgentAddress(address.agent_id, address.project_id) ===
        agentAddress;
    for (const [key, launch] of launches) {
      if (matches(launch.address) || matches(launch.source)) {
        launch.invalidated = true;
        launches.delete(key);
      }
    }
    const removed = popups.find(
      (entry) =>
        matches(entry.address ?? entry.launch?.address) ||
        matches(entry.launch?.source),
    );
    if (removed) dismiss(removed.instance);
  }

  function renameAgent(oldId, newId, replayActiveRuns, roster) {
    const rename = identityAgentRename(oldId, newId, replayActiveRuns, roster);
    submit.renameAgent(rename);
    const moves = (address) =>
      !address?.project_id &&
      rename.moves(address?.agent_id, address?.session_id);
    const drafts = new SvelteSet(launches.values());
    for (const entry of popups) if (entry.launch) drafts.add(entry.launch);
    for (const launch of drafts) {
      for (const address of [launch.source, launch.address]) {
        if (moves(address)) address.agent_id = newId;
      }
    }
    popups = popups.map((entry) => {
      const address = entry.address;
      return moves(address)
        ? { ...entry, address: { ...address, agent_id: newId } }
        : entry;
    });
  }

  return {
    get popups() {
      return popups;
    },
    get popup() {
      return popup;
    },
    openSession,
    openSideDraft,
    openSpecialist,
    forgetSession,
    renameAgent,
    dismiss,
    close,
  };
}
