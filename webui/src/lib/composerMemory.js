// Cross-mount memory for the chat composer: per-session drafts and per-agent
// send history, both mirrored to localStorage so they survive a page reload.
//
// The chat surface is torn down whenever the user leaves the Chat tab, so the
// composer's own component state cannot remember an unsent draft. This module
// is the app-level home that outlives that unmount. The in-memory copy is the
// live source (instant across tab switches); localStorage is the durable copy
// (debounced during typing, flushed on unmount/unload) so a reload restores it.
//
// Three scopes, three keys:
//   - draft  → keyed by the full session key (`<agent>::<session>`): each
//     conversation remembers its own unsent text. Drafts with picker
//     selections store { text, files } together so another tab can never
//     apply a path's working directory to a different edit.
//   - attachment → keyed by that same full session key: completed uploads stay
//     with their originating conversation until sent or removed.
//   - history → keyed by the agent id/address alone: the messages you sent to
//     an agent are recallable from any of its sessions.
//
// Several browser tabs share one origin's localStorage. A tab therefore never
// writes its whole in-memory maps back: it records which drafts/attachments it
// changed, which messages it sent, and which Agents were renamed. It re-reads
// the stored maps and applies those changes on persist, and adopts other tabs'
// writes from the `storage` event. Concurrent tabs neither erase nor resurrect
// each other's entries.
//
// A `/secret` command with an argument can hold a Secret value: it is never
// kept as a draft or a history entry, so it reaches neither memory nor
// localStorage.

import { holdsSecretArgument } from './agentSecrets.js';
import { identityAgentRename } from './agentAddress.js';
import { containsPotentialApiKey } from './secretDetection.js';
import {
  ACCESS_LOSS_DEVICES_UNAVAILABLE,
  onAccessLoss,
} from './api/accessLoss.js';

const DRAFTS_STORAGE_KEY = 'vbot.composer.drafts.v1';
const HISTORY_STORAGE_KEY = 'vbot.composer.history.v1';
const ATTACHMENTS_STORAGE_KEY = 'vbot.composer.attachments.v1';
const WINDOW_DRAFTS_STORAGE_KEY = 'vbot.composer.window-drafts.v1';

// Caps keep localStorage bounded on a long-lived install. Drafts clear on send,
// so abandoned ones are the only growth; history is the durable list.
const MAX_DRAFT_SESSIONS = 80;
const MAX_HISTORY_PER_AGENT = 100;
const PERSIST_DEBOUNCE_MS = 350;

let drafts = readStore(DRAFTS_STORAGE_KEY) ?? {};
let histories = readStore(HISTORY_STORAGE_KEY) ?? {};
let attachments = readStore(ATTACHMENTS_STORAGE_KEY) ?? {};
// Before a Quick Chat has a Session, and throughout an Ephemeral Session,
// its draft survives a reload but belongs only to that Desktop window.
let windowDrafts = readStore(WINDOW_DRAFTS_STORAGE_KEY) ?? {};
let windowDraftsDirty = false;
// Oldest edit first. A rename moves the edit itself, including removals.
let pendingDraftEdits = new Map();
let pendingDraftRenames = [];
const draftListeners = new Set();
const agentRenameListeners = new Set();
const attachmentListeners = new Set();
// Native File/Blob objects and their server tickets stay in this tab.
const parkedMedia = new Map();
// An already-running upload can settle after its composer unmounts.
const detachedUploads = new Set();
let mediaGeneration = 0;
export function currentMediaGeneration() {
  return mediaGeneration;
}
export function detachedUploadScopes() {
  return Array.from(detachedUploads, ({ getKey }) => getKey);
}

export function trackDetachedUpload(getKey, generation, take) {
  if (generation !== mediaGeneration) return null;
  const entry = { getKey, take };
  detachedUploads.add(entry);
  notifyPendingAttachments({ detachedUploadsChanged: true });
  return () => {
    if (detachedUploads.delete(entry))
      notifyPendingAttachments({ detachedUploadsChanged: true });
  };
}

