import {
  ApiClientError,
  RPC_ERROR_HTTP,
  RPC_ERROR_NETWORK,
  RPC_ERROR_RESPONSE,
} from '../apiErrors.js';
import { holdsSecretArgument, isBareSecretCommand } from '../agentSecrets.js';
import { trackAnswer } from '../clientMetrics.js';
import { containsPotentialApiKey } from '../secretDetection.js';
import { t } from '../i18n.js';

const STORAGE_KEY = 'vbot.pending-chat-inputs';
const MAX_PENDING_INPUTS = 32;
// A confirmed send can outlive a failed storage cleanup. All controllers in
// this tab must retire its identity even while the stale record is readable.
const retiredByStorage = new WeakMap();

// The controller owns submissions. This private helper keeps an ordinary
// message's exact prepared request and identity across uncertain acknowledgments.
// Restoring a page only reads these records; a deliberate send performs retries.
export function createChatSubmissions(send, storage = browserStorage()) {
  let pending = [];
  // Purge older pending requests before they can be restored or retried.
  readPending(storage);

  function persist(entries) {
    if (!storage) return false;
    try {
      if (entries.length) storage.setItem(STORAGE_KEY, JSON.stringify(entries));
      else storage.removeItem(STORAGE_KEY);
      return true;
    } catch {
      // A full or unavailable storage keeps the identities for this controller.
      return false;
    }
  }

  function forget(record) {
    pending = pending.filter((entry) => entry.inputId !== record.inputId);
    if (!record.persisted) return;
    const retired = retiredByStorage.get(storage) ?? new Set();
    retired.add(record.inputId);
    retiredByStorage.set(storage, retired);
    readPending(storage);
  }

  // Only the lookup scope follows a confirmed Identity Agent rename. The
  // server checks the receipt against the original request, old address and all.
  function renameAgent(rename) {
    const prefix = `:${rename.fromAgent}::`;
    function move(entries) {
      let changed = false;
      for (const entry of entries) {
        const boundary = entry.scope.lastIndexOf(prefix) + 1;
        if (!boundary) continue;
        const key = entry.scope.slice(boundary);
        const next = rename.key(key);
        if (next === key || !canFollowRename(JSON.parse(entry.request)))
          continue;
        entry.scope = entry.scope.slice(0, boundary) + next;
        changed = true;
      }
      return changed;
    }
    move(pending);
    const stored = readPending(storage);
    if (stored && move(stored)) persist(stored);
  }

  async function submit(scope, params) {
    // Slash input can execute Commands, including a Secret command. Retain its
    // identity only in memory for an explicit retry: ordinary slash text is
    // deduplicated by admission, while Commands ignore the id as before.
    // Neither automatic replay nor browser persistence is safe for Commands.
    const commandCandidate = Boolean(slashCommandText(params.content));
    const request = JSON.stringify(params);
    const sensitive = containsPotentialKeyInValue(params);
    const intent = inputIdentity(request);
    // An embed and Open in Chat share a receipt. Its successful retry in
    // either retires the other controller's cached copy too. Keep local-only
    // identities, and all identities while storage cannot be read.
    const stored = commandCandidate ? null : readPending(storage);
    if (stored) {
      const ids = new Set(stored.map((entry) => entry.inputId));
      pending = pending.filter(
        (entry) => !entry.persisted || ids.has(entry.inputId),
      );
    }
    const matches = (entry) =>
      !retiredByStorage.get(storage)?.has(entry.inputId) &&
      entry.scope === scope &&
      (entry.request === request || inputIdentity(entry.request) === intent);
    let record = pending.find(matches);
    if (!record) {
      const saved = stored?.find(matches);
      const input = saved ?? { scope, request, inputId: newInputId() };
      const persisted =
        Boolean(saved) ||
        (stored &&
          !sensitive &&
          persist([...stored, input].slice(-MAX_PENDING_INPUTS)));
      record = { ...input, persisted };
      pending = [...pending.slice(-(MAX_PENDING_INPUTS - 1)), record];
    }
    const answerFrom = trackAnswer();
    const prepared = {
      ...JSON.parse(record.request),
      input_id: record.inputId,
    };
    for (let attempt = 0; ; attempt += 1) {
      try {
        const response = await send(prepared);
        // A retained receipt can acknowledge storage but also confirm the
        // queued message never reached a Run. Keep the composer intact and
        // retire this input id so only an explicit Send starts a new attempt.
        if (
          response?.accepted === true &&
          response.input_state === 'unavailable'
        )
          throw new Error(t('chat.inputUndeliverable'));
        if (commandCandidate && response?.command_handled === true) {
          forget(record);
          return response;
        }
        if (
          !response ||
          (response.accepted !== true &&
            response.queued !== true &&
            typeof response.run_id !== 'string')
        ) {
          throw new ApiClientError(
            RPC_ERROR_RESPONSE,
            'Chat response names no accepted input, Run or Queue item',
          );
        }
        forget(record);
        // A receipt (`accepted`) repeats an earlier send's Run.
        if (response.run_id && response.accepted !== true)
          answerFrom(response.run_id);
        return response;
      } catch (error) {
        const uncertain = uncertainAcknowledgment(error);
        if (!uncertain) forget(record);
        if (uncertain && attempt === 0 && !commandCandidate) continue;
        throw error;
      }
    }
  }

  submit.renameAgent = renameAgent;
  return submit;
}

