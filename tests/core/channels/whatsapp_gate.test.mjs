import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { acceptsSelfMessage, accountKey, incomingMessage } from '../../../core/channels/whatsapp_bridge/gate.js';
import { hasLegacyDelivery, openDelivery } from '../../../core/channels/whatsapp_bridge/delivery.js';

const user = { id: '491234:8@s.whatsapp.net', lid: '987:8@lid' };
const message = { key: { id: 'incoming', fromMe: true, remoteJid: '491234@s.whatsapp.net' }, messageTimestamp: 200 };
test('only media evicts pending media and a reply retains its embedded text', () => {
  const cache = new Map();
  incomingMessage(message, { imageMessage: {} }, cache);
  for (let i = 0; i < 257; i++) {
    const contextInfo = { stanzaId: 'A', quotedMessage: { conversation: 'Monday' } };
    const reply = incomingMessage({ key: { id: String(i) } }, { extendedTextMessage: { text: 'This', contextInfo } }, cache);
    assert.equal(reply.quote, 'Monday');
  }
  assert.equal(cache.size, 1);
  assert.equal(cache.get('incoming'), message);
  for (let i = 0; i < 256; i++) incomingMessage({ key: { id: String(i) } }, { imageMessage: {} }, cache);
  assert.equal(cache.has('incoming'), false);
  assert.equal(cache.size, 256);
  assert.equal(incomingMessage(message, { extendedTextMessage: { text: 'This', contextInfo: { stanzaId: 'B' } } }, cache).quote, undefined);
});
test('static pins and quoted document names survive without fetching the original', () => {
  const cache = new Map();
  const pin = { locationMessage: { degreesLatitude: 0, degreesLongitude: -2.5, name: 'Cafe', address: 'West, 6' } };
  const location = { latitude: 0, longitude: -2.5, name: 'Cafe', address: 'West, 6' };
  assert.deepEqual(incomingMessage(message, pin, cache).location, location);
  assert.equal(incomingMessage(message, { locationMessage: { degreesLatitude: 0 } }, cache), null);
  assert.equal(incomingMessage(message, { locationMessage: { ...pin.locationMessage, isLive: true } }, cache), null);
  for (const [quotedMessage, expected] of [
    [pin, location],
    [{ documentMessage: { fileName: 'A.txt' } }, { filename: 'A.txt' }],
    [{ documentMessage: { fileName: 'B.txt', caption: 'Final' } }, { filename: 'B.txt', caption: 'Final' }],
  ]) {
    const contextInfo = { quotedMessage };
    for (const body of [
      { extendedTextMessage: { text: 'This', contextInfo } },
      { imageMessage: { caption: 'This', contextInfo } },
      { documentMessage: { caption: 'This', contextInfo } },
    ]) {
      const event = incomingMessage(message, body, cache);
      assert.equal(event.text, 'This');
      assert.deepEqual(event.quote, expected);
      assert.equal(event.files.length, body.extendedTextMessage ? 0 : 1);
    }
  }
});
test('accepts phone and LID self-chat identities', () => {
  assert.equal(acceptsSelfMessage(message, user, new Set(), 100), true);
  assert.equal(acceptsSelfMessage({ ...message, key: { ...message.key, remoteJid: '987@lid' } }, user, new Set(), 100), true);
  const account = accountKey(user);
  assert.match(account, /^[0-9a-f]{64}$/);
  assert.equal(accountKey(user, { id: '491234:92@s.whatsapp.net' }), account);
  assert.equal(accountKey({ id: '987:73@lid' }), account);
  assert.equal(accountKey({ id: '987@lid', phoneNumber: '555@s.whatsapp.net' }), account);
  assert.equal(accountKey({ id: '491234:92@s.whatsapp.net' }), null);
  assert.equal(accountKey({ id: '491234@s.whatsapp.net' }, user), null);
  assert.equal(accountKey(undefined, user), null);
  const reassigned = { id: '491234@s.whatsapp.net', lid: '1111@lid' };
  assert.notEqual(accountKey(reassigned), account);
  assert.equal(accountKey(user, reassigned), null);
  assert.equal(accountKey({ id: 'other@g.us' }, user), null);
  assert.equal(accountKey({ id: '123@lid' }, user), null);
  assert.equal(acceptsSelfMessage(message, { id: '987@lid', phoneNumber: user.id }, new Set(), 100), true);
});
test('rejects contacts, groups, other senders and old history', () => {
  for (const remoteJid of ['491235@s.whatsapp.net', 'group@g.us', 'status@broadcast', '']) {
    assert.equal(acceptsSelfMessage({ ...message, key: { ...message.key, remoteJid } }, user, new Set(), 100), false);
  }
  assert.equal(acceptsSelfMessage({ ...message, key: { ...message.key, fromMe: false } }, user, new Set(), 100), false);
  assert.equal(acceptsSelfMessage(message, user, new Set(), 300), false);
});
test('scopes echo receipts and history boundaries to the verified account across restart', async t => {
  const dir = await mkdtemp(join(tmpdir(), 'vbot-wa-'));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const account = accountKey(user);
  const other = accountKey({ id: '491234@s.whatsapp.net', lid: '1111@lid' });
  await writeFile(join(dir, 'delivery.json'), JSON.stringify({ since: 100, sent: ['old'] }));
  assert.equal(await hasLegacyDelivery(dir), true);
  const first = await openDelivery(dir, other, false, 300);
  assert.equal(first.since, 300);
  assert.equal(first.sent.has('old'), false);
  assert.equal(await hasLegacyDelivery(dir), true);
  const adopted = await openDelivery(dir, account, true, 300);
  assert.equal(adopted.since, 100);
  assert.equal(adopted.sent.has('old'), true);
  assert.equal(await hasLegacyDelivery(dir), false);
  await adopted.record('incoming');
  const loaded = await openDelivery(dir, account, false, 400);
  assert.equal(acceptsSelfMessage(message, user, loaded.sent, loaded.since), false);
  const separate = await openDelivery(dir, other, true, 400);
  assert.equal(separate.sent.has('incoming'), false);
  assert.equal(separate.since, 300);
  assert.equal(acceptsSelfMessage(message, user, separate.sent, separate.since), false);
  await writeFile(join(dir, `delivery-${account}.json`), '{');
  await assert.rejects(openDelivery(dir, account, true, 500));
  assert.equal(await readFile(join(dir, `delivery-${account}.json`), 'utf8'), '{');
});