export function parkDraftMedia(key, entry, generation) {
  if (!key || generation !== mediaGeneration) {
    entry.transfer.cancel();
    return;
  }
  const items = parkedMedia.get(key) ?? [];
  items.push(entry);
  parkedMedia.set(key, items);
  notifyPendingAttachments({ mediaKey: key });
}
export function takeDraftMedia(key, acceptRecording) {
  const entries = parkedMedia.get(key) ?? [];
  const taken = [];
  const remaining = [];
  // Reclaim the original file slots before the user can add later files.
  // Until then the previous owner can still publish a completed upload.
  for (const entry of detachedUploads) {
    if (entry.getKey() !== key) continue;
    const upload = entry.take();
    if (upload) taken.push(upload);
  }
  for (const entry of entries) {
    if (entry.kind === 'recording' && !acceptRecording) {
      remaining.push(entry);
      continue;
    }
    taken.push(entry);
    if (entry.kind === 'recording') acceptRecording = false;
  }
  if (remaining.length) parkedMedia.set(key, remaining);
  else parkedMedia.delete(key);
  return taken.sort((a, b) => (a.index ?? -1) - (b.index ?? -1));
}
function forgetDraftMedia() {
  mediaGeneration++;
  for (const entries of parkedMedia.values())
    for (const entry of entries) entry.transfer.cancel();
  parkedMedia.clear();
  if (detachedUploads.size > 0) {
    detachedUploads.clear();
    notifyPendingAttachments({ detachedUploadsChanged: true });
  }
}
onAccessLoss((reason) => {
  if (reason !== ACCESS_LOSS_DEVICES_UNAVAILABLE) forgetDraftMedia();
});
// Only additions and explicit removals belong to this tab. An unchanged file
// in a dirty Session must not return after another tab removed or sent it.
let pendingAttachmentChanges = [];
// Sends and Agent renames since the last persist, replayed in their original
// order so a rename also moves sends that have not reached storage yet.
let pendingHistoryChanges = [];
let persistTimer = null;

adoptOtherTabWrites();

function storageFor(storageKey) {
  return storageKey === WINDOW_DRAFTS_STORAGE_KEY
    ? globalThis.sessionStorage
    : globalThis.localStorage;
}

// The stored map, `{}` when absent, or `null` when storage is unavailable or
// holds corrupt JSON (the caller then keeps its in-memory copy).
function readStore(storageKey) {
  try {
    const storage = storageFor(storageKey);
    if (!storage) {
      return null;
    }
    const parsed = parseStore(storage.getItem(storageKey));
    if (!parsed) return parsed;
    const cleaned = cleanStoredText(storageKey, parsed);
    if (JSON.stringify(cleaned) !== JSON.stringify(parsed)) {
      storage.setItem(storageKey, JSON.stringify(cleaned));
    }
    return cleaned;
  } catch {
    // Storage disabled (private browsing): never throw into module load.
    return null;
  }
}

function cleanStoredText(storageKey, store) {
  if (
    storageKey === DRAFTS_STORAGE_KEY ||
    storageKey === WINDOW_DRAFTS_STORAGE_KEY
  ) {
    return Object.fromEntries(
      Object.entries(store).filter(([, value]) => {
        const text = draftText(value);
        return !containsPotentialApiKey(text) && !holdsSecretArgument(text);
      }),
    );
  }
  if (storageKey === HISTORY_STORAGE_KEY) {
    return Object.fromEntries(
      Object.entries(store).map(([key, value]) => [
        key,
        Array.isArray(value) ? value.filter(canKeepHistoryEntry) : [],
      ]),
    );
  }
  return store;
}

function parseStore(raw) {
  if (!raw) {
    return {};
  }
  try {
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed)
      ? parsed
      : null;
  } catch {
    return null;
  }
}

function writeStore(storageKey, value) {
  try {
    const storage = storageFor(storageKey);
    if (!storage) {
      return false;
    }
    storage.setItem(storageKey, JSON.stringify(value));
    return true;
  } catch {
    // Storage unavailable or over quota: the in-memory copy still serves this
    // browser session, only durability across a reload is lost.
    return false;
  }
}

function schedulePersist() {
  if (typeof setTimeout !== 'function') {
    persistNow();
    return;
  }
  if (persistTimer !== null) {
    return;
  }
  persistTimer = setTimeout(() => {
    persistTimer = null;
    persistNow();
  }, PERSIST_DEBOUNCE_MS);
}

