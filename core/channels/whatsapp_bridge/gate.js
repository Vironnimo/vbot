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

function staticLocation(pin) {
  if (!pin || pin.isLive || !Object.hasOwn(pin, 'degreesLatitude') || !Object.hasOwn(pin, 'degreesLongitude')) return;
  const { degreesLatitude: latitude, degreesLongitude: longitude, name, address } = pin;
  if (!Number.isFinite(latitude) || Math.abs(latitude) > 90 ||
      !Number.isFinite(longitude) || Math.abs(longitude) > 180) return;
  return { latitude, longitude, ...(name && { name }), ...(address && { address }) };
}

function quotedContent(original) {
  if (!original) return;
  const document = original.documentMessage || original.documentWithCaptionMessage?.message?.documentMessage;
  if (document?.fileName) {
    return { filename: document.fileName, ...(document.caption && { caption: document.caption }) };
  }
  return original.conversation || original.extendedTextMessage?.text ||
    original.imageMessage?.caption || original.videoMessage?.caption || document?.caption ||
    staticLocation(original.locationMessage);
}

// The media cache holds only messages needed by a later download request.
export function incomingMessage(raw, body, messages) {
  const id = raw.key.id;
  const text = body.conversation || body.extendedTextMessage?.text || '';
  const media = body.imageMessage || body.audioMessage || body.videoMessage || body.documentMessage;
  const location = staticLocation(body.locationMessage);
  if (!text && !media && !location) return null;
  if (media) {
    messages.set(id, raw);
    while (messages.size > 256) messages.delete(messages.keys().next().value);
  }
  const original = (body.extendedTextMessage || media || body.locationMessage)?.contextInfo?.quotedMessage;
  return {
    id, text: text || media?.caption || '', location, quote: quotedContent(original),
    files: media ? [{ id, name: media.fileName || 'whatsapp-media', size: Number(media.fileLength || 0), mimetype: media.mimetype }] : [],
  };
}
