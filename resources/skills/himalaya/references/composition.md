# Mailbox drafts, HTML, and raw MIME

Use the local shell prefix and `env_keys` from the Skill. Work in your Scratch Area. `<drafts-folder>` and `<sent-folder>` come from `mailbox list`, and `<eml-file>` is the complete RFC 5322 message you create or export.

## Store or send a draft

For a plain draft, run `message compose` or `message reply` with your usual flags, omit `--json`, `--send` and `--save`, and redirect the emitted message to a fresh `.eml` file. On Bash and PowerShell 7.4 or later use `> '<eml-file>'`. If native byte redirection is unavailable, capture stdout as bytes with Python `subprocess.run` and write it to the file. After successful composition, append the message with the `draft` flag.

```text
message compose --to '<address>' --subject '<subject>' --body-file '<body-file>' > '<eml-file>'
--json message add --mailbox '<drafts-folder>' --flag draft '<eml-file>'
```

`message compose --save` puts a seen message in a folder. `message add --flag draft` sets the IMAP draft flag. Use the returned ID, if present, or find the saved draft by its Message-ID when you need to refer to it again.

To send an existing draft, take `<uid>` from the Drafts folder's envelope listing and export the draft as raw bytes. Verify the account, recipients and intended content, then send the file. The existing draft remains in Drafts. If the user wants it removed or replaced, wait for confirmed success of the send or the replacement save before removing the original.

```text
message read --mailbox '<drafts-folder>' --raw '<uid>' > '<eml-file>'
--json message send --save '<sent-folder>' '<eml-file>'
```

Omit `--save` if no Sent copy is needed. For an edit, preserve the original headers, MIME parts and attachments the user wants to keep, save a new draft with `message add`, and remove the original by its old UID after the new copy is confirmed.

## Compose with HTML

Use Python's `email` package to build proper MIME. Replace the example addresses, subject, text, HTML and file with the user's content, using the selected Channel's configured address as `From`. Omit unrequested `Cc`, `Bcc` and attachment parts. Write the script and resulting `.eml` in Scratch, or adapt it to an existing MIME message when editing a draft.

```python
from email import policy
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path

message = EmailMessage(policy=policy.SMTP)
message["From"] = "sender@example.org"
message["To"] = "recipient@example.org"
message["Cc"] = "colleague@example.org"
message["Bcc"] = "observer@example.org"
message["Subject"] = "Quarterly figures"
message["Date"] = formatdate(localtime=True)
message["Message-ID"] = make_msgid(domain="example.org")
message.set_content("The quarterly report is attached.")
message.add_alternative("<p>The <strong>quarterly report</strong> is attached.</p>", subtype="html")
attachment = Path("quarterly.pdf")
message.add_attachment(
    attachment.read_bytes(), maintype="application", subtype="pdf", filename=attachment.name
)
Path("quarterly.eml").write_bytes(message.as_bytes())
```

For a rich reply, use `message reply` without send or save to generate its addressing and thread headers. Preserve `In-Reply-To` and `References` in the outgoing MIME and give the reply its own Message-ID. For a rich forward use `message forward` to prepare the headers and attachments before changing the body.

```text
message parse '<eml-file>'
--json message add --mailbox '<drafts-folder>' --flag draft '<eml-file>'
--json message send --save '<sent-folder>' '<eml-file>'
```

`message parse` previews the MIME. Choose `message add` for a stored draft or `message send` for delivery. `message send` uses `To`, `Cc` and `Bcc` as recipients and suppresses `Bcc` in the transmitted headers. The Sent copy can retain those addresses. Check for `sent: true` before interpreting any send error as grounds to try again.