function persistNow() {
  if (windowDraftsDirty && writeStore(WINDOW_DRAFTS_STORAGE_KEY, windowDrafts))
    windowDraftsDirty = false;
  if (pendingDraftEdits.size > 0 || pendingDraftRenames.length > 0) {
    const stored = readStore(DRAFTS_STORAGE_KEY);
    if (stored) drafts = withPendingDrafts(stored);
    if (writeStore(DRAFTS_STORAGE_KEY, drafts)) {
      pendingDraftEdits.clear();
      pendingDraftRenames = [];
    }
    notifyDrafts();
  }
  if (pendingAttachmentChanges.length > 0) {
    attachments = withPendingAttachments(
      readStore(ATTACHMENTS_STORAGE_KEY) ?? attachments,
    );
    pruneOldest(attachments, MAX_DRAFT_SESSIONS);
    if (writeStore(ATTACHMENTS_STORAGE_KEY, attachments)) {
      pendingAttachmentChanges = [];
    }
    notifyPendingAttachments();
  }
  if (pendingHistoryChanges.length > 0) {
    const stored = readStore(HISTORY_STORAGE_KEY) ?? histories;
    histories = withPendingHistory(stored);
    if (writeStore(HISTORY_STORAGE_KEY, histories)) {
      pendingHistoryChanges = [];
    }
  }
}

function withPendingDrafts(stored, renames = pendingDraftRenames) {
  let merged = { ...stored };
  for (const rename of renames) merged = rename.keys(merged);
  for (const [key, { text, base, removed }] of pendingDraftEdits) {
    // A send can finish before the storage event for another tab's next
    // draft. Only remove the version we saw or the text we just consumed.
    if (
      !text &&
      !sameDraft(merged[key], base) &&
      !sameDraft(merged[key], removed)
    )
      continue;
    delete merged[key];
    if (text) merged[key] = text;
  }
  pruneOldest(merged, MAX_DRAFT_SESSIONS);
  return merged;
}

function recordDraftEdit(key, edit) {
  pendingDraftEdits.delete(key);
  pendingDraftEdits.set(key, edit);
}

function withPendingHistory(base) {
  let merged = { ...base };
  for (const change of pendingHistoryChanges) {
    if (change.from) {
      merged = withRenamedHistory(merged, change.from, change.to);
    } else {
      const { agentKey, entry } = change;
      merged[agentKey] = withHistoryEntry(merged[agentKey], entry);
    }
  }
  return merged;
}

function withPendingAttachments(base) {
  let merged = { ...base };
  for (const change of pendingAttachmentChanges) {
    if (change.fromAgent) {
      merged = change.keys(merged);
      continue;
    }
    const { sessionKey, removed, added, order } = change;
    const current = Array.isArray(merged[sessionKey])
      ? merged[sessionKey].filter(isStoredAttachment)
      : [];
    const next = current.filter(
      (attachment) => !removed.includes(attachment.attachment_id),
    );
    for (const attachment of added) {
      const index = next.findIndex(
        (entry) => entry.attachment_id === attachment.attachment_id,
      );
      if (index >= 0) {
        next[index] = attachment;
        continue;
      }
      // Uploads can finish out of order. Use surviving neighbours as
      // anchors without bringing back anything removed by another tab.
      const position = order.get(attachment.attachment_id);
      const before = next.findIndex(
        (entry) => order.get(entry.attachment_id) > position,
      );
      next.splice(before < 0 ? next.length : before, 0, attachment);
    }
    delete merged[sessionKey];
    if (next.length > 0) merged[sessionKey] = next;
  }
  return merged;
}

// Another tab persisted: adopt its maps, keeping this tab's not yet persisted
// changes on top. The listener lives as long as this app-wide module.
function adoptOtherTabWrites() {
  if (typeof window === 'undefined' || !window.addEventListener) {
    return;
  }
  window.addEventListener('storage', (event) => {
    const adoptAll = event.key === null;
    if (adoptAll || event.key === DRAFTS_STORAGE_KEY) {
      const external =
        readStore(DRAFTS_STORAGE_KEY) ??
        (adoptAll ? null : parseStore(event.newValue));
      if (external) {
        drafts = withPendingDrafts(
          cleanStoredText(DRAFTS_STORAGE_KEY, external),
        );
        notifyDrafts();
      }
    }
    if (adoptAll || event.key === ATTACHMENTS_STORAGE_KEY) {
      // Events can lag behind a newer local persist. Read current storage so
      // an older removal notification cannot erase a just-completed upload.
      const external =
        readStore(ATTACHMENTS_STORAGE_KEY) ??
        (adoptAll ? null : parseStore(event.newValue));
      if (external) {
        attachments = withPendingAttachments(external);
        notifyPendingAttachments();
      }
    }
    if (adoptAll || event.key === HISTORY_STORAGE_KEY) {
      const external =
        readStore(HISTORY_STORAGE_KEY) ??
        (adoptAll ? null : parseStore(event.newValue));
      if (external) {
        histories = withPendingHistory(
          cleanStoredText(HISTORY_STORAGE_KEY, external),
        );
      }
    }
  });
}

