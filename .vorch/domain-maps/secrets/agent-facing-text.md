# Secrets Agent-facing text

Why each sentence of the Agent-facing text the Secrets domain owns exists: the `secrets` Tool (`core/tools/secrets.py`: definition, results, errors), the `## Secrets` System Prompt block and the Secret line format it shares with results and notes, the note `/secret` and its form add to a Session (`core/chat/secret_giving.py`), and the substitution refusals of `core/secrets/agent_secrets.py`. Rules for this file: `.vorch/workflows/domain-map-workflow.md` -> Agent-facing text. Failure codes F1-F6: `tools/agent-facing-text.md` -> Failure modes.

The initial wording dates to 2026-10-21. The rows below record the failure each sentence is meant to prevent and observations from Sessions where available.

## `secrets` Tool definition

| Text | Reason |
|---|---|
| Description: `Manage Secrets: passwords, API keys and other values you use by reference without seeing them.` | Names the resource and the one property every use depends on: the Agent never sees a value (F3: an Agent that expects to read the value tries to print it). |
| Description: `When a task needs such a value you do not have, request it here instead of asking the user to write it in the chat.` | Without it Agents ask for a password in their reply, and the value lands in the Session history, the Provider request and logs (F1). |
| `action`: `request asks the user for a value and waits up to 10 minutes where forms are available.` | Prevents polling an attended form or promising a form on a Channel (F4). |
| `action`: `An answered request can replace a Secret you hold directly.` | Shows how to replace an expired value and whose Secret can change (F3). |
| `action`: `generate stores a random password under a new name.` | Prevents trying to read or rotate an existing password through generation (F1, F3). |
| `name`: `Required for request and generate, such as GITHUB or STRIPE_API_KEY.` | Shows the form names take (upper case, underscores) so the reference the Agent writes later matches (F2). |
| `kind`: `For request: token for one key or code, login for a username and password, text for multi-line values such as an SSH key. Omit for token.` | The form the user sees follows the kind; a login asked as token loses the username (F3). |
| `description`: `For request and generate: what the Secret is for, shown to the user, ...` | The user decides whether to answer from this text; an empty form is hard to judge. The example shows a concrete purpose rather than a restated name. |
| `lifetime`: `For generate, omit for permanent or use session to keep the password until this session ends. For request, omit for session or suggest permanent or once (one use). The user decides.` | Generation and requests have different defaults. An Agent creating a temporary login needs the Session option before generating it. A request suggests a lifetime to the user and can ask for one use. |
| `username`: `For generate: the account's username or email. Omit if it has none.` | A generated login without its username cannot be used for a sign-in later. |
| `length`: `Password length for generate. Omit for 24 characters.` (range 8-128) | Names the unit and supported range before an Agent selects a password length (F2). |
| `symbols`: `For generate, pass permitted printable ASCII symbols without spaces. Use "" for letters and digits only. Omit to allow common ASCII symbols.` | Sign-up forms can restrict punctuation; the requested alphabet has to survive generation (F2, F3). |
| Summary: `Use passwords and API keys without seeing them.` | Lets an Agent that loads Tools on demand pick `secrets` when a task needs a credential. |

## `## Secrets` block and the Secret line

| Text | Reason |
|---|---|
| Block, shown only while the Agent has Secrets granted to it and never in a Sub-Agent Session: `## Secrets` + `You can use these Secrets without seeing their values.` | A Secret the Agent does not know of is never used; the block is empty (dropped) when there is none, so Agents without Secrets pay nothing. A Sub-Agent Session uses only passed Secrets (user decision 2026-10-21), which its start note lists; the Agent's list there would name Secrets it cannot use. User approval of the wording is pending (vbot-agent-text). |
| `Write a reference such as {{secret:NAME.field}} where the value belongs, in the places listed for each Secret; vBot inserts the value there.` | The reference form and the rule that it works only in the listed places (sinks); elsewhere it stays literal text (F2, F3). |
| `Tool output shows values as their references.` | Without it an Agent that sees `{{secret:X}}` in command output thinks the substitution failed and retries (F4). |
| `To write the text {{secret:NAME}} itself, such as in documentation, write {{!secret:NAME}}.` | Without it an Agent asked to document a reference writes `{{secret:NAME}}` into a file, which puts the real value on disk when it holds that Secret; the refusal hint covers only names it does not hold. User-approved wording (2026-10-22). |
| Line: `- NAME (kind[, this session \| one use, this session \| until <time>]): <description>.` | Kind and lifetime tell the Agent which fields exist and how long it can rely on the Secret. |
| Line fields: `username julian, password {{secret:NAME.password}}` | User decision: visible fields (a username) show their value; concealed ones only their reference, which is what the Agent writes. |
| Line: `Usable in: shell env_keys ["NAME"] (NAME_USERNAME, NAME_PASSWORD), terminal input, typed text.` | The places vBot substitutes in, named by the Tool parameter the Agent fills; for the environment the exact `env_keys` value and the variables it sets, because a shell reference in the command line is refused (F2). |
| `nowhere until the user allows a use in Settings` | A Secret without sinks must not look usable. |

