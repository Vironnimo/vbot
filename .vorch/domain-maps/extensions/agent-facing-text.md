# Extensions Agent-facing text

Why each sentence of the Agent-facing authoring text the Extensions domain owns exists: the `vbot-docs` references `extensions.md`, `extension-pages.md` and `extension-platform.md`. Rules for this file: `.vorch/workflows/domain-map-workflow.md` -> Agent-facing text.

Rows cover the listed additions to the `vbot-docs` authoring references and Extension-owned usage guides; older wording has no recorded reasons yet. Software Factory runtime/usage text has its sentence reasons in `extensions/factory-agent-facing-text.md`.

| Text | Reason |
|---|---|
| API version entry `24 notifications and page badges...` | Authors must declare the version that owns each newly used capability so older hosts refuse before partially loading it. |
| API version entry `27 required owner Tool and Model-request admission...` | Owners using either admission callback or canonical consumption reads declare the version that provides those boundaries. |
| `register_session_runtime declares before_request...` | Lists the optional admission callbacks alongside the existing delivery callbacks so authors choose the correct boundary. |
| `before_model_request(context) runs before each physical Chat Model request...` | A logical-request check occurs before Compaction charges and misses physical retries; owners enforcing settled consumption need the actual admission boundary. |
| `Owned descendants also call it before preparing their request...` | Descendants have no private delivery callback to admit Runs; idempotent admission before their Compaction prevents spending beyond an already exhausted cap. |
| `Return None to admit or raise to stop the request.` | Prevents returning a delivery or refusal string that this no-delivery callback cannot interpret. |
| `This callback does not deliver Notes; use before_request for receipt-backed input.` | Keeps Agent input on the durable delivery and acknowledgment path instead of silently discarding it during admission. |
| `Use await host.notify(...) to request user attention on a declared page; key replaces...` | Gives the supported transient attention channel and keyed replacement rather than a duplicate inbox or an unbounded pile of toasts. |
| `Titles hold up to 200 characters...` | Authors can bound title/body/route/key at the source and send a valid internal page route instead of guessing an external URL. |
| `host.set_page_badge(page_id, count) sets a transient non-negative navigation count...` | The badge is derived presentation; the Extension's database remains its durable inbox. |
| `Both capabilities belong to the current registration...` | A retained callback cannot send attention from an undeclared page or retired owner. |
| `api.on_config_change(handler) calls a sync or async handler(previous, current)...` | Authors can respond to saved live settings without unnecessary reloads. |
| `Use it to re-evaluate idle background admission...` | A cached startup value would leave queued work stalled after a capacity change; live reads preserve current policy. |
| `For a Tool that distinguishes user-authorized work...host.input_authority...` | Old or ancestral human messages do not authorize this Run's autonomous proposal. The current ingress classification must come from the host, not the Model. |
| `await host.pending_approvals(group_id, run_ids) reports...openSession(address)...` | Reuses the owner-scoped normal approval flow without exposing other owners' Runs or inventing a second approval form. |
| `For TemporaryAgentConfig with repository_profile, model="" inherits...` | A Team profile resolves its own defaults; explicit overrides must be applied after that resolution instead of being silently lost. |
| `host.inspect_prompt returns those effective values...` | A setup's same-Model warning needs actual profile resolution, not guessed global defaults. |
| `Raise ExtensionOperationError(code, message)...` | Real RPC otherwise erases domain codes to invalid_request, so a page cannot recover from a deleted Card or stale revision even when its fake bridge tests pass. |
| `A bundled page keeps its English UI text in its own catalog: ...` | The WebUI English catalog is the only source of page text and `t()` takes no English fallback (`webui.md`). Without the paragraph, an Agent authoring a bundled page hard-codes English text or calls `t()` for keys no catalog holds, which render as raw keys; a key that collides with the WebUI catalog makes `registerCatalog` throw before the page mounts. Preventive; no Session evidence yet (2026-09). |
| `The context's route is the page's place in the app's Back/Forward history: ...` | Pages became places in the app-wide Back/Forward history (2026-09-29, `webui/app-shell.md` -> Navigation): `pushRoute` adds a step, `replaceRoute` corrects the current one, and the route arrives through context. Awaiting navigation returns with the accepted route, so a participant selected after navigation is not lost to an older page context. Without it, an Agent authoring a page replaces the route on every selection, so Back skips the page's steps, or applies its own selection instead of the route it receives, so Back does nothing visible. Preventive; no Session evidence yet. |
| `A Svelte page calls provideNavigation(...) ...` | Back and Forward close the topmost dialog or menu app-wide before navigating (2026-09-29). A page that does not provide the client's layer registry leaves its dialogs open while Back moves the page's place underneath them. Preventive; no Session evidence yet. |
| `An invalidation callback receives {reason, change}: ...` | Scoped page invalidation (2026-09-28): `publish_change` forwards `{resource, ids, revision}` only to the owning Extension's open page, and `null` marks a full refresh (descriptor reload, reconnect, Run-stream recovery). Without the sentence, an Agent authoring a page reloads every read model on each change; the Swarm page did exactly that under a 23-Agent load (~3.5 operations/s plus a descriptor reload per change). |
| `To let the user enter a path on the vBot server, ... render the shared PathField ...` | Server paths are entered only through the shared `PathField`, never a browser file dialog, because the server may run on another computer (`webui.md` -> Ownership); pages can list the server's folders since API v12 (2026-10, `client.listDirectory`). Without the paragraph, an Agent authoring a page offers a browser file input, which reads the viewer's computer and yields no server path, or a plain text field without completion; `projectShortcuts` would call the app API, which the sandboxed page cannot reach. The trailing-separator sentence comes from the Swarm page: a completed `C:/work/` differed from the profile's `C:/work` and counted as a changed Run directory. The field drops the separator when focus leaves it (2026-10), but a value submitted while the field has focus still carries it. Preventive; no Session evidence yet. |

