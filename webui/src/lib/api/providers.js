import { rpc, requireNonEmptyString, requirePlainObject } from './transport.js';
import { providerAccountPayload } from '../providerAccount.js';

// Settings and pickers ask for the same catalogs in one render turn. Share
// only a read in flight: subsequent reads still observe the server anew.
const pendingCatalogReads = new Map();

export function invalidateCatalogReads() {
  pendingCatalogReads.clear();
}

function readCatalog(method, params, options) {
  // A caller's cancellation, transport or server target belongs to that call.
  if (Object.keys(options).length) return rpc(method, params, options);
  const key = JSON.stringify([method, Object.entries(params).sort()]);
  if (!pendingCatalogReads.has(key)) {
    const read = rpc(method, params).finally(() => {
      if (pendingCatalogReads.get(key) === read)
        pendingCatalogReads.delete(key);
    });
    pendingCatalogReads.set(key, read);
  }
  return pendingCatalogReads.get(key);
}

export function listModels(params = {}, options = {}) {
  requirePlainObject(params, 'Model filters must be an object', 'model.list');
  return readCatalog('model.list', { ...params, compact: true }, options);
}

export function listModelFavorites(options = {}) {
  return rpc('model.favorites', {}, options);
}

export function setModelFavorite(model, favorite, options = {}) {
  requireNonEmptyString(
    model,
    'Model id must be a non-empty string',
    'model.set_favorite',
  );
  return rpc('model.set_favorite', { model, favorite }, options);
}

export function refreshModelDatabase(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Model refresh options must be an object',
    'model.refresh_db',
  );
  return rpc('model.refresh_db', params, options);
}

export function listConnections(options = {}) {
  return readCatalog('connection.list', {}, options);
}

export function setConnectionEnabled(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Connection update must be an object',
    'connection.set_enabled',
  );
  return rpc('connection.set_enabled', params, options);
}

export function listProviderRoutingOptions(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Provider routing filters must be an object',
    'provider.routing_options',
  );
  return rpc('provider.routing_options', params, options);
}

export function setProviderKey(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Provider key payload must be an object',
    'provider.set_key',
  );
  return rpc('provider.set_key', params, options);
}

export function unsetProviderKey(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Provider key payload must be an object',
    'provider.unset_key',
  );
  return rpc('provider.unset_key', params, options);
}

export function saveCustomProvider(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Custom Provider payload must be an object',
    'provider.custom_save',
  );
  return rpc('provider.custom_save', params, options);
}

export function deleteCustomProvider(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Custom Provider delete payload must be an object',
    'provider.custom_delete',
  );
  return rpc('provider.custom_delete', params, options);
}

export function getProviderUsage(options = {}) {
  return rpc('provider.usage', {}, options);
}

export function getProviderUsageHistory(params = {}, options = {}) {
  return rpc('provider.usage_history', params, options);
}

export function clearProviderUsageHistory(options = {}) {
  return rpc('provider.usage_history.clear', {}, options);
}

export async function connectProvider(
  providerId,
  connectionId,
  account = undefined,
  options = {},
) {
  return (options.rpc ?? rpc)(
    'provider.connect',
    providerAccountPayload(providerId, connectionId, account),
    options,
  );
}

export async function disconnectProvider(
  providerId,
  connectionId,
  account = undefined,
  options = {},
) {
  return (options.rpc ?? rpc)(
    'provider.disconnect',
    providerAccountPayload(providerId, connectionId, account),
    options,
  );
}

export function getProviderConnectionStatus(
  providerId,
  connectionId,
  { account = undefined, recheckRejected = false, ...options } = {},
) {
  return rpc(
    'provider.connection_status',
    {
      provider_id: providerId,
      connection_id: connectionId,
      ...(account ? { account } : {}),
      ...(recheckRejected ? { recheck_rejected: true } : {}),
    },
    options,
  );
}
