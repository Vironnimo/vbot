# WebUI

The WebUI is vBot's Svelte Accessor. It presents server-owned state and sends user intent through the server's HTTP, RPC, WebSocket, and SSE contracts.

## Overview

`webui/src/` owns presentation, interaction state, navigation and transport adaptation. Domain policy and durable state stay on the server. The server hosts `webui/dist/`, so source changes need a build. A missing build leaves the server running without the UI.

## Ownership

- `lib/api.js` and its internal `lib/api/` modules own raw transport, including RPC method names and envelopes. Use their wrappers in components. Failures normalize to `ApiClientError`. Binary transfers stay outside RPC. `rpcOwnership.guard.test.js` guards this boundary.
- `AccessGate.svelte` checks server access before mounting App or Quick Chat. Every transport must report access refusals through `lib/api/accessLoss.js` and stop reconnecting on access loss. The gate unmounts the active surface and handles recovery or browser pairing (`webui/app-shell.md` -> Access gate).
- `App.svelte` and `appController.js` own availability, server events, refreshes, view composition, Agent selection and navigation badges. `lib/navigation.svelte.js` owns the current place and history. AppShell gates native Desktop controls on capabilities. For owners of individual views and shared infrastructure see `webui/source-map.md`.
- **Editable configuration and existing records** use `lib/autosave.js`, including Extension pages. Before changing fields, save controls or navigation away from an editor read `webui/autosave.md`. Reuse input timing, tracked saves and transition handling. Controllers retain validation and response reconciliation.
- **Shared controls** in `components/ui/` own reordering (`SortableList`), context menus (`ContextMenu`) and data tables (`DataTable`, never raw `<table>`). Use the shared `PathField` for paths on the server. A browser file input or native dialog would browse the wrong machine when the server is remote. See `webui/shared-controls.md` for caller contracts.
- Use `modelSelection.js` for Model selection across pickers. Reuse the Skills view's panels and actions in Agent and Project editors. Keep the Project being managed separate from Chat's Working Project.
- `ChatWorkspace.svelte` owns split layout and retained areas. Use `SessionView.svelte` to embed an addressed Session elsewhere. Each `ChatView.svelte` keeps its own state and Run stream. Hidden Chat areas still reconcile Runs and history. Only active Chat publishes navigation and activation follows App's selection (`webui/chat.md`).
- `ExtensionPage.svelte` owns opaque frames. `extensionPageClient.js` exposes declared services and capabilities only. Bind messages to the source window, nonce and registration epoch. Compose controls and preferences through `ContributionSurface.svelte` and `lib/contributions*` without Extension-name checks. Keep each Chat area's context local (`webui/extension-pages.md`).

## Invariants

- Use Svelte 5 callback props instead of event dispatchers. Shared components accept content as snippets. Follow their prop names and mount them in tests to catch silent wiring failures (`webui/shared-controls.md` -> Component callers).
- Sidebar changes follow the Session list and Schedules (user requirement 2026-11-04); read `webui/design.md` -> Sidebar design requirement before implementation.
- Configuration pages follow the content-driven grammar (user requirement 2026-12-06, app-wide; Agents is the reference); read `webui/design.md` -> Configuration page design requirement before redesigning or substantially changing one.
- Back/Forward is consistent app-wide (user requirement): a change of the main content (view, selected record, sub-page, page-level tab) is one navigator step with a readable URL, corrections replace the current entry, filters/search/sort/scroll/disclosures/representation tabs are no steps, and Back first closes the topmost open layer. Views never touch `window.history`; they read and move their place through their navigation handle (`webui/app-shell.md` -> Navigation).
- Optimistic continuity is allowed; server responses and events stay authoritative - Queue contents, continuation availability, usage, connection state, and settings reconcile to server truth.
- Every browser resource needs an owner and cleanup path, including streams, sockets, timers, observers, media, object URLs, listeners and bridge subscriptions. Preserve reconnect handling on recovery closes (`webui/app-shell.md` -> Server connection and events).
- Icon-only controls need accessible names independently of tooltips. Preserve keyboard access, visible focus, WCAG AA contrast for readable text on page and panel surfaces, and reduced-motion handling. These requirements do not prescribe a layout. Never use `--text-faint` for readable text (`webui/design.md` -> Tokens and assets).
- Before handling Enter or Escape in a text control, call `lib/keyboard.js`'s `isImeComposing`. Leave composing keystrokes to the input method, including legacy key code 229, so confirming a candidate never submits, selects or cancels.
- Dialogs need a visible accessible name, background isolation, trapped focus and focus restoration on close. Leave listbox and combobox keyboard handling to the shared Dropdowns.
- Invalidate backing data without displacing drafts, pickers, modals or forms. Controllers defer visible changes to safe boundaries. Apply Identity Agent renames from any window or CLI synchronously across all Agent-keyed state before roster reconciliation. Otherwise selection can fall back to the first Agent and orphan Session and draft keys (`webui/chat.md` -> Selection and Sessions).
- Format dates and numbers with the app locale. Cache-hit percentages always use one decimal (user requirement). Keep decimal settings as text during editing and normalize comma decimals at the payload boundary.
- After Settings load, use the app's IANA zone for timestamps. Cache formatters per locale, options and zone. Building one per Timeline row stalls Chat streaming (`webui/app-shell.md` -> Startup and availability).
- Nothing appears above the active view (user requirement, `webui/app-shell.md` -> Startup and availability). Extend the shared feedback owner (`ToastStack`, hints, lib modules) instead of adding view-specific copies.