## API 30 authoring

The following rows cover the API 30 additions and revised sentences in the three authoring references; sentence beginnings identify wording in the source instead of maintaining a second copy.

| Text | Reason |
|---|---|
| `An Extension declares capabilities in a manifest or a Python register(api) function...` | The old Python-only definition caused authors to create unnecessary server code for declarative UI. |
| `Python Extensions run with the full rights of vBot itself...` | Keeps the trust statement scoped to executable server code after adding isolated UI-only packages. |
| `This covers creating and changing a server Extension.` and the following links | Routes UI, service and native work to a focused reference instead of requiring the entire legacy Tool guide. |
| Manifest-only layout row | Makes the required filename and lack of Python entry concrete. |
| `Server Extension code changes apply through reload...` | Replaces the false blanket no-restart claim with separate server and local native lifecycle boundaries. |
| `A Python server entry exposes one register(api)...` | Preserves the declaration timeout without imposing a Python entry on UI-only Extensions. |
| Updated page signature and new contribution, Provider and Channel registration table rows | Authors can use the public declaration functions without guessing keyword arguments or importing registries. |
| `A Python package or directory Extension can add an extension.json...` | Distinguishes an optional manifest for Python from the manifest that makes a UI-only directory discoverable. |
| `currently 31` and the API 30/31 version entries | New callers declare a compatible host before trying unavailable platform APIs. |
| `Read this reference for page lifecycle or Extension-owned Sessions.` and its two starting references | A UI-only author needs the small page setup guide; an owned-Session author needs the server host contract. |
| `the public page client is @vbot/extension-sdk/client` | Gives the installed public import instead of an internal repository filename. |
| `Installed Extensions ship prebuilt assets...` and `Bundled source Extensions also build...` | Gives independent author builds and repository builds their respective paths without requiring Node on the running server. |
| `The child imports createExtensionPageClient...`, updated `provideNavigation`, `PathField` and `registerCatalog` imports | External authors cannot resolve the repository's `$lib` alias; the public package preserves the same implementations. |
| `Leave projectShortcuts unset, because that shortcut loader uses the app transport directly.` | Retains the needed shared-control restriction without claiming that a page can never read Projects through declared services. |
| `A page keeps its English UI text...` | The own-catalog contract applies to externally built pages as well as bundled ones. |
| `Read this reference to add UI controls or pages...` and the following cross-reference sentence | Defines the new reference's trigger and sends unrelated Tool and Session work to its existing owner. |
| `Use a manifest-only Extension for static status text...` | A small visual customization no longer needs a Python lifecycle. |
| `Add a Python server entry when...` | Identifies behavior that still requires server execution. |
| `Add a separate local Desktop entry only...` | Prevents server installation from being mistaken for native local execution. |
| `Run vbot home on the server's computer...` | Authors need actual install paths and must not write to the CLI computer when targeting a remote server. |
| `Give it a unique directory name...` | Identity controls settings and ownership; a display label cannot disambiguate duplicate folders. |
| `After changing server declarations or assets...` | Establishes reload and diagnostics as the first observable acceptance check. |
| `Declare api_version: 31...` and the feature list | Gives the compatibility gate and exact supported feature names. |
| `The host rejects unknown required features...` | Explains why feature declarations prevent partial initialization on an incompatible server. |
| `Python server code is trusted...` | A sandboxed view does not make an accompanying Python module sandboxed. |
| `For a composer button...` and the manifest example | Provides a minimal complete UI customization without a server entry, bundler or custom action handler. |
| `Python declares the same contribution...` | Shows the shared declaration path and prevents duplicate local registration. |
| `Local ids start with a lowercase letter...` | Prevents registration failures from invalid identifiers. |
| `The public id is extension:<directory-name>:<local-id>.` | Authors need the stable namespaced id when declaring replacement targets. |
| Surface table | Lists supported placement names once so authors do not guess DOM locations or unsupported extension points. |
| `Every contribution supplies surface, kind and title...` | States the minimal schema and three render modes. |
| `Use text for display text...` | Gives default order and exact-match visibility semantics without encouraging arbitrary expressions. |
| `Context fields depend on the surface...` | Enumerates accepted bindings while preserving absence as meaningful instead of promising fabricated state. |
| `A text value or a direct parameter value can bind...` | Demonstrates bounded data binding and its missing-value refusal. |
| `An action names either an owner operation...` | Separates owner behavior from existing UI commands using the actual descriptor shapes. |
| `Composer surfaces provide...` | Gives commands and parameters needed by the minimal manifest example and its common variations. |
| `An embedded page receives the available command names...` | Authors discover scoped commands from live context instead of assuming every surface has composer authority. |
| `For dynamic controls, declare source...` and the example response | Connects an owner read operation to the exact native item shape the renderer accepts. |
| `List any additional operation named by returned items...` | Dynamic actions need an explicit allowlist; declaring the source alone does not authorize all owner operations. |
| `Publish changes with host.publish_change...` | Keeps controls current through invalidation, with the correct resource, ids and revision arguments. |
| `Results display at most 100 items...` | Authors design a page rather than relying on silently omitted overflow controls. |
| `Use kind: view and page: panel...` | Shows reuse of the page boundary and how embedded-only views avoid unwanted sidebar entries. |
| `The page receives client.context.ui.surface...` | Locates the context projection and specifies reacting to updates instead of caching initial selection. |
| `Use native status or action contributions...` | Keeps trivial controls on shared product rendering while retaining custom layout freedom. |
| `An icon is one of...` | Describes accepted names or geometry and prevents markup/URL values the parser refuses. |
| `Users hide, order and select replacements...` | Shows where customization is controlled after an author has shipped a contribution. |
| `Set replaces to the exact public id...` | Prevents an author from assuming installation silently replaces core controls; records fallback behavior. |
| `Declare pages in the manifest or Python...` and both examples | Shows the shared page declaration, required service names and portable asset entry. |
| `navigation defaults to true...` | Authors know when they need explicit embedding and service declarations. |
| `Assets stay under the page's build root...` | Prevents absolute repository paths and references outside served assets. |
| `The installed SDK artifact is...` | Locates the packaged WebUI SDK by its shipped version so authors can use ModelPicker outside a checkout. |
| `Extract the artifact into a temporary directory...` and the npm recipe | Copying the template before installing that version preserves the recorded dependencies. |
| `Replace <vbot_root> with the path...` | Placeholders and paths with spaces must become valid shell arguments. |
| `Keep package-lock.json and use npm ci...` | Makes repeat builds deterministic and distinguishes build artifacts from runtime requirements. |
| `The SDK's packaged README.md and package.json...` | Routes detailed component contracts to the actual public package instead of duplicating them in the Skill. |
| `Import createExtensionPageClient...` | Gives the supported bridge, styles and shared-control entry points. |
| `Create one client per page lifetime...` | Avoids duplicate message listeners and retained pending requests. |
| `Apply the host's theme, locale, timezone and route...` | Maintains product presentation through the public theme-to-CSS mapping and directs lifecycle details to one canonical reference. |
| `For a Model picker, declare...` | Gives authors the shared picker, its data source and its required Service instead of rebuilding a partial list from the Extension host catalog. |
| `Add connection.list when...` | Connection choices need a second Service that automatic routing can omit. |
| `Use the startup host's host.services...` | Names the integration boundary instead of encouraging direct Runtime or RPC access. |
| `host.services.describe() returns...` | Supplies the discovery result shape needed to choose current capabilities. |
| `Choose a returned name and its parameter schema...` | Preserves query/mutation separation and schema-based arguments. |
| `A standalone Runtime can have no application service catalog...` | Avoids assuming server application handlers exist in every embedding. |
| `For pages, declare the needed service names...` | Connects manifest service grants to the matching bridge methods. |
| `An undeclared service is refused...` | Makes grants page-specific rather than implicitly Extension-wide. |
| `These services are trusted operator integrations...` | Prevents a Tool author from interpreting operator services as a way around ToolContext policy. |
| `Subscribe with subscription = host.services.subscribe...` | Gives the actual synchronous registration and returned disposer. |
| `The callback receives an invalidation...` | A coalesced signal requires rereading current state and cannot reconstruct a durable event log. |
| `Call subscription.close() or subscription()...` | Releases unneeded listeners and explains registration retirement. |
| `Keep callbacks short...` | Observer deadlines and lifecycle cleanup require ongoing work to be separately owned. |
| `Register a Provider during register(api)...` and example | Reuses the shipped Provider schema and demonstrates a complete no-auth local endpoint definition. |
| `The optional adapter_type is a concrete...` | Distinguishes selecting an existing protocol adapter from supplying a new implementation. |
| `Provider ids are shared...` | Prevents accidental override assumptions and directs authors to collision diagnostics. |
| `Registration and Model discovery belong to the current Runtime...` | Avoids global monkeypatches that leak registrations across independent instances. |
| `Register a Channel platform with...` | Gives the public registration signature and optional schema. |
| `The synchronous factory(config, context) returns...` | States the factory contract and supported imports. |
| `config.settings contains...` | Identifies where validated platform config and shared services enter the adapter. |
| `Give the settings schema an object root...` | Matches validation and keeps credentials out of the persisted generic settings object. |
| `Construct the adapter without I/O...` | Keeps effects in the supported start lifecycle and preserves common inbound authorization and Session routing. |
| `Platform ids share one catalog...` | Authors cannot silently replace an existing platform by choosing its id. |
| `Factories start after Extension startup...` | Resource setup precedes adapter construction and saved configuration survives retirement. |
| `Configure the resulting platform...` | Sends setup to the catalog-driven CLI workflow instead of a fixed built-in enum. |
| `Install native code on the computer where Desktop runs...` | Distinguishes the local native extension root from server data and provides platform-specific locations. |
| `Add desktop: ... to extension.json...` | States the independently versioned native entry declaration. |
| `Use Reload local Extensions...` | Gives the local reload action and distinguishes it from server reload. |
| `Import DesktopExtensionAPI...` | Gives the supported native SDK imports. |
| `The synchronous register(api) calls...` | Provides the exact declaration interface without eager effects. |
| `Registration only declares the factory...` | Keeps handler creation behind the local grant boundary. |
| `Grants start disabled...` | Prevents author workflows from assuming automatic native access or remote installation. |
| `The handler implements async execute...` | Defines required execution/lifecycle methods and the event sink shape. |
| `Optional async ready()...` | Gives the actual readiness hook name and safe-read declaration. |
| `Release connections and tasks...` | Native state must survive disconnection and terminate on revocation/shutdown; loading alone is insufficient. |
| `Local Desktop settings extensions.disabled...` | Gives the local no-import control, distinct from server enablement. |
| `The local extension folder takes precedence...` | Explains identity shadowing even for failed or disabled local copies so restoration does not require guessing. |