function canFollowRename(params) {
  return (
    params.session_id &&
    typeof params.expected_generation_id === 'string' &&
    params.expected_generation_id &&
    !slashCommandText(params.content)
  );
}

// UI location is captured by the app for the user's message. A retry made
// after navigation must replay the original location as part of the exact
// admitted envelope. All user choices, attachments and the destination
// continue to distinguish separate inputs.
function inputIdentity(request) {
  const params = JSON.parse(request);
  delete params.ui_context;
  // The matching scope already pins the current Agent, Session and area.
  // A renamed request must still name the same Session generation.
  if (canFollowRename(params)) delete params.agent_id;
  return JSON.stringify(params);
}

export function uncertainAcknowledgment(error) {
  return (
    error?.code === RPC_ERROR_NETWORK ||
    error?.code === RPC_ERROR_RESPONSE ||
    error?.code === 'internal_error' ||
    (error?.code === RPC_ERROR_HTTP && error.status >= 500)
  );
}

function slashCommandText(content, hasAttachments = false) {
  const texts =
    typeof content === 'string'
      ? [content]
      : Array.isArray(content)
        ? content
            .filter((block) => block?.type === 'text')
            .map((block) => block.text)
        : [];
  if (texts.length !== 1) return '';
  const text = texts[0];
  // CommandDispatcher accepts mixed content only for /secret. An ordinary
  // slash-prefixed message with attachments needs the same retry identity as
  // other user input; a Secret value must never enter submission storage.
  if (
    (hasAttachments || (Array.isArray(content) && content.length !== 1)) &&
    !isBareSecretCommand(text) &&
    !holdsSecretArgument(text)
  )
    return '';
  return typeof text === 'string' && text.trimStart().startsWith('/')
    ? text.trim()
    : '';
}

// Widget delivery and the composer's Send/Queue label use the same catalog.
export function namesKnownCommand(
  content,
  availableSkills,
  hasAttachments = false,
) {
  const text = slashCommandText(content, hasAttachments);
  if (!text) return false;
  const [name, argument] = text.slice(1).split(/\s+/, 2);
  const command = availableSkills?.find(
    (item) => item?.type === 'command' && item.name === name.toLowerCase(),
  );
  if (!command) return false;
  if (command.argument === 'none') return !argument;
  if (command.argument === 'required') return Boolean(argument);
  return true;
}

function newInputId() {
  if (typeof globalThis.crypto?.randomUUID === 'function') {
    return `inp_${globalThis.crypto.randomUUID()}`;
  }
  return `inp_${Date.now().toString(36)}_${Math.random().toString(36).slice(2)}_${Math.random().toString(36).slice(2)}`;
}

function browserStorage() {
  try {
    return globalThis.sessionStorage ?? null;
  } catch {
    return null;
  }
}

function readPending(storage) {
  if (!storage) return null;
  try {
    const entries = JSON.parse(storage.getItem(STORAGE_KEY) ?? '[]');
    if (!Array.isArray(entries)) return [];
    const retired = retiredByStorage.get(storage);
    const safe = entries
      .filter(
        (entry) =>
          typeof entry?.scope === 'string' &&
          typeof entry.request === 'string' &&
          isSafeStoredRequest(entry.request) &&
          typeof entry.inputId === 'string' &&
          !retired?.has(entry.inputId) &&
          entry.inputId.length > 0 &&
          entry.inputId.length <= 128,
      )
      .slice(-MAX_PENDING_INPUTS);
    if (safe.length !== entries.length) {
      try {
        if (safe.length) storage.setItem(STORAGE_KEY, JSON.stringify(safe));
        else storage.removeItem(STORAGE_KEY);
      } catch {
        // Retry cleanup on the next read, keeping other live identities usable.
        return safe;
      }
    }
    retiredByStorage.delete(storage);
    return safe;
  } catch {
    return null;
  }
}

// Inspect decoded values: JSON escapes such as \n and \t otherwise hide
// the boundary immediately before a key prefix.
function containsPotentialKeyInValue(value) {
  if (typeof value === 'string') return containsPotentialApiKey(value);
  if (value && typeof value === 'object') {
    return Object.values(value).some(containsPotentialKeyInValue);
  }
  return false;
}

function isSafeStoredRequest(request) {
  try {
    const params = JSON.parse(request);
    return (
      !slashCommandText(params.content) && !containsPotentialKeyInValue(params)
    );
  } catch {
    return false;
  }
}