// Force the latest in-memory state to localStorage immediately. The composer
// calls this on unmount and before the page unloads so a debounced edit is
// never lost to a reload.
export function flushComposerMemory() {
  if (persistTimer !== null) {
    clearTimeout(persistTimer);
    persistTimer = null;
  }
  persistNow();
}

function isWindowDraft(key) {
  return key.startsWith('~quick:');
}

function updateWindowDraft(key, changes) {
  const next = { ...windowDrafts[key], ...changes };
  if (next.text || next.attachments?.length) windowDrafts[key] = next;
  else delete windowDrafts[key];
  windowDraftsDirty = true;
  schedulePersist();
}

function draftEntry(key) {
  return key && (isWindowDraft(key) ? windowDrafts[key] : drafts[key]);
}

function draftText(entry) {
  const text = typeof entry === 'string' ? entry : entry?.text;
  return typeof text === 'string' ? text : '';
}

function draftFiles(entry) {
  if (!Array.isArray(entry?.files)) return [];
  return entry.files.filter(
    (file) =>
      typeof file?.path === 'string' &&
      file.path &&
      (file.root == null || typeof file.root === 'string'),
  );
}

export function sameDraftFiles(left, right) {
  return (
    left.length === right.length &&
    left.every(
      (item, index) =>
        item.path === right[index].path && item.root === right[index].root,
    )
  );
}

function sameDraft(left, right) {
  return (
    left === right ||
    (draftText(left) === draftText(right) &&
      sameDraftFiles(draftFiles(left), draftFiles(right)))
  );
}

export function getDraft(sessionKey) {
  return draftText(draftEntry(sessionKey));
}

export function getDraftFiles(sessionKey) {
  return draftFiles(draftEntry(sessionKey));
}

// A popup and a retained Chat may both hold the same Session. Notify only
// when the text or its file selections change. Text excluded from
// composer memory is never broadcast to a second input.
export function subscribeDraft(sessionKey, listener) {
  let previous = draftEntry(sessionKey);
  const update = () => {
    const value = draftEntry(sessionKey);
    if (sameDraft(previous, value)) return;
    const replaced = previous;
    previous = value;
    listener(draftText(value), draftText(replaced), draftFiles(value));
  };
  draftListeners.add(update);
  return () => draftListeners.delete(update);
}

function notifyDrafts() {
  for (const update of draftListeners) update();
}

export function setDraft(sessionKey, text, files = []) {
  if (!sessionKey) {
    return;
  }
  const next = typeof text === 'string' ? text : '';
  if (!next || holdsSecretArgument(next) || containsPotentialApiKey(next)) {
    clearDraft(sessionKey);
    return;
  }
  const entry = files.length ? { text: next, files } : next;
  if (sameDraft(draftEntry(sessionKey), entry)) {
    return;
  }
  if (isWindowDraft(sessionKey)) {
    updateWindowDraft(sessionKey, { text: next, files });
    notifyDrafts();
    return;
  }
  // Re-insert at the end so the most recently edited session is the freshest
  // for the insertion-order LRU prune below.
  const base =
    pendingDraftEdits.get(sessionKey)?.base ?? drafts[sessionKey] ?? '';
  delete drafts[sessionKey];
  drafts[sessionKey] = entry;
  recordDraftEdit(sessionKey, { text: entry, base });
  pruneOldest(drafts, MAX_DRAFT_SESSIONS);
  schedulePersist();
  notifyDrafts();
}