## Extension usage documentation

| Text | Reason |
|---|---|
| Authoring reference routes installed Extension usage and CLI guides to `extension-index.md`. | Keeps authoring separate from using an installed Extension and removes the hard-coded bundled-Extension list. |
| API version `29 usage documentation` and `Declare one or more usage guides in your extension.json...` | Authors opt into the public metadata contract and make guides discoverable through the existing Skill instead of defining another Skill. |
| `Each entry requires a non-empty title and description...` | Gives authors the complete metadata shape and the encoding and root against which paths resolve. |
| `Use / separators and unique .md paths without .., symbolic links or reserved path names.` | Prevents a guide that cannot be safely published as a portable package resource. |
| `The description tells an Agent which task needs that guide; write the guide with the Extension and declare every guide you link to.` | The index must let an Agent choose a useful guide; undeclared files are not copied and would leave broken links. |
| `Links between declared guides keep their relative paths.` | Authors can split instructions across declared documents without referring to internal generated paths. |
| `vBot includes these guides in vbot-docs under...` | Names the public resource location when an author needs to link to it from other app documentation. |
| `The index records the Extension's load status...` | Prevents interpreting readable setup help as evidence that its commands are currently runnable; disabled and failed code still needs setup guidance. |
| `Editing a guide or its declaration takes effect after vbot extensions reload.` | Gives authors the refresh action instead of expecting running Agents to see changed package content immediately. |
| `Explain setup, task workflows and complete CLI examples...` | Places workflows in the guide and current argument schemas in operation help, reducing duplicated command contracts. |
| `These are reference files of vbot-docs, not separately discoverable Skills.` | User correction 2026-11-14: Extension CLI documentation is distinct from Extension-provided Skills. |
| Computer Use: `The computer_use Extension lets an Agent operate the selected Computer's Windows desktop...` / `The Computer can be the vBot server or a connected Desktop app...` | Corrects the moved guide's server-only description to the existing selected-Computer contract; a headless server can use a shared Windows Desktop. |
| Computer Use: `Inspect the configuration with vbot extensions show computer_use...` | Provides the actual CLI settings route, retaining the user's choice of whether per-app approval is enabled. |
| Computer Use: `These CLI commands configure desktop access; desktop actions themselves use the Computer Use Tools.` | Prevents inventing desktop-action CLI operations when configuring the Extension. |
| Computer Use: `Read the active controls, then use the intended Computer's control_id...` and full status/stop examples. | Makes the control workflow executable with the exact id from current state. |
| Computer Use: `When the result includes controls, select the entry...` | The top-level summary may describe another Computer; each desktop has its own stop target. |
| Computer Use: `An entry with active: false has no active control to stop.` | Prevents inventing an id when no active control is reported. |
| Computer Use: `Read the returned active and stopping state...` | Stopping input does not imply an in-flight action has already finished. |
| Computer Use: `respond relays the user's answer to a pending access request shown by vBot...` and help/stdin examples. | Names the actual response operation without inventing a CLI request-list operation. |
| Computer Use: `Pipe a JSON object into the second command...` | Gives the nested response shape and allowed decisions that generic object help cannot explain. |
| Computer Use: `An Agent does not approve its own access request.` | Distinguishes transporting the user's decision from granting oneself access. |
| Computer Use: `A request that no longer exists cannot be answered...` | Directs an expired-response error back to current state rather than retries of a stale request. |
| Home Assistant: `The homeassistant Extension connects vBot to Home Assistant...` / `Configure it through the CLI or Settings...` | Gives an Agent the purpose and supported setup surfaces before it attempts entity work. |
| Home Assistant: `Inspect its connection settings` and `vbot extensions show homeassistant`. | Exposes the live declared fields without copying the complete schema into the guide. |
| Home Assistant: `Set url to the Home Assistant instance's base URL...` | Distinguishes the server root from an API endpoint and identifies the existing default. |
| Home Assistant: `Save its long-lived access token through ... --stdin or the Extension settings form.` | Names the secret-safe configuration path instead of putting a token in arguments or plain config. |
| Home Assistant: `The token stays in the Secret Store...a saved token alone does not verify connectivity.` | Names live readiness without misreporting credential storage as a successful connection test. |
| Home Assistant: `The CLI configures the connection; entity and service work uses the Agent Tools...` / `An Agent also needs access to those Tools.` | Prevents inventing management operations or assuming that setup bypasses Tool policy. |
| Home Assistant: `Use an entity or service id returned by the discovery Tools...` | Prevents guessing targets or repeating a service mutation after an unknown outcome. |
| Home Assistant: `For Desktop wakeword commands, save a phrase...` | Locates the editor and identifies its fixed arguments for a user configuring spoken commands. |
| Home Assistant: `Include the intended action and target...` | The Decision Model sees phrases and aliases, so targets described only in the Tool arguments cannot disambiguate similar commands. |
| Home Assistant: `Exact phrases work without a Decision Model.` | Lets the user configure literal commands on an installation without a Decision binding. |
| Home Assistant: `Home Assistant's settings independently control...` | Explains both initial settings without suggesting an Agent Run or applying them to ordinary Chat messages. |
| Shell Review: `The shell_review Extension reviews prepared shell commands...` / `It uses the normal permission approval UI...` | States the feature and its relation to existing Permission Rules without promising a second permission system. |
| Shell Review: `Inspect the selected Model and the Extension settings` and CLI examples. | Gives the read paths for the two independent prerequisites. |
| Shell Review: `The enabled setting activates review...` | The Extension can be loaded while execution review is off; avoids treating load status as activation. |
| Shell Review: `policy supplies...allow_threshold...timeout_seconds...` | Identifies the settings an Agent configuring review needs without guessing their purpose. |
| Shell Review: `These settings apply live; the probability is a Model estimate...` | Avoids unnecessary reloads and prevents treating a threshold as measured accuracy. |
| Shell Review: `The review operation previews a judgment...` / `It neither executes the command nor grants approval.` | Makes the diagnostic operation usable without promising it changes execution authority. |
| Shell Review: `Pass the request with --stdin as a JSON object containing...` | Gives the complete required request shape; operation help owns optional fields. |
| Shell Review: `Preserve what the user actually authorized...` | Prevents rewriting a preview's authority to force the desired answer. |
| Shell Review: `For example, this PowerShell pipeline previews a directory listing on Windows...` and JSON stdin example. | Shows a complete command without putting nested JSON through shell argument parsing. |
| Shell Review: `Replace the example's directory, command and user request...` | The preview evaluates the supplied evidence; the example's authorization is not the actual user's authorization. |
| Shell Review: `The preview uses the configured Decision Model...` | Explains the preview's Model usage despite the automatic-review switch being off. |
| Shell Review: `Read decision and reason_code...` | Uses the real result fields to distinguish a successful favorable judgment from a request for confirmation. |
| Shell Review: `Other ask reasons, such as missing_authority...` | A review failure is not the same as a Model deciding that the command needs confirmation. |
| Shell Review: `A successful Model judgment also reports...` | Fallback results have no probability or Model fields; callers must not assume them. |
| MCP guide description, `When the user wants an integration ...` / `Inspect an existing connection ...` | Route installation tasks to the existing guide and avoid creating a second connection for an available server. |
| `If the user named a specific server ...` / `Otherwise, search ...` and the CLI example | Preserve a requested implementation. Give the exact discovery command when the user names only the app. |
| `The search sends the query ...` / `Keep private details ...` / `To browse the bundled services offline ...` | Distinguish public lookups from the local catalog so private task details stay local. |
| `connections` / `catalog` / `registry.servers` / `For more ...` / `A registry.error ...` | Tell the Agent which entries can be added in one step and how to continue after a page or an outage. |
| `Also check the app maker` / `A registry listing ...` | Registry coverage is incomplete. A project claiming an app's name can be independently maintained. |
| `Compare the actual Tools ...` / `Check the publisher ...` / `Treat listings ...` | Compare task fit, compatibility and side effects using primary sources before following any setup instructions. |
| `For a comparison request ...` / `For an installation ...` / `If the user asked you to make something ...` | Match the requested scope through verification and the original app task. |
| MCP: `Repeat the same target options...before extensions...` | Flags following an operation belong to its dynamic schema; leading target flags keep follow-up calls on the same server. |
| MCP: `Each enabled connection ...` / `Use load_tools ...` / `Follow the returned offset ...` / `Pass the returned Tool name ...` | Explains how to browse an app and invoke an action even with ordinary On-demand loading off. |
| MCP: `Search for resources ...` / `For a resource ...` / `Prompt messages ...` / `The app name ...` | Maps protocol content to the common search interface, attributes external data and distinguishes access from execution. |
| MCP: `In the WebUI, open ...` / `Read a resource ...` / `A connectivity test ...` | Identify the category and acting Agent and separate application reads from connection checks. |
| MCP: `Inside a Session ...` / `Only that Session ...` / `For a running call ...` / `Stopping cannot undo ...` | Name the shared result reader, ownership boundary and effect of a stop. |
| MCP: `Read a resource with ...` / `Setting the last missing credential ...` | Give CLI operations and state when an enabled connection starts again. |
| MCP: `To check an existing connection, take its id from list...` and full commands. | Gives an executable discovery/check workflow with ids taken from actual results. |
| MCP: `Replace <job-id> with the job_id returned by test...` | Starting the asynchronous check does not establish its outcome. |
| MCP: `A completed connectivity check verifies catalog access and health...` | Prevents reporting an application task as verified from a protocol health check alone. |
| MCP: `inspect reads the cached catalog without connecting...` | Explains offline catalog inspection. |
| MCP: `By default, --query ...` / `Omit for a Tool page ...` | Prevents treating a preview of the other categories as a complete search result. |
| MCP: `To search one category ...` / `Choose kind to search ...` / `Search names, descriptions and URIs.` | Names the category selector and searchable fields, including Resource URIs. |
| MCP: `For the next page ...` | Keeps the query and category stable while advancing by the supplied offset. |

