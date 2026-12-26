import { rpc, requireNonEmptyString, requirePlainObject } from './transport.js';

export function listChannels(options = {}) {
  return rpc('channel.list', {}, options);
}

export function startTelegramSetup(params = {}, options = {}) {
  return rpc('channel.telegram.setup', params, options);
}

export function getPendingTelegramSetup(params, options = {}) {
  return rpc('channel.telegram.pending', params, options);
}

export function getTelegramSetup(params, options = {}) {
  return rpc('channel.telegram.status', params, options);
}

export function advanceTelegramSetup(params, options = {}) {
  return rpc('channel.telegram.step', params, options);
}

export function getTelegramDirectory(params, options = {}) {
  return rpc('channel.telegram.directory', params, options);
}

export function revokeTelegramChat(params, options = {}) {
  return rpc('channel.telegram.revoke', params, options);
}

export function getWhatsAppStatus(id, options = {}) {
  return rpc('channel.whatsapp.status', { id }, options);
}
export function setupWhatsApp(id, options = {}) {
  return rpc('channel.whatsapp.setup', { id }, options);
}
export function pairWhatsApp(id, reset = false, options = {}) {
  return rpc('channel.whatsapp.pair', { id, reset }, options);
}
export function selectWhatsAppAccount(id, choice, confirmation, options = {}) {
  return rpc('channel.whatsapp.account', { id, choice, confirmation }, options);
}

export function getChannelAccess(id, options = {}) {
  requireNonEmptyString(
    id,
    'Channel id must be a non-empty string',
    'channel.access.get',
  );
  return rpc('channel.access.get', { id }, options);
}

export function createChannel(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Channel payload must be an object',
    'channel.create',
  );
  return rpc('channel.create', params, options);
}

export function updateChannel(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Channel payload must be an object',
    'channel.update',
  );
  return rpc('channel.update', params, options);
}

export function enableChannel(id, options = {}) {
  requireNonEmptyString(
    id,
    'Channel id must be a non-empty string',
    'channel.enable',
  );
  return rpc('channel.enable', { id }, options);
}

export function disableChannel(id, options = {}) {
  requireNonEmptyString(
    id,
    'Channel id must be a non-empty string',
    'channel.disable',
  );
  return rpc('channel.disable', { id }, options);
}

export function setChannelMemberTools(id, accessScopeId, policy, options = {}) {
  requireNonEmptyString(
    id,
    'Channel id must be a non-empty string',
    'channel.member_tools.set',
  );
  return rpc(
    'channel.member_tools.set',
    {
      id,
      ...(accessScopeId === null ? {} : { access_scope_id: accessScopeId }),
      policy,
    },
    options,
  );
}

export function setChannelIdentity(id, userId, options = {}) {
  requireNonEmptyString(
    id,
    'Channel id must be a non-empty string',
    'channel.identity.set',
  );
  requireNonEmptyString(
    userId,
    'Channel user id must be a non-empty string',
    'channel.identity.set',
  );
  return rpc('channel.identity.set', { id, user_id: userId }, options);
}

export function grantChannelAdmin(id, accessScopeId, userId, options = {}) {
  return mutateChannelAdmin(
    'channel.admin.grant',
    id,
    accessScopeId,
    userId,
    options,
  );
}

export function revokeChannelAdmin(id, accessScopeId, userId, options = {}) {
  return mutateChannelAdmin(
    'channel.admin.revoke',
    id,
    accessScopeId,
    userId,
    options,
  );
}

function mutateChannelAdmin(method, id, accessScopeId, userId, options) {
  requireNonEmptyString(id, 'Channel id must be a non-empty string', method);
  requireNonEmptyString(
    accessScopeId,
    'Channel group id must be a non-empty string',
    method,
  );
  requireNonEmptyString(
    userId,
    'Channel user id must be a non-empty string',
    method,
  );
  return rpc(
    method,
    { id, access_scope_id: accessScopeId, user_id: userId },
    options,
  );
}

export function deleteChannel(channelId, options = {}) {
  requireNonEmptyString(
    channelId,
    'Channel id must be a non-empty string',
    'channel.delete',
  );

  return rpc('channel.delete', { id: channelId }, options);
}