export function clearDraft(sessionKey) {
  if (!sessionKey) return;
  if (isWindowDraft(sessionKey)) {
    if (windowDrafts[sessionKey]?.text) {
      updateWindowDraft(sessionKey, { text: '', files: [] });
      notifyDrafts();
    }
    return;
  }
  if (!(sessionKey in drafts)) return;
  const removed = drafts[sessionKey];
  const base = pendingDraftEdits.get(sessionKey)?.base ?? removed;
  delete drafts[sessionKey];
  recordDraftEdit(sessionKey, { text: '', base, removed });
  schedulePersist();
  notifyDrafts();
}

// Attachments have already been uploaded when they enter this store, so their
// opaque ids can safely outlive a Composer mount. Browser object URLs and File
// instances deliberately stay in the component; neither survives a reload.
export function getPendingAttachments(sessionKey) {
  if (!sessionKey) {
    return [];
  }
  const stored = isWindowDraft(sessionKey)
    ? windowDrafts[sessionKey]?.attachments
    : attachments[sessionKey];
  if (!Array.isArray(stored)) {
    return [];
  }
  return stored
    .filter(isStoredAttachment)
    .map((attachment) => ({ ...attachment }));
}

// Mounted composers keep upload progress locally, but completed attachments
// follow this shared store, including removals and sends in another tab.
// A rename also names the moved Agent so they can move their running uploads.
export function subscribePendingAttachments(listener) {
  attachmentListeners.add(listener);
  return () => attachmentListeners.delete(listener);
}

function notifyPendingAttachments(change) {
  for (const listener of attachmentListeners) listener(change);
}

export function setPendingAttachments(sessionKey, values) {
  if (!sessionKey) {
    return;
  }
  const next = Array.isArray(values)
    ? values.filter(isStoredAttachment).map(toStoredAttachment)
    : [];
  const previous = getPendingAttachments(sessionKey).map(toStoredAttachment);
  if (JSON.stringify(next) === JSON.stringify(previous)) {
    return;
  }
  if (isWindowDraft(sessionKey)) {
    updateWindowDraft(sessionKey, { attachments: next });
    notifyPendingAttachments();
    return;
  }
  pendingAttachmentChanges.push({
    sessionKey,
    order: new Map(next.map((entry, index) => [entry.attachment_id, index])),
    removed: previous
      .filter(
        (attachment) =>
          !next.some(
            (entry) => entry.attachment_id === attachment.attachment_id,
          ),
      )
      .map((attachment) => attachment.attachment_id),
    added: next.filter(
      (attachment) =>
        !previous.some(
          (entry) => JSON.stringify(entry) === JSON.stringify(attachment),
        ),
    ),
  });
  // A storage event can arrive after this local operation. Merge against what
  // the other tab already wrote, without copying our stale unchanged files.
  attachments = withPendingAttachments(
    readStore(ATTACHMENTS_STORAGE_KEY) ?? attachments,
  );
  pruneOldest(attachments, MAX_DRAFT_SESSIONS);
  schedulePersist();
  notifyPendingAttachments();
}

function isStoredAttachment(attachment) {
  return (
    attachment &&
    typeof attachment === 'object' &&
    typeof attachment.attachment_id === 'string' &&
    attachment.attachment_id.trim() !== '' &&
    typeof attachment.filename === 'string' &&
    attachment.filename.trim() !== '' &&
    typeof attachment.media_type === 'string' &&
    attachment.media_type.trim() !== ''
  );
}

function toStoredAttachment(attachment) {
  return {
    attachment_id: attachment.attachment_id,
    filename: attachment.filename,
    media_type: attachment.media_type,
  };
}

// Insertion-order LRU: drop the least recently edited sessions past the cap.
function pruneOldest(store, max) {
  const keys = Object.keys(store);
  if (keys.length <= max) {
    return;
  }
  for (const staleKey of keys.slice(0, keys.length - max)) {
    delete store[staleKey];
  }
}

// Newest-first list of messages sent to this agent, deduplicated. The caller
// recalls index 0 first (most recent).
export function getHistory(agentKey) {
  if (!agentKey) {
    return [];
  }
  const list = histories[agentKey];
  return Array.isArray(list) ? list : [];
}

function canKeepHistoryEntry(entry) {
  return (
    typeof entry === 'string' &&
    entry.trim() !== '' &&
    !holdsSecretArgument(entry) &&
    !containsPotentialApiKey(entry)
  );
}

