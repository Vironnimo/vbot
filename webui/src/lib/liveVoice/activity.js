import { isPlainObject } from '../values.js';

const CAPTION_LIMIT = 40;
const CAPTION_TEXT_LIMIT = 2000;
const ACTION_LIMIT = 40;
const LINK_KINDS = new Set(['session', 'terminal']);
export const isText = (value) => typeof value === 'string' && value.length > 0;

function sessionRef(value) {
  return isPlainObject(value) &&
    isText(value.agent_id) &&
    isText(value.session_id)
    ? { agent_id: value.agent_id, session_id: value.session_id }
    : null;
}

function boundCaption(text) {
  return text.length > CAPTION_TEXT_LIMIT
    ? text.slice(-CAPTION_TEXT_LIMIT)
    : text;
}

export function createCallActivity(state) {
  // Orders captions and actions of the current state.
  let sequence = 0;

  // Each caption frame carries the role's whole current turn so far, so it
  // replaces the open turn's text; a final frame also closes that turn.
  function applyCaption(frame) {
    const { role, text } = frame;
    if ((role !== 'user' && role !== 'assistant') || typeof text !== 'string')
      return;
    const final = frame.final === true;
    const captions = state.captions;
    const index = captions.findLastIndex(
      (entry) => entry.role === role && !entry.final,
    );
    let next;
    if (index >= 0) {
      next = captions.toSpliced(index, 1, {
        seq: captions[index].seq,
        role,
        text: boundCaption(text || captions[index].text),
        final,
      });
    } else {
      if (!text) return;
      sequence += 1;
      next = [
        ...captions,
        { seq: sequence, role, text: boundCaption(text), final },
      ];
    }
    state.captions = next.slice(-CAPTION_LIMIT);
  }

  // A link names one Session (agent_id, session_id) or Terminal (terminal_id).
  function actionLink(link) {
    if (!isPlainObject(link) || !LINK_KINDS.has(link.kind)) return null;
    if (!isText(link.ref)) return null;
    const ids =
      link.kind === 'session'
        ? { agent_id: link.agent_id, session_id: link.session_id }
        : { terminal_id: link.terminal_id };
    if (!Object.values(ids).every(isText)) return null;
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
    state.sessions = {
      voice: sessionRef(frame.voice),
      backend: sessionRef(frame.backend),
    };
  }

  return { applyCaption, applyAction, applySessions };
}
