import { getTelegramDirectory } from '$lib/api.js';

// The saved allowlist owns membership. Telegram supplies names only, and may
// be offline or return partial results. A different bot or a new selection
// must never show the previous bot's contacts.
export function createTelegramDirectory(getChannel) {
  let channel = $derived(getChannel());
  let id = $derived(channel?.id);
  let key = $derived(
    channel &&
      JSON.stringify([
        channel.id,
        channel.telegram_username,
        channel.token_env_var,
        channel.allowed_chat_ids,
      ]),
  );
  let revision = $state(0);
  let result = $state.raw(null);

  $effect(() => {
    const target = key;
    const attempt = revision;
    if (!target) {
      result = null;
      return;
    }
    const request = new AbortController();
    function receive(directory) {
      if (!request.signal.aborted) result = { target, attempt, directory };
    }
    getTelegramDirectory({ id }, { signal: request.signal }).then(
      receive,
      (error) => receive({ error: error.message }),
    );
    return () => request.abort();
  });

  let directory = $derived(
    result?.target === key && result?.attempt === revision
      ? result.directory
      : null,
  );
  let chats = $derived.by(() => {
    const peers = Object.fromEntries(
      (directory?.chats ?? []).map((chat) => [chat.chat_id, chat]),
    );
    const allowed = channel?.allowed_chat_ids ?? [];
    const counts = Object.create(null);
    const rows = allowed.map((chat_id) => {
      const contact = Object.hasOwn(peers, chat_id) ? peers[chat_id] : null;
      const username = contact?.username ? '@' + contact.username : '';
      const label =
        [contact?.name, username].filter(Boolean).join(' · ') || chat_id;
      counts[label] = (counts[label] ?? 0) + 1;
      const group = contact?.kind
        ? contact.kind === 'group'
        : chat_id.startsWith('-');
      return { chat_id, group, label };
    });
    for (const row of rows) {
      if (counts[row.label] > 1) row.label += ' · ' + row.chat_id;
    }
    return rows;
  });
  let names = $derived(
    Object.fromEntries(
      chats
        .filter((chat) => chat.chat_id !== chat.label)
        .map((chat) => [chat.chat_id, chat.label]),
    ),
  );

  return {
    get chats() {
      return chats;
    },
    get names() {
      return names;
    },
    get loading() {
      return Boolean(channel && !directory);
    },
    get error() {
      return directory?.error;
    },
    get username() {
      return directory?.bot?.username;
    },
    retry() {
      revision++;
    },
  };
}
