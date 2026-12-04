# AGENTS.md

## Load context for the task

At session start, read these core files completely unless their current contents are already in context. Load them once; re-read affected sections when they change:

- `.vorch/PROJECT.md` - project context
- `.vorch/GLOSSARY.md` - project-specific terms

Before working in or discussing a domain, read its root map under `.vorch/domain-maps/` (index in PROJECT.md), plus adjacent maps when ownership or contracts cross domains. Use them to locate owners, contracts, source, and tests. The task's `read:` list is a starting point; add a map only when the task reaches into its domain. Follow the root map's `## References` only for supplementary files whose triggers match the task; do not preload a supplementary folder. Supplementary files never replace the root map or enter the Domain Maps index.

Before changing a domain map or supplementary file, read `.vorch/workflows/domain-map-workflow.md` up to `## Creating or restructuring a map` unless its current contents are already in context; read the rest too when you create, split, merge, rename or restructure a map. Ordinary map reading does not require that workflow.

## Interpret documentation

Distinguish explicit user requirements and engineering contracts from descriptions of current behavior, examples, and proposals. Follow applicable requirements and contracts; a documented implementation or past choice is not automatically a constraint on new work. Existing behavior and design may be revised within the user's requested scope without a documentation exception. When the user asks to rethink or rebuild a system, its documented design, invariants and earlier decisions about it are open for revision; say which ones you would keep and why. A recorded user requirement stays in force until the user agrees to drop it by name.

Source code establishes what is implemented, not what ought to be implemented. Verify behavior claims against source and relevant tests. Correct stale descriptions; when code conflicts with an explicit requirement or contract, address the discrepancy rather than rewriting the requirement to match the code. Keep observations, requirements, and proposed changes identifiable in the docs.

## Communication with the user

### Present Agent-facing text changes

For runtime Agent-facing text, explain the meaningful changes in the conversation and show the relevant proposed wording verbatim. Include the corresponding current wording when comparison helps the user assess the change.

For larger changes, keep the conversation focused on the passages that materially affect Agent behavior. Make the complete changes available through the source-file diff. Do not create additional files solely to present the review. Show complete wording when the user requests it.

Runtime Agent-facing text includes System Prompt blocks, Tool descriptions, Skill instructions, and System Reminders supplied by vBot to an Agent or Model. Repository governance and development documentation are outside this review rule.

### Use established terminology

Use vBot's established terms as defined in the glossary and domain maps: Tools, Run, Session, Queue, Skill, Provider, and so on. Keep these terms untranslated.

## Agent-facing work

Before writing or reviewing runtime Agent-facing text, load the matching Skill and follow it: `vbot-agent-tools` for Tools (definitions, results, errors, argument tolerance), `vbot-agent-text` for System Prompt blocks, System Reminders and prompts for other Model jobs, `vbot-agent-eval` to test such a change with real Models.

## Architecture & code

**Few, deep modules:** Prefer clear ownership, small interfaces, and hidden implementation. Extend an existing owner when the capability belongs there. Before introducing a new responsibility, public interface, layer, or abstraction, identify the closest existing owner and explain why the new boundary is warranted. Avoid pass-through layers and abstractions that expose their internals or add little beyond their interface.

Judge complexity by responsibilities, coupling, and what callers must understand, not file count alone. Tests, documentation, components, and internal file splits do not need a new-owner justification unless they introduce an architectural boundary. Split files when it improves clarity and cohesion; do not overload an existing file merely to avoid creating one.

**Technical Decisions** — when making technical decisions, do not give much weight to development cost. Instead, prefer quality, simplicity, robustness, scalability, and long-term maintainability.

## Testing

Tests guard behavior against regressions from concurrent and later work. Every test also costs runtime and maintenance for all later tasks, so keep the suite a curated set of behavior contracts, not a record of every change.

**Write tests for contracts, not for changes.**

- Test behavior at the owning module's public interface: contracts, persisted formats, protocols, Tool-visible behavior. Test an internal helper directly only when it carries its own contract that is impractical to reach through that interface.
- A bug fix extends the existing test that owns the behavior, with a new parameter case or assertion. Add a new test only when no existing test covers that behavior.
- One test per distinct behavior; parameterize only over genuinely different cases.
- Developer scripts and probes get at most a smoke test, unless they protect data or installations (converters, installers, update and worktree tooling).
- Keep tests fast and deterministic: controlled clocks and in-memory fakes instead of real waits, subprocesses, and network. A test that needs more than about a second must justify it. Load and scale variants carry the `stress` marker, which the normal suite skips (PROJECT.md -> Testing).
- Durable I/O is the main hidden cost: the suite skips disk syncs (`os.fsync`, SQLite `synchronous`) unless a test is marked `durable` because it checks them. Build expensive setup such as empty databases or a Runtime once per worker and copy it, or share it where tests cannot change it, instead of rebuilding it in every test.
- When a change makes tests obsolete or redundant, delete or merge them in the same change.
- Documentation-only edits need no tests; review content, references, and the diff.

**Tests run at push, not at commit or merge.** Commits and merges get static checks only: run the tests covering your change yourself and commit once they pass; leave failures your change cannot explain to the push and mention them in your report.

