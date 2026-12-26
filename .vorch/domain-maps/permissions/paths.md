# Permission Rules paths

Read when changing how the boundary decides a path: normalization and unsafe forms, links and junctions, how a path pattern covers a subtree, recursive and wildcard accesses, listings that skip refused entries, or case and platform differences. The decision order every check follows is in `../permissions.md` -> Decision order; rule strings in `rule-language.md`.

## Normalization

`normalize_path(path, *, base, home, platform)` gives the lexical and resolved forms exactly as the checks compare them (`_paths.py`):

1. `~`, relative paths joined to `base` (default: the working directory), separators, `.`/`..`, Windows trailing dots and spaces, `\\?\` drive prefixes, 8.3 short names (`GetLongPathNameW` on the longest existing prefix, including names without a tilde).
2. Unsafe forms are recognized lexically before any filesystem access: network paths (UNC, `\\?\UNC\`, `file://host`), device paths (`\\.\`, `\\?\GLOBALROOT`, NT `\??\`), alternate data streams and drive-relative paths. They are refused (`unsafe_form`, `location` names the form) unless an allow rule without wildcards in every layer names the path or a folder above it, and the check never resolves a directly supplied unsafe path. A local link whose resolved destination is unsafe also needs an allow rule naming that destination in every layer.
3. Links and junctions resolve with `os.path.realpath` (non-strict). POSIX resolves the joined path as written, so `link/..` climbs out of the link target as the kernel does; Windows resolves the lexical form, as Win32 does. Both forms must pass every later step; a refusal then names where the link leads (`resolved`).

The base directory's lexical components use a bounded cache keyed by the directory text and platform. A restricted check still probes the filesystem for 8.3 expansion, existence and link resolution, while `build` resolves every folder and pattern prefix once.

## Protected locations and data access

Chat supplies `BoundaryContext.credential_paths` as absolute patterns (`*` matches one name). Neither grants nor approvals override these protections or the Agent's own config. Protect `rule_files` even when inherited through a ceiling (`chat/run-execution.md` -> Permission Boundary).

Inside the data directory a restricted Run can write only its own Workspace within the Agent folder and its Scratch Area. Its `readable_dirs` grant reads of artifact and Skill folders, subject to explicit denies and scoped checks such as raw Terminal log provenance. Other reads need a grant naming a path inside the data directory in every Layer. A broad base or a grant on an ancestor cannot open it. Reading into it from outside by a recursive or wildcard access also refuses (`not_permitted`, `location=data_dir`, `below` identifies the directory). See `permissions/approvals.md` -> User decisions.

## Patterns and subtrees

- `_compiled.py` prepares the lexical and resolved roots for each Layer. The compiled regular expressions for normalized pattern strings use a 4,096-entry LRU. Filesystem resolution and short-name expansion still run at each restricted check.
- Segment-pattern intersections are memoized in two process-wide LRU caches, each capped at 32,768 entries; distinct paths cannot grow either cache without bound. The per-segment recursion cache exists only for one comparison.
- A path pattern covers what it names and everything below it, with or without wildcards (`{workdir}/secret*` covers `{workdir}/secrets/key.pem`). Windows matching uses one-to-one Windows case mappings, preserving names such as `straße` and `strasse` as distinct. It assumes normal case-insensitive directories. POSIX matching is case-sensitive.
- Tool paths do not expand placeholders: `{workdir}` in a Tool argument is a file name, as in `ToolContext.resolve_path` (`../tools/file_state.md` -> Path resolution); only `~` expands.
- `check_path(..., glob=, subtree=, pruned=)`: `glob` (a relative rule-syntax pattern, `*.md`) and `subtree` (everything below, or below the glob's matches: a recursive delete, copy or listing) also refuse when a protected location or a deny rule could meet what they reach, segment by segment (`**` always can), except a deny below a folder named in `pruned`, which the access leaves out at every depth; `below` then names the denied part. `git`: a git operation across the files below `path`; below it only vBot's own protected locations refuse, not deny rules or rule files (`commands.md` -> Paths). The reach is case-folded like the path on Windows.
- `check_path(..., deny_only=True)` (command mentions, `permissions/commands.md` -> Paths): ordinary words need no base grant. A stream mention checks the owning file's hard denies, including through links and 8.3 aliases. Other missing mentions skip the link walk. Generated output, listing and search grants cover concrete paths and apply the full hard checks, including resolved parent directories.
- `refusable_below(folder, access) -> tuple[str, ...]`: patterns, relative to a folder, of what below it may still be refused (deny rules, `agent.json`, `credential_paths`, install dirs for writes, the data directory; `**` is the whole folder). Below a permitted folder only these and links leading out can refuse, because bases and allow rules cover whole subtrees.
- `refused_below(folder, access) -> RefusedBelow`: the same, as a Tool result may name it: `rules`, the deny rules' parts spelled as the rules write them (letter case and closing `/**`, which the comparison keys of `refusable_below` fold on Windows; `spelled_like` in `_paths.py`), and `protected`, a flag for protected locations, whose paths the System Prompt never names.
- `readable_entries(folder, entries)` keeps the `os.DirEntry`s of a listing that may be read and checks only links and junctions unless `refusable_below` names something. Both cost nothing under full access; listings and path suggestions use readable entries (`../tools/file_state.md` -> Path resolution).
- A restricted Run's implicit attachment read grant covers its own generation folder. Reusing an address starts a separate generation. The full-access delivery folders that same-scope forks share receive no implicit grant, including after a Run's rules tighten. The canonical blob store stays protected (see `../attachments.md` -> Contracts).
- A launch-scoped artifact category is protected even when a general readable directory, explicit allow or approval covers it. The category's owner can grant an exact readable subtree for the current layer fingerprints. At a containing root, recursive and wildcard checks still treat the category as protected. At an authorized subtree, ordinary deny checks apply to its contents. This guards raw Terminal logs (`../tools/terminal.md` -> Permission Rules).

## Paths beyond the Tool target

Listings, missing-path suggestions, diagnostics, search roots and exclusions, image, media, Channel files, instruction files (`project` Tool, Working Project, folder notes), MCP roots and Assistant `file:` references are checked before any access, so no refused path is touched or named beyond a readable folder's entries and deny rules (`tools/file_state.md` -> Path resolution, `chat/request-building.md` for file references, `extensions/mcp.md` for roots).

## Limits

- Hardlinks to files outside the permitted folders are not detected on read: a hardlink is an ordinary file name.
- The library protects only the folders the caller names: which folders count as installation or as readable vBot artifacts (and whether a development checkout is an installation) is the caller's decision (`core/chat/_run_permissions.py`).