Factory, MCP and Swarm usage guides originated in the central `vbot-docs` references and now include owner-specific CLI workflows. KeePassXC and 1Password retain their previous setup guidance in separate owner files, with each shared introduction naming just its owner. Existing Computer Use Tool instructions and its separate workflow Skill are unchanged apart from the usage guide's setup and CLI management guidance above.

## Swarm CLI recipes

Sentence reasons for the CLI sections added to `resources/extensions/swarm/docs/usage.md` (2026-11-14). The operation catalog, parser and schema probe cover the command shapes; no operation handler or Model ran.

| Text | Reason |
|---|---|
| `Every abbreviated command below starts with vbot extensions run swarm.` | Gives every compact inline recipe its complete executable prefix. |
| `Use named --profile-id, --swarm-id and --page-id flags: these ids are not positional arguments.` | Generic positional parsing fills id, request_id or job_id, not these resource fields; a bare resource id can become a receipt instead. |
| `Replace placeholders with ids from the corresponding read results...` | Prevents invented identities and keeps the complete current schema discoverable without copying it into prose. |
| `profiles.list returns profile summaries; read a selected profile in full...` | A replacement must start from the full profile rather than a list summary. |
| `To create one, prepare a JSON argument object...` and the JSON example. | Supplies the profile wrapper, minimum usable structure and explicit null creation revision; those cannot be inferred from command names. |
| `Replace the name, Model id and server directory...` | The illustrative Model and directory are placeholders, not installed choices. |
| `The empty allowed list grants no ordinary Tools...` | Prevents silently creating a profile without the Tools its requested work needs. |
| `To use a Project, replace working_directory...` | A Project id supplies Project Context; merely copying its filesystem path does not. |
| `Write the argument object to a UTF-8 file...` and the PowerShell/Bash stdin examples. | Sends complete JSON without shell-quoting loss and locates the input on the CLI's computer. |
| `For an edit, put the complete profile from profiles.get in profile...` | Protects unrelated settings and uses the returned revision to reject competing edits. |
| `A successful save returns the normalized profile with its id and revision.` | The Agent can take the definitive identity and revision from the result instead of inventing them or rereading. |
| `profiles.preview --stdin takes...` | Names the preview wrapper and participant-row selection while making clear that no Run starts. |
| `profiles.delete --profile-id...removes a saved profile; retained Swarms keep their snapshots.` | Distinguishes deletion of a reusable definition from removal of its retained executions. |
| `For each new mutation that takes request_id, generate a fresh UUID...` | Receipt ids distinguish intentional new mutations from exact retries; reusing an id with changed content conflicts and changing it on retry repeats effects. |
| `Start with the chosen profile's id and revision and the user's goal:` and the start/read examples. | Gives a complete start call, including its required receipt, with the reads that expose execution state and usage. |
| `Take swarm-id from the start result or swarms.list.` | The started Swarm identity differs from the reusable profile identity. |
| `swarms.get returns its participants and saved profile snapshot...` | States the read's content and the bounded read option when the snapshot is unnecessary. |
| `swarms.events --swarm-id...reads lifecycle events.` | Makes event diagnosis reachable without direct database access. |
| `Lists and event pages return has_more and a cursor...` | Without continuation, the Agent can incorrectly report that an omitted profile or Swarm does not exist. |
| `Stop with swarms.stop...and resume with swarms.resume...` | Both lifecycle actions require swarm_id and a request_id even though they change no text. |
| `Resume can name --participant-id...; omission resumes inactive participants.` | Names the identity source and separates one-participant recovery from the whole inactive group. |
| `The same participant filter works with swarms.usage.` | Allows a focused usage query instead of reading or attributing the whole group's consumption. |
| `swarms.delete --swarm-id...permanently removes a stopped Swarm.` | Stop retains the conversation; deletion is a distinct operation with a stopped-state requirement. |
| `To change delivery for retained work, swarms.settings --stdin takes...` | Supplies the live-settings wrapper rather than directing an Agent to edit a profile that only affects future work. |
| `Read the current delivery and settings_revision with swarms.get...` | The live settings revision differs from the profile revision; preserving untouched routes avoids unrequested replacement. |
| `A profile edit affects future Swarms, not this snapshot.` | Makes the retained execution boundary explicit at the live-settings recipe. |
| `Read discussions and the requested discussion's posts:` and Board read examples. | Gives the two actual operations instead of making an Agent guess a discussion's identity. |
| `Take discussion-id from board.list; omitting it reads the main discussion.` | Explains both explicit targeting and the useful default without guessing a main-discussion id. |
| `--message-id...reads one exact post.` | A post id is not a discussion id or numeric paging position. |
| `A returned cursor continues with older posts; --after...reads newer ones...` | The two paging directions have different continuation values; confusing them skips or rereads posts. |
| `Post the user's message with board.post...; --reply-to...answers a particular post.` | Provides all required write inputs and distinguishes a new post from an answer. |
| `For multiline text or a recipients array, use the same JSON stdin method...` | Preserves multiline content and typed recipient arrays without shell escaping. |
| `These are operator posts: a fresh post can resume a stopped or failed Swarm...` | Posting can start work; it cannot serve as a harmless status probe. |
| `Find and read Wiki pages:` and Wiki examples. | Exposes Wiki operations through the management surface rather than the participants' private Tools. |
| `Take page-id and its current revision from Wiki results.` | Both are scoped recorded values needed for later reads and changes. |
| `--query...searches pages with list, or text in one page with read.` | Defines the search scope so a no-match in one page is not taken as a whole-Wiki result. |
| `For create, send action, swarm_id, title, complete Markdown content and request_id...` | Supplies the full create wrapper including the receipt and preserves Markdown through stdin. |
| `update, delete and restore also take page_id and expected_revision...` | Distinguishes the current edit baseline from restore's historical revision and explains whole-content versus passage edits. |
| `On a conflict, inspect the changed page before reapplying the requested edit.` | A competing edit changes the basis for the mutation; blindly sending a new revision can erase that work. |
| `Wiki edits send no Board messages; post the returned page link when participants need to notice it.` | A saved knowledge page does not itself deliver a message or wake participants. |

