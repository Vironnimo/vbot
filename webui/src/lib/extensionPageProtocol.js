// Shared by the isolated Extension page and its host. Each endpoint checks
// the sending window before accepting a message.
export const BRIDGE_VERSION = 1;
export const MAX_MESSAGE_BYTES = 64 * 1024;
export const MAX_VIEW_MEMORY_BYTES = 1024 * 1024;
export const MAX_HOST_MESSAGE_BYTES = 8 * 1024 * 1024;
const MAX_REQUEST_ID_LENGTH = 128;

// The host captures the epoch in its registration. The page echoes the
// top-level epoch it received at init, even if the descriptor omits it.
export function frameEnvelope({ nonce, descriptor, epoch = descriptor.epoch }) {
  return { version: BRIDGE_VERSION, nonce, epoch, descriptor };
}

export function matchesContext(data, context) {
  if (!context) return false;
  const expected = frameEnvelope(context);
  return (
    data?.version === expected.version &&
    data.nonce === expected.nonce &&
    data.epoch === expected.epoch &&
    data.descriptor?.owner === expected.descriptor.owner &&
    data.descriptor?.page === expected.descriptor.page
  );
}

export function validRequestId(id) {
  return (
    typeof id === 'string' &&
    id.length > 0 &&
    id.length <= MAX_REQUEST_ID_LENGTH
  );
}

export function isPlainObject(value) {
  if (!value || typeof value !== 'object') return false;
  const prototype = Object.getPrototypeOf(value);
  return prototype === Object.prototype || prototype === null;
}

export function serializeMessage(value, maxBytes = MAX_MESSAGE_BYTES) {
  try {
    if (!isPlainObject(value)) return null;
    const json = JSON.stringify(value);
    return new TextEncoder().encode(json).byteLength <= maxBytes ? json : null;
  } catch {
    return null;
  }
}

export function validChange(change) {
  return (
    isPlainObject(change) &&
    typeof change.resource === 'string' &&
    change.resource.length > 0 &&
    Array.isArray(change.ids) &&
    change.ids.every((id) => typeof id === 'string' && id.length > 0) &&
    Number.isInteger(change.revision) &&
    change.revision >= 0
  );
}
