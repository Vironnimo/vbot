import { makeWASocket, useMultiFileAuthState, DisconnectReason, downloadMediaMessage, normalizeMessageContent, generateMessageIDV2 } from '@whiskeysockets/baileys';
import pino from 'pino';
import QRCode from 'qrcode';
import { createInterface } from 'node:readline';
import { mkdir } from 'node:fs/promises';
import { join } from 'node:path';
import { acceptsSelfMessage, accountKey, accountLid, incomingMessage } from './gate.js';
import { hasLegacyDelivery, openDelivery } from './delivery.js';

const directory = process.argv[2];
const maxBytes = Number(process.argv[3]);
if (!directory || !Number.isSafeInteger(maxBytes) || maxBytes <= 0) process.exit(2);
await mkdir(directory, { recursive: true, mode: 0o700 });
const emit = value => process.stdout.write(JSON.stringify(value) + '\n');
// stdout is a private framed protocol. Library logs and credentials never leave it.
const logger = pino({ level: 'silent' });
const legacyDelivery = await hasLegacyDelivery(directory);
const startedAt = Math.floor(Date.now() / 1000);
const { state, saveCreds } = await useMultiFileAuthState(join(directory, 'auth'));
const socket = makeWASocket({ auth: state, logger, syncFullHistory: false, shouldSyncHistoryMessage: () => false, markOnlineOnConnect: false });
const messages = new Map();
const waiting = [];
const noSentIds = new Set();
let account = null;
let delivery = null;
function matchesAccount(key) {
  return Boolean(key) && key === account && key === accountKey(state.creds.me, socket.user);
}
function fail(reason) {
  emit({ event: 'failed', reason });
  process.exit(1);
}
let authWrites = Promise.resolve();
let closing = false;
async function closeBridge(code) {
  if (closing) return;
  closing = true;
  account = null;
  // Ending the socket can itself emit another close or credential update.
  if (code === 0) socket.end(undefined);
  let pending;
  do {
    pending = authWrites;
    await pending;
  } while (pending !== authWrites);
  process.exit(code);
}
socket.ev.on('creds.update', () => { authWrites = authWrites.then(saveCreds).catch(() => { emit({ event: 'failed', reason: 'credential_write_failed' }); process.exit(1); }); });
socket.ev.on('connection.update', async update => {
  if (closing) return;
  if (update.qr) emit({ event: 'qr', image: await QRCode.toDataURL(update.qr, { width: 320, margin: 2 }) });
  if (update.connection === 'open') {
    const key = accountKey(state.creds.me, socket.user);
    if (!key || (account && key !== account)) fail('account_unavailable');
    if (!account) {
      account = key;
      emit({ event: 'account', account, legacy_delivery: legacyDelivery });
    }
  }
  if (update.connection === 'close') {
    const loggedOut = update.lastDisconnect?.error?.output?.statusCode === DisconnectReason.loggedOut;
    emit({ event: 'closed', reason: loggedOut ? 'logged_out' : 'disconnected' });
    await closeBridge(loggedOut ? 2 : 1);
  }
});

function receive(raw) {
  if (!acceptsSelfMessage(raw, state.creds.me, delivery.sent, delivery.since)) return;
  const body = normalizeMessageContent(raw.message);
  if (!body) return;
  const incoming = incomingMessage(raw, body, messages);
  if (incoming) emit({ event: 'message', account, ...incoming });
}

socket.ev.on('messages.upsert', ({ messages: incoming, type }) => {
  if (!account || !['notify', 'append'].includes(type)) return;
  if (!matchesAccount(account)) fail('account_unavailable');
  for (const raw of incoming) {
    if (delivery) receive(raw);
    else if (acceptsSelfMessage(raw, state.creds.me, noSentIds, 0)) {
      if (waiting.length >= 64) fail('inbound_buffer_full');
      waiting.push(raw);
    }
  }
});

async function command(request) {
  if (!matchesAccount(request.account)) throw new Error('not_connected');
  if (request.action === 'activate') {
    if (delivery) throw new Error('already_active');
    delivery = await openDelivery(directory, account, request.legacy === true, startedAt);
    if (!matchesAccount(request.account)) throw new Error('not_connected');
    emit({ event: 'connected', account });
    for (const raw of waiting.splice(0)) receive(raw);
    return;
  }
  if (!delivery) throw new Error('not_connected');
  if (request.action === 'download') {
    const raw = messages.get(request.message_id);
    if (!raw) throw new Error('media_expired');
    const stream = await downloadMediaMessage(raw, 'stream', {}, { logger, reuploadRequest: socket.updateMediaMessage });
    const chunks = [];
    let size = 0;
    for await (const chunk of stream) {
      size += chunk.length;
      if (size > maxBytes) { stream.destroy(); throw new Error('media_too_large'); }
      chunks.push(chunk);
    }
    if (!matchesAccount(request.account)) throw new Error('not_connected');
    return { data: Buffer.concat(chunks).toString('base64') };
  }
  if (request.action !== 'send' || request.target !== 'self') throw new Error('invalid_target');
  let content;
  if (request.file) {
    const bytes = Buffer.from(request.file.data, 'base64');
    if (bytes.length > maxBytes) throw new Error('media_too_large');
    const mime = request.file.mimetype;
    if (mime.startsWith('image/')) content = { image: bytes, mimetype: mime };
    else if (mime.startsWith('audio/')) content = { audio: bytes, mimetype: mime };
    else if (mime.startsWith('video/')) content = { video: bytes, mimetype: mime };
    else content = { document: bytes, mimetype: mime, fileName: request.file.name };
  } else {
    if (typeof request.text !== 'string' || !request.text.trim()) throw new Error('empty_message');
    content = { text: request.text };
  }
  const destination = accountLid(state.creds.me, socket.user);
  const id = generateMessageIDV2(destination);
  // Persist before transmission: an immediate echo or restart cannot become a new Run.
  await delivery.record(id);
  if (!matchesAccount(request.account)) throw new Error('not_connected');
  try {
    await socket.sendMessage(destination, content, { messageId: id });
  } catch {
    // A rejected send promise does not prove that WhatsApp posted nothing.
    const error = new Error('send_unconfirmed');
    error.possiblyDelivered = true;
    throw error;
  }
  return {};
}

const input = createInterface({ input: process.stdin });
let commands = Promise.resolve();
input.on('line', line => {
  commands = commands.then(async () => {
    let request;
    try {
      if (line.length > maxBytes * 1.4 + 8192) throw new Error('frame_too_large');
      request = JSON.parse(line);
      const result = await command(request);
      if (request.action !== 'activate') emit({ id: request.id, ok: true, ...result });
    } catch (error) {
      if (request?.action === 'activate') fail('activation_failed');
      const code = request?.action === 'download' && ['media_expired', 'media_too_large'].includes(error?.message)
        ? error.message : 'operation_failed';
      emit({ id: request?.id, ok: false, error: code, possibly_delivered: error?.possiblyDelivered === true });
    }
  });
});
input.on('close', () => closeBridge(0));