## API 31 authoring and Python SDK

| Text | Reason |
|---|---|
| `Import server contracts from vbot_extension_sdk...` | Gives stable author imports for server, Provider, Channel and native implementations. |
| `These are the same host classes used by built-ins...` | Avoids duplicate adapter implementations and preserves API 30 import compatibility. |
| `For an external Python 3.14 authoring environment...` | Locates the installable wheel and states the actual supported interpreter without requiring an application checkout. |
| `The wheel supplies dependency-free type declarations...` | Prevents attempting to execute adapters without their host or installing the full application into an author environment. |
| `The package metadata contains its complete build and migration guide.` | Makes detailed packaging guidance discoverable in the distributed artifact. |
| `Declare API 31 when using services.exports...` | Ties capability adoption to load-time negotiation and keeps Desktop API 2 independent. |
| `API 30 manifests remain supported...` | Avoids unnecessary migration of working Extensions and rejects new calls on older hosts. |
| SDK imports in `extensions.md` and the three runnable Python templates | Makes the examples usable through the supported author namespace rather than internal modules. |
| `Use text for display text and order...when accepts...` | Introduces conditions through the actual supported grammar instead of arbitrary expressions. |
| `Operators are eq, ne...` | Makes missing-field and numeric comparison behavior predictable when surface context changes. |
| Added Message, Session-list and editor surface rows and context fields | Authors can select actual supported placements without DOM patching or guessing context names. |
| `Message actions provide message.copy...` | Limits the command to the selected Message and opens only the current Session row. |
| `Editor sections provide editor.focus...` | Names the supported field values and avoids inventing write or submit commands. |
| `Message data contains id...` | Makes text truncation and the bounded row projection explicit for embedded views. |
| `Editor data exposes bounded name/description values...` | Keeps author code from depending on raw editor state or credentials. |
| `A callback failure or timeout leaves the subscription active...` | Authors can monitor degraded subscriptions and receive safe diagnostics without silently losing updates. |
| `Observers run with their own Extension identity...` | Establishes the caller identity for follow-up service use without borrowing the triggering request. |
| `During register(api), declare resources...` | Provides complete declarations with valid closed schemas and local resource references. |
| `The handler receives validated parameters...` | Distinguishes JSON service values from transport objects and permits both callback styles. |
| `Consumers discover extension:...through describe()...` | Gives the owner-qualified identity and execution identity for cross-Extension calls. |
| `Publish an owned change with host.services.publish...` | Connects changes to schema-validated invalidations, without publishing another Extension's resources. |
| `Registration validates the complete declaration set...` | Prevents unnecessary ordering workarounds when resources are declared after services. |
| `Read each returned service's parameter schema...` | Keeps integration arguments aligned with live contracts and identifies safe field-level diagnostics. |
| `The catalog includes product-domain services...` | Directs authors to live discovery and explains intentional exclusions instead of implying every internal RPC is callable. |
| `Reload preserves sharing choices for the same local package...` | Makes explicit local reload useful while retaining deny-by-default for newly installed native code. |
| `Capability ids are extension:<percent-encoded-directory-name>:<local-name>...` | Prevents cross-Extension collisions and guessed ids, including escaped owner names. |
| `Users hide, order and select replacements...saved on the server...` | Gives the shared preference scope instead of implying each browser owns a separate layout. |
| `An existing browser-local layout can be explicitly imported...` | Preserves user choice during migration and avoids overwriting an already saved shared layout. |

