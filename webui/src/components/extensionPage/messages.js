import { t } from '$lib/i18n.js';

import {
  isPlainObject,
  matchesContext,
  MAX_HOST_MESSAGE_BYTES,
  MAX_MESSAGE_BYTES,
  MAX_VIEW_MEMORY_BYTES,
  serializeMessage,
  validRequestId,
} from '$lib/extensionPageProtocol.js';

// Only this inbound message includes the envelope around a full view snapshot.
const MAX_VIEW_MEMORY_MESSAGE_BYTES = MAX_VIEW_MEMORY_BYTES + MAX_MESSAGE_BYTES;

export const safeId = (value) =>
  typeof value === 'string' &&
  value.length > 0 &&
  value.length <= 256 &&
  !/[\s/\\@?#\p{C}]/u.test(value);
export function validRelatedAgent(item) {
  if (
    !isPlainObject(item) ||
    !safeId(item.id) ||
    typeof item.name !== 'string' ||
    item.name.length > 512
  )
    return false;
  if (item.placement == null) return true;
  const placement = item.placement;
  if (!isPlainObject(placement)) return false;
  if (placement.kind === 'private')
    return (
      safeId(placement.owner_id) && typeof placement.orphaned === 'boolean'
    );
  return placement.kind === 'chat' || placement.kind === 'helper';
}

const METHODS = new Set([
  'operation',
  'history.read',
  'history.children',
  'history.tool_call',
  'link.open',
  'session.open',
  'agent.open',
  'session.embed',
  'chat.open_specialist',
  'chat.open_app',
  'media.open',
  'route.push',
  'route.replace',
  'toast',
  'run.subscribe',
  'run.unsubscribe',
  'run.cancel_tool',
  'directory.list',
  'favorite_models.list',
  'favorite_models.set',
  'service.describe',
  'service.query',
  'service.execute',
  'ui.command',
  'external.open',
  'search.index',
]);

export function descriptorIdentity(value) {
  if (!value || typeof value !== 'object') return '';
  return [value.extension, value.page, value.epoch, value.entry_url].join(
    '\u0000',
  );
}

export function newNonce() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, (value) => value.toString(16).padStart(2, '0')).join(
    '',
  );
}

export function captureDescriptor(value) {
  if (
    !value ||
    typeof value.extension !== 'string' ||
    typeof value.page !== 'string' ||
    typeof value.epoch !== 'string'
  )
    return null;
  return { owner: value.extension, page: value.page, epoch: value.epoch };
}

export function sendMessage(context, data, fallback = null) {
  // Replies include catalogs and canonical history, not just small commands.
  // Never drop a reply silently: onMessage returns this failure to its caller.
  const json =
    serializeMessage(data, MAX_HOST_MESSAGE_BYTES) ??
    (fallback && serializeMessage(fallback, MAX_HOST_MESSAGE_BYTES));
  if (!json) throw new Error(t('extensions.page.responseTooLarge'));
  context.window.postMessage(JSON.parse(json), '*');
}

export function pageUrl(context, value, external) {
  if (typeof value !== 'string' || !value)
    throw new Error(t('extensions.page.invalidLink'));
  let url;
  try {
    url = new URL(value, external ? undefined : window.location.origin);
  } catch {
    throw new Error(t('extensions.page.invalidLink'));
  }
  if (!external && url.protocol === 'mailto:') return url;
  if (
    !['https:', 'http:'].includes(url.protocol) ||
    url.username ||
    url.password
  )
    throw new Error(t('extensions.page.invalidLink'));
  if (url.origin === window.location.origin) {
    const localUrl = `${url.pathname}${url.search}`;
    if (!context.allowedUrls.has(localUrl))
      throw new Error(t('extensions.page.fileUnavailable'));
  }
  return url;
}

export function validCall(data) {
  return (
    data.type === 'vbot.extension.call' &&
    METHODS.has(data.method) &&
    validRequestId(data.id) &&
    isPlainObject(data.params)
  );
}

export function validListing(params) {
  return (
    (params.path == null || typeof params.path === 'string') &&
    (params.root === undefined || typeof params.root === 'string') &&
    (params.include_files === undefined ||
      typeof params.include_files === 'boolean') &&
    (params.prefix == null || typeof params.prefix === 'string')
  );
}

// Domain codes survive every bridge call; listings additionally keep their
// structured reason for the shared PathField's recovery choices.
export function requestFailure(error, method) {
  const failure = {};
  if (typeof error?.code === 'string' && error.code) failure.code = error.code;
  const reason = error?.details?.data?.reason;
  if (method === 'directory.list' && typeof reason === 'string' && reason)
    failure.reason = reason;
  if (method.startsWith('service.') && isPlainObject(error?.details?.data))
    failure.data = error.details.data;
  return failure;
}

export function receiveMessage(event, context) {
  const data = event.data;
  if (
    event.origin !== 'null' ||
    !context ||
    event.source !== context.window ||
    !serializeMessage(
      data,
      data?.type === 'vbot.extension.view_memory'
        ? MAX_VIEW_MEMORY_MESSAGE_BYTES
        : MAX_MESSAGE_BYTES,
    ) ||
    !matchesContext(data, context)
  )
    return;
  return data;
}

export function validHostEvent(event) {
  return Boolean(serializeMessage(event, MAX_HOST_MESSAGE_BYTES));
}

export function searchIndex(entries) {
  const ids = [];
  if (
    !Array.isArray(entries) ||
    entries.length > 200 ||
    entries.some((entry) => {
      if (
        !isPlainObject(entry) ||
        typeof entry.id !== 'string' ||
        !entry.id ||
        entry.id.length > 128 ||
        ids.includes(entry.id) ||
        typeof entry.label !== 'string' ||
        !entry.label ||
        entry.label.length > 256 ||
        typeof entry.terms !== 'string' ||
        entry.terms.length > 4096
      )
        return true;
      ids.push(entry.id);
      return false;
    })
  )
    throw new Error(t('extensions.page.requestInvalid'));
  return entries.map(({ id, label, terms }) => ({
    id,
    label,
    terms,
  }));
}
