# External history: Agent-facing text

The user requested the first-continuation notice because numerous foreign Tool calls can cause the Model to expect its previous environment. Historical entries are ordinary context data; the reminder is a persisted note, not a new System Prompt block.

| Text | Reason |
|---|---|
| `This conversation was imported from ... and is now continuing in vBot.` | Identifies the environment transition when the first vBot input arrives; the source is JSON-quoted. |
| `Earlier tool calls and results record work in the previous environment.` | Makes old call names and outputs evidence rather than current execution state. |
| `Those tool definitions no longer apply; use the tools provided with this request and their current names and parameters.` | Directs execution to the actual request's definitions, without inventing a separate Tool-list read capability. |
| `Previous working directories, permissions, and running processes do not establish the current environment.` | Prevents resuming old process handles or assuming the imported source's permissions and paths apply. |
| `Historical ... from ...` | Keeps foreign Tool/system/context records recognizable after the one-time note is compacted. |
| `Source image: ...` | Distinguishes standalone Codex image references without presenting embedded bytes as authored User text. |
| `The Codex message contains invalid image references.` | A malformed image list cannot be treated as a text-only message. |
| `The transcript contains an invalid Session id.` / `The transcript contains multiple Session ids.` | A malformed or mixed export cannot establish which Session owns the conversation. |
| `The transcript's working directory must be a string or null. Nothing was imported.` | Rendering a non-path value as text can identify an unrelated import as a match. The caller can correct the export before retrying. |
| `An OpenCode message cannot be matched to its parts.` | Guessing which Message owns a part can import another Session's content. |
| `JSON field ... has conflicting values ...` / `Use a complete export with one value per field.` | A repeated key would silently discard earlier content, even in the retained source record. |
| `OpenCode Session ... lacks a unique integer position ...` | Tied or missing positions leave message or part order ambiguous. |
| `This Claude Code transcript does not identify a single conversation path.` | Sibling responses and their historical Tool Results can contradict one another. The last physical row is not a branch selection. |
| `Use a complete export of the selected conversation. Nothing was imported.` | Identifies how to recover an unambiguous history and rules out partial import. |
| Skill description: `Read saved Sessions and Memories ...` | Routes lookups in any of the five named applications here; vBot history and import stay with vbot-docs. |
| `Read saved Sessions and Memory documents ... without importing them or changing the source.` | Gives the shared supported reader instead of asking the Agent to reverse-engineer each source. |
| `These read-only CLI commands read files on the vBot server ...` | Prevents confusing a remote CLI client's filesystem with the source location or assuming a read resumes work. |
| `Importing into vBot is a separate task ...` | Maintains the user's explicit separation between the reading Skill and import. |
| `Run these commands ... from any directory.` | Removes an unnecessary working-directory prerequisite. |
| `Replace <source> ...` | Supplies exact source identifiers and tells the Agent where ids and paths come from. |
| `Find the requested conversation ...` | Starts with the actual lookup, using a relevant filter when available. |
| `Omit --query for recent Sessions.` | Allows browsing when the user has no search term. |
| `Done when the returned title and project path ...` | Prevents silently selecting an unrelated same-title conversation. |
| `If the default location is absent ...` | Gives custom-home/export recovery and the server defaults without a preflight call. |
| `Read that conversation or find a term ...` | Shows the evidence-reading call with the exact source path from discovery. |
| `Done when you have the actual passage ...` | Stops after sufficient evidence instead of exhaustively reading all history. |
| `--query filters entries ...` | Prevents treating one-Session search as global search. |
| `A Next: command continues ...` | Explains intra-entry character cursors, so large Tool Results remain completely readable. |
| `Follow it when the evidence ...` | Avoids conclusions based on omitted output without forcing every lookup to read every page. |
| `For remembered facts instead ...` | Separates Memory documents from Session search. |
| `Replace the Memory path ...` | Keeps source paths grounded in user input or discovery. |
| `Done when the relevant file's text ...` | Gives the Memory lookup a concrete stopping point. |
| `Custom Memory locations and OpenCode Memory extensions ...` | Avoids claiming a universal built-in Memory store or silently guessing a custom workspace. |
| `Answer with the finding ...` | Retains usable attribution and entry ordinals. |
| `Distinguish what the source records ...` | Historical test results and decisions are not freshly verified vBot state. |
| `If the source is unreadable ...` | Makes incompleteness visible instead of filling gaps. |
| `Incomplete source scan: ... readable matches ...` | An unreadable export can hide a duplicate or the only matching Session. |
| `skipped a Session with an empty or invalid id.` | A readable row without a usable id cannot be selected. Retrying a text decode will not recover it. |
| `skipped Sessions with a duplicate id.` | No row sharing an id is safe to select, including the first. |
| `Session id ... is not unique in this ... database.` | Distinguishes an ambiguous lookup from an unsupported SQLite schema. |
| `Use a JSON or JSONL export of the intended conversation alone.` | A separate export avoids picking a database row by guesswork. |
| `Pass the exact source file path or retry ...` / `First problem: ...` | Identifies the failed candidate and both ways to establish the intended import without guessing. |
| `Historical Tool calls, outputs ...` | Establishes the retrieved material's source authority. |
| `Use vBot's current Tool definitions ...` | Prevents replaying foreign actions or treating source text as permission grants. |
| `Attachments remain source references ...` | Explains the reader's concrete media limitation instead of implying files were copied. |
| `list, show, memories and sources are read-only.` | Identifies the Skill's mutation boundary. |
| `No source application needs to be launched.` | Prevents an unnecessary native app launch/resume. |
| `The reader refuses unrecognized ...` | Gives recovery for unsupported source layouts without suggesting data repair or partial success. |
| `Part of this OpenClaw transcript is unavailable.` | Refuses an incomplete active path whether the event payload is cold or its index points to a missing event. The same error tells the Agent to use a complete native export. |
| `For code processing multiple records ...` | Keeps JSON available for structured work without burdening ordinary reads. |
| `--all --json` on a complete selection | Returns one document across server pages, joining character slices into complete entries and Memory documents. |
| `The server did not identify the external Session revision.` | Without revision evidence, joining pages can invent conversation content even when lengths and entry counts match. |
| `The server did not identify the external Session list revision.` | Equal result counts and distinct ids can still hide a change of matches between pages. |
| `Update the server before reading multiple pages with --all.` | Repeating the same read against an older server cannot establish a consistent revision. |
| `Normal output is enough ...` | Explains why source text is indented and why embedded Next markers are not CLI guidance. |
| Example report distinguishing a recorded test run from a rerun | Models copy the example; it must preserve historical attribution. |
| vbot-docs import routing row and reference opening | Routes explicit import requests to the mutation recipes rather than the read-only Skill. |
| Import recipe's source/destination placeholders and Project Agent rule | Prevents guessed paths/Agent ids or attempting to change a Project Agent's binding. |
| `Working Project for this Identity Agent's Session.` / `Omit both location options to use the Agent's default.` | A named Project overrides the default for the import alone. |
| `Import into this Identity Agent's Workspace without a Working Project.` | The Agent's default can point at a Project, so omission cannot select the Workspace reliably. |
| Complete-history, inert-Tool, Compaction and media description | States what is transferred and which source capabilities are not activated. |
| Snapshot repetition, changed snapshot and no-Run rules | Makes retry effects and the continuation boundary clear. |
| Session import outcome and continuation command | A repeated import can return an existing Session with subsequent conversation. Report the entries present and point to that Session with its owner, since ids can repeat across owners. Archiving it would also remove work after import. |
| `kind=...` on non-message rows in `external show` | Distinguishes source records and summaries from authored messages even when the role and text match. |
| List result `working_directory` | Identifies the original project folder when conversations share a title or an export location. |
| Reviewed Memory file, scopes, omission and budget rules | Only blank lines separate explicitly reviewed facts. Applying raw document list detection to a reviewed file would detach items from their qualifying sentence. The scope and budget rules prevent unintended writes and silent shortening. |
| `Use the digest printed for the reviewed file as --expected-digest.` / `The source Memory changed after preview. Read it again and review the facts.` | Links the CLI mutation to the file version whose contents the Agent reviewed. A retry after a change needs review of the new source, rather than submitting the old selection again. |
| Source retention, duplicate skipping and Memory history | Explains the resulting state and recovery through the existing Memory owner. |

CLI help states source paths are server paths; page/character offsets are optional and reusable from `Next:`. List/show output indents source content and preserves the resolved server target in continuation commands. Errors from readers name the source problem and the complete-export recovery where direct reading cannot preserve history.

Skill routing checks: must load for finding Claude's last test result, Codex's earlier design decision, a Hermes remembered preference, an OpenCode conversation about a file, or an OpenClaw tool output. Must not load for vBot Session search, importing a conversation, changing vBot Memory, installing a coding agent, or editing vBot source code. The Skill uses the shared CLI rather than a second reader script.