## Terminal usage guide

| Text | Reason |
|---|---|
| Manifest `Terminal sharing` title and description | Makes the native-only Extension's usage guide discoverable in the composed Skill. |
| `The terminal Extension supplies native Terminal execution...` | Identifies where programs execute and which server receives the capability. |
| `Agents use the existing terminal Tool...` | Directs Agents and users to the established Tool and operator surface instead of inventing Extension operations. |
| `The user enables Terminal under Share this computer...` | Supplies the actual local opt-in and separate Session Computer selection needed to reach Desktop programs. |
| `Sharing starts disabled and belongs to the connected server.` | Prevents assuming discovery grants access or that consent transfers to another server. |
| `An Agent also needs access to the terminal Tool...` | Local sharing does not bypass Tool access or the current full-access requirement for remote Terminals. |
| `Other Tools, including file access and shell commands...` | Selecting a Desktop Computer does not move ordinary file or shell Tools to it. |
| `The Desktop can stay minimized while sharing.` | Gives the supported background lifetime without requiring a visible window. |
| `Quitting it or turning off Terminal sharing closes...` | Makes process shutdown and the local confirmation boundary explicit. |
| `A temporary network disconnect keeps programs alive...` | A reconnect is not evidence that a program ended; inspecting retained Terminals avoids duplicate launches. |
| `Live reload requires a server that supports native capability updates...` in the platform reference | An older connected server cannot accept live catalog updates; startup or offline reload remains the supported fallback. |

