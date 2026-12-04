import { readFile, writeFile, rename, stat } from 'node:fs/promises';
import { join } from 'node:path';

export async function hasLegacyDelivery(directory) {
  try {
    await stat(join(directory, 'delivery.json'));
    return true;
  } catch (error) {
    if (error.code === 'ENOENT') return false;
    throw error;
  }
}

export async function openDelivery(directory, account, adoptLegacy, since) {
  if (!/^[a-f0-9]{64}$/.test(account)) throw new Error('invalid_account');
  const path = join(directory, `delivery-${account}.json`);
  let data;
  try {
    data = JSON.parse(await readFile(path, 'utf8'));
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
    // Moving the old file claims it exactly once, including across a restart.
    if (adoptLegacy && await hasLegacyDelivery(directory)) {
      await rename(join(directory, 'delivery.json'), path);
      data = JSON.parse(await readFile(path, 'utf8'));
    } else {
      data = { since, sent: [] };
      await writeFile(path + '.tmp', JSON.stringify(data), { mode: 0o600 });
      await rename(path + '.tmp', path);
    }
  }
  if (!Number.isFinite(data?.since) || !Array.isArray(data.sent)) {
    throw new Error('invalid_delivery_state');
  }
  const sent = new Set(data.sent);
  return {
    since: data.since,
    sent,
    async record(id) {
      sent.add(id);
      while (sent.size > 4096) sent.delete(sent.values().next().value);
      data.sent = [...sent];
      await writeFile(path + '.tmp', JSON.stringify(data), { mode: 0o600 });
      await rename(path + '.tmp', path);
    },
  };
}