## Results and errors

| Text | Reason |
|---|---|
| Historical Secret catalog result or reminder: `[redacted]` | A revoked grant or a same-named replacement must keep the prior Secret's name, fields, account and source out of a later Model request. Old formatted rows lack record IDs. A current `secrets` list can supply the recipient's available records. |
| `The call's output was withheld because vBot could not securely store an API key it contains.` (`secret_capture_failed`, `core/chat/_tool_registry.py`) | Explains why an executed Tool's content is unavailable instead of leaking the value or presenting an unusable Secret reference (F4). |
| `The call may have taken effect; check its outcome before repeating it.` | Secret capture happens after execution, so retrying a mutation can duplicate an effect (F3, F5). |
| list: `You have no Secrets. Use action request to ask the user for one.` / `If you need one, name it and its purpose in your report.` | The empty result points to a form or Channel command where one is available. An unattended Run can report what it needs without a request that would fail (F4). |
| list, request and generate results end with `Write a reference where the value belongs; vBot puts the value there, and output shows it to you as the reference.` | Results reach Agents whose System Prompt has no block (Session Secrets, Sub-Agents), so the use rule travels with the Secret. |
| Source line: `It comes from <source>, which is <state>: ask the user to unlock it in Settings -> Secrets.` | A locked password manager fails at use time; the Agent learns the remedy before it tries. |
| request stored: `The user stored <NAME>:` / `The user replaced the value of <NAME>:` + line | The outcome and the reference to use, without the value. |
| request declined: `The user declined the Secret request. Continue without it or ask how to proceed.` | A declined request supplies no credential and does not call for another form (F5). |
| request expired: `The Secret request expired after 10 minutes without an answer. No Secret was provided.` | A Dev Run mistook a completely masked timeout for a successful grant. The outcome stays readable even when there is no granted name. |
| private Channel: `No Secret was requested. This private chat cannot show a form.` | Explains why the user has to send a separate message. |
| group Channel: `No Secret was requested. Ask the user to open this Session in the WebUI and use /secret there.` | A group cannot receive a credential privately. Opening the same Session gives the intended recipient the grant. Older Channel receipts lack the conversation kind and use this path on replay. |
| Follow-up for a new Secret: `If you still need it, ask the user to choose a new Secret name and send this command as a separate message:` | A name placeholder and the caller's requested fields and lifetime let the user provide a new Secret later. For a replacement, the WebUI hint above lets the user choose the intended Secret. Replaying a command with the old name could overwrite a different account. |
| `no_user`: `No Secret was requested. Nobody can answer in this run. Report what you need so the user can give it in this Session through the WebUI.` | An unattended Run can report its need without waiting for a form. A grant given in some other Session may be unavailable here. |
| `secret_from_source`: `Nothing was requested. <NAME> comes from <source>; ask the user ... to correct it there or to unlock it ...` | A source-bound value cannot be replaced through vBot. |
| `secret_exists` (generate): `Nothing was generated. <NAME> already exists. Use another name, such as <NAME>_NEW, or ask the user to delete <NAME> ...` | Preserves the existing credential and points the Agent to a free name. |
| generate result: `Generated a N-character password and stored it as <NAME>: ... The user can see the password in Settings -> Secrets.` | The Agent can tell the user where to find the password. The Secret line marks a Session login as `(login, this session)` so the Agent can use it before the Session ends. |
| Invalid action, name, kind, lifetime and length refusals (`Nothing was ... Use one of: ...`) | Three-part errors per the vbot-agent-tools Skill (F5). |
| `Nothing was changed. Session Secret cleanup is pending. Ask the user to resolve the pending cleanup in Archive before retrying.` | A reserved Session address cannot accept new grants until the archived bindings are removed. This sends the Agent to the owner who can resolve the pending cleanup. |
| `Nothing was generated. This call cannot verify its original Session. Generate the password from the intended active Session.` | A delayed call cannot create a password for a new Session using the original address. |
| `Nothing was changed. The target Session is no longer available. Choose an active Session.` | A Session grant requires live generation evidence. A disappeared or changed target must be resolved before trying the same mutation again. |
| `Secret values come from the user through request or from generate. Send the Secret name without its value.` | Blocks a form or permanent creation that would silently discard supplied password material. The refusal does not quote it. |
| `Use one argument object ... Aliases for the same field must agree.` / `Send action and its fields in one object.` | Refuses conflicting targets and contents or malformed wrappers without copying credential-bearing arguments into the error. |
| `Set action to ...` / `Send ... as text.` / `Set ... to one of ...` / `Give the Secret a name that starts with a letter ...` | Names the repair without exposing the value of a malformed field. |
| `Request accepts lifetime as ...` / `Generate accepts session or permanent. Use request with lifetime once for a one-use Secret.` | An explicit scope or expiry cannot be dropped in a call that creates a credential. |
| `Generate stores a login. Use request for a token or text.` / `already holds a ... Secret. Request a new name ...` | A generated password or replacement form of another kind would give the user different fields from those requested. |
| `Set length to a whole number ...` / `Send symbols as printable ASCII characters ...` | Keeps a malformed length or alphabet from producing an unusable password. |
| `secrets_failed`: `Could not list the Secrets ...` / `Could not confirm whether the password was stored ...` / `Could not confirm the outcome of the Secret request ...` | Reading can be retried. After a mutation, checking the name or the user's form avoids issuing another password or replacement request on an uncertain outcome. |