## SDK contract and resource invalidation

| Text | Reason |
|---|---|
| `The host supplies api.operations and command-handler contexts...` | Prevents constructing objects whose required private wiring the SDK intentionally does not expose; both typed constructors are unavailable to authors. |
| `Pages receive the canonical resource id...` | Gives browser consumers the actual invalidation key without promising Python-only scope data. |
| `For a contribution's source.resource...` | Lets authors match both owner-local and canonical resource events without inventing another registration id. |
| `A resource data change refreshes matching consumers...` | Distinguishes resource data updates from declaration reloads so authors retain unrelated page state. |
| `Use Reload local Extensions...changed code, assets, data files and native modules...` | Authors can apply any installed package change without restarting the Desktop or confusing server and local reload. |
| `Keep mutable state outside the installed Extension package...` | Avoids handler retirement on each reload after the Extension writes its own state; dependency and cache exclusions explain the fingerprint boundary. |
| `Package scanning accepts up to 10,000 entries...` | Makes deterministic package-size failures actionable instead of prompting repeated reloads of a partially read package. |

## API 32 actual identities

| Text | Reason |
|---|---|
| `Declare api_version: 32 to use host.identity_agents...` | Keeps actual identity calls from loading on a host that has only snapshot Profiles. |
| `From the startup host, identity = await...` | Supplies the observed proof fields and tells a membership author how to avoid rebinding to a replacement identity. |
| `Create a specialist with...` | Establishes durable request identity before a cross-owner creation so restart can reconcile the result. |
| `An exact retry returns the original identity...` | Makes replay and conflict consequences explicit. |
| `Configure an original specialist with...` | Prevents an author from silently reconfiguring a shared attached Agent. |
| `These are trusted server capabilities...` | Locates task/remit authorization in the Extension instead of implying the host knows Factory roles. |
| `Import TemporaryAgentConfig and TemporaryRunInput...` | Gives the supported authoring imports rather than private repository paths. |
| `To run the actual identity, set...` | Supplies the actual mode, required constructor values and live Model inheritance. |
| `Optional instructions, explicit Model/effort overrides...` | Places local configuration on the owned Session instead of editing the shared identity. |
| `The actual Agent retains its Workspace...` | Distinguishes actual identity context from snapshot Profile behavior and keeps private capabilities scoped. |
| `Tool selections intersect...` | Describes the enforced policy and the supported narrowing mechanism. |
| `The existing identity_profile remains...` | Prevents substituting the old workspace-less snapshot for the actual Agent. |
| `Use binding = await...` | Supplies the existing canonical create/open/start sequence with an actual identity. |
| `The selected Project becomes...` | Prevents constructing a Project-Agent address for a real Identity Agent. |
| `Give each independent task or topic...` | Keeps separate conversations out of one undifferentiated Session while retaining continuations. |
| `Keep each continuation's request id...` | Teaches receipt identity, closed-group participant changes and existing shutdown/recovery ownership. |
| Owned Sessions opening now names temporary or actual identity modes | Removes the former blanket claim that every owned Session has no Identity Workspace. |
| Python SDK wheel path now names version 32.0.0 | Points authors to the artifact actually shipped with API 32. |

