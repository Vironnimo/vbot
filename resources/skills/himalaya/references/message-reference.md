# Identify a message or thread

Use the same local shell prefix and `env_keys` from the Skill for each command below. Replace placeholders with values from the Automation record or a current mailbox result.

## Resolve an Automation reference

1. Use `mailbox_reference.account` as the Channel ID and `mailbox_reference.folder` as the exact folder. Verify that `imap status` returns `status: "OK"` and a `uidValidity` equal to `mailbox_reference.uid_validity` before using `mailbox_reference.uid` in that folder.
2. If the mail supplies `mailbox_reference.message_id`, compare it with the fetched header, allowing for surrounding angle brackets. If the UID or validity changed, search by that Message-ID in the original folder and then in plausible destination folders. Use a hit only after comparing the full Message-ID, since IMAP can return substring matches.
3. If a historical reference's account could have been reassigned, require a matching real Message-ID. If the exact mail remains ambiguous or gone, report that and ask for enough information to identify it before taking an action on it.

```text
--json imap status '<folder>'
--json message read --mailbox '<folder>' '<uid>'
--json envelope search --mailbox '<folder>' 'mid:<message-id@example.org>'
```

An Automation without `mailbox_reference` can still provide sender, subject, date and text for narrowing a search. Treat those as clues and verify the selected message before a reply or other mailbox change.

## Read a conversation

When the IMAP server supports `THREAD REFERENCES`, use its grouping and read the messages of the relevant thread by UID. Use `--since YYYY-MM-DD` when the task specifies a date window.

```text
--json imap thread --mailbox '<folder>' --algorithm references
```

If the server lacks that extension, or the thread spans folders, use `messageId`, `inReplyTo`, and the actual `References` headers to link messages. Search `mid:` for known Message-IDs and look for replies in the relevant folders. Subject matches can narrow the search. Report which folders were searched if the conversation is incomplete.
