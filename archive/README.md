# Archived capabilities

`browser-use.zip` preserves the retired Browser Use Extension at its original paths,
including its Skill, focused tests, documentation and developer probes. It is a
frozen source archive, excluded from application discovery and source distributions.
See [Archived Browser Use](../.vorch/domain-maps/extensions/browser-use.md) for restoration and replacement details. Do not extract
shared scripts over a current checkout without reconciling their changes.

`edit.zip` preserves the retired `edit` Tool, focused tests, prior documentation,
and original shared integration/probe files. Its manifest records the source
commit and content hashes. See [Archived Edit Tool](../.vorch/domain-maps/tools/edit.md)
for the `apply_patch` replacement and restoration boundary.

`write.zip` preserves the retired `write` Tool, focused tests, prior documentation,
and original shared integration/probe files with source commit and SHA-256 hashes.
See [Archived Write Tool](../.vorch/domain-maps/tools/write.md) for replacement and restoration.

`history.zip` preserves the retired `history` Tool, its focused tests, prior
documentation, Provider probe scenario and original shared integration files
(checkpoint grant, store reads, E2E spec) with source commit and SHA-256 hashes.
See [Archived History Tool](../.vorch/domain-maps/tools/history.md) for the
`vbot-cli` Session search replacement and restoration.

`quality-gates.zip` preserves the retired `scripts/quality.py` and
`scripts/quality-frontend.py` runners with their shared helper, documentation,
tests and the integration files that invoked them, with source commit and SHA-256
hashes. The tracked pre-commit hook, targeted test runs and CI on every push to
`main` replace them (`.vorch/PROJECT.md` -> Testing). Restore only in a worktree.

`computer-use.zip` preserves the first Computer Use Extension (one `computer` Tool
with window targets, view ids, background delivery, element refs and the external
Cua Driver), its focused tests, domain map and Provider probe cases, plus snapshots
of the shared files it touched, with source commit and SHA-256 hashes. The rebuilt
Extension at `resources/extensions/computer_use/` replaces it; see
[Computer Use](../.vorch/domain-maps/extensions/computer-use.md). Restore only in a worktree.

`search_files.zip` preserves the retired `search_files` Tool and its original
integration, tests, Provider probes, and domain map at the recorded Git commit.
The manifest gives the SHA-256 of every archived source file. See
[Archived File Search Tool](../.vorch/domain-maps/tools/search_files.md) for
the shell replacement, the active Chat file picker and restoration.

`antigravity-provider.zip` preserves the retired Google Antigravity subscription
Provider that ran the headless CLI, exposed the vBot Tool inventory through MCP
and handed denied native calls back to Chat. The archive includes its Model
catalog, tests, documentation and shared integration files at their original
paths. `MANIFEST.json` records the source commit and each file's SHA-256.
Restore in a worktree and reconcile shared files with the current checkout.

[`create_goal.zip`](create_goal.zip) preserves the retired `create_goal` Tool,
its tests, domain maps and shared Chat and Runtime integration. The manifest
records the source commit and SHA-256 hashes. To restore it, extract in a
separate worktree and reconcile the shared files with current source. Users
start [Session Goals](../.vorch/domain-maps/automation/goals.md) with `/goal`.
