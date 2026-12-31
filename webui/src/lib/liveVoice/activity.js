import { isPlainObject } from '../values.js';

const CAPTION_LIMIT = 40;
const CAPTION_TEXT_LIMIT = 2000;
const ACTION_LIMIT = 40;
const LINK_KINDS = new Set(['session', 'terminal']);
export const isText = (value) => typeof value === 'string' && value.length > 0;

function sessionRef(value) {
  if (
    !isPlainObject(value) ||
    !isText(value.agent_id) ||
    !isText(value.session_id)
  )
    return null;
  const ref = { agent_id: value.agent_id, session_id: value.session_id };
  // A broken generation pin must never become an unpinned link.
  if (Object.hasOwn(value, 'generation_id')) {
    if (!isText(value.generation_id) || !value.generation_id.trim())
      return null;
    ref.generation_id = value.generation_id;
  }
  return ref;
}

function boundCaption(text) {
  return text.length > CAPTION_TEXT_LIMIT
    ? text.slice(-CAPTION_TEXT_LIMIT)
    : text;
}

export function createCallActivity(state) {
  // Orders captions and actions of the current state.
  let sequence = 0;
  const emptyTurns = [];

  // Each caption frame carries the role's whole current turn so far, so it
  // replaces the open turn's text; a final frame also closes that turn.
  function applyCaption(frame) {
    const { role, text } = frame;
    if ((role !== 'user' && role !== 'assistant') || typeof text !== 'string')
      return;
    const final = frame.final === true;
    const captions = state.captions;
    const turn =
      Number.isSafeInteger(frame.turn) && frame.turn > 0 ? frame.turn : null;
    if (frame.correction === true || frame.late === true) {
      if (!turn || !text || !final) return;
      const fixed = captions.findIndex(
        (entry) => entry.role === role && entry.turn === turn && entry.final,
      );
      if (fixed >= 0) {
        state.captions = captions.toSpliced(fixed, 1, {
          ...captions[fixed],
          text: boundCaption(text),
        });
      }
      if (fixed >= 0 || frame.late !== true) return;
    }
    const index =
      frame.late === true
        ? -1
        : captions.findLastIndex(
            (entry) => entry.role === role && !entry.final,
          );
    let next;
    if (index >= 0) {
      next = captions.toSpliced(index, 1, {
        seq: captions[index].seq,
        role,
        text: boundCaption(text || captions[index].text),
        final,
        ...(turn ? { turn } : {}),
      });
    } else {
      if (!text) {
        // A provider may close a turn before delivering its first text.
        // Reserve its position without showing an empty caption.
        if (final && turn) {
          emptyTurns.push({ role, turn, seq: ++sequence });
          if (emptyTurns.length > CAPTION_LIMIT) emptyTurns.shift();
        }
        return;
      }
      const pending =
        frame.late === true
          ? emptyTurns.findIndex(
              (entry) => entry.role === role && entry.turn === turn,
            )
          : -1;
      // Its position expired, so it must not become the newest caption.
      if (frame.late === true && pending < 0) return;
      const seq =
        pending >= 0 ? emptyTurns.splice(pending, 1)[0].seq : ++sequence;
      const after = captions.findLastIndex((entry) => entry.seq < seq);
      next = captions.toSpliced(after + 1, 0, {
        seq,
        role,
        text: boundCaption(text),
        final,
        ...(turn ? { turn } : {}),
      });
    }
    state.captions = next.slice(-CAPTION_LIMIT);
  }

  // A link names one Session, optionally pinned, or Terminal (terminal_id).
  function actionLink(link) {
    if (!isPlainObject(link) || !LINK_KINDS.has(link.kind)) return null;
    if (!isText(link.ref)) return null;
    const ids =
      link.kind === 'session'
        ? sessionRef(link)
        : isText(link.terminal_id)
          ? { terminal_id: link.terminal_id }
          : null;
    if (!ids) return null;
    return {
      ref: link.ref,
      kind: link.kind,
      label: isText(link.label) ? link.label : link.ref,
      ...ids,
    };
  }

  function applyAction(frame) {
    if (!isText(frame.tool)) return;
    sequence += 1;
    const action = {
      seq: sequence,
      tool: frame.tool,
      ok: frame.ok === true,
      arguments: isPlainObject(frame.arguments) ? { ...frame.arguments } : {},
      result: typeof frame.result === 'string' ? frame.result : '',
      links: (Array.isArray(frame.links) ? frame.links : [])
        .map(actionLink)
        .filter(Boolean),
    };
    state.actions = [...state.actions, action].slice(-ACTION_LIMIT);
  }

  function applySessions(frame) {
    const work = sessionRef(frame.work);
    if (work) {
      for (const key of ['agent_name', 'title']) {
        if (isText(frame.work[key])) work[key] = frame.work[key];
      }
    }
    state.sessions = {
      voice: sessionRef(frame.voice),
      backend: sessionRef(frame.backend),
      work,
    };
  }

  return { applyCaption, applyAction, applySessions };
}