Do not run existing tests to analyze, review, or investigate code: `main` passed the full suite at push, so they only confirm what they already assert. To check a specific behavior claim, run a small targeted probe instead.

## Dependencies

If a task requires a new dependency, **check first** that no existing dependency already covers the need. Then install it, add it to `pyproject.toml` (or `webui/package.json` for frontend), and commit the lock file changes. Do not install packages speculatively — only what the current task requires.

## You maintain the docs & domain maps

Maintain affected documentation as part of the task with small, factual updates:

- `.vorch/PROJECT.md` — architecture, conventions, dev/test setup, domain-maps index, strategic context. Every agent reads it, so a fact whose use is confined to one domain goes into that domain's map instead
- `.vorch/domain-maps/<domain>.md` — a domain's ownership, contracts, or documented behavior changes, including affected supplementary files, or a new domain emerges (a new domain also gets added to the domain-maps index in PROJECT.md). Per `.vorch/workflows/domain-map-workflow.md`, the root map gets only what other tasks in the domain need, the rest a supplementary file; delete what no task needs
- `.vorch/GLOSSARY.md` — shared vocabulary under the Terminology rules below
- `.vorch/FLAGGED.md` — git-ignored, never commit it; keep only confirmed, concrete, still-open concerns, with the evidence and affected behavior. During implementation, fix confirmed bugs with a clear, bounded, low-risk solution even outside the original task; defer them to this file only with a concrete reason. Investigate a suspicion before adding it; when reviewing an existing suspicion, check it before removing it. Do not add pending Evals, missing live checks, speculative future failures, or completion notes. Append at the bottom, or fold into a related entry when one fits; delete an entry once its concern is resolved or verified fixed instead of annotating it.

**Write all project documents in English.** Plans, design documents, decision records (like the system-prompt handoff), domain maps, PROJECT.md, GLOSSARY.md, FLAGGED.md — every project artifact is written in English, regardless of the language you and the user speak in chat. User-facing chat follows the user's language; the documents do not.

## Terminology

`.vorch/GLOSSARY.md` holds the terms every agent needs in every task: a term belongs there when several domains use it and an agent would otherwise misread it, especially as a concept of its own environment or of another system, such as Agent, Tool, Session, and Workspace. A term only one domain uses belongs in that domain map's `## Terms` section, even when the user mentions it; when other domains start using it, move it to the glossary and leave a pointer. Standard vocabulary gets no entry.

An entry, in the glossary or in a map's Terms, says what the term means, not how it works: at most two sentences of definition plus a "Not ..." distinction where a misreading is realistic, and the map or section that owns the concept. Tables, columns, functions, syntax, limits, states and procedures stay out of entries; they belong in the owning map's Data Model, Interfaces or a supplementary file, which the entry names. Give each term one canonical home; use references elsewhere.

Maintain terminology as part of relevant work when a missing, stale, or ambiguous definition could cause mistakes. Make clear, evidence-backed updates directly; no separate Skill or interview is required. Ask the user when competing meanings would materially affect the work, rather than silently establishing a new meaning.

## Git

- Work directly on `main` — no feature branches by default. When you finish a task, commit it (the user may also ask you to commit mid-way); you don't need to wait to be asked.
- **Small, quick, low-risk changes go directly on `main`; use a worktree for larger or uncertain tasks, or when concurrent work could interfere.** Create worktrees with `python scripts/worktree.py create <task-name>` (see PROJECT.md → Development), then work and commit inside them. Once everything is committed, run `python scripts/worktree.py merge <task-name>` to merge into `main` and remove the worktree; the merge commit passes the commit check. For conflicts, follow `.vorch/workflows/worktree-workflow.md`. No user confirmation is needed before merging.
- **Commits carry only the user's authorship.** Never commit as an AI tool (such as `Claude <noreply@anthropic.com>`) and never add `Co-Authored-By`, `Claude-Session`, or "Generated with" lines to commit messages or PRs. The hooks enforce this (`scripts/commit_authorship.py`): a tool identity blocks the commit, attribution lines are stripped from messages, and a push carrying either is refused. If a commit is blocked, commit under the user's identity with repository-local config only, never `--global`.
- **Line endings are handled for you.** `.gitattributes` stores every text file with LF; Git's `CRLF will be replaced by LF` warning is harmless. Never convert files by hand to silence it (PROJECT.md -> Conventions -> Line endings).
- Conventional format: `<type>(<scope>): <what>` — lowercase, ≤72 chars, no trailing period. Types: `feat` `fix` `docs` `refactor` `perf` `test` `chore`. Breaking change → `!`. When a break affects users, state in the commit body who is affected and what they need to do so the release agent can write the Before you update entry.
- One logical unit per commit; never batch unrelated changes; commit once the tests covering your change pass.
- **The commit hook checks every commit.** It formats, lints, and type-checks the staged files and re-stages its fixes for completely staged files (PROJECT.md -> Testing). Stage whole files and review its fixes. When it blocks, fix the reported problems, stage, and commit again; never bypass it with `--no-verify`. It reports mypy errors in another session's uncommitted work without blocking; leave those files alone. If a commit of Python or WebUI files prints no `Commit check` report, the hook is not enabled: enable it (PROJECT.md -> Development).