export function pushHistory(agentKey, text) {
  if (!agentKey) {
    return;
  }
  const entry = typeof text === 'string' ? text.trim() : '';
  if (!canKeepHistoryEntry(entry)) {
    return;
  }
  const existing = histories[agentKey];
  if (Array.isArray(existing) && existing[0] === entry) {
    return;
  }
  histories[agentKey] = withHistoryEntry(existing, entry);
  pendingHistoryChanges.push({ agentKey, entry });
  schedulePersist();
}

// Drop any earlier identical entry and float this one to the top, so a prompt
// reused across sessions stays near the front instead of cluttering the list.
// Re-applying the same ordered pushes is idempotent, so a merge can replay them
// onto a list that already contains them.
function withHistoryEntry(list, entry) {
  const existing = Array.isArray(list) ? list : [];
  if (existing[0] === entry) {
    return existing;
  }
  const next = [entry, ...existing.filter((item) => item !== entry)];
  if (next.length > MAX_HISTORY_PER_AGENT) {
    next.length = MAX_HISTORY_PER_AGENT;
  }
  return next;
}

export function subscribeComposerAgentRenames(listener) {
  agentRenameListeners.add(listener);
  return () => agentRenameListeners.delete(listener);
}

// An Identity Agent was renamed: its Sessions' drafts and attachments
// (`<old>::<session>`, also an unsaved draft's key) and its send history move
// to the new id. Every open tab applies the rename it was told about; a key
// another tab already moved is simply absent, so repeating it changes nothing.
export function renameComposerAgent(
  oldAgentId,
  newAgentId,
  replayActiveRuns,
  roster,
) {
  if (!oldAgentId || !newAgentId || oldAgentId === newAgentId) {
    return;
  }
  const rename = identityAgentRename(
    oldAgentId,
    newAgentId,
    replayActiveRuns,
    roster,
  );
  pendingDraftRenames.push(rename);
  const edits = pendingDraftEdits;
  pendingDraftEdits = new Map();
  for (const [key, edit] of edits) {
    recordDraftEdit(rename.key(key), edit);
  }
  const stored = readStore(DRAFTS_STORAGE_KEY);
  drafts = stored
    ? withPendingDrafts(stored)
    : withPendingDrafts(drafts, [rename]);
  for (const [key, entries] of [...parkedMedia]) {
    const next = rename.key(key);
    if (next !== key) {
      parkedMedia.set(next, [...(parkedMedia.get(next) ?? []), ...entries]);
      parkedMedia.delete(key);
    }
  }
  notifyDrafts();
  attachments = rename.keys(attachments);
  pendingAttachmentChanges.push(rename);
  notifyPendingAttachments(rename);
  histories = withRenamedHistory(histories, oldAgentId, newAgentId);
  pendingHistoryChanges.push({ from: oldAgentId, to: newAgentId });
  for (const listener of agentRenameListeners) listener(rename);
  schedulePersist();
}

// The old id's history leads, followed by anything already kept for the new
// id (a former Agent of that id), deduplicated and bounded.
function withRenamedHistory(store, oldAgentId, newAgentId) {
  if (!Object.hasOwn(store, oldAgentId)) {
    return store;
  }
  const { [oldAgentId]: moved, ...rest } = store;
  const merged = [
    ...new Set([
      ...(Array.isArray(moved) ? moved : []),
      ...(Array.isArray(rest[newAgentId]) ? rest[newAgentId] : []),
    ]),
  ].slice(0, MAX_HISTORY_PER_AGENT);
  return { ...rest, [newAgentId]: merged };
}

// Test support: drop all in-memory and persisted composer memory.
export function resetComposerMemory() {
  forgetDraftMedia();
  drafts = {};
  histories = {};
  attachments = {};
  windowDrafts = {};
  windowDraftsDirty = false;
  pendingDraftEdits.clear();
  pendingDraftRenames = [];
  pendingAttachmentChanges = [];
  pendingHistoryChanges = [];
  if (persistTimer !== null) {
    clearTimeout(persistTimer);
    persistTimer = null;
  }
  writeStore(DRAFTS_STORAGE_KEY, drafts);
  writeStore(WINDOW_DRAFTS_STORAGE_KEY, windowDrafts);
  writeStore(HISTORY_STORAGE_KEY, histories);
  notifyDrafts();
  writeStore(ATTACHMENTS_STORAGE_KEY, attachments);
  notifyPendingAttachments();
}