| `The configuration's allowed_skills is a hard ceiling...` | Names the enforced owned scope, including delegated private/Project grants, so authors do not add a separate incomplete filter. |
| `API 32 supplies context.model...` | Owners must check the selected physical target after fallback and Connection resolution rather than trusting the binding's creation-time Model. |

## Embedded Sessions and specialist chats

| Text | Reason |
|---|---|
| `With API 37 (ui.session-chats)...` | Gives the package import, component props and layout requirement for placing a native Session inline. |
| `With API 38, pass references and onReference to SessionEmbed...` | Shows how an embedded Session opens the page's numbered or named records, including the fragment the page receives on click. |
| `Pass the group and participant ids...` | The page grant resolves an owned participant, even when the Agent is outside the roster. |
| `Choose conversation (default)...` | Authors can choose the requested level of work detail for each surface. |
| `Each view provides Open in Chat...` | The component supplies promotion to the same Session, so the page can omit its own button. |
| `From a user click, call client.openAppChat()` | Pages launch the common App Agent for a user-authored question about the current view. |
| `For both App and specialist chats, the host creates a new Session when the user sends the first message...` | Extension authors can open the composer without allocating a Session for an abandoned question. |
| `For a specialist, declare its role and Tools...` | Gives the server declaration including the role and the existing Tool to enable. |
| `Call client.openSpecialist...` | Launch must follow the user's interaction with the page. |
| `As the user moves, publish visible labels...` | Names the shape and clear operation that keep location descriptions current. |
| `The host attaches the current context...` | Explains the lifetime of labels and keeps private form data out of persisted Agent context. |
| API-version entries 32-37 and the SDK archive paths | Authors can target the minimum host feature and use the SDK files shipped with it. |
