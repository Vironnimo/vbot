import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { acceptsSelfMessage, accountKey } from '../../../core/channels/whatsapp_bridge/gate.js';
import { hasLegacyDelivery, openDelivery } from '../../../core/channels/whatsapp_bridge/delivery.js';

const user = { id: '491234:8@s.whatsapp.net', lid: '987:8@lid' };
const message = { key: { id: 'incoming', fromMe: true, remoteJid: '491234@s.whatsapp.net' }, messageTimestamp: 200 };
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
