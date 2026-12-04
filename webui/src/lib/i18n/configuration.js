export default Object.freeze({
  'extensions.pageUnavailable': 'This Extension page is unavailable.',
  'extensions.page.attentionCount': '{count} waiting for you',
  'extensions.page.open': 'Open',
  'extensions.page.returnToApp': 'Return to vBot',
  'extensions.page.invalidLink': 'This link cannot be opened.',
  'extensions.page.fileUnavailable': 'This local file is no longer available.',
  'extensions.page.requestFailed': 'The Extension request failed.',
  'extensions.page.hostUnavailable':
    'This Extension page is not connected to vBot.',
  'extensions.page.requestInvalid': 'The Extension request is invalid.',
  'extensions.page.requestTooLarge': 'The Extension request is too large.',
  'extensions.page.requestTimedOut':
    'The Extension request timed out. Refresh to try again.',
  'extensions.page.responseTooLarge':
    'The answer is too large for this Extension page.',
  'extensions.page.reloaded':
    'The Extension page was reloaded before the request finished.',
  'extensions.page.disposed':
    'The Extension page was closed before the request finished.',
  'extensions.inputWaiting': '{count} Extension requests need your response.',
  'extensions.inputWaitingOne': 'An Extension request needs your response.',
  'extensions.reviewInput': 'Review request',
  'extensions.inputTitle': 'Request from {name}',
  'extensions.signInHelp':
    'Open the sign-in page and sign in. vBot completes the sign-in when the browser returns to it. If the browser shows an error page instead, paste its complete address below.',
  'extensions.redirectUrl': 'Redirected address',
  'extensions.sendResponse': 'Send response',
  'extensions.declineInput': 'Decline',
  'extensions.declineHelp': 'Refuse the request.',
  'extensions.cancelInput': 'Cancel request',
  'extensions.cancelHelp': 'End the request without an answer.',
  'extensions.noChoice': 'No choice',
  'extensions.inputTimeZone': 'Time in {zone}.',
  'extensions.inputTimeOfDay': '{field}: time',
  'extensions.inputExpires':
    'Answer by {time} ({distance}); then the request ends unanswered.',
  'extensions.inputRequired': 'Enter a value.',
  'extensions.inputChoicesMin': 'Choose at least {count}.',
  'extensions.inputChoicesMax': 'Choose at most {count}.',
  'extensions.inputJson': 'Enter a valid JSON value.',
  'extensions.inputNumber': 'Enter a number.',
  'extensions.inputInteger': 'Enter a whole number.',
  'extensions.inputMinimum': 'Enter {minimum} or more.',
  'extensions.inputMaximum': 'Enter {maximum} or less.',
  'extensions.inputMinLength': 'Enter at least {count} characters.',
  'extensions.inputMaxLength': 'Enter at most {count} characters.',
  'extensions.inputEmail': 'Enter an email address.',
  'extensions.inputUri':
    'Enter a complete address, such as https://example.com.',
  'extensions.inputDate': 'Enter a valid date.',
  'extensions.inputDateTime': 'Enter a valid date and time.',
  'extensions.urlRequest':
    '{name} asks you to open a page in your browser. Check where the address leads before you open it.',
  'extensions.urlConsent':
    'Opening the page accepts the request. Decline refuses it.',
  'extensions.urlAddress': 'Full address',
  'extensions.urlOpensOn': 'Opens on',
  'extensions.urlInsecure':
    'This address does not use HTTPS: others on the network can read or change the page.',
  'extensions.urlInternational':
    'This address contains international characters (xn--), which can imitate the name of another site.',
  'extensions.urlCredentials':
    'This address has text before an @ sign, which can look like a site name. The page opens on the site named under Opens on.',
  'extensions.urlIpAddress':
    'This address names a numeric IP address instead of a site name.',
  'extensions.urlInvalid':
    'The requested address is not a web address and cannot be opened.',
  'extensions.openPage': 'Open page',
  'extensions.openSignIn': 'Open sign-in page',
  'extensions.openFailed':
    'The page could not be opened. Copy the address into your browser instead.',
  'settings.providers.opencode.sharedKey':
    'This Account key is shared by OpenCode Go and Zen. Replacing or removing it affects both. Each connection can be enabled separately.',
  'settings.providers.opencode.sharedKeyShort':
    'Shared by OpenCode Go and Zen.',
  'settings.providers.opencode.goHelp':
    'Uses your OpenCode Go subscription. OpenCode may charge Zen credits if you enabled Use balance in your OpenCode account.',
  'settings.providers.opencode.zenHelp':
    'Paid Models use Zen credits. Free Models are restricted to the OpenCode app and cannot be used in vBot, even with another key.',
  'settings.providers.opencode.removeKey': 'Remove shared key',
  'settings.pages.general': 'General',
  'settings.pages.generalDescription':
    'Display, Session titles, notifications, time zone, and setup.',
  'settings.pages.providersDescription':
    'Connect the services and local runtimes that supply your Models.',
  'settings.pages.voiceDescription':
    'Speaking, listening, live conversations, and voice activation.',
  'settings.pages.memory': 'Memory',
  'settings.pages.memoryDescription':
    'How Agents learn from conversations, tidy up their Skills, and find past conversations.',
  'settings.pages.tools': 'Tools',
  'settings.pages.toolsDescription':
    'How Agents search and read the web, create media, and delegate work.',
  'settings.pages.integrations': 'Integrations',
  'settings.pages.integrationsDescription':
    'Messaging Channels, Extensions, and MCP connections.',
  'settings.pages.archiveDescription':
    'Restore deleted Agents, Projects and Sessions or delete them for good, and choose how long vBot keeps them.',
  'settings.pages.system': 'System',
  'settings.pages.systemDescription':
    'Server information, access, and connections.',
  'settings.archive.title': 'Archive',
  'settings.archive.retentionTitle': 'Automatic deletion',
  'settings.archive.automatic': 'Delete archived items automatically',
  'settings.archive.automaticDescription':
    'Deleted Agents, Projects and Sessions wait in the Archive, where you can restore them. When this is off, they stay until you delete them there. Files from older vBot versions, items that may hold folders of your own and items vBot found without a record of when they were archived are never deleted automatically.',
  'settings.archive.days': 'Days in the Archive',
  'settings.archive.invalidDays': 'Enter a whole number from 1 to 3650 days.',
  'settings.archive.daysDescription':
    '1 to 3650 days, counted from when an item was archived. A lower value deletes older items at the next hourly check.',
  'settings.sections.wakeword': 'Wakeword',
  'settings.sections.transcriptionAudio': 'Transcription audio',
  'settings.sections.speechModels': 'Speech models',
  'settings.sections.liveVoice': 'Live voice',
  'settings.sections.liveVoiceShortcut': 'Live voice shortcut',
  'settings.sections.microphone': 'Microphone',
  'settings.sections.desktopDictation': 'Desktop dictation',
  'settings.shortcut.combination': 'Key combination',
  'settings.shortcut.combinationHelp':
    'Combine a letter, digit, function key, or Space with Ctrl, Alt, Shift, or Win. F13 to F24 also work alone.\n\nClick the combination, then press the new keys. Escape cancels.',
  'settings.shortcut.combinationHelpAria': 'About the key combination',
  'settings.shortcut.captureHint':
    'Press the new key combination. Escape cancels.',
  'settings.shortcut.capturing': 'Press keys…',
  'settings.shortcut.capturingAria': 'Recording a new key combination',
  'settings.shortcut.changeAria':
    'Change the key combination, currently {combination}',
  'settings.shortcut.space': 'Space',
  'settings.shortcut.error.inUse':
    'Another app or another vBot shortcut already uses this key combination. Choose a different one.',
  'settings.shortcut.error.invalid':
    'This key combination cannot be used. Combine a letter, digit, function key, or Space with Ctrl, Alt, Shift, or Win.',
  'settings.shortcut.error.failed':
    'Windows could not register the shortcut. Choose another key combination or restart the Desktop app.',
  'settings.liveShortcut.enabled': 'Global shortcut',
  'settings.liveShortcut.enabledAria': 'Enable the Live voice shortcut',
  'settings.liveShortcut.description':
    'Starts or stops Live voice, even while another app is in front.',
  'settings.liveShortcut.loadError':
    'The Desktop app did not return the shortcut settings.',
  'settings.liveShortcut.unsupported':
    'Global shortcuts are available in the vBot Desktop app on Windows.',
  'settings.microphone.device': 'Microphone',
  'settings.microphone.deviceDescription':
    'Used by Wakeword listening and Desktop dictation.',
  'settings.microphone.deviceHelp':
    'Wakeword listening and Desktop dictation record from this microphone. System default uses the input device chosen in Windows, or another compatible one when that cannot be used.\n\nLive voice and the Chat and Terminal microphones do not use this setting.',
  'settings.microphone.deviceHelpAria': 'About the microphone',
  'settings.microphone.systemDefault': 'System default',
  'settings.microphone.compatible': 'Compatible',
  'settings.microphone.unsupported': 'Unsupported format',
  'settings.microphone.notConnected': 'Not connected',
  'settings.microphone.notConnectedWarning':
    'The chosen microphone is not connected. Wakeword listening and Desktop dictation cannot record until you connect it again or choose another one.',
  'settings.microphone.echoCancellation': 'Echo cancellation',
  'settings.microphone.echoCancellationHelp':
    'Removes speaker output, such as Live voice or read-aloud replies, from the microphone signal before wake phrases are detected and commands are recorded. Desktop dictation records without it, because it would remove your speech while other audio plays.',
  'settings.microphone.echoCancellationHelpAria': 'About echo cancellation',
  'settings.microphone.echoCancellationAria': 'Use echo cancellation',
  'settings.microphone.loadError':
    'The Desktop app did not return the microphone settings.',
  'settings.microphone.error.configInvalid':
    'The Desktop app rejected this microphone setting. Reload the settings and try again.',
  'settings.dictation.enabled': 'Dictation shortcut',
  'settings.dictation.enabledAria': 'Enable Desktop dictation',
  'settings.dictation.description': 'Types what you say into the app in front.',
  'settings.dictation.help':
    'Press the shortcut in any app and speak. vBot records from the chosen microphone, transcribes with the Speech to text Model, and types the text where the cursor is. Escape cancels a running dictation.\n\nIf another window came to the front while you spoke, or the app in front runs as administrator, the text goes to the clipboard instead, ready to paste.',
  'settings.dictation.helpAria': 'About Desktop dictation',
  'settings.dictation.mode': 'Recording mode',
  'settings.dictation.modeToggle': 'Press to start and stop',
  'settings.dictation.modeToggleDescription':
    'Press the shortcut to start recording and again to stop.',
  'settings.dictation.modeHold': 'Hold to talk',
  'settings.dictation.modeHoldDescription':
    'Records while you hold the keys down and stops when you let go.',
  'settings.dictation.loadError':
    'The Desktop app did not return the dictation settings.',
  'settings.dictation.unsupported':
    'Desktop dictation is available in the vBot Desktop app on Windows.',
  'settings.dictation.error.configInvalid':
    'The Desktop app rejected this dictation setting. Reload the settings and try again.',
  'settings.dictation.lastResult': 'Last problem, {time}: {message}',
  'settings.dictation.result.clipboard':
    'The text could not be typed into the app in front and is on the clipboard instead.',
  'settings.dictation.result.nothingHeard': 'No speech was heard.',
  'settings.dictation.result.microphoneUnavailable':
    'No compatible microphone was available.',
  'settings.dictation.result.recordingInterrupted':
    'Audio was lost during recording. No text was inserted. Please dictate again.',
  'settings.dictation.result.microphoneReadFailed':
    'The microphone stopped delivering audio. No text was inserted. Check the microphone and try again.',
  'settings.dictation.result.serverUnreachable':
    'vBot could not reach the server.',
  'settings.dictation.result.speechToTextUnconfigured':
    'No Speech to text Model is configured. Choose one under Speech models.',
  'settings.dictation.result.speechToTextUnavailable':
    'The Speech to text Model could not be used. Check its Provider connection.',
  'settings.dictation.result.transcriptionFailed':
    'The recording could not be transcribed.',
  'settings.dictation.result.insertFailed':
    'The text could not be typed into the app in front or put on the clipboard.',
  'settings.dictation.result.dictationFailed':
    'The dictation stopped unexpectedly. Try again, or restart the Desktop app if it keeps happening.',
  'settings.dictation.result.failed': 'The dictation failed.',
  'settings.sections.recall': 'Conversation search',
  'settings.sections.mediaModels': 'Images, video & music',
  'settings.sections.decisionModel': 'Decision Model',
  'settings.sections.delegation': 'Sub-Agent limits',
  'settings.agentShortcut.hint':
    'The chat Model, Thinking, and Compaction are configured in',
  'settings.specializedModels.resetOptions': 'Reset options',
  'settings.search.resultCount': 'Matching settings: {count}',
  'settings.agentShortcut.search':
    'Agents → Shared defaults · Model, Thinking, fallbacks and Compaction',
  'settings.title': 'Settings',
  'settings.loading': 'Loading settings…',
  'settings.loadError': 'Settings could not be loaded.',
  'settings.saveError': 'Settings could not be saved.',
  'settings.saveConflict':
    'Some of these settings were changed elsewhere while you edited. The editor now shows the saved values.',
  'settings.sections': 'Settings sections',
  'settings.preferences.title': 'Region & setup',
  'settings.search.results': 'Search results',
  'settings.search.placeholder': 'Search settings…',
  'settings.search.label': 'Search settings',
  'settings.search.noMatches': 'No settings match your search.',
  'settings.search.location': '{page} › {section}',
  'settings.desktop.connection.title': 'Connection',
  'settings.desktop.connection.count': '{count} saved',
  'settings.desktop.connection.help':
    'This Desktop app shows the WebUI of the connected server. Connect switches it to another saved server and reloads it; Sessions and Runs stay on the server that holds them.\n\nSaved servers are remembered only by the Desktop app on this computer.',
  'settings.desktop.connection.loading': 'Loading saved servers…',
  'settings.desktop.connection.loadError': 'Saved servers could not be loaded.',
  'settings.desktop.connection.emptyTitle': 'No saved servers',
  'settings.desktop.connection.emptyDescription':
    'Save a local or remote vBot server to switch this Desktop app to it.',
  'settings.desktop.connection.active': 'Connected',
  'settings.desktop.connection.connect': 'Connect',
  'settings.desktop.connection.connecting': 'Connecting…',
  'settings.desktop.connection.connectError':
    'The Desktop app could not connect to that server.',
  'settings.desktop.connection.host': 'Host or https:// address',
  'settings.desktop.connection.hostPlaceholder':
    'pi.lan or https://vbot.example.com',
  'settings.desktop.connection.hostRequired': 'Enter a server host.',
  'settings.desktop.connection.port': 'Port',
  'settings.desktop.connection.portFromAddress':
    'An address uses its own port, 443 for https:// unless it names another.',
  'settings.desktop.connection.portInvalid':
    'Enter a port between 1 and 65535.',
  'settings.desktop.connection.label': 'Label (optional)',
  'settings.desktop.connection.labelPlaceholder': 'Home server',
  'settings.desktop.connection.addAction': 'Add server',
  'settings.desktop.connection.addSuccess': 'Server saved.',
  'settings.desktop.connection.addError': 'Server could not be saved.',
  'settings.desktop.connection.removeSuccess': 'Server removed.',
  'settings.desktop.connection.removeError': 'Server could not be removed.',
  'settings.desktop.switchModalTitle': 'Switch server',
  'settings.sections.server': 'Server',
  'settings.general.version': 'Version',
  'settings.general.versionRelease': 'Release',
  'settings.general.copyVersion': 'Copy version',
  'settings.general.serverHost': 'Server host',
  'settings.general.dataDirectory': 'Data directory',
  'settings.general.dataDirectoryHelp':
    'The folder on the computer running the vBot server that holds its settings, Agents, Sessions, and logs.',
  'settings.general.copyDataDirectory': 'Copy data directory',
  'settings.general.timezone': 'Time zone',
  'settings.general.timezoneHelp':
    'vBot shows every date and time in this time zone. Agents, Automations, and Calendar events use it for the current time.\n\nIt starts as the time zone of the computer running the vBot server.',
  'settings.general.timezoneSearch': 'Search time zones…',
  'settings.general.keepAwake': 'Keep computer awake',
  'settings.general.keepAwakeHelp':
    'Keeps the computer running the vBot server from going to sleep on its own, so Channels such as Telegram and scheduled work stay reachable. You can still put it to sleep yourself.\n\nOnly Windows supports this; other systems ignore it.',
  'settings.general.setupGuide': 'Setup guide',
  'settings.general.setupGuideDescription':
    'Connect a Provider and choose a Model step by step.',
  'settings.general.setupGuideOpen': 'Open',
  'settings.general.setupGuideAction': 'Open setup guide',
  'settings.general.clients.title': 'Connected clients',
  'settings.general.clients.loading': 'Loading connected clients…',
  'settings.general.clients.empty': 'No apps connected.',
  'settings.general.clients.loadError':
    'Connected clients could not be loaded.',
  'settings.general.clients.thisWindow': 'This window',
  'settings.general.clients.connectedAt': 'Connected {time}',
  'settings.general.clients.accessor.browser': 'Browser',
  'settings.general.clients.accessor.desktop': 'Desktop',
  'settings.general.clients.accessor.tray': 'vBot tray',
  'settings.general.clients.accessor.tui': 'Terminal',
  'settings.general.clients.accessor.unknown': 'Unknown',
  'settings.defaults.model': 'Model',
  'settings.defaults.modelDescription': 'Used when an agent model is empty.',
  'settings.defaults.fallbackModels': 'Fallback models',
  'settings.defaults.fallbackModelDescription':
    'Used when an agent fallback chain is empty.',
  'settings.defaults.thinkingEffort': 'Thinking effort',
  'settings.defaults.thinkingEffortDescription':
    'Used when an agent thinking effort is unset.',
  'settings.defaults.thinkingEffortHelp':
    'How much internal reasoning the Model may spend before answering. Every Agent and Project without its own Thinking effort uses this value. With either — option, vBot sends no effort and the Provider decides.',
  'settings.defaults.noThinkingEffort': '— (no default)',
  'settings.defaults.providerThinkingEffortDefault': '— (provider default)',
  'settings.defaults.noModelDefault': '— (no default)',
  'settings.defaults.noFallbackModelDefault': '— (no default)',
  'settings.skills.defaultDirectory': 'Default skill directory',
  'settings.skills.defaultDirectoryDescription':
    'Always scanned from the vBot data directory and kept read-only here.',
  'settings.skills.extraDirectories': 'Additional skill directories',
  'settings.skills.extraDirectoriesDescription':
    'Enter a folder on the computer running vBot that contains Skill folders with a SKILL.md file. Skills stay in that folder and join the global library; each Agent’s Skill selection still applies.',
  'settings.skills.pathPlaceholder': 'C:/path/to/skills',
  'settings.skills.addDirectory': 'Add directory',
  'settings.skills.removeDirectory': 'Remove skill directory {path}',
  'settings.skills.emptyDirectories':
    'No additional skill directories configured.',
  'settings.skills.scopeGlobal': 'Global skills',
  'settings.skills.scopeAgent': '{name} (private)',
  'settings.skills.nameLabel': 'Skill name',
  'settings.skills.contentLabel': 'SKILL.md content',
  'settings.skills.namePlaceholder': 'skill-name',
  'settings.skills.create': 'Create skill',
  'settings.skills.created': 'Skill created.',
  'settings.skills.createError': 'Skill could not be created.',
  'settings.skills.saved': 'Skill saved.',
  'settings.skills.contentSaveError': 'Skill could not be saved.',
  'settings.skills.deleted': 'Skill moved to Archived.',
  'settings.skills.deleteError': 'Skill could not be deleted.',
  'settings.subagents.maxDepth': 'Maximum nesting depth',
  'settings.subagents.maxDepthHelp':
    'Sub-Agents can start Sub-Agents of their own. This sets how many levels deep that can go; at the limit, a Sub-Agent has to do the work itself. Default: 2.',
  'settings.subagents.maxActive': 'Working Sub-Agents per conversation',
  'settings.subagents.maxActiveHelp':
    'The most Sub-Agents one conversation can have working at the same time. Only the Sub-Agents it started count, not the ones they started in turn. At the limit, the Agent is told to wait for a result, stop a Sub-Agent, or do the work itself. Default: 8.',
  'settings.subagents.maxActiveTotal': 'Working Sub-Agents in total',
  'settings.subagents.maxActiveTotalHelp':
    'The most Sub-Agents working at the same time across the whole app. At the limit, no Agent can start another one until one finishes, and the Agent is told to do the work itself or wait for its own Sub-Agents. Default: 50.',
  'settings.reflection.title': 'Reflection',
  'settings.reflection.enabled': 'Background reflection',
  'settings.reflection.enabledDescription':
    'Agents reflect on finished conversations to update Memory and Skills.',
  'settings.reflection.enabledHelp':
    'From time to time after a Run, the Agent reflects on the conversation in a separate copy and saves lasting facts to Memory and reusable procedures as Skills. The original conversation is never changed.\n\nA Reflection is an ordinary Run with the Agent’s own Model, so it uses tokens. An Agent reflects on Memory only if its Tool access allows the memory Tool, and on Skills only if it allows the skill and skill_manage Tools. Sub-Agent conversations are skipped.\n\nEach Reflection is kept as its own Session, so you can see what it changed. Type /reflect in a chat to start a Reflection yourself.',
  'settings.reflection.memoryInterval': 'Memory reflection interval',
  'settings.reflection.memoryIntervalDescription':
    'Your messages per conversation between Memory reflections.',
  'settings.reflection.memoryIntervalHelp':
    'A Memory reflection becomes due after this many completed Runs in one conversation, usually one per message you send. When the Agent saves to Memory on its own, the count starts over. Default: 10.',
  'settings.reflection.skillInterval': 'Skill reflection interval',
  'settings.reflection.skillIntervalDescription':
    'Agent steps per conversation between Skill reflections.',
  'settings.reflection.skillIntervalHelp':
    'A Skill reflection becomes due after this many Agent steps in one conversation. Every Model response is one step, including each round of Tool calls, so one message can add several steps. When the Agent edits a Skill on its own, the count starts over. Default: 10.',
  'settings.librarian.title': 'Skill maintenance',
  'settings.librarian.enabled': 'Scheduled Skill maintenance',
  'settings.librarian.enabledDescription':
    'The Librarian tidies up each Agent’s own Skills.',
  'settings.librarian.enabledHelp':
    'From time to time, the Librarian goes through one Agent’s own Skills. It retires Skills that went unused for a long time, and it merges overlapping Skills. Pinned Skills are never changed.\n\nPasses run one at a time. A pass starts only while neither the Agent nor the Librarian has an active or queued Run, and only for Agents that have Skills of their own and whose Librarian switch is on (Agents → Context & Memory). Sub-Agents are skipped.\n\nEvery change is recorded in the Skill history and can be reverted. An Agent’s page in the Skills manager shows the last pass and starts a pass on request, also while scheduled maintenance is off.',
  'settings.librarian.interval': 'Maintenance interval',
  'settings.librarian.intervalDescription':
    'Days between scheduled passes of one Agent.',
  'settings.librarian.intervalHelp':
    'A pass becomes due this many days after the Agent’s last pass and starts once the Agent is idle. An Agent’s first pass becomes due this many days after the Librarian first saw it. From 1 to 3650 days. Default: 7.',
  'settings.librarian.archiveAfter': 'Retire unused Skills after',
  'settings.librarian.archiveAfterDescription':
    'Days without use or change before an unpinned Skill is retired.',
  'settings.librarian.archiveAfterHelp':
    'A pass retires an unpinned Skill, whoever created it, once it was neither used nor changed in a conversation or by you for this many days. Use by the Agents a Skill is shared with counts too; changes by Reflection and earlier passes do not. Retired Skills move to the archive, where you can restore them. A Skill named in one of the Agent’s Automations, including the Agent jobs of Calendar events, stays, because those use it only when they run. From 1 to 3650 days. Default: 90.',
  'settings.librarian.consolidate': 'Merge overlapping Skills',
  'settings.librarian.consolidateDescription':
    'Each pass lets the Librarian merge and correct the Agent’s Skills.',
  'settings.librarian.consolidateHelp':
    'After retiring unused Skills, the Librarian reads the Agent’s unpinned Skills, merges overlapping ones into one Skill, corrects hard-to-use instructions and deletes wrong or obsolete ones. Merged Skills move to the archive; the Agents they were shared with and the Automations that named them move to the Skill that absorbed them.\n\nThis step runs only when there are at least two such Skills and one of them changed since the last merge. It is a Run of the Librarian in a new Session of its own, with the Librarian’s Model, so it uses tokens. Default: on.',
  'settings.librarian.agent': 'The Librarian',
  'settings.librarian.agentDescription':
    'The Librarian is an Agent of its own that works only on Skills. Its Model decides how well it merges; the settings and conversations of the curated Agents are not affected.',
  'settings.librarian.agentLoadError': 'The Librarian could not be loaded.',
  'settings.librarian.passes': 'Recent passes',
  'settings.librarian.passesDescription':
    'Each merge runs in a Session of the Librarian that stays. Open it to read what the Librarian did, or to ask it about the pass and have it change more.',
  'settings.librarian.passesLoading': 'Loading passes…',
  'settings.librarian.passesError': 'The passes could not be loaded.',
  'settings.librarian.passesEmpty': 'No pass has run yet.',
  'settings.librarian.running': 'A pass of {name} is running.',
  'settings.librarian.openSession': 'Open session',
  'settings.librarian.openRunningSessionLabel':
    'Open the Session of the running pass of {name}',
  'settings.librarian.openSessionLabel':
    'Open the Session of the pass of {name} on {time}',
  'settings.notifications.title': 'Desktop notifications',
  'settings.notifications.intro': 'Shown by the vBot tray app on Windows.',
  'settings.notifications.help':
    'The vBot tray app of an installed vBot on Windows shows these notifications.\n\nRun completed and Run failed cover Agent Runs in your Sessions, not Sub-Agent, Channel, or other background work. They are skipped while a vBot window already shows that Session.\n\nAutomation failed covers Automations, including the Agent jobs of Calendar events, that fail. Update finished reports how a vBot update ended, successfully or not. Server stopped appears when the server the tray started stops unexpectedly.',
  'settings.notifications.runCompleted': 'Run completed',
  'settings.notifications.approvalRequired': 'Approval needs your decision',
  'settings.notifications.runFailed': 'Run failed',
  'settings.notifications.automationFailed': 'Automation failed',
  'settings.notifications.updateResult': 'Update finished',
  'settings.notifications.updateAvailable': 'New version available',
  'settings.notifications.serverStopped': 'Server stopped',
  'settings.notifications.extensions': 'Extension notifications',
  'settings.compaction.title': 'Compaction',
  'settings.compaction.summaryModelPlaceholder': 'Active agent model',
  'settings.toolLoading.description':
    'Only Tools marked Always loaded are sent with every request. Agents load the others when they need them, which saves context.',
  'settings.toolLoading.help':
    'Agents see the other allowed Tools by name with a one-line summary and load their full definitions with the load_tools Tool before they first call one. What an Agent may use does not change.\n\nEvery Agent and Project Agent that does not choose for itself follows this setting and this list; an Agent that changes its list replaces the whole list. Built-in Agents are not affected.',
  'settings.toolLoading.builtInList':
    'The built-in list of always-loaded Tools applies. Select Tools below to choose your own list.',
  'settings.toolLoading.ownList':
    'Agents that do not choose their own list always load the Tools selected below.',
  'settings.toolLoading.resetHint':
    'Use the built-in list of always-loaded Tools again',
  'settings.toolLoading.count': '{enabled} of {total} always loaded',
  'settings.recall.method': 'Search method',
  'settings.recall.methodHelp':
    'Agents look through earlier conversations with the session_search Tool.\n\nKeywords finds the words searched for, using a fast local index. Keywords and meaning also finds passages that say the same thing in other words, so a search for “vehicles” also finds “cars”. Meaning only ranks by meaning alone; it can miss exact names and numbers that keyword search finds.\n\nSearching by meaning needs an embedding model. vBot builds its search index in the background shortly after conversations and keeps it up to date. Until the index has caught up, searches return every keyword match plus the meaning matches among the passages indexed so far.\n\nExtensions can add search methods of their own.',
  'settings.recall.methodRecommended': 'Recommended',
  'settings.recall.methodExtension': 'A search method added by an Extension.',
  'settings.recall.backends.sqlite_fts': 'Keywords',
  'settings.recall.backends.hybrid': 'Keywords and meaning',
  'settings.recall.backends.vector': 'Meaning only',
  'settings.recall.backendDescriptions.sqlite_fts':
    'Finds conversations that contain the searched words.',
  'settings.recall.backendDescriptions.hybrid':
    'Also finds conversations that say the same thing in other words.',
  'settings.recall.backendDescriptions.vector':
    'Ranks by meaning alone; can miss exact names and numbers.',
  'settings.recall.model.loading': 'Loading embedding models…',
  'settings.recall.model.placeholder': 'Choose a model',
  'settings.recall.model.search': 'Search embedding models',
  'settings.recall.model.none': 'No embedding models found',
  'settings.recall.model.groupLocal': 'On this computer',
  'settings.recall.model.groupCloud': 'Cloud',
  'settings.recall.model.groupSaved': 'No longer offered',
  'settings.recall.model.free': 'Free',
  'settings.recall.model.price': '{price} / 1M tokens',
  'settings.recall.model.notInstalled': 'Not installed',
  'settings.recall.model.notInstalledSize': 'Not installed · {size}',
  'settings.recall.model.unavailable': 'Unavailable',
  'settings.recall.model.englishOnly': 'English only',
  'settings.recall.model.choose':
    'Choose a model to search by meaning. Connect a Provider that offers embedding models if the list is empty.',
  'settings.recall.model.chooseRecommended':
    'Choose a model to search by meaning. {model} is a good start.',
  'settings.recall.model.notOffered':
    'This model is no longer offered. Choose another one.',
  'settings.recall.model.installNeeded':
    'This model is not installed yet. Choose it again to install it.',
  'settings.recall.model.privacyLocal':
    'Runs on this computer, free. Conversation text stays here.',
  'settings.recall.model.privacyLocalRuntime':
    'Runs in {provider} on this computer. Conversation text stays here.',
  'settings.recall.model.privacyProvider':
    'Conversation text is sent to {provider} to build the search index.',
  'settings.recall.model.privacyProviderPrice':
    'Conversation text is sent to {provider} to build the search index, at {price} per 1M tokens.',
  'settings.recall.index': 'Search index',
  'settings.recall.indexHelp':
    'The passages of your conversations that the embedding model has turned into the search index. vBot adds new passages in the background shortly after each conversation and checks regularly for other changes.\n\nWaiting passages are not indexed yet. Skipped passages were rejected by the embedding model and stay out of the index until it is rebuilt. Spent counts the indexing since the model was chosen or the index was last rebuilt; costs are estimated from the model’s listed price when the Provider does not report them.',
  'settings.recall.status.loading': 'Checking the search index…',
  'settings.recall.status.loadError':
    'The search index status could not be loaded.',
  'settings.recall.status.empty': 'No passages to index yet',
  'settings.recall.status.complete': 'All passages indexed ({count})',
  'settings.recall.status.progress': 'Indexed {indexed} of {total} passages',
  'settings.recall.status.indexing': 'Indexing: {indexed} of {total} passages',
  'settings.recall.status.waiting': 'about {tokens} tokens waiting',
  'settings.recall.status.waitingCost':
    'about {tokens} tokens waiting (~{cost})',
  'settings.recall.status.skipped': '{count} skipped',
  'settings.recall.status.spent': '{cost} spent',
  'settings.recall.status.spentUnknown': 'Indexing spend unknown',
  'settings.recall.status.spentTokens': '{tokens} tokens spent',
  'settings.recall.status.retrying': 'Retrying {when}.',
  'settings.recall.status.nextAttempt': 'Next attempt {when}.',
  'settings.recall.indexError.generic': 'Indexing failed.',
  'settings.recall.indexError.provider_unavailable':
    'The embedding Provider is unreachable or failing for now.',
  'settings.recall.indexError.provider_rate_limited':
    'The embedding Provider is limiting requests.',
  'settings.recall.indexError.provider_auth':
    'The embedding Provider rejected the credentials. Check its connection under Providers.',
  'settings.recall.indexError.embedding_unusable':
    'The chosen embedding model cannot be used. Choose another model or check its Provider.',
  'settings.recall.indexError.embedding_model_unavailable':
    'The Provider does not offer the chosen embedding model. Choose another model.',
  'settings.recall.indexError.embedding_failed':
    'The embedding Provider returned an unusable response.',
  'settings.recall.indexError.provider_rejected':
    'The embedding Provider rejected some texts.',
  'settings.recall.indexError.context_overflow':
    'Some texts are longer than the embedding model accepts.',
  'settings.recall.indexError.index_unavailable':
    'The search index could not be read or written.',
  'settings.recall.indexError.space_unstable':
    'The embedding model kept changing during indexing.',
  'settings.recall.indexError.local_model_missing':
    'The local embedding model is not installed. Choose it under Embedding model to install it, or choose another model.',
  'settings.recall.indexError.local_engine_failed':
    'The local embedding model failed to run on this computer.',
  'settings.recall.status.etaSoon': 'less than a minute left',
  'settings.recall.status.eta': 'about {duration} left',
  'settings.recall.rebuild': 'Rebuild',
  'settings.recall.rebuildTitle': 'Rebuild the search index?',
  'settings.recall.rebuildBody':
    'Every conversation is indexed again from scratch, which is only needed when search by meaning finds poor results. A cloud embedding model bills its Provider again for all conversation text.',
  'settings.recall.rebuildConfirm': 'Rebuild index',
  'settings.recall.rebuildError': 'The search index could not be rebuilt.',
  'settings.recall.modelOptions': 'Model options',
  'settings.localModel.state.checking': 'Checking whether it is installed…',
  'settings.localModel.state.missing': 'Not set up on this computer yet.',
  'settings.localModel.state.ready': 'Installed.',
  'settings.localModel.state.restart_required':
    'Installed. Restart the vBot server to use it.',
  'settings.localModel.dialogTitle': 'Install {model}',
  'settings.localModel.dialogIntro':
    'It runs on this computer, so conversation text never leaves it. vBot downloads it once.',
  'settings.localModel.downloadSize': '{size} download',
  'settings.localModel.license': '{license} license',
  'settings.localModel.progress': '{completed} of {total}',
  'settings.localModel.progressLabel': 'Download progress',
  'settings.activity.downloading': 'Downloading {model}',
  'settings.activity.installing': 'Installing {model}',
  'settings.activity.installFailed': '{model} could not be installed',
  'settings.activity.installed': '{model} is installed',
  'settings.activity.restartToUse': 'Restart the vBot server to use it.',
  'settings.activity.whatsappInstalling':
    'Installing WhatsApp support for {channel}',
  'settings.activity.whatsappFailed':
    'WhatsApp support for {channel} could not be installed',
  'settings.activity.whatsappRetry': 'Open the Channel to try again.',
  'settings.activity.whatsappInstalled':
    'WhatsApp support for {channel} is installed',
  'settings.activity.indexing': 'Indexing conversations for search',
  'settings.activity.indexRetrying':
    'Paused after a problem; it continues automatically.',
  'settings.activity.indexFailed': 'Indexing conversations for search failed',
  'settings.activity.indexed': 'All conversations are indexed for search',
  'settings.activity.open': 'Open',
  'settings.activity.cancel': 'Cancel',
  'settings.activity.dismiss': 'Dismiss',
  'settings.activity.actionFailed':
    'The server could not be reached. Try again.',
  'settings.localModel.install': 'Install',
  'settings.localModel.installing': 'Installing…',
  'settings.localModel.retry': 'Try again',
  'settings.localModel.checkAgain': 'Check again',
  'settings.localModel.phase.checking': 'Checking this computer…',
  'settings.localModel.phase.queued':
    'Waiting for another installation to finish…',
  'settings.localModel.phase.python': 'Preparing the local model runtime…',
  'settings.localModel.phase.gpu': 'Preparing GPU support…',
  'settings.localModel.phase.downloading':
    'Downloading the local model runtime…',
  'settings.localModel.phase.installing': 'Installing the local model runtime…',
  'settings.localModel.phase.verifying': 'Checking the installation…',
  'settings.localModel.downloadingModel':
    'Downloading the model. You can close this dialog; the download continues.',
  'settings.localModel.error.connection':
    'The server could not be reached. Check again to see the installation status.',
  'settings.localModel.error.install_failed':
    'Installation failed. Check the server’s internet connection, free disk space and write permissions, then try again.',
  'settings.localModel.error.download_failed':
    'The model download failed. Check the server’s internet connection, then try again.',
  'settings.localModel.error.checksum_mismatch':
    'The downloaded model files were damaged. Try again.',
  'settings.localModel.error.insufficient_space':
    'This computer does not have enough free disk space for the model. Free some space, then try again.',
  'settings.localModel.error.verification_failed':
    'The installed model could not start. Try the installation again.',
  'settings.localModel.error.setup_unavailable':
    'Setup could not access the vBot installation. Check its files and write permissions, then try again.',
  'settings.localModel.error.timeout':
    'Installation took too long. Check the server’s internet connection, then try again.',
  'settings.localModel.error.interrupted':
    'Installation was interrupted. Try again to finish it.',
  'settings.webFetch.direct': 'Direct (no service)',
  'settings.webFetch.fallback': 'Only when direct reading fails',
  'settings.webFetch.prefer': 'Prefer this service',
  'settings.webFetch.provider': 'Extraction service',
  'settings.webFetch.browser': 'Local browser',
  'settings.webFetch.browserFound':
    'Uses {browser} on the server for pages that block bots or need JavaScript.',
  'settings.webFetch.browserMissing':
    'No Chrome, Edge or Chromium found on the server. Install one to use this.',
  'settings.webFetch.browserHelp':
    'When vBot cannot read a page directly because it shows a bot check or needs JavaScript, it opens the page in a hidden browser window on the server and reads it there. This is free but takes a few seconds.\n\nEach page opens in a fresh browser profile without your sign-ins or cookies, and the browser can only reach public internet addresses. Some sites still block it; an extraction service can help with those.',
  'settings.webFetch.description':
    'Optional service for sites that block bots or need JavaScript.',
  'settings.webFetch.providerHelp':
    'By default, vBot reads web pages itself when an Agent opens one (web_fetch Tool), with the local browser as backup. An extraction service can read pages that still block automated visitors.\n\nThe service receives every URL it reads and may charge per page; free allowances and prices vary. Paging through or searching a page that was already read makes no new service request.',
  'settings.webFetch.mode': 'When to use it',
  'settings.webFetch.modeHelp':
    'Only when direct reading fails: vBot reads the page itself first, then with the local browser, and uses the service for pages that stay blocked, failed or unreadable.\n\nPrefer this service: the service reads pages first; if it fails, vBot reads the page itself. Images and documents are always read directly first.',
  'settings.webFetch.cost':
    'The service receives the URLs it reads and may charge per page.',
  'settings.webFetch.pricing': 'Pricing',
  'settings.webFetch.title': 'Web page reading',
  'settings.webSearch.title': 'Web search',
  'settings.webSearch.provider': 'Search provider',
  'settings.webSearch.fallbackProvider': 'Fallback provider',
  'settings.webSearch.noFallback': 'None',
  'settings.webSearch.fallbackHelp':
    'During an outage or rate limit, send searches to this service if it supports the requested filters. Its usual charges apply.',
  'settings.webSearch.providerHelp':
    'The service Agents use when they search the web (web_search Tool). The choice applies to every Agent.\n\nDuckDuckGo needs no API key but may block frequent searches. SearXNG needs an instance you run or can reach. The other services need an API key and may charge per search.',
  'settings.webSearch.providers.brave': 'Brave Search',
  'settings.webSearch.providers.duckduckgo': 'DuckDuckGo',
  'settings.webSearch.providers.tavily': 'Tavily',
  'settings.webSearch.providers.exa': 'Exa',
  'settings.webSearch.providers.serper': 'Serper',
  'settings.webSearch.providers.firecrawl': 'Firecrawl',
  'settings.webSearch.providers.perplexity': 'Perplexity',
  'settings.webSearch.providers.searxng': 'SearXNG',
  'settings.webSearch.providers.parallel': 'Parallel',
  'settings.webSearch.defaultCount': 'Results per search',
  'settings.webSearch.defaultCountHelp':
    'How many results a web search returns when the Agent does not ask for a specific number: 1 to 20, default 12.\n\nMore results give the Agent more to choose from but take more room in its context.',
  'settings.webSearch.searxngBaseUrl': 'SearXNG URL',
  'settings.webSearch.searxngBaseUrlDescription':
    'A SearXNG instance you run yourself or can reach.',
  'settings.webSearch.searxngBaseUrlHelp':
    'SearXNG is a free, self-hosted metasearch engine; vBot does not include one. Enter the address of your own instance or of one you can reach.\n\nThe instance must allow JSON results (add json to search.formats in its settings.yml); otherwise every search fails with HTTP 403.',
  'settings.webSearch.searxngBaseUrlPlaceholder': 'http://localhost:8888',
  'settings.secretStore.unavailable':
    'vBot cannot open its Secret Store on the server, so saved API keys, sign-ins and tokens are missing and saving new ones fails. Credentials set in the server environment still work. On the server’s computer, vbot data-store secrets status shows why.',
  'settings.secretStore.damaged':
    'Some credentials saved in vBot’s Secret Store cannot be decrypted and count as missing: {names}. Save them again or remove them.',
  'settings.serviceKey.label': 'API key',
  'settings.serviceKey.help':
    'vBot keeps the key encrypted in its Secret Store on the server and never shows it again. A key set in the server environment takes precedence over a saved one and can only be changed there.',
  'settings.serviceKey.helpShared':
    'Web search and Web page reading use the same {variable} key, so a change here applies to both.',
  'settings.serviceKey.set': 'Set',
  'settings.serviceKey.optionSet': 'API key set',
  'settings.serviceKey.optionMissing': 'API key missing',
  'settings.serviceKey.missing': 'Missing',
  'settings.serviceKey.stateSaved':
    'Saved in vBot’s Secret Store as {variable}.',
  'settings.serviceKey.stateMissing':
    'This service needs an API key ({variable}).',
  'settings.serviceKey.stateEnvironment':
    'Set in the server environment ({variable}); change it there.',
  'settings.serviceKey.stateEnvironmentEmpty':
    '{variable} is empty in the server environment, which overrides a saved key. Set it there, or remove it and restart vBot.',
  'settings.serviceKey.replace': 'Replace',
  'settings.serviceKey.placeholder': 'Paste the API key…',
  'settings.serviceKey.inputLabel': 'New API key ({variable})',
  'settings.serviceKey.saveSuccess': 'API key saved.',
  'settings.serviceKey.removeSuccess': 'API key removed.',
  'settings.credentials.title': 'Credentials',
  'settings.credentials.count': '{count} saved',
  'settings.credentials.help':
    'Named values such as API keys and tokens that Skills, Channels, Extensions and MCP connections read by name, like environment variables. Provider keys, service keys and tokens saved elsewhere in Settings are listed here too.\n\nvBot keeps them encrypted in its Secret Store on the server and never shows a value again. A variable set in the server environment takes precedence over a saved value and can only be changed there.',
  'settings.credentials.add': 'Add credential',
  'settings.credentials.empty': 'No credentials saved yet.',
  'settings.credentials.listLabel': 'Saved credentials',
  'settings.credentials.loadError': 'Credentials could not be loaded.',
  'settings.credentials.unavailable':
    'vBot cannot open its Secret Store, so credentials cannot be added, replaced or removed.',
  'settings.credentials.unavailableReason': 'The server reports: {reason}',
  'settings.credentials.unavailableAction':
    'Unavailable while vBot cannot open its Secret Store.',
  'settings.credentials.stored': 'Saved in vBot',
  'settings.credentials.environment':
    'Set in the server environment, which takes precedence. Change it there.',
  'settings.credentials.environmentEmpty':
    'Empty in the server environment, which hides the saved value. Change it there.',
  'settings.credentials.damaged': 'Cannot be decrypted. Replace or remove it.',
  'settings.credentials.unreadable': 'Saved, but vBot cannot read it now.',
  'settings.credentials.chipDamaged': 'Damaged',
  'settings.credentials.chipMissing': 'Missing',
  'settings.credentials.replace': 'Replace',
  'settings.credentials.replaceAria': 'Replace {name}',
  'settings.credentials.removeAria': 'Remove {name}',
  'settings.credentials.addTitle': 'Add credential',
  'settings.credentials.replaceTitle': 'Replace credential “{name}”',
  'settings.credentials.name': 'Name',
  'settings.credentials.nameHelp':
    'Letters, digits and underscores, not starting with a digit, like an environment variable.',
  'settings.credentials.value': 'Value',
  'settings.credentials.valueHelp':
    'vBot keeps it encrypted and never shows it again.',
  'settings.credentials.valuePlaceholder': 'Paste the value…',
  'settings.credentials.nameRequired': 'Enter a name.',
  'settings.credentials.nameInvalid':
    'Use only letters, digits and underscores, and do not start with a digit.',
  'settings.credentials.nameTooLong': 'Use at most {max} characters.',
  'settings.credentials.nameTaken':
    'A credential with this name is already saved. Use Replace in its row.',
  'settings.credentials.valueRequired': 'Enter a value.',
  'settings.credentials.saveError': 'The credential could not be saved.',
  'settings.credentials.saved': '{name} saved.',
  'settings.credentials.savedShadowed':
    '{name} saved, but the server environment also sets it and takes precedence.',
  'settings.credentials.removeTitle': 'Remove credential “{name}”?',
  'settings.credentials.removeBody':
    'vBot deletes the saved value. Skills, Channels, Providers and connections that read {name} lose it until it is saved again.',
  'settings.credentials.removeError': 'The credential could not be removed.',
  'settings.credentials.removed': '{name} removed.',
  'settings.localSpeech.memoryTitle': 'Local speech memory',
  'settings.localSpeech.memoryLoaded': 'Loaded in memory',
  'settings.localSpeech.memoryEmpty': 'Not loaded',
  'settings.localSpeech.memoryBusy':
    'This model is busy. Unload becomes available when processing finishes.',
  'settings.localSpeech.memoryChecking': 'Checking loaded speech model…',
  'settings.localSpeech.memoryHelp':
    'Unload models individually to free RAM and GPU memory. Other models stay loaded. Downloads stay on disk for the next use.',
  'settings.localSpeech.unloadButton': 'Unload from memory',
  'settings.localSpeech.unloadAria': 'Unload {model} from memory',
  'settings.localSpeech.unloading': 'Releasing speech model memory…',
  'settings.localSpeech.memoryError':
    'Could not check speech memory. Reconnecting…',
  'settings.localSpeech.unloadError':
    'Could not unload the speech model. Try again.',
  'settings.localSpeech.ttsReady':
    'Installed on the vBot server and works offline. The first preview or Tool request loads the model into memory, which can take a moment.',
  'settings.localSpeech.ttsMissing':
    'Not installed on the vBot server yet. Installing downloads this voice model and the engine that runs it; afterwards it works offline.',
  'settings.localSpeech.phase.queued':
    'Waiting for another speech installation to finish…',
  'settings.localSpeech.phase.python':
    'Preparing the local speech environment…',
  'settings.localSpeech.previewText':
    'Hello! This is a preview of my local voice.',
  'settings.localSpeech.previewLabel': 'Text for voice preview',
  'settings.localSpeech.previewButton': 'Generate voice preview',
  'settings.localSpeech.cancelPreview': 'Cancel',
  'settings.localSpeech.previewAudio': 'Voice preview',
  'settings.localSpeech.previewFailed':
    'Voice preview failed. Please try again.',
  'settings.localSpeech.options.voice.label': 'Voice',
  'settings.localSpeech.options.instructions.label': 'Speaking instructions',
  'settings.localSpeech.options.instructions.help':
    'Optional style instructions, such as a calm or cheerful voice.',
  'settings.localSpeech.options.exaggeration.label': 'Expressiveness',
  'settings.localSpeech.options.cfg_weight.label': 'Guidance',
  'settings.localSpeech.ready':
    'Installed on the vBot server and works offline. The first transcription loads the model into memory, which can take a moment.',
  'settings.localSpeech.state.checking': 'Checking local speech support…',
  'settings.localSpeech.state.missing':
    'Not installed on the vBot server yet. Installing downloads this speech-to-text model and the engine that runs it; afterwards it works offline.',
  'settings.localSpeech.state.restart_required':
    'Installation complete. Restart the server to enable local speech recognition. Active Runs will be interrupted.',
  'settings.localSpeech.state.restarting':
    'Restarting the server. Reconnecting automatically…',
  'settings.localSpeech.installButton': 'Install',
  'settings.localSpeech.installingButton': 'Installing…',
  'settings.localSpeech.restartButton': 'Restart server',
  'settings.localSpeech.restartingButton': 'Restarting…',
  'settings.localSpeech.retry': 'Try again',
  'settings.localSpeech.checkAgain': 'Check again',
  'settings.localSpeech.phase.checking': 'Checking the server environment…',
  'settings.localSpeech.phase.gpu': 'Preparing GPU support…',
  'settings.localSpeech.phase.downloading':
    'Downloading the speech engine. This can take several minutes; you can leave this page.',
  'settings.localSpeech.phase.installing': 'Installing the speech engine…',
  'settings.localSpeech.phase.verifying':
    'Checking the installed speech engine…',
  'settings.localSpeech.downloadingModel':
    'Downloading the model. You can leave this page; the download continues.',
  'settings.localSpeech.error.connection':
    'The server could not be reached. Check the connection to see the current installation status.',
  'settings.localSpeech.error.install_failed':
    'Installation failed. Check the server’s internet connection, available storage and write permissions, then try again.',
  'settings.localSpeech.error.pip_unavailable':
    'The server’s Python package installer is unavailable. Repair the vBot installation, then try again.',
  'settings.localSpeech.error.setup_unavailable':
    'Setup could not access the vBot installation. Check its files and write permissions, then try again.',
  'settings.localSpeech.error.verification_failed':
    'The installed speech engine could not start. Try the installation again.',
  'settings.localSpeech.error.download_failed':
    'The model download failed. Check the server’s internet connection, then try again; the finished part is kept.',
  'settings.localSpeech.error.checksum_mismatch':
    'The downloaded model files were damaged. Try again.',
  'settings.localSpeech.error.insufficient_space':
    'The vBot server does not have enough free disk space for this model. Free some space, then try again.',
  'settings.localSpeech.error.gpu_unavailable':
    'The GPU could not be used after installation. Update the server’s graphics driver, then try again.',
  'settings.localSpeech.error.timeout':
    'Installation took too long. Check the server’s internet connection, then try again; completed downloads can be reused.',
  'settings.localSpeech.error.interrupted':
    'Installation was interrupted. Try again to finish setup.',
  'settings.localSpeech.error.setup_not_finished':
    'Finish the installation before restarting the server.',
  'settings.localSpeech.error.restart_unavailable':
    'The server could not restart automatically. Restart it using the application that started it.',
  'settings.localSpeech.error.restart_timeout':
    'The server has not reconnected yet. Check whether it is running, then check again.',
  'settings.localSpeech.options.device.label': 'Device',
  'settings.localSpeech.options.dtype.label': 'Precision',
  'settings.localSpeech.options.model_path.label': 'Model directory',
  'settings.localSpeech.options.model_path.help':
    'Optional directory on the vBot server with a Transformers model of this engine’s architecture, loaded instead of the installed model. Leave empty to use the installed model.',
  'settings.localSpeech.options.language.label': 'Language',
  'settings.localSpeech.options.language.help':
    'Leave empty for automatic detection, or enter a language code such as de or en.',
  'settings.localSpeech.options.prompt.label': 'Vocabulary and context',
  'settings.localSpeech.options.prompt.help':
    'Optional names or terminology to help recognize your recording.',
  'settings.localSpeech.choices.auto': 'Automatic',
  'settings.specializedModels.loading': 'Loading specialized model targets…',
  'settings.specializedModels.loadError':
    'Specialized model targets could not be loaded.',
  'settings.specializedModels.optionsLoadError':
    'Model options could not be loaded.',
  'settings.specializedModels.speechToText': 'Speech to text',
  'settings.specializedModels.speechToTextHelp':
    'Transcribes what you say into the Chat or Terminal microphone and the commands spoken after a wake phrase. Audio attachments are also transcribed with it when the Agent’s Model cannot take audio.\n\nThe recording format is set under Transcription audio at the end of this page.',
  'settings.specializedModels.textToSpeech': 'Text to speech',
  'settings.specializedModels.textToSpeechHelp':
    'Speaks text aloud when an Agent uses the generate_speech Tool.',
  'settings.specializedModels.liveVoice': 'Live voice',
  'settings.specializedModels.liveVoiceModel': 'Voice model',
  'settings.specializedModels.liveVoiceDescription':
    'Live voice appears in the sidebar once a Model is chosen.',
  'settings.specializedModels.liveVoiceHelp':
    'The realtime Model you talk with in Live voice.\n\nIts Backend option decides who answers the requests the voice model hands on: the vBot backend set up below, the Provider’s own backend model, or the voice model itself. The choices depend on the voice Model.\n\nThe Provider bills voice time, including pauses; backend requests are billed separately.',
  'settings.liveVoice.voiceTools': 'Voice model Tools',
  'settings.liveVoice.voiceToolsDescription':
    'What the voice model can do in vBot during a call. With the OpenAI backend, OpenAI’s backend model uses these Tools for it.',
  'settings.liveVoice.voiceToolsHint':
    'With GPT-Live and the vBot backend, these Tools are not used: GPT-Live hands every request to the vBot backend, which uses its own Tools.',
  'settings.liveVoice.backend': 'vBot backend',
  'settings.liveVoice.backendDescription':
    'The Agent that answers the voice model’s requests when its Backend option is vBot. It works in a second Session of the call with the Model and Tools set here.',
  'settings.liveVoice.backendTools': 'vBot backend Tools',
  'settings.liveVoice.agentLoadError': 'The Agent could not be loaded.',
  'settings.liveVoice.agentUnavailable':
    'This built-in Agent is not available right now.',
  'settings.liveVoice.toolsLoadError': 'The Tools could not be loaded.',
  'settings.liveVoice.calls': 'Recent calls',
  'settings.liveVoice.callsDescription':
    'Each call is recorded in a Session of the voice model. Open one to read the call in Chat.',
  'settings.liveVoice.callsLoading': 'Loading calls…',
  'settings.liveVoice.callsError': 'The calls could not be loaded.',
  'settings.liveVoice.callsEmpty': 'No call yet.',
  'settings.liveVoice.callRunning': 'In progress',
  'settings.liveVoice.openSessionLabel': 'Open the Session of {title}',
  'settings.specializedModels.imageUnderstanding': 'Image understanding',
  'settings.specializedModels.imageUnderstandingDescription':
    'Describes images for Agents whose Model cannot see them.',
  'settings.specializedModels.imageUnderstandingHelp':
    'Used by the analyze_image Tool. Agents whose Model cannot see images can use it; Agents with vision only when it is enabled in their Tool settings.\n\nThe images are sent to this Model’s Provider.',
  'settings.specializedModels.imageGeneration': 'Image generation',
  'settings.specializedModels.imageGenerationHelp':
    'Used by the generate_image Tool. Agents can also edit existing images when this Model accepts images as input.\n\nThe options below apply to every request; an Agent can set only the aspect ratio and resolution per request.',
  'settings.specializedModels.videoGeneration': 'Video generation',
  'settings.specializedModels.videoGenerationHelp':
    'Used by the generate_video Tool.',
  'settings.specializedModels.musicGeneration': 'Music generation',
  'settings.specializedModels.musicGenerationHelp':
    'Used by the generate_music Tool.',
  'settings.specializedModels.embeddingModel': 'Embedding model',
  'settings.specializedModels.embeddingModelHelp':
    'Turns conversation text into the search index for searching by meaning, and embeds each search query. Models on this computer are listed first, then the embedding models your Providers offer; recommended ones come first in each group. A model on this computer that is not installed yet is installed once when you choose it.\n\nChanging the model rebuilds the index from all stored conversations. That takes a while and, with a cloud model, adds Provider usage.',
  'settings.specializedModels.fallbacks': 'Fallback models',
  'settings.specializedModels.fallbacksHelp':
    'Tried in this order when a model is unavailable. Each model keeps its own options. Drag to reorder, or use Alt+Arrow keys.',
  'settings.specializedModels.addFallback': 'Add fallback model…',
  'settings.specializedModels.addFallbackAria': 'Add fallback for {name}',
  'settings.specializedModels.removeFallback': 'Remove',
  'settings.specializedModels.removeFallbackAria': 'Remove fallback {name}',
  'settings.specializedModels.noTarget': 'Not configured',
  'settings.specializedModels.customTarget': 'Custom target: {target}',
  'settings.specializedModels.aboutAria': 'About {name}',
  'settings.specializedModels.resetOptionsAria': 'Reset options for {task}',
  'settings.specializedModels.jsonPlaceholder': 'e.g. {"name": "value"}',
  'settings.specializedModels.providerDefault': 'Provider default',
  'settings.specializedModels.booleanOn': 'On',
  'settings.specializedModels.booleanOff': 'Off',
  'settings.specializedModels.jsonInvalid': 'Invalid JSON: {error}',
  'settings.specializedModels.decision': 'Decision model',
  'settings.specializedModels.decisionHelp':
    'Answers the questions of the classify Tool: a probability of yes, one of the given options, or a level on a scale.',
  'settings.specializedModels.decisionYesNo': 'Yes/no',
  'settings.specializedModels.decisionChoice': 'Choice',
  'settings.specializedModels.decisionScore': 'Score',
  'settings.specializedModels.decisionInputLimit':
    'Input: up to {count} tokens',
  'settings.specializedModels.decisionQuestionLimit':
    'Questions: up to {count}',
  'settings.specializedModels.decisionChoiceLimit': 'Choices: up to {count}',
  'settings.specializedModels.decisionLevelLimit': 'Levels: up to {count}',
  'settings.specializedModels.decisionInputPrice': '{price} / 1M input tokens',
  'settings.providers.title': 'Providers',
  'settings.providers.noneConnected':
    'No providers connected yet. Add one to make its models available.',
  'settings.providers.modelCount': '{count} Models',
  'settings.providers.modelCountOne': '1 Model',
  'settings.providers.billingInfoAria': 'Billing for {provider}',
  'settings.providers.unreachableHint':
    'Start the local server; its Models appear automatically.',
  'settings.providers.endpoint': 'Endpoint',
  'settings.providers.modelDb.title': 'Model list',
  'settings.providers.modelDb.description':
    'Fetch new Models after a Provider releases them.',
  'settings.providers.modelDb.help':
    'Fetches the current Model lists from your connected Providers and the public Model catalog. Run it when a Provider ships new Models.\n\nYour hand-maintained Model overrides are never changed.',
  'settings.providers.refreshModels': 'Update Model list',
  'settings.providers.refreshModelsAria': 'Update Model list',
  'settings.providers.refreshingModels': 'Updating…',
  'settings.providers.refreshSuccess':
    'Model list updated: {providerCount} providers, {count} models available.',
  'settings.providers.refreshError': 'Model list could not be updated.',
  'settings.providers.refreshPartial':
    'Some providers could not be reached and were skipped: {providers}.',
  'settings.providers.connect': 'Connect',
  'settings.providers.disconnect': 'Disconnect',
  'settings.providers.keyConfigured': 'API key configured',
  'settings.providers.keyConfiguredHint': 'This Connection has an API key.',
  'settings.providers.connected': 'Connected',
  'settings.providers.disabledChip': 'Disabled',
  'settings.providers.notReachableChip': 'Not reachable',
  'settings.providers.connectedHint': 'Enabled and ready to send requests.',
  'settings.providers.external.setupHelp':
    'Install the program required by {provider} and sign in on the vBot server computer, under the same operating-system account. Then check the login here.',
  'settings.providers.external.installGuide': 'Installation guide',
  'settings.providers.external.checkLogin': 'Check login and connect',
  'settings.providers.external.status.ready': '{provider} is ready.',
  'settings.providers.external.status.loggedOut':
    'Sign in on the server computer, then check {provider} again.',
  'settings.providers.external.status.apiBilling':
    '{provider} is using API or cloud billing. Sign in with a subscription and remove conflicting API or cloud credentials from the server environment.',
  'settings.providers.external.status.subscriptionUnconfirmed':
    '{provider} did not confirm a subscription for this login. Sign in with your subscription account on the vBot server and check again.',
  'settings.providers.external.status.incompatible':
    'Update the program required by {provider} on the server computer, then check again.',
  'settings.providers.external.status.missing':
    'The program required by {provider} was not found. Install it on the server computer, then check the login again.',
  'settings.providers.external.status.busy':
    '{provider} has no free process slots. Check again after an active Run finishes.',
  'settings.providers.external.status.unavailable':
    '{provider} could not be checked. Check the server installation and login, then try again.',
  'settings.providers.external.status.notChecked':
    '{provider} has not been checked yet.',
  'settings.providers.external.status.disabled':
    '{provider} is disabled in vBot. Its external login is unchanged.',
  'settings.providers.external.notCheckedChip': 'Not checked',
  'settings.providers.external.notCheckedHint':
    'Enabled; the external login has not been checked yet.',
  'settings.providers.claudeAgent.executable': 'Claude Code executable',
  'settings.providers.claudeAgent.executableHelp':
    'Path on the vBot server. Leave empty to search PATH and ~/.local/bin. VBOT_CLAUDE_PATH overrides this setting. Install the standalone CLI and run claude auth login; vBot does not use Claude Desktop’s private executable.',
  'settings.providers.claudeAgent.executablePlaceholder': 'Automatic discovery',
  'settings.providers.notReachableChipHint':
    'vBot could not reach this Connection’s server at its last check.',
  'settings.providers.notUsableChipHint':
    'No account has a usable credential: a key is empty or a sign-in is no longer valid.',
  'settings.providers.disabledChipHint':
    'Turned off: vBot offers none of its Models and sends it no requests.',
  'settings.providers.enable': 'Enable',
  'settings.providers.enableAria': 'Enable connection {id}',
  'settings.providers.disable': 'Disable',
  'settings.providers.disableAria': 'Disable connection {id}',
  'settings.providers.detailsAria': 'Details for {id}',
  'settings.providers.disabledDescription':
    'Not used or probed until you enable it.',
  'settings.providers.enabledReachableToast':
    '{connection} enabled — endpoint reachable, model catalog refreshed.',
  'settings.providers.enabledUnreachableToast':
    '{connection} enabled, but the endpoint is not reachable. Start the service and its models appear automatically.',
  'settings.providers.disabledToast': '{connection} disabled.',
  'settings.providers.toggleError': 'Provider connection could not be updated.',
  'settings.providers.connectError':
    'Provider connection could not be started.',
  'settings.providers.disconnectError':
    'Provider connection could not be disconnected.',
  'settings.providers.oauthTokenHelp':
    'This sign-in cannot be started or changed here. vBot keeps its token encrypted in the Secret Store on the server.',
  'settings.providers.localContext.title': 'Context windows',
  'settings.providers.localContext.help':
    'The context window vBot budgets against and requests from the local server per call.\n\nLeave a field empty to use the default of 32k tokens, capped at the Model maximum.',
  'settings.providers.localContext.inputLabel': 'Context window for {model}',
  'settings.providers.localContext.maxHint': 'max {max}',
  'settings.providers.localContext.invalidValue':
    'Context window must be a positive whole number',
  'settings.providers.openrouter.title': 'Routing',
  'settings.providers.openrouter.help':
    'Choose which upstream providers OpenRouter may use. vBot sends a stable Session identifier so OpenRouter can apply Sticky Routing.\n\nSticky Routing is best effort. To prevent provider switches, allow one exact endpoint and turn provider fallbacks off.',
  'settings.providers.openrouter.helpAria': 'About OpenRouter routing',
  'settings.providers.openrouter.summary.automatic': 'Automatic',
  'settings.providers.openrouter.summary.allowed': 'Allowed providers only',
  'settings.providers.openrouter.summary.ordered': 'Preferred order',
  'settings.providers.openrouter.scopeLabel': 'Scope',
  'settings.providers.openrouter.scopeHelp':
    'Global routing applies to every OpenRouter model unless that model has an override.',
  'settings.providers.openrouter.globalScope': 'Global routing',
  'settings.providers.openrouter.modelSearch': 'Find an OpenRouter model…',
  'settings.providers.openrouter.modelOverride': 'Model override',
  'settings.providers.openrouter.modelOverrideOn':
    'This model has its own routing policy. Global blocks still apply.',
  'settings.providers.openrouter.modelOverrideOff':
    'This model inherits the global routing policy.',
  'settings.providers.openrouter.modelOverrideAria':
    'Use a routing override for {model}',
  'settings.providers.openrouter.modeLabel': 'Routing mode',
  'settings.providers.openrouter.mode.automatic':
    'Automatic (OpenRouter managed)',
  'settings.providers.openrouter.mode.allowed': 'Only allowed providers',
  'settings.providers.openrouter.mode.ordered': 'Preferred provider order',
  'settings.providers.openrouter.orderWarning':
    'A manual order overrides Sticky Routing and turns off automatic cache affinity.',
  'settings.providers.openrouter.preferredProviders': 'Provider priority',
  'settings.providers.openrouter.allowedProviders': 'Allowed providers',
  'settings.providers.openrouter.blockedProviders': 'Blocked providers',
  'settings.providers.openrouter.blockedProvidersModel':
    'Additionally blocked for this model',
  'settings.providers.openrouter.addProvider': 'Add provider…',
  'settings.providers.openrouter.blockProvider': 'Block provider…',
  'settings.providers.openrouter.providerSearch': 'Find a provider…',
  'settings.providers.openrouter.customProvider': 'Custom provider slug',
  'settings.providers.openrouter.customProviderHelp':
    'Use an exact endpoint tag such as google-vertex/europe when it is not in the fetched list.',
  'settings.providers.openrouter.customProviderPlaceholder':
    'google-vertex/europe',
  'settings.providers.openrouter.block': 'Block',
  'settings.providers.openrouter.select': 'Select',
  'settings.providers.openrouter.moveUp': 'Move {provider} up',
  'settings.providers.openrouter.moveDown': 'Move {provider} down',
  'settings.providers.openrouter.removeProvider': 'Remove {provider}',
  'settings.providers.openrouter.unblockProvider': 'Unblock {provider}',
  'settings.providers.openrouter.invalidSlug':
    'Enter a valid OpenRouter provider slug.',
  'settings.providers.openrouter.providerRequired':
    '{scope} needs at least one provider for this routing mode.',
  'settings.providers.openrouter.providerConflict':
    '{provider} is both selected and blocked in {scope}.',
  'settings.providers.openrouter.fallbacks': 'Provider fallbacks',
  'settings.providers.openrouter.fallbacksDescription':
    'When off, OpenRouter fails the request instead of using a backup.',
  'settings.providers.openrouter.fallbacksAria':
    'Allow OpenRouter provider fallbacks',
  'settings.providers.openrouter.saveError':
    'OpenRouter routing settings could not be saved.',
  'settings.providers.device_flow.title': 'Connect {provider}',
  'settings.providers.device_flow.instructions':
    'Enter this code at the link below:',
  'settings.providers.device_flow.copy_aria': 'Copy device code {code}',
  'settings.providers.device_flow.copied': 'Copied',
  'settings.providers.device_flow.copy_success': 'Device code copied.',
  'settings.providers.device_flow.copy_error':
    'Device code could not be copied.',
  'settings.providers.device_flow.waiting':
    'Waiting for {provider} authorization…',
  'settings.providers.device_flow.success_toast':
    '{provider} connected successfully',
  'settings.providers.device_flow.error_toast':
    'Authorization failed or timed out',
  'settings.providers.replaceKey': 'Replace key…',
  'settings.providers.accounts.defaultLabel': 'Default',
  'settings.providers.accounts.notUsable': 'Not usable',
  'settings.providers.accounts.source.processEnv': 'Environment variable',
  'settings.providers.accounts.source.dataDir': 'Secret Store',
  'settings.providers.accounts.source.oauth': 'OAuth sign-in',
  'settings.providers.accounts.variable': 'Variable',
  'settings.providers.accounts.sourceHint.processEnv':
    'Read from the environment of the vBot server process. Change or remove it where the server is started.',
  'settings.providers.accounts.sourceHint.dataDir':
    'Stored encrypted in vBot’s Secret Store on the server.',
  'settings.providers.accounts.sourceHint.oauth':
    'Signed in with the Provider; vBot stores and refreshes the token.',
  'settings.providers.accounts.notUsableKey':
    'Its credential variable is empty.',
  'settings.providers.accounts.notUsableOAuth':
    'Its saved sign-in is no longer valid.',
  'settings.providers.accounts.addButton': 'Add account…',
  'settings.providers.accounts.nameLabel': 'Account',
  'settings.providers.accounts.nameHint':
    'Optional. Only needed when you add more than one account.',
  'settings.providers.accounts.invalidId':
    'Account names use 1–32 lowercase letters, digits, or underscores and start with a letter or digit.',
  'settings.providers.accounts.removeEnvHint':
    'This credential comes from the process environment and cannot be removed here.',
  'settings.providers.removeKeySuccess': 'API key removed.',
  'settings.providers.removeKeyError': 'API key could not be removed.',
  'settings.providers.removeKeyStillEnv':
    'Key removed, but the process environment still provides a credential.',
  'settings.providers.add.button': 'Add provider',
  'settings.providers.add.connectionButton': 'Add connection',
  'settings.providers.add.title': 'Add provider',
  'settings.providers.add.chooseProvider': 'Choose a provider to connect.',
  'settings.providers.add.search': 'Search providers…',
  'settings.providers.add.noMatch': 'No provider matches “{query}”.',
  'settings.providers.add.chooseMethod': 'Choose how to connect {provider}.',
  'settings.providers.add.allConnected':
    'All available providers are already connected.',
  'settings.providers.add.methodApiKey': 'API key',
  'settings.providers.add.methodApiKeyDescription':
    'Paste a static API key; vBot stores it encrypted on the server.',
  'settings.providers.add.methodOAuth': 'Sign in (OAuth)',
  'settings.providers.add.methodOAuthDescription':
    'Authorize vBot through the provider account in a browser.',
  'settings.providers.add.apiKeyLabel': 'API key',
  'settings.providers.add.apiKeyPlaceholder': 'Paste the API key…',
  'settings.providers.add.apiKeyHint':
    'Stored as {credentialKey} in vBot’s encrypted Secret Store. A {credentialKey} set in the server environment takes precedence.',
  'settings.providers.add.keyVerified':
    '{provider} accepted the API key. The key is saved.',
  'settings.providers.add.checkingKey': 'Checking API key…',
  'settings.providers.add.keyRejected':
    'The Provider rejected this API key. Check the key and try again.',
  'settings.providers.add.keyUnavailable':
    'The Provider could not confirm this key. Retry the check or save it as unverified.',
  'settings.providers.add.keyUnsupported':
    'This endpoint cannot verify API keys. You can save the key as unverified.',
  'settings.providers.add.keyOverridden':
    'This Account uses an environment variable. Update the key in the server environment.',
  'settings.providers.add.saveUnchecked': 'Save unverified key',
  'settings.providers.add.keySavedUnchecked':
    'API key saved. Provider access is unverified.',
  'settings.providers.add.saveKey': 'Save key',
  'settings.providers.add.keyError': 'API key could not be saved.',
  'settings.providers.add.oauthIntro':
    'Click Connect to begin. vBot then shows a code to enter at {provider} in your browser.',
  'settings.providers.add.localUnreachable':
    '{provider} was added, but is not reachable.',
  'settings.providers.add.localSuccess': '{provider} added successfully.',
  'settings.providers.add.localError': 'Provider could not be added.',
  'settings.providers.add.methodLocal': 'Local',
  'settings.providers.add.methodLocalDescription':
    'Connect to the local endpoint without credentials.',
  'settings.providers.add.localIntro':
    'Add the local endpoint. Models are discovered now and loaded only when used.',
  'settings.providers.add.localSubmit': 'Add provider',
  'settings.providers.custom.addButton': 'Add custom',
  'settings.providers.custom.addTitle': 'Add custom provider',
  'settings.providers.custom.editTitle': 'Edit custom provider',
  'settings.providers.custom.intro':
    'Connect an OpenAI-compatible endpoint you control and describe its Models.',
  'settings.providers.custom.connectionTitle': 'Connection',
  'settings.providers.custom.id': 'Provider id',
  'settings.providers.custom.idHint':
    'Stable id used in Model references, for example local-ai.',
  'settings.providers.custom.name': 'Name',
  'settings.providers.custom.adapter': 'Adapter',
  'settings.providers.custom.adapterOpenAiCompatible': 'OpenAI compatible',
  'settings.providers.custom.auth': 'Authentication',
  'settings.providers.custom.authMethod': 'Method',
  'settings.providers.custom.authApiKey': 'Bearer API key',
  'settings.providers.custom.authNone': 'No API key',
  'settings.providers.custom.baseUrl': 'Endpoint URL',
  'settings.providers.custom.baseUrlHint':
    'Include the API prefix, for example /v1.',
  'settings.providers.custom.baseUrlPlaceholder': 'http://127.0.0.1:8080/v1',
  'settings.providers.custom.modelsEndpoint': 'Model discovery path',
  'settings.providers.custom.modelsEndpointHint':
    'Optional. Leave empty to use manual Models only.',
  'settings.providers.custom.modelsEndpointPlaceholder': '/models',
  'settings.providers.custom.modelsTitle': 'Manual Models',
  'settings.providers.custom.modelsHint':
    'Describe Models the endpoint does not list, or correct the facts of listed ones. A manual Model overrides a discovered Model with the same wire id.',
  'settings.providers.custom.modelsHintAria': 'About manual Models',
  'settings.providers.custom.addModel': 'Add Model',
  'settings.providers.custom.noModels':
    'No manual Models. Discovered Models appear without one.',
  'settings.providers.custom.modelId': 'Wire id',
  'settings.providers.custom.modelIdHint': 'The Model id the endpoint expects.',
  'settings.providers.custom.modelNumber': 'Model {number}',
  'settings.providers.custom.modelName': 'Display name',
  'settings.providers.custom.modelContext': '{tokens} context',
  'settings.providers.custom.modelDetailsAria': 'Details for {model}',
  'settings.providers.custom.modelHasErrors':
    'Some fields of this Model need fixing.',
  'settings.providers.custom.removeModel': 'Remove Model',
  'settings.providers.custom.contextWindow': 'Context window',
  'settings.providers.custom.maxOutput': 'Max output tokens',
  'settings.providers.custom.capabilities': 'Capabilities',
  'settings.providers.custom.inputModalities': 'Input modalities',
  'settings.providers.custom.inputModalitiesHint':
    'Comma-separated: text, image, audio, file, video',
  'settings.providers.custom.outputModalities': 'Output modalities',
  'settings.providers.custom.outputModalitiesHint':
    'Comma-separated: text, image, speech, transcription, embeddings',
  'settings.providers.custom.taskTypes': 'Task types',
  'settings.providers.custom.taskTypesHint': 'Optional, comma-separated.',
  'settings.providers.custom.parameters': 'Supported parameters',
  'settings.providers.custom.parametersHint':
    'Optional, comma-separated wire names.',
  'settings.providers.custom.voices': 'Supported voices',
  'settings.providers.custom.voicesHint':
    'Optional, comma-separated voice ids.',
  'settings.providers.custom.tools': 'Tools',
  'settings.providers.custom.vision': 'Vision',
  'settings.providers.custom.jsonMode': 'JSON mode',
  'settings.providers.custom.reasoning': 'Reasoning',
  'settings.providers.custom.capabilityAria': '{capability} for {model}',
  'settings.providers.custom.validationIdRequired': 'Enter a Provider id.',
  'settings.providers.custom.validationId':
    'Use lowercase letters and digits in hyphen-separated segments.',
  'settings.providers.custom.validationName': 'Enter a Provider name.',
  'settings.providers.custom.validationBaseUrl':
    'Enter an absolute HTTP(S) endpoint URL.',
  'settings.providers.custom.validationModelId':
    'Enter a wire id without "::".',
  'settings.providers.custom.validationDuplicateModel':
    'Another Model already uses this wire id.',
  'settings.providers.custom.validationPositiveInteger':
    'Enter a positive whole number.',
  'settings.providers.custom.advancedTitle': 'Advanced',
  'settings.providers.custom.wireTitle': 'Wire profile',
  'settings.providers.custom.wireIntro':
    'How this endpoint expects reasoning and request fields.',
  'settings.providers.custom.wireStateCustom': 'Custom',
  'settings.providers.custom.wireStateDefault': 'Defaults',
  'settings.providers.custom.wireWhen':
    'Leave it empty to use the OpenAI Chat Completions defaults. Fill it in when reasoning has no effect, its text does not appear, or the endpoint rejects a request field.',
  'settings.providers.custom.wireLabel': 'Wire profile JSON',
  'settings.providers.custom.wireHint':
    'A JSON object with "defaults" for every Model, "rules" for the Models a "when" condition matches (for example "when": {"prefix": "qwen"}) with their values under "set", and "models" with a "set" per Model id.\n\nModel entries win over rules, rules over defaults. Empty removes the profile.',
  'settings.providers.custom.wireHintAria': 'About the wire profile format',
  'settings.providers.custom.wirePlaceholder':
    '{\n  "defaults": {\n    "reasoning": {"dialect": "thinking_toggle"},\n    "response": {"reasoning_fields": ["reasoning_content"]}\n  }\n}',
  'settings.providers.custom.wireFieldsTitle': 'Field reference',
  'settings.providers.custom.wireFieldDialect':
    'How an effort is sent. reasoning_effort (the default) sends "reasoning_effort": "high"; thinking_toggle sends "thinking": {"type": "enabled"} or {"type": "disabled"}; thinking_toggle_with_effort sends reasoning_effort for a level and the thinking switch otherwise; chat_template_kwargs sends "chat_template_kwargs": {"enable_thinking": true} or false, as vLLM and SGLang read it; openrouter_reasoning sends a "reasoning" object; none sends nothing.',
  'settings.providers.custom.wireFieldLevels':
    'The effort levels the endpoint accepts, for example ["low", "high"]. Other efforts snap to an accepted level.',
  'settings.providers.custom.wireFieldOff':
    'What the effort none sends: auto, omit, enabled, lowest or a level.',
  'settings.providers.custom.wireFieldUnset':
    'What is sent when no effort is chosen: omit, enabled or a level.',
  'settings.providers.custom.wireFieldSupported':
    'A Model without the Reasoning capability never gets reasoning fields, whatever "defaults" says. Turn the capability on, or set "reasoning": {"supported": true} in a rule or Model entry.',
  'settings.providers.custom.wireFieldResponse':
    'The response fields that carry reasoning text, in the order vBot checks them, for example ["reasoning_content"].',
  'settings.providers.custom.wireFieldHistory':
    'The message field that sends earlier reasoning back with the conversation, for example "reasoning_content".',
  'settings.providers.custom.wireFieldScope':
    'The turns whose reasoning is sent back: none, current_run, tool_turns or full_history.',
  'settings.providers.custom.wireFieldFidelity':
    'The kind of reasoning state sent back: meta_preferred, meta_only or readable_only.',
  'settings.providers.custom.wireFieldOutputLimit':
    'The field that limits output: max_tokens or max_completion_tokens.',
  'settings.providers.custom.wireFieldParameters':
    'Rules per request parameter, for example "temperature": {"mode": "drop"}.',
  'settings.providers.custom.wireInvalidJson':
    'The wire profile is not valid JSON: {detail}',
  'settings.providers.custom.wireNotObject':
    'The wire profile must be a JSON object.',
  'settings.providers.custom.wireIssues':
    'vBot would ignore these wire profile entries. Fix or remove them:',
  'settings.providers.custom.wireIssuesHint':
    'Check the wire profile entries listed under Advanced.',
  'settings.providers.custom.saved': 'Custom Provider saved.',
  'settings.providers.custom.saveError': 'Custom Provider could not be saved.',
  'settings.providers.custom.changedElsewhere':
    'This Custom Provider was changed elsewhere after you opened it. Close and reopen it to edit the current version.',
  'settings.providers.custom.deleted': 'Custom Provider deleted.',
  'settings.providers.custom.deleteError':
    'Custom Provider could not be deleted.',
  'settings.providers.custom.deleteTitle': 'Delete custom provider “{name}”?',
  'settings.providers.custom.deleteBody':
    'Its stored API keys are removed too. Model references to it stay but become unavailable.',
  'settings.channels.title': 'Channels',
  'settings.providers.connectedCount': '{count} configured',
  'settings.channels.add': 'Add channel',
  'settings.channels.count': '{count} configured',
  'settings.channels.edit': 'Edit channel {id}',
  'settings.channels.enableAria': 'Enable channel {id}',
  'settings.channels.delete': 'Delete channel {id}',
  'settings.channels.id': 'Channel ID',
  'settings.channels.platform': 'Platform',
  'settings.channels.platform.telegram': 'Telegram',
  'settings.channels.platform.discord': 'Discord',
  'settings.channels.platform.slack': 'Slack',
  'settings.channels.platform.mattermost': 'Mattermost',
  'settings.channels.platform.whatsapp': 'WhatsApp',
  'settings.channels.platform.email': 'Email',
  'settings.channels.platform.help':
    'Changing the platform of an existing Channel clears its own identity and group access, because user and group IDs from one platform mean nothing on another.',
  'settings.channels.agent': 'Agent',
  'settings.channels.agent.placeholder': 'Select agent',
  'settings.channels.agent.none': 'No agents available',
  'settings.channels.agent.required': 'Select an agent before saving.',
  'settings.channels.dm_scope': 'DM scope',
  'settings.channels.dm_scope.per_conversation': 'Per conversation',
  'settings.channels.dm_scope.main': 'Main',
  'settings.channels.dm_scope.per_peer': 'Per peer',
  'settings.channels.dm_scope.per_account_channel_peer':
    'Per account + channel + peer',
  'settings.channels.token_env_var': 'Token env var',
  'settings.channels.token_env_var.help':
    'Name of the variable that holds the bot token; only the name goes here. vBot reads it from the server environment, or else from its encrypted Secret Store, where vbot channel token set <channel-id> --stdin saves a token.',
  'settings.channels.idHelp': 'A name you choose; it cannot be changed later.',
  'settings.channels.dm_scope.help':
    'How direct messages are grouped into Sessions.\n\nPer conversation: one Session per chat.\n\nMain: all DMs share one Session.\n\nPer peer: one Session per person.\n\nPer account + channel + peer: one Session per chat and person.\n\nGroup chats always share one Session per group, regardless of this setting.',
  'settings.channels.allowed_chat_ids.help':
    'The chats that may send messages to this Channel, separated by commas. An empty list allows nobody. WhatsApp accepts only self, your own chat.\n\nMessages from other chats are rejected and listed under Blocked chats in the Channel row, where Allow adds the chat to this list.',
  'settings.channels.allowed_chat_ids': 'Allowed chat IDs',
  'settings.channels.allowed_chat_ids.description':
    'Separate IDs with commas. An empty list allows nobody.',
  'settings.channels.allowed_chat_ids.placeholder': '12345, -1009876543210',
  'settings.channels.running': 'Running',
  'settings.channels.stopped': 'Stopped',
  'settings.channels.failed': 'Failed',
  'settings.channels.empty': 'No Channels yet',
  'settings.channels.emptyHint':
    'Talk to your Agents from Telegram, Discord, Slack, Mattermost, WhatsApp or email.',
  'settings.channels.delete_confirm_title': 'Delete channel “{id}”?',
  'settings.channels.delete_confirm':
    'vBot stops listening on it and removes its configuration.',
  'settings.channels.createSuccess': 'Channel created.',
  'settings.channels.enableSuccess': 'Channel enabled.',
  'settings.channels.disableSuccess': 'Channel disabled.',
  'settings.channels.deleteSuccess': 'Channel deleted.',
  'settings.channels.memberTools.default': 'Default Tools for members',
  'settings.channels.memberTools.title': 'Tools for members',
  'settings.channels.memberTools.channelSelection': 'Channel’s Tools',
  'settings.channels.memberTools.inherited': 'Inherited from Channel',
  'settings.channels.memberTools.custom': 'Own selection',
  'settings.channels.memberTools.none': 'None',
  'settings.channels.memberTools.selected': 'Selected Tools',
  'settings.channels.memberTools.all': 'All Agent Tools',
  'settings.channels.memberTools.effective': 'Member access: {tools}',
  'settings.channels.memberTools.help':
    'Members can use these Tools only if the Agent also has access. Companion Tools follow their selected Tool. Removing access applies to the next Tool call; added access applies to new messages. Commands and Run buttons require an admin.',
  'settings.channels.access.title': 'Group access',
  'settings.channels.access.help':
    'Groups where this Channel has seen messages, with the people who wrote there.\n\nAdmins can use commands and the Agent’s Tools. Member Tools follow the Channel default unless the group sets its own selection.\n\nThis is me marks your own account on this platform. It is an admin in every group and cannot be demoted.',
  'settings.channels.access.helpAria': 'About group access',
  'settings.channels.access.identity': 'Own identity',
  'settings.channels.access.identitySuccess': 'Own identity updated.',
  'settings.channels.access.roleSuccess': 'Group role updated.',
  'settings.channels.access.empty': 'No groups seen yet.',
  'settings.channels.access.group': 'Group',
  'settings.channels.access.noParticipants': 'No seen participants.',
  'settings.channels.access.admin': 'Admin',
  'settings.channels.access.member': 'Member',
  'settings.channels.access.me': 'Me',
  'settings.channels.access.thisIsMe': 'This is me',
  'settings.channels.access.thisIsMeAria': 'Use {name} as own identity',
  'settings.channels.access.makeAdmin': 'Make admin',
  'settings.channels.access.makeMember': 'Make member',
  'settings.channels.access.makeAdminAria': 'Make {name} an admin',
  'settings.channels.access.makeMemberAria': 'Make {name} a member',
  'settings.channels.denied.allowSuccess': 'Chat allowed.',
  'settings.channels.denied.group': 'Group',
  'settings.channels.denied.direct': 'Direct',
  'settings.channels.denied.title': 'Blocked chats',
  'settings.channels.denied.help':
    'Recent messages from chats that are not in Allowed chat IDs. Allow adds the chat to the list.\n\nThe list is kept only while the Channel runs.',
  'settings.channels.denied.helpAria': 'About blocked chats',
  'settings.channels.denied.allowAria': 'Allow chat {id}',
  'settings.channels.denied.allow': 'Allow',
  'settings.channels.app_token_env': 'App token env var',
  'settings.channels.app_token_help':
    'Slack needs a second token for Socket Mode. Enter the name of the variable holding the xapp token with connections:write permission.',
  'settings.channels.server_url': 'Mattermost server URL',
  'settings.channels.email.address': 'Email address',
  'settings.channels.email.trusted_authserv_ids':
    'Trusted authentication servers',
  'settings.channels.email.trusted_authserv_ids.description':
    'Comma-separated authserv-id values confirmed by your receiving mail server administrator. That server must remove forged results claiming these names. An empty list authenticates no sender.',
  'settings.channels.email.username': 'Login name',
  'settings.channels.email.username.description':
    'Leave empty when it is the email address.',
  'settings.channels.email.imap_host': 'IMAP server',
  'settings.channels.email.imap_port': 'IMAP port',
  'settings.channels.email.smtp_host': 'SMTP server',
  'settings.channels.email.smtp_port': 'SMTP port',
  'settings.channels.email.smtp_security': 'SMTP security',
  'settings.channels.email.smtp_security.auto': 'Automatic (SSL on port 465)',
  'settings.channels.email.smtp_security.ssl': 'SSL',
  'settings.channels.email.smtp_security.starttls': 'STARTTLS',
  'settings.channels.email.folders': 'Folders',
  'settings.channels.email.folders.description':
    'Folders to watch, separated by commas. vBot never marks, moves or deletes mails.',
  'settings.channels.email.require_sender_authentication':
    'Require verified From domains',
  'settings.channels.email.require_sender_authentication.help':
    'Start a conversation only when a trusted receiving server verifies the From domain using DKIM or DMARC. The individual mailbox remains unverified. Cron From filters use the trusted authentication servers independently of this setting.',
  'settings.channels.email.allowed': 'Allowed senders',
  'settings.channels.email.allowed.description':
    'Separate addresses with commas. An empty list answers nobody.',
  'settings.channels.email.allowed.help':
    'Mails from these addresses start a conversation with the Agent, one per sender. Other mails, automatic replies and mailing lists start none; Cron jobs with an email trigger can act on them.\n\nAn allowed sender whose mail was not verified is listed under Blocked chats.',
  'settings.channels.email.password_env_var': 'Password env var',
  'settings.channels.email.password_env_var.help':
    'Name of the variable that holds the mail account’s password, usually an app password from the provider’s security settings; only the name goes here. vBot reads it from the server environment, or else from its encrypted Secret Store, where vbot channel token set <channel-id> --stdin saves it. Outlook.com and Microsoft 365 need OAuth2 sign-in, which vBot does not support.',
  'settings.channels.whatsapp.help':
    'Link your existing WhatsApp account and talk to vBot in your self chat: send a message to yourself to reach this Channel’s Agent. Other conversations cannot trigger Runs.\n\nThis uses an unofficial linked-device connection; WhatsApp may restrict the account.\n\nRequires Node.js 22 or newer on the vBot server.',
  'settings.channels.whatsapp.helpAria': 'About WhatsApp linking',
  'settings.channels.whatsapp.risk':
    'Unofficial connection; WhatsApp may restrict the account.',
  'settings.channels.whatsapp.notInstalled':
    'WhatsApp support is not installed yet.',
  'settings.channels.whatsapp.disableForSetup':
    'Disable this Channel to install WhatsApp support, then connect it again.',
  'settings.channels.whatsapp.installing': 'Installing WhatsApp support…',
  'settings.channels.whatsapp.install': 'Install WhatsApp support',
  'settings.channels.whatsapp.connected': 'WhatsApp connected.',
  'settings.channels.whatsapp.accountChoice':
    'The previous account’s conversation and pending replies are on hold. Start a separate conversation or transfer the history and deliver its pending replies to the linked account.',
  'settings.channels.whatsapp.legacyChoice':
    'This Channel has history without a recorded WhatsApp account. Start a separate conversation or assign the history and deliver its pending replies to the linked account.',
  'settings.channels.whatsapp.separate': 'Start a separate conversation',
  'settings.channels.whatsapp.transfer': 'Transfer history and pending replies',
  'settings.channels.whatsapp.scan':
    'In WhatsApp, open Settings → Linked devices → Link a device, then scan this QR code.',
  'settings.channels.whatsapp.qr': 'WhatsApp device linking QR code',
  'settings.channels.whatsapp.waiting':
    'Connect to show a QR code or restore your linked device.',
  'settings.channels.whatsapp.connect': 'Connect WhatsApp',
  'settings.channels.whatsapp.repair': 'Link again with a new QR code',
  'settings.extensions.title': 'Extensions',
  'settings.extensions.count': '{count} discovered',
  'settings.extensions.empty': 'No extensions discovered.',
  'settings.extensions.statusFailed': 'Failed',
  'settings.extensions.statusOverridden': 'Overridden',
  'settings.extensions.overriddenBy': 'Overridden by your copy at {path}',
  'settings.extensions.waiting': 'Needs setup',
  'settings.extensions.waitingFor': 'Waiting for: {fields}',
  'settings.extensions.enableAria': 'Enable extension {name}',
  'settings.extensions.enableSuccess': 'Extension enabled.',
  'settings.extensions.disableSuccess': 'Extension disabled.',
  'settings.extensions.error': 'Error',
  'settings.extensions.warning': 'Warning',
  'settings.extensions.hooks': 'Hooks',
  'settings.extensions.tools': 'Tools',
  'settings.extensions.commands': 'Commands',
  'settings.extensions.recallBackends': 'Recall backends',
  'settings.extensions.startup': 'startup',
  'settings.extensions.shutdown': 'shutdown',
  'settings.extensions.detailsAria': 'Details for extension {name}',
  'settings.extensions.idTitle':
    'Extension id, used by the CLI and in settings.json',
  'settings.extensions.fieldAria': '{label} for extension {name}',
  'settings.extensions.numberInvalid': 'Enter a valid number.',
  'settings.extensions.secretSet': 'Set',
  'settings.extensions.secretUnset': 'Not set',
  'settings.extensions.secretSave': 'Save',
  'settings.extensions.secretClear': 'Clear',
  'settings.extensions.secretPlaceholder': 'Enter a new value',
  'settings.extensions.secretAria': 'Secret {label} for extension {name}',
  'settings.extensions.secretSaved': 'Secret saved.',
  'settings.extensions.secretCleared': 'Secret cleared.',
  'settings.extensions.reload': 'Reload extensions',
  'settings.extensions.reloadInfoAria': 'About reloading extensions',
  'settings.extensions.reloadSuccess': 'Extensions reloaded.',
  'settings.extensions.reloadHelp':
    'Rebuilds all extensions from disk — picks up code edits, new and removed extensions.',
  'settings.appearance.title': 'Appearance',
  'settings.appearance.language': 'Language',
  'settings.appearance.chatWidth.label': 'Chat width',
  'settings.appearance.chatWidth.description':
    'How wide the conversation runs on large screens. Comfortable keeps short lines for easy reading; Wide and Full width let text, code and Tool activity use more of the screen.',
  'settings.appearance.chatWidth.comfortable': 'Comfortable',
  'settings.appearance.chatWidth.wide': 'Wide',
  'settings.appearance.chatWidth.full': 'Full width',
  'settings.appearance.chatWorkingMode.label': 'Work details',
  'settings.appearance.chatWorkingMode.description':
    'How Thinking and Tool activity appear in Chat.',
  'settings.appearance.chatWorkingMode.help':
    'Normal shows each Thinking block and Tool call in the Chat as it happens.\n\nCompact folds each stretch of Thinking and Tool calls between the Agent’s messages into one line that says whether the Agent is still working there, how many Tool calls it made, which Tools it used, any failures and how long it took. The Agent’s messages always stay visible, and the line opens to show every step.',
  'settings.appearance.chatWorkingMode.normal': 'Normal',
  'settings.appearance.chatWorkingMode.compact': 'Compact',
  'settings.appearance.zoom.label': 'Zoom',
  'settings.appearance.zoom.description':
    'Scales everything in this Desktop app on this computer. Ctrl + Plus, Ctrl + Minus and Ctrl + mouse wheel change it too; Ctrl + 0 resets it.',
  'settings.appearance.zoom.level': '{percent}%',
  'settings.appearance.zoom.defaultLevel': '{percent}% (default)',
  'settings.language.en': 'English',
  'settings.voice.title': 'Voice',
  'settings.voice.aboutAria': 'About {name}',
  'settings.voice.transcriptionProfile': 'Transcription conversion profile',
  'settings.voice.transcriptionProfileLabel': 'Conversion profile',
  'settings.voice.transcriptionProfileHelp':
    'Used only when a transcription Provider needs a different format or a smaller file. Supported original recordings are sent unchanged. Local speech recognition decodes the original recording directly at 16 kHz and ignores this profile.\n\nThe recommended preset uses 16 kHz WAV. The 48 kHz FLAC preset preserves a higher source sample rate when available. Custom lets you choose the format and sample rate.',
  'settings.voice.transcriptionProfileCompatibility':
    '16 kHz WAV (recommended)',
  'settings.voice.transcriptionProfileHighQuality': '48 kHz FLAC',
  'settings.voice.transcriptionProfileCustom': 'Custom',
  'settings.voice.transcriptionFormat': 'Format',
  'settings.voice.transcriptionFormatHelp':
    'For conversion only: mono, signed 16-bit audio. WAV is widely supported; FLAC stores the converted audio losslessly in smaller files.',
  'settings.voice.transcriptionFormatWav': 'WAV (PCM16)',
  'settings.voice.transcriptionFormatFlac': 'FLAC (lossless PCM16)',
  'settings.voice.transcriptionSampleRate': 'Sample rate',
  'settings.voice.transcriptionSampleRateHelp':
    'For conversion only. 16 kHz is the speech-focused default. A higher rate can retain more detail from a higher-rate source, but cannot restore detail missing from the recording.',
  'settings.voice.transcriptionSampleRate16': '16 kHz (recommended for speech)',
  'settings.voice.enabled': 'Wakeword listening',
  'settings.voice.enabledHelp':
    'Listens on this device for wake phrases that send a spoken command to an Agent or start Live voice.\n\nWhile listening is on, microphone audio is analyzed continuously on this device. Nothing is sent unless a wake phrase matches. After a match, the command recording, including up to 320 ms of audio from just before the phrase was detected, is sent to the Speech to text Model for transcription.\n\nTo discard a command, say “abbrechen” or “vergiss es” at the end of the same recording; no Run starts.',
  'settings.voice.desktopUpdateRequired':
    'Update the vBot Desktop app to use Voice with this server.',
  'settings.voice.phraseLimit': '{count} of {max} phrases active',
  'settings.voice.phraseNotReady': 'Not ready',
  'settings.voice.phraseUnavailable': 'Not installed',
  'settings.voice.overlapWarning':
    '“{name}” can also be heard as {others}, which does something else. Give them the same action or keep only one of them active.',
  'settings.voice.actionCommand': 'Send a command',
  'settings.voice.actionLiveToggle': 'Start or end Live voice',
  'settings.voice.actionLiveStart': 'Start Live voice',
  'settings.voice.phraseAgent': 'Agent',
  'settings.voice.phraseAgentAria': 'Agent for {name}',
  'settings.voice.agentUnavailable': 'Not on this server',
  'settings.voice.phraseSession': 'Session',
  'settings.voice.phraseSessionAria': 'Session for {name}',
  'settings.voice.calibrate': 'Tune sensitivity',
  'settings.voice.calibrateAria': 'Tune sensitivity for {name}',
  'settings.voice.defaultAgent': 'Default Agent',
  'settings.voice.defaultAgentDescription':
    'For phrases without an Agent of their own.',
  'settings.voice.defaultAgentHelp':
    'Receives the spoken commands of phrases that name no Agent of their own.\n\nThis choice applies to the server this Desktop app is connected to.',
  'settings.voice.noDefaultAgent': 'None',
  'settings.voice.defaultSession': 'Default Session behavior',
  'settings.voice.defaultSessionHelp':
    'Whether spoken commands continue the Agent’s active Session or start a new one each time, unless a phrase chooses otherwise.',
  'settings.voice.activeMicrophone': 'Microphone in use',
  'settings.voice.echoOff': 'Off',
  'settings.voice.echoOffDetail':
    'Speaker output can trigger wake phrases and end up in command recordings. Turn echo cancellation on under Microphone.',
  'settings.voice.echoStarting': 'Starting',
  'settings.voice.echoStartingDetail':
    'Echo cancellation is still loading. Until it is ready, the microphone signal is used unprocessed.',
  'settings.voice.echoActive': 'Active',
  'settings.voice.echoNoReference': 'No speaker signal',
  'settings.voice.echoNoReferenceDetail':
    'The Desktop cannot capture the speaker output, so the microphone signal is used unprocessed.',
  'settings.voice.echoUnavailable': 'Unavailable',
  'settings.voice.echoUnavailableDetail':
    'Echo cancellation is not installed in this Desktop app, so the microphone signal is used unprocessed.',
  'settings.voice.calibrationHeading': 'Tune sensitivity for “{name}”',
  'settings.voice.error.missingTarget':
    'Choose an Agent for this phrase or a default Agent for this server.',
  'settings.voice.error.targetUnavailable':
    'The chosen Agent no longer exists on this server. Choose another Agent.',
  'settings.voice.error.session':
    'vBot could not open the target Agent Session. Check the server connection and retry.',
  'settings.voice.error.configInvalid':
    'The Desktop rejected this Voice setting. Reload Voice settings and try again.',
  'settings.voice.error.modelActive':
    'This wake phrase is active. Deactivate it before removing its model.',
  'settings.voice.error.modelDeleteFailed':
    'The Desktop could not remove this wakeword model. Check the Desktop log and try again.',
  'settings.voice.error.calibrationUnavailable':
    'Calibration needs Voice listening with this wake phrase active. Wait until Voice is listening, then try again.',
  'settings.voice.error.calibrationInactive':
    'No calibration is running anymore. Start the calibration again.',
  'voice.state.idle': 'No active wakewords',
  'settings.voice.addWakeword': 'Add wakeword',
  'settings.voice.addWakewordShort': 'Add',
  'settings.voice.addAria': 'Add {name}',
  'settings.voice.addingWakeword': 'Adding…',
  'settings.voice.added': 'Added',
  'settings.voice.downloadAndAdd': 'Download & add',
  'settings.voice.downloadWakeword': 'Download',
  'settings.voice.downloadNeeded':
    'Download this wakeword to use it on this Desktop.',
  'settings.voice.selectionEmpty':
    'No wakewords selected. Add one from the catalog to get started.',
  'settings.voice.removeSelection': 'Remove from your wakewords',
  'settings.voice.removeSelectionAria': 'Remove {name} from your wakewords',
  'settings.voice.detectionSettings': 'Detection settings',
  'settings.voice.catalogTitle': 'Wakeword catalog',
  'settings.voice.catalogDescription':
    'Choose a phrase to listen for. Downloads stay on this Desktop and work offline.',
  'settings.voice.catalogSearch': 'Search wakewords',
  'settings.voice.catalogEmpty': 'No matching wakewords.',
  'settings.voice.communityModel': 'Community',
  'settings.voice.communityHelp':
    'Community models may respond differently to accents and background sound. You can tune sensitivity after adding a wakeword.',
  'settings.voice.included': 'Included',
  'settings.voice.languageEnglish': 'English',
  'settings.voice.modelSource': 'Source & license',
  'settings.voice.sourceAria': 'Source and license for {name}',
  'settings.voice.sourceFailed': 'The source page could not be opened.',
  'settings.voice.deleteAria': 'Delete imported model {name}',
  'settings.voice.error.modelSpace':
    'There is not enough free space on this Desktop to download the wakeword.',
  'settings.voice.error.modelDownloadFailed':
    'The wakeword could not be downloaded or verified. Check your connection and try again. Your selection has not changed.',
  'settings.voice.models': 'Your wakewords',
  'settings.voice.modelsHelp':
    'Turn on the phrases to listen for. Each active phrase has its own sensitivity and action: send a spoken command to an Agent, or start or end Live voice.\n\nSensitivity tuning is optional. It suggests a setting for an existing phrase using a short background check and a few repetitions. It does not train a new phrase or learn to recognize only your voice.',
  'settings.voice.modelImported': 'Imported',
  'settings.voice.modelToggleAria': 'Listen for {name}',
  'settings.voice.importModel': 'Import TFLite model',
  'settings.voice.importHelp':
    'Your own phrase needs a trained, compatible openWakeWord TFLite model. Importing adds that model; sensitivity tuning does not create one.',
  'settings.voice.removeModel': 'Remove imported model',
  'settings.voice.importSuccessActive':
    'Wakeword model imported and activated.',
  'settings.voice.importSuccessInactive':
    'Wakeword model imported. Activate it to listen for it.',
  'settings.voice.importTooLargeTitle': 'Wakeword model is too large.',
  'settings.voice.importTooLargeMessage':
    'Choose a TFLite model no larger than 20 MiB.',
  'settings.voice.importReadFailed': 'The wakeword model could not be read.',
  'settings.voice.deleteConfirmTitle': 'Delete wakeword model “{name}”?',
  'settings.voice.deleteConfirm':
    'vBot deletes its stored TFLite file from this Desktop.',
  'settings.voice.deleteSuccess': 'Wakeword model removed.',
  'settings.voice.sensitivity': 'Sensitivity',
  'settings.voice.sensitivityHelp':
    'Higher: fewer missed phrases, more false activations. Lower: fewer false activations, more missed phrases.',
  'settings.voice.calibrationOptional': 'Optional guided tuning',
  'settings.voice.calibrationNeedsListening':
    'Turn on wakeword listening and wait until the microphone is listening.',
  'settings.voice.calibrationAlreadyRunning':
    'Finish the current sensitivity tuning first.',
  'settings.voice.calibrationCommandBusy':
    'Wait for the current command recording to finish.',
  'settings.voice.modelAction': 'When heard',
  'settings.voice.modelActionAria': 'When {name} is heard',
  'settings.voice.sessionBehaviorActive': 'Use active Session',
  'settings.voice.sessionBehaviorNew': 'New Session each time',
  'settings.voice.calibrationNoiseInstruction':
    'Stay quiet for {seconds} seconds. Keep your usual background sounds while vBot checks for false matches.',
  'settings.voice.calibrationPhraseInstruction':
    'Say “{name}” once at your normal distance and volume. Then pause until the repetition count increases.',
  'settings.voice.calibrationPauseInstruction':
    'Phrase heard. Stay quiet for a moment so this repetition can finish.',
  'settings.voice.calibrationSettlingInstruction':
    'Pause briefly. Wait for the prompt before saying the phrase again.',
  'settings.voice.calibrationReviewInstruction':
    'This setting fits the repetitions just measured. Apply it, then check it in everyday use; a short test cannot guarantee there will be no false activations.',
  'settings.voice.calibrationPurpose':
    'Wake phrase actions are paused while tuning. This adjusts sensitivity only; it does not train a phrase or your voice. Nothing changes until you apply the suggestion.',
  'settings.voice.calibrationNoProgressHelp':
    'Count not increasing? Pause longer, then try again at a comfortable speaking volume. If the phrase still does not register, keep your current sensitivity and try a different phrase or microphone.',
  'settings.voice.calibrationInconclusive': 'No reliable suggestion',
  'settings.voice.calibrationInconclusiveInstruction':
    'These measurements do not support a reliable sensitivity setting. Keep your current sensitivity, or try a different phrase or microphone and start over. No setting has changed.',
  'settings.voice.calibrationListening': 'Wake actions paused',
  'settings.voice.calibrationReadyToApply': 'Ready to apply',
  'settings.voice.calibrationProgressAria': 'Calibration progress',
  'settings.voice.calibrationStepNoise': 'Check background',
  'settings.voice.calibrationStepPhrases': 'Repeat phrase',
  'settings.voice.calibrationStepReview': 'Review',
  'settings.voice.calibrationScore': 'Match score',
  'settings.voice.calibrationNoise': 'Background score',
  'settings.voice.calibrationPeak': 'Peak',
  'settings.voice.calibrationThreshold': 'Threshold',
  'settings.voice.calibrationSamples':
    '{count} of {required} repetitions captured',
  'settings.voice.calibrationRecommendation':
    'Recommended sensitivity {value}%',
  'settings.voice.calibrationMeterAria': '{name} detector score',
  'settings.voice.calibrationDetails': 'Detection details',
  'settings.voice.calibrationDetailsHelp':
    'These are phrase-match scores, not microphone volume or recognition accuracy. The threshold is the suggested setting when available, otherwise your current setting. A single crossing does not always count as a detection.',
  'settings.voice.calibrationReset': 'Start over',
  'settings.voice.calibrationDiscard': 'Keep current sensitivity',
  'settings.voice.calibrationApply': 'Apply suggestion',
  'settings.voice.calibrationStartFailed': 'Calibration could not start.',
  'settings.voice.calibrationResetFailed': 'Calibration could not restart.',
  'settings.voice.calibrationStopFailed': 'Calibration could not stop.',
  'settings.voice.calibrationApplied': 'Wakeword sensitivity applied.',
  'settings.voice.calibrationApplyFailed': 'Calibration could not be applied.',
  'settings.voice.calibrationNoiseHighWarning':
    'Background sounds are matching this phrase strongly. Reduce the background sound or try another phrase, then start over.',
  'settings.voice.calibrationCurrentSensitivity': 'Current',
  'settings.voice.desktopOnly': 'Available in the vBot Desktop app.',
  'settings.voice.statusUnavailableTitle': 'Desktop Voice status unavailable',
  'settings.voice.statusUnavailableMessage':
    'The Desktop bridge did not return Voice settings. Retrying automatically…',
  'settings.voice.mockWarning':
    'Voice is running in demo mode. State changes are simulated; no microphone is heard and no command is sent. Restart Desktop without --mock-wakeword for real detection.',
  'settings.voice.error.serverUnreachable':
    'Voice could not reach the active server. Check the Desktop connection and try again.',
  'settings.voice.error.speechToTextUnconfigured':
    'Configure a Speech-to-text Model under Settings → Voice to send voice commands.',
  'settings.voice.error.speechToTextUnavailable':
    'The configured Speech-to-text Model is not currently usable. Check its Provider connection or choose another Model under Settings → Voice.',
  'settings.voice.error.speechToTextReadiness':
    'Voice could not verify the Speech-to-text configuration. Check the Desktop log and try again.',
  'settings.voice.error.pipeline':
    'The Voice pipeline stopped unexpectedly. Retry listening or restart the Desktop app.',
  'settings.voice.error.recordingInterrupted':
    'The recording was interrupted. Say the wake phrase again.',
  'settings.voice.error.unknown':
    'Voice stopped unexpectedly. Retry listening or restart the Desktop app.',
  'settings.voice.error.noServer':
    'Voice has no active server. Connect the Desktop app to a server and try again.',
  'settings.voice.error.engine':
    'The on-device wakeword model could not start. Restart the Desktop app and try again.',
  'settings.voice.error.modelUnavailable':
    'The selected wakeword model is no longer available. Choose another model or import it again.',
  'settings.voice.error.modelInvalid':
    'The wakeword model is not a compatible pyopen-wakeword TFLite model.',
  'settings.voice.error.microphone':
    'No compatible microphone is available. Connect a microphone or choose another input device, then retry.',
  'settings.voice.error.microphoneRead':
    'The microphone stopped responding. Check the device connection and retry.',
  'settings.voice.error.detection':
    'Wakeword detection stopped unexpectedly. Retry listening.',
  'settings.voice.error.send':
    'The spoken command could not be sent. Check the server connection and retry.',
  'settings.voice.error.wakewordResultUnknown':
    'The Desktop received no result. Check the device state before repeating the command.',
  'settings.voice.error.stackUnavailable':
    'The Desktop Voice components are unavailable. Install the desktop Voice dependencies and restart vBot.',
  'settings.voice.microphoneDisconnectedTitle': 'Microphone disconnected',
  'settings.voice.errorTitle': 'Voice needs attention',
  'settings.voice.retryFailed': 'Voice could not restart.',
  'settings.voice.enabledAria': 'Enable wakeword listening',
  'settings.voice.retry': 'Retry listening',
  'settings.sessionTitles.title': 'Session titles',
  'settings.sessionTitles.enabled': 'Automatic Session titles',
  'settings.sessionTitles.enabledDescription':
    'Uses one extra Model request for each new Session.',
  'settings.sessionTitles.enabledHelp':
    'Every new Session first gets a local title from the start of its first message, up to 40 characters.\n\nWhen this is on, vBot also sends an excerpt of that first message to the Title model once and replaces the local title with a short generated one. If the request fails, the local title stays.',
  'settings.sessionTitles.model': 'Title model',
  'settings.sessionTitles.modelHelp':
    'Agent Model (default) uses the Model of the Agent the Session belongs to. A small, inexpensive Model keeps titles cheap.',
  'settings.sessionTitles.agentModel': 'Agent Model (default)',
  'settings.content': 'Settings content',
  'settings.models.loadError': 'Model catalog could not be loaded.',
});