## Constraints & gotchas

- Vitest aliases exactly `svelte/reactivity` to its client implementation: the default Node export has plain, non-reactive `Set`/`Map`. Component tests use this shared resolution instead of per-file mocks.
- In WebUI code, ESLint forbids a mutable `Map` in Svelte derived contexts (`svelte/prefer-svelte-reactivity`, enabled by the Svelte plugin's recommended config in `webui/eslint.config.js`) - group with plain objects.
- Use shared tooltips or `InfoHint` for product help. Keep native `title` attributes out of the markup.
- Keep `reasoning_meta` out of rendering and client persistence. Render untrusted content only through safe text, Markdown or media paths. Never use attachment paths for filesystem addressing.
- Import `t` directly from `lib/i18n.js`. Use statically visible keys, one literal call per branch or table entry. Reserve `tOr` for composed keys from server codes. Keep shell and Chat text available before management views load (`webui/i18n.md`).

## References

Read when the task matches.

- Adding text, placeholders, catalog entries, composed keys or Extension translations -> `webui/i18n.md`
- Adding or changing editable settings, existing-record forms, save controls, input handling, or editor-replacing navigation (including Extension pages) -> `webui/autosave.md`
- Using or changing shared controls, including form fields, selection, feedback, tabs, keyboard behavior, snippets and callbacks, menus, dialogs, tables, lists, MediaLightbox, lazy loading, Model pickers and default choices -> `webui/shared-controls.md`
- Extension contribution surfaces, shared UI preferences and browser-layout migration, page host/client, frame bridge, page routes and layers, invalidations, services, Settings search, Run streams and page styles -> `webui/extension-pages.md`
- Live voice control, call media/owner socket, UI requests from a Live call, or spoken Run updates -> `model_tasks/live.md`
- The Terminals view: xterm rendering, Terminal sockets, geometry, dictation -> `tools/terminal.md`
- Sidebar rows/groups, configuration pages, shared appearance, first paint, contrast or redesign -> relevant sections of `webui/design.md` (current state plus explicit user requirements)
- Finding the owning file/component/controller/style/test -> `webui/source-map.md`
- App startup, the access gate and browser pairing, navigation, Desktop context menu and clipboard, time zone, connection/reconnect, global events, recovery incidents, invalidation, transport contracts -> `webui/app-shell.md`
- Chat selection/Sessions/history/streaming/Queue/timeline/composer/attachments/speech or HTML and file previews -> `webui/chat.md`
- Quick Chat popup, per-window drafts and native screenshots -> `desktop/quick-chat.md`
- Settings, Providers and Model pickers, Extensions, the New Tools dialog, Skills view, Agents, onboarding, appearance, channels, Desktop Voice, Access & devices, named credentials, credential texts, Agent Secrets -> `webui/settings.md`
- Debug settings, turning capture on or off, trace and speech inspection, Model Probe or export -> `debug/webui-inspection.md`
- Logs tab, selection, filtering, paging or reconnect -> `logs/webui-tab.md`
- Projects management view/discovery/scans/Team rows/overrides -> `webui/projects.md`
- The Settings Archive page (retention, archived items, entry sub-pages) or the delete dialogs' permanent option -> `webui/archive.md`
- Changing the production build: the minifier or `codeSplitting` groups in `webui/vite.config.js` -> `webui/build.md`
- External history reads, imports and continuation -> `external-history.md`
