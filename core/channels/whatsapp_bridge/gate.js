import { createHash } from 'node:crypto';

// Account identity comes from Baileys, never from a caller-supplied destination.
export function normalizeJid(value) {
  return typeof value === 'string' ? value.replace(/:\d+@/, '@') : '';
}

function selfIds(contact) {
  return [contact?.id, contact?.lid, contact?.phoneNumber].map(normalizeJid)
    .filter(id => /^\d+@(s\.whatsapp\.net|lid)$/.test(id));
}

export function accountLid(me, user = me) {
  // Baileys replaces creds.me with the login result before publishing 'open'.
  // Higher socket layers can still expose an earlier snapshot of that contact.
  const current = selfIds(me);
  const snapshot = selfIds(user);
  if (user && !snapshot.some(id => current.includes(id))) return null;
  const lids = [...new Set(current.filter(id => id.endsWith('@lid')))];
  if (lids.length !== 1 || snapshot.some(id => id.endsWith('@lid') && id !== lids[0])) return null;
  return lids[0];
}

export function accountKey(me, user = me) {
  const lid = accountLid(me, user);
  return lid && createHash('sha256').update(lid).digest('hex');
}

export function acceptsSelfMessage(message, user, sent, since) {
  const key = message.key || {};
  const identities = selfIds(user);
  return key.fromMe === true && Boolean(key.id) &&
    identities.includes(normalizeJid(key.remoteJid)) && !sent.has(key.id) &&
    Number(message.messageTimestamp || 0) >= since;
}