## Substitution refusals (`secret_unavailable`)

Every refusal starts with `<tool> was not run:` like the other dispatch refusals (`tools/agent-facing-text.md`).

| Text | Reason |
|---|---|
| `<NAME> is unavailable in this Session. Your Secrets: <names>.` | A caller receives the same state for absent names, ungranted names and system credentials. It can correct a misspelling from its own catalog. |
| `Use the secrets Tool to request it from the user.` / `If you need it, ask your Parent Agent to pass it.` | Suggests a way to obtain the value that fits the receiving Session's grant rules. |
| `To write the reference as literal text, use {{!secret:NAME}}.` | An Agent writing documentation or tests needs the escaped form (user decision 2026-10-22). |
| `<NAME> has no field <field>; use <references>.` | Lists the valid references (F5). |
| `<NAME> may not be used in <place> (allowed: ...). Tell the user if this use is needed; they can allow it in Settings -> Secrets.` | The user restricts sinks; the Agent must not work around the restriction, only report it. |
| `<source> did not deliver <NAME>.<field>: <error> Tell the user to unlock it ...` / `Tell the user what failed.` | A locked or failing password manager has a remedy only the user can apply. An unexpected callback failure supplies `The Secret Source is unavailable.` as the reason because its exception may contain a password. |

| `A Secret changed, expired or was used while this call was prepared.` / `A Secret changed while this call was waiting.` | Reports a stale prepared call without disclosing a name after revocation. Listing available Secrets avoids repeating a stale reference. |
| `That Secret name is unavailable here. Choose another name.` | Creation refuses a colliding name without distinguishing another Agent's Secret from a reserved credential. |

## Session notes

| Text | Reason |
|---|---|
| `The user gave you a Secret for this session: <line> SECRET_USE_HINT` | The note carries the same use rule as Tool results (one home: `core/tools/secrets.py`), including that output shows the reference; the System Prompt block lists only agent-wide Secrets, so the Agent learns of Session Secrets from a note at the moment they arrive. Changes to agent-wide Secrets reach it through the block's change reminders. A Sub-Agent Session has no block at all, so there a permanent Secret given with `/secret` gets this note too. |
| `The user replaced the Secret: <line>` | After a failed sign-in the Agent knows a retry can now succeed, and the line gives the replacement's actual lifetime and references, including when the user narrowed a permanent grant to one use. |
| No note for a new permanent or until Secret | The block's change reminder reports it; a note as well would say it twice. |
