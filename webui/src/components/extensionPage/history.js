import { isSignedFileUrl } from '$lib/mediaUrls.js';
import {
  createExtensionRunStream,
  RUN_STREAM_TIMEOUT_MS,
} from '$lib/extensionRunStream.js';
import {
  openExtensionPageRun,
  cancelExtensionPageToolCall,
  readExtensionPageHistory,
  readExtensionPageTimelineChildren,
  readExtensionPageToolCall,
  subscribeRunEvents,
} from '$lib/api.js';
import { frameEnvelope, isPlainObject } from '$lib/extensionPageProtocol.js';
import { validHostEvent } from './messages.js';
import { noteExtensionPageInvalidation } from '$lib/clientMetrics.js';
import { t } from '$lib/i18n.js';

function validRunSubscription(params) {
  return (
    typeof params.group_id === 'string' &&
    params.group_id.length > 0 &&
    typeof params.run_id === 'string' &&
    params.run_id.length > 0 &&
    (params.timeline === undefined || typeof params.timeline === 'boolean') &&
    (params.after_sequence === undefined ||
      (Number.isInteger(params.after_sequence) &&
        params.after_sequence >= 0)) &&
    (params.child_limit === undefined ||
      (params.timeline === true && validStepCount(params.child_limit)))
  );
}

function validStepCount(value) {
  return Number.isInteger(value) && value >= 1 && value <= 200;
}

function validChildrenRead(params) {
  return (
    [
      'group_id',
      'participant_id',
      'run_id',
      'before',
      'history_generation',
    ].every(
      (key) => typeof params[key] === 'string' && params[key].length > 0,
    ) &&
    (params.limit === undefined || validStepCount(params.limit))
  );
}

function validToolCallRead(params) {
  return [
    'group_id',
    'participant_id',
    'run_id',
    'tool_id',
    'history_generation',
  ].every((key) => typeof params[key] === 'string' && params[key].length > 0);
}

// Each selection has its own identity, even on a return to the same
// participant. A late read or stream from an earlier visit grants nothing.
function grantHistoryFiles(context, scope, result) {
  if (context.historyScope !== scope || !Array.isArray(result?.file_urls))
    return;
  for (const url of result.file_urls)
    if (isSignedFileUrl(url)) context.allowedUrls.add(url);
}

function enterHistoryScope(context, groupId, participantId) {
  const key = JSON.stringify([groupId, participantId]);
  if (context.historyScope.key !== key) {
    // Streams may be opened before the page reads its first History.
    if (context.historyScope.key === null) context.historyScope.key = key;
    else context.historyScope = { key };
    context.allowedUrls.clear();
  }
  return context.historyScope;
}

function runOptions(params) {
  return {
    timeline: params.timeline === true,
    ...(params.child_limit === undefined
      ? {}
      : { childLimit: params.child_limit }),
  };
}

// The host retires every pending read and stream with the frame that opened it.
export function createPageHistory(
  context,
  { isCurrent, post, contextPayload },
) {
  const runReads = new Set();
  const runSubscriptions = new Map();
  const { owner, page, epoch } = context.descriptor;
  const registration = { id: page, epoch };

  async function subscribe(data) {
    const historyScope = context.historyScope;
    const afterSequence = data.params.after_sequence ?? 0;
    const openRun = (sequence, options) =>
      openExtensionPageRun(
        owner,
        registration,
        data.params.group_id,
        data.params.run_id,
        sequence,
        { ...runOptions(data.params), ...options },
      );
    const request = new AbortController();
    runReads.add(request);
    const timer = setTimeout(() => request.abort(), RUN_STREAM_TIMEOUT_MS);
    request.signal.addEventListener('abort', () => clearTimeout(timer), {
      once: true,
    });
    const opened = await openRun(afterSequence, {
      signal: request.signal,
    }).finally(() => {
      clearTimeout(timer);
      runReads.delete(request);
    });
    if (!isCurrent()) return;
    if (request.signal.aborted)
      throw new Error(t('extensions.page.requestTimedOut'));
    const url = opened?.stream?.url;
    if (typeof url === 'string' && url.startsWith('/api/extension-runs/')) {
      const runScope =
        typeof opened.participant_id === 'string'
          ? JSON.stringify([data.params.group_id, opened.participant_id])
          : null;
      const subscription = createExtensionRunStream({
        opened,
        afterSequence,
        subscribeRunEvents,
        openRun,
        onResync: () => {
          noteExtensionPageInvalidation('run_stream_recovered');
          post(context, {
            ...contextPayload(context),
            type: 'vbot.extension.invalidate',
            reason: 'run_stream_recovered',
          });
        },
        onEvent: ({ type, data: payload }) => {
          const event = { ...payload, type };
          if (isCurrent() && validHostEvent(event)) {
            if (
              runScope !== null &&
              (historyScope.key === null || historyScope.key === runScope)
            )
              grantHistoryFiles(context, historyScope, event);
            post(context, {
              type: 'vbot.extension.stream',
              ...frameEnvelope(context),
              id: data.id,
              event,
            });
          }
        },
      });
      runSubscriptions.get(data.id)?.close();
      runSubscriptions.set(data.id, subscription);
      return {
        live: true,
        subscription_id: data.id,
        replay_through_sequence: opened.replay_through_sequence,
        timeline_version: opened.stream?.timeline_version,
      };
    }
    return { live: false };
  }

  async function request(data) {
    const { method, params } = data;
    if (method === 'run.unsubscribe' && typeof params.id === 'string') {
      runSubscriptions.get(params.id)?.close();
      runSubscriptions.delete(params.id);
      return {};
    }
    if (method === 'run.subscribe' && validRunSubscription(params))
      return subscribe(data);
    if (
      method === 'run.cancel_tool' &&
      validRunSubscription(params) &&
      typeof params.tool_call_id === 'string' &&
      params.tool_call_id.length > 0
    ) {
      return cancelExtensionPageToolCall(
        owner,
        registration,
        params.group_id,
        params.run_id,
        params.tool_call_id,
      );
    }

    const { group_id: group, participant_id: participant } = params;
    const read =
      method === 'history.read' &&
      typeof group === 'string' &&
      group &&
      typeof participant === 'string' &&
      participant &&
      (params.query === undefined || isPlainObject(params.query));
    const children = method === 'history.children' && validChildrenRead(params);
    const toolCall =
      method === 'history.tool_call' && validToolCallRead(params);
    if (!read && !children && !toolCall)
      throw new Error('Extension capability is unavailable');

    const scope = enterHistoryScope(context, group, participant);
    let result;
    if (read)
      result = await readExtensionPageHistory(
        owner,
        registration,
        group,
        participant,
        params.query ?? {},
      );
    else if (children)
      result = await readExtensionPageTimelineChildren(
        owner,
        registration,
        group,
        participant,
        {
          runId: params.run_id,
          before: params.before,
          historyGeneration: params.history_generation,
          ...(params.limit === undefined ? {} : { limit: params.limit }),
        },
      );
    else
      result = await readExtensionPageToolCall(
        owner,
        registration,
        group,
        participant,
        {
          runId: params.run_id,
          toolId: params.tool_id,
          historyGeneration: params.history_generation,
        },
      );
    if (isCurrent()) grantHistoryFiles(context, scope, result);
    return result;
  }

  function dispose() {
    for (const request of runReads) request.abort();
    for (const stream of runSubscriptions.values()) stream.close();
    runSubscriptions.clear();
  }
  return { request, dispose };
}
