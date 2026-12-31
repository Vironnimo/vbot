// Shared with Chat or the app shell before a management view opens.
export default Object.freeze({
  'newTools.titleOne': 'New Tool: {name}',
  'newTools.titleMany': '{count} new Tools',
  'newTools.helpOne':
    'Choose which Agents get it. Agents with access to all Tools are selected.',
  'newTools.helpMany':
    'Choose which Agents get them. Agents with access to all Tools are selected.',
  'newTools.noAgents':
    "You have no Agents of your own yet. Choose this in an Agent's Tool access later.",
  'newTools.agents': 'Agents',
  'newTools.builtIn': 'Built-in',
  'newTools.fromExtension': 'Extension {name}',
  'newTools.modeAll': 'All Tools',
  'newTools.modeSelected': 'Own selection',
  'newTools.modeNone': 'No Tools',
  'agents.details.connection': 'Connection',
  'agents.form.id': 'Agent ID',
  'agents.form.modelSearchEmpty': 'No models match',
  'agents.form.modelSearchPlaceholder': 'Filter models…',
  'agents.form.modelUnavailableConnectionOption':
    'Unavailable / custom: {model} ({connection})',
  'agents.form.modelUnavailableOption': 'Unavailable / custom: {model}',
  'agents.form.thinkingEffortOption.high': 'high',
  'agents.form.thinkingEffortOption.low': 'low',
  'agents.form.thinkingEffortOption.max': 'max',
  'agents.form.thinkingEffortOption.medium': 'medium',
  'agents.form.thinkingEffortOption.minimal': 'minimal',
  'agents.form.thinkingEffortOption.none': 'none',
  'agents.form.thinkingEffortOption.xhigh': 'xhigh',
  'agents.profile.edit': 'Edit Agent',
  'archive.deleteNotice.days':
    'It stays in Settings › Archive for {days} days, then vBot deletes it automatically.',
  'archive.deleteNotice.kept':
    'It stays in Settings › Archive for the retention period set there.',
  'archive.deleteNotice.off':
    'It stays in Settings › Archive until you delete it there.',
  'archive.deleteNotice.oneDay':
    'It stays in Settings › Archive for one day, then vBot deletes it automatically.',
  'archive.deleteNotice.unknown':
    'It stays in Settings › Archive for now: vBot cannot read the retention period from its settings file, so automatic deletion is paused.',
  'archive.deleteOption.permanent': 'Delete permanently instead',
  'archive.deletePermanently': 'Delete permanently',
  'chat.secretForm.description':
    'The Agent uses the value through its reference and never sees it.',
  'chat.secretForm.descriptionQuote':
    'In a new chat the description cannot contain ". Send a message first, then give the Secret.',
  'chat.secretForm.give': 'Give Secret',
  'chat.secretForm.lifetimeChanged': 'Its lifetime is now: {lifetime}.',
  'chat.secretForm.replaced': 'Replaced the value of {name}.',
  'chat.secretForm.sendError':
    'The Secret could not be sent. Check the message above the composer.',
  'chat.secretForm.shortValue':
    'The value has fewer than {min} characters, so vBot cannot recognize it if a program prints it.',
  'chat.secretForm.storeError': 'The Secret could not be stored.',
  'chat.secretForm.stored': 'Stored {name}. The Agent sees only {reference}.',
  'chat.secretForm.title': 'Give the Agent a Secret',
  'chat.secretForm.usernameSpace':
    'In a new chat the username cannot contain spaces. Send a message first, then give the Secret.',
  'chat.secretRequest.decline': 'Decline',
  'chat.secretRequest.declineError': 'The request could not be declined.',
  'chat.secretRequest.enter': 'Enter value',
  'chat.secretRequest.lead':
    '{kind}. The Agent uses it as {reference} and never sees the value.',
  'chat.secretRequest.notice': 'The Agent asks for the Secret {name}.',
  'chat.secretRequest.replaceNotice':
    'The Agent asks for a new value of {name}.',
  'chat.secretRequest.replaces': 'Storing replaces the current value.',
  'chat.secretRequest.store': 'Store',
  'chat.secretRequest.storeError': 'The Secret could not be stored.',
  'chat.secretRequest.title': 'Secret {name}',
  'chat.secretRequest.waits': 'The Agent waits until {time}.',
  'chat.secretsUsed.title': 'Secrets used',
  'cron.runs.unread': '{count} unread Automation results',
  'extensions.cancelHelp': 'End the request without an answer.',
  'extensions.cancelInput': 'Cancel request',
  'extensions.declineHelp': 'Refuse the request.',
  'extensions.declineInput': 'Decline',
  'extensions.inputChoicesMax': 'Choose at most {count}.',
  'extensions.inputChoicesMin': 'Choose at least {count}.',
  'extensions.inputDate': 'Enter a valid date.',
  'extensions.inputDateTime': 'Enter a valid date and time.',
  'extensions.inputEmail': 'Enter an email address.',
  'extensions.inputExpires':
    'Answer by {time} ({distance}); then the request ends unanswered.',
  'extensions.inputInteger': 'Enter a whole number.',
  'extensions.inputIntegerRange':
    'Enter a whole number between -9007199254740991 and 9007199254740991.',
  'extensions.inputJson': 'Enter a valid JSON value.',
  'extensions.inputMaxLength': 'Enter at most {count} characters.',
  'extensions.inputMaximum': 'Enter {maximum} or less.',
  'extensions.inputMinLength': 'Enter at least {count} characters.',
  'extensions.inputMinimum': 'Enter {minimum} or more.',
  'extensions.inputNumber': 'Enter a number.',
  'extensions.inputRequired': 'Enter a value.',
  'extensions.inputTimeOfDay': '{field}: time',
  'extensions.inputOffset': '{field} UTC offset',
  'extensions.inputUtcOffset': 'UTC{offset}',
  'extensions.inputTimeZone': 'Time in {zone}.',
  'extensions.inputTitle': 'Request from {name}',
  'extensions.inputUri':
    'Enter a complete address, such as https://example.com.',
  'extensions.inputWaiting': '{count} Extension requests need your response.',
  'extensions.inputWaitingOne': 'An Extension request needs your response.',
  'extensions.inputReadFailed':
    'Could not check for pending Extension requests.',
  'extensions.noChoice': 'No choice',
  'extensions.openFailed':
    'The page could not be opened. Copy the address into your browser instead.',
  'extensions.openPage': 'Open page',
  'extensions.openSignIn': 'Open sign-in page',
  'extensions.page.attentionCount': '{count} waiting for you',
  'extensions.page.open': 'Open',
  'extensions.redirectUrl': 'Redirected address',
  'extensions.reviewInput': 'Review request',
  'extensions.sendResponse': 'Send response',
  'extensions.signInHelp':
    'Open the sign-in page and sign in. vBot completes the sign-in when the browser returns to it. If the browser shows an error page instead, paste its complete address below.',
  'extensions.urlAddress': 'Full address',
  'extensions.urlConsent':
    'Opening the page accepts the request. Decline refuses it.',
  'extensions.urlCredentials':
    'This address has text before an @ sign, which can look like a site name. The page opens on the site named under Opens on.',
  'extensions.urlInsecure':
    'This address does not use HTTPS: others on the network can read or change the page.',
  'extensions.urlInternational':
    'This address contains international characters (xn--), which can imitate the name of another site.',
  'extensions.urlInvalid':
    'The requested address is not a web address and cannot be opened.',
  'extensions.urlIpAddress':
    'This address names a numeric IP address instead of a site name.',
  'extensions.urlOpensOn': 'Opens on',
  'extensions.urlRequest':
    '{name} asks you to open a page in your browser. Check where the address leads before you open it.',
  'librarian.name': 'Librarian',
  'librarian.problem.agentIdTaken':
    'One of your Agents uses the ID librarian. Give that Agent another ID on its page under Agents, then restart vBot.',
  'librarian.problem.invalidConfig':
    'Its file agents/librarian/agent.json cannot be loaded. vbot doctor config names the problem; fix the file and restart vBot.',
  'librarian.problem.missing':
    'It does not exist yet. Restart vBot to create it.',
  'librarian.problem.unknown':
    'Restart vBot; vbot doctor config names any problem.',
  'models.filter.belowMinContext': 'below 32k context',
  'models.filter.contextUnknown': 'context unknown',
  'models.filter.noTools': 'no tool calling',
  'models.filter.showAll': 'Show all models ({count} hidden)',
  'models.filter.showSuitable': 'Show only suitable models',
  'models.filter.unreachable': 'service not running',
  'models.wire.verified': 'Wire profile verified',
  'models.wire.verifiedOn': 'Wire profile verified on {date}',
  'models.zdr': 'Zero Data Retention (ZDR) per the provider’s last update',
  'projects.order.saveError': 'Project order could not be saved.',
  'secrets.duration.1d': 'For 1 day',
  'secrets.duration.1h': 'For 1 hour',
  'secrets.duration.30d': 'For 30 days',
  'secrets.duration.7d': 'For 7 days',
  'secrets.duration.8h': 'For 8 hours',
  'secrets.field.optional': '{field} (optional)',
  'secrets.field.password': 'Password',
  'secrets.field.required': 'Enter a value.',
  'secrets.field.totp': 'TOTP seed',
  'secrets.field.url': 'URL',
  'secrets.field.username': 'Username',
  'secrets.field.value': 'Value',
  'secrets.form.descriptionHelp':
    'Tells the Agent what the Secret is for. The Agent sees it.',
  'secrets.form.descriptionOptional': 'Description (optional)',
  'secrets.form.descriptionTooLong': 'Use at most {max} characters.',
  'secrets.form.kind': 'Kind',
  'secrets.form.lifetime': 'Keep it',
  'secrets.form.name': 'Name',
  'secrets.form.nameHelp':
    'Letters, digits and underscores, starting with a letter.',
  'secrets.form.nameInvalid': 'Start the name with a letter.',
  'secrets.form.nameRequired': 'Enter a name.',
  'secrets.form.referencePreview': 'The Agent writes {reference}.',
  'secrets.input.hide': 'Hide',
  'secrets.input.show': 'Show',
  'secrets.kind.login': 'Login',
  'secrets.kind.text': 'Text',
  'secrets.kind.token': 'Token or key',
  'secrets.lifetime.keep': 'As it is now',
  'secrets.lifetime.keepOrSession': 'As it is now, or this Session if new',
  'secrets.lifetime.once': 'One use',
  'secrets.lifetime.permanent': 'Permanent',
  'secrets.lifetime.session': 'This Session',
  'secrets.lifetime.until': 'Until a time',
  'secrets.sink.environment': 'Command environment variables',
  'secrets.sink.externalTools': 'External Tools (MCP, Extensions)',
  'secrets.sink.files': 'File contents',
  'secrets.sink.terminal': 'Terminal input',
  'secrets.sink.typing': 'Typed text (Computer Use)',
  'settings.appearance.chatWidth.comfortable': 'Comfortable',
  'settings.appearance.chatWidth.description':
    'How wide the conversation runs on large screens.',
  'settings.appearance.chatWidth.full': 'Full width',
  'settings.appearance.chatWidth.help':
    'Comfortable keeps short lines for easy reading; Wide and Full width let text, code and Tool activity use more of the screen.',
  'settings.appearance.chatWidth.label': 'Chat width',
  'settings.appearance.chatWidth.wide': 'Wide',
  'settings.appearance.chatWorkingMode.compact': 'Compact',
  'settings.appearance.chatWorkingMode.description':
    'How Thinking and Tool activity appear in Chat.',
  'settings.appearance.chatWorkingMode.help':
    'Normal shows each Thinking block and Tool call in the Chat as it happens.\n\nCompact folds each stretch of Thinking and Tool calls between the Agent’s messages into one line that says whether the Agent is still working there, how many Tool calls it made, which Tools it used, any failures and how long it took. The Agent’s messages always stay visible, and the line opens to show every step.',
  'settings.appearance.chatWorkingMode.label': 'Work details',
  'settings.appearance.chatWorkingMode.normal': 'Normal',
  'settings.compaction.summaryModelPlaceholder': 'Active agent model',
  'settings.desktop.switchModalTitle': 'Switch server',
  'settings.dictation.error.configInvalid':
    'The Desktop app rejected this dictation setting. Reload the settings and try again.',
  'settings.general.versionRelease': 'Release',
  'settings.language.en': 'English',
  'settings.microphone.error.duckingConfigInvalid':
    'The Desktop app rejected this audio ducking setting. Reload the settings and try again.',
  'settings.microphone.error.configInvalid':
    'The Desktop app rejected this microphone setting. Reload the settings and try again.',
  'settings.providers.accounts.defaultLabel': 'Default',
  'settings.providers.accounts.notUsableKey':
    'Its credential variable is empty.',
  'settings.providers.accounts.notUsableOAuth':
    'Its saved sign-in is no longer valid.',
  'settings.providers.accounts.source.dataDir': 'Secret Store',
  'settings.providers.accounts.source.oauth': 'OAuth sign-in',
  'settings.providers.accounts.source.processEnv': 'Environment variable',
  'settings.providers.accounts.sourceHint.dataDir':
    'Stored encrypted in vBot’s Secret Store on the server.',
  'settings.providers.accounts.sourceHint.oauth':
    'Signed in with the Provider; vBot stores and refreshes the token.',
  'settings.providers.accounts.sourceHint.processEnv':
    'Read from the environment of the vBot server process. Change or remove it where the server is started.',
  'settings.providers.accounts.variable': 'Variable',
  'claudeCodeLogin.open': 'Claude Code sign-in',
  'claudeCodeLogin.provider': 'Claude Code',
  'claudeCodeLogin.signedOut': 'Claude Code is signed out.',
  'claudeCodeLogin.signedOutShort': 'Signed out',
  'claudeCodeLogin.expired': 'Your Claude Code sign-in has expired.',
  'claudeCodeLogin.expiredShort': 'Sign-in expired',
  'claudeCodeLogin.rejected':
    'Claude Code rejected your sign-in. Sign in again to continue.',
  'claudeCodeLogin.rejectedShort': 'Sign-in rejected',
  'claudeCodeLogin.unverified':
    'Claude Code reports that you’re signed in. Your next successful Run will confirm the sign-in.',
  'claudeCodeLogin.unverifiedShort': 'Sign-in awaiting confirmation',
  'claudeCodeLogin.expiringShort': 'Sign-in expiring',
  'claudeCodeLogin.warningTitle': 'Claude Code sign-in may expire soon',
  'claudeCodeLogin.warningBody':
    'Sign in again to keep using Claude Code in vBot.',
  'claudeCodeLogin.expiryRange':
    'Your sign-in can end between {earliest} and {latest}.',
  'claudeCodeLogin.launch': 'Open Claude Code sign-in',
  'claudeCodeLogin.manual':
    'Open a terminal on the vBot server (PowerShell on Windows) under the operating-system account that runs vBot. Run this command and sign in with your Claude account.',
  'claudeCodeLogin.check': 'Check sign-in',
  'claudeCodeLogin.checkAgain': 'Check again',
  'claudeCodeLogin.ready': 'Signed in. Claude Code is ready.',
  'claudeCodeLogin.launched':
    'Finish signing in in the command window. vBot will check the sign-in again automatically.',
  'claudeCodeLogin.launchFailed':
    'vBot could not open Claude Code sign-in. Use the command below.',
  'claudeCodeLogin.checkFailed':
    'vBot could not check your Claude Code sign-in. Try again.',
  'claudeCodeLogin.copyFailed':
    'The command could not be copied. You can select and copy it manually.',
  'settings.providers.external.checkLogin': 'Check login and connect',
  'settings.providers.external.status.busy':
    '{provider} has no free process slots. Check again after an active Run finishes.',
  'settings.providers.external.status.checkFailed':
    'vBot could not check the sign-in for {provider}. Try checking again.',
  'settings.providers.external.status.disabled':
    '{provider} is disabled in vBot. Its external login is unchanged.',
  'settings.providers.external.status.incompatible':
    'Update the program required by {provider} on the server computer, then check again.',
  'settings.providers.external.status.loggedOut':
    '{provider} is signed out. Sign in on the server computer, then check again.',
  'settings.providers.external.status.missing':
    'The program required by {provider} was not found. Install it on the server computer, then check the login again.',
  'settings.providers.external.status.notChecked':
    '{provider} has not been checked yet.',
  'settings.providers.external.status.ready': '{provider} is ready.',
  'settings.providers.external.status.unavailable':
    '{provider} could not be checked. Check the server installation and login, then try again.',
  'settings.providers.modelCount': '{count} Models',
  'settings.providers.modelCountOne': '1 Model',
  'settings.providers.opencode.goHelp':
    'Uses your OpenCode Go subscription. OpenCode may charge Zen credits if you enabled Use balance in your OpenCode account.',
  'settings.providers.opencode.sharedKey':
    'This Account key is shared by OpenCode Go and Zen. Replacing or removing it affects both. Each connection can be enabled separately.',
  'settings.providers.opencode.zenHelp':
    'Paid Models use Zen credits. Free Models are restricted to the OpenCode app and cannot be used in vBot, even with another key.',
  'settings.saveConflict':
    'Some of these settings were changed elsewhere while you edited. The editor now shows the saved values.',
  'settings.saveError': 'Settings could not be saved.',
  'settings.voice.error.calibrationInactive':
    'No calibration is running anymore. Start the calibration again.',
  'settings.voice.error.calibrationUnavailable':
    'Calibration needs Voice listening with this wake phrase active. Wait until Voice is listening, then try again.',
  'settings.voice.error.configInvalid':
    'The Desktop rejected this Voice setting. Reload Voice settings and try again.',
  'settings.voice.error.detection':
    'Wakeword detection stopped unexpectedly. Retry listening.',
  'settings.voice.error.engine':
    'The on-device wakeword model could not start. Restart the Desktop app and try again.',
  'settings.voice.error.microphone':
    'No compatible microphone is available. Connect a microphone or choose another input device, then retry.',
  'settings.voice.error.microphoneRead':
    'The microphone stopped responding. Check the device connection and retry.',
  'settings.voice.error.missingTarget':
    'Choose an Agent for this phrase or a default Agent for this server.',
  'settings.voice.error.modelActive':
    'This wake phrase is active. Deactivate it before removing its model.',
  'settings.voice.error.modelDeleteFailed':
    'The Desktop could not remove this wakeword model. Check the Desktop log and try again.',
  'settings.voice.error.modelDownloadFailed':
    'The wakeword could not be downloaded or verified. Check your connection and try again. Your selection has not changed.',
  'settings.voice.error.modelInvalid':
    'The wakeword model is not a compatible pyopen-wakeword TFLite model.',
  'settings.voice.error.modelSpace':
    'There is not enough free space on this Desktop to download the wakeword.',
  'settings.voice.error.modelUnavailable':
    'The selected wakeword model is no longer available. Choose another model or import it again.',
  'settings.voice.error.noServer':
    'Voice has no active server. Connect the Desktop app to a server and try again.',
  'settings.voice.error.pipeline':
    'The Voice pipeline stopped unexpectedly. Retry listening or restart the Desktop app.',
  'settings.voice.error.recordingInterrupted':
    'The recording was interrupted. Say the wake phrase again.',
  'settings.voice.error.send':
    'The spoken command could not be sent. Check the server connection and retry.',
  'settings.voice.error.serverUnreachable':
    'Voice could not reach the active server. Check the Desktop connection and try again.',
  'settings.voice.error.session':
    'vBot could not open the target Agent Session. Check the server connection and retry.',
  'settings.voice.error.speechDetector':
    'Voice cannot tell speech from silence. Retry listening or restart the Desktop app.',
  'settings.voice.error.speechToTextReadiness':
    'Voice could not verify the Speech-to-text configuration. Check the Desktop log and try again.',
  'settings.voice.error.speechToTextUnavailable':
    'The configured Speech-to-text Model is not currently usable. Check its Provider connection or choose another Model under Settings → Voice.',
  'settings.voice.error.speechToTextUnconfigured':
    'Configure a Speech-to-text Model under Settings → Voice to send voice commands.',
  'settings.voice.error.stackUnavailable':
    'The Desktop Voice components are unavailable. Install the desktop Voice dependencies and restart vBot.',
  'settings.voice.error.fixedSessionUnavailable':
    'The fixed Session no longer exists for this Agent. Select another Session.',
  'settings.voice.error.targetUnavailable':
    'The chosen Agent no longer exists on this server. Choose another Agent.',
  'settings.voice.error.unknown':
    'Voice stopped unexpectedly. Retry listening or restart the Desktop app.',
  'settings.voice.error.wakewordResultUnknown':
    'The Desktop received no result. Check the device state before repeating the command.',
  'settings.voice.errorTitle': 'Voice needs attention',
  'skills.followed': 'Planned moves: {items}. Individual moves can fail.',
  'skills.followed.automation': 'automation “{name}”',
  'skills.followed.bootstrap': 'bootstrap job “{name}”',
  'skills.followed.calendar': 'calendar event “{name}”',
  'skills.followed.cron': 'cron job “{name}”',
  'skills.followed.shared': 'share with {name}',
  'skills.librarian.mergeFailed':
    'Did not finish: {merged} merged away, {changed} changed, {created} created',
  'skills.librarian.mergeOff': 'Off',
  'skills.librarian.incompleteHistory':
    'The counts come from the saved pass. Some Skill revisions may be missing.',
  'skills.librarian.mergeRan':
    '{merged} merged away, {changed} changed, {created} created',
  'skills.librarian.mergeTooFew': 'Skipped; fewer than two Skills to compare',
  'skills.librarian.mergeUnchanged':
    'Skipped; no Skill changed since the last merge',
  'skills.librarian.triggerManual': 'started by hand',
  'skills.librarian.triggerSchedule': 'scheduled',
  'statistics.cost.allowance': 'Go allowance used',
  'statistics.duration.hoursMinutes': '{hours}h {minutes}m',
  'statistics.duration.milliseconds': '{ms} ms',
  'statistics.duration.minutesSeconds': '{minutes}m {seconds}s',
  'statistics.duration.seconds': '{seconds} s',
  'statistics.duration.shortHours': '{hours}h',
  'statistics.duration.shortMinutes': '{minutes}m',
  'statistics.duration.shortSeconds': '{seconds}s',
  'statistics.limits.account': 'Account',
  'statistics.limits.balance': 'Balance {balance}',
  'statistics.limits.credits': '{balance} credits',
  'statistics.limits.creditsAvailable': 'Credits available',
  'statistics.limits.disabledBalance': '{label} (disabled)',
  'statistics.limits.from': 'From',
  'statistics.limits.gapDetail': 'No snapshot for {duration}',
  'statistics.limits.primaryWindow': '{label} · Primary',
  'statistics.limits.secondaryWindow': '{label} · Secondary',
  'statistics.limits.remainingAmount': '{remaining} of {total} remaining',
  'statistics.limits.remainingUnits': '{remaining} of {total} {unit} remaining',
  'statistics.limits.remainingOnlyAmount': '{remaining} remaining',
  'statistics.limits.remainingOnlyUnits': '{remaining} {unit} remaining',
  'statistics.limits.totalAmount': '{total} total',
  'statistics.limits.totalUnits': '{total} {unit} total',
  'statistics.limits.resetDetail': 'Reset: {values}',
  'statistics.limits.resets': 'Resets',
  'statistics.limits.sincePrevious': 'Since previous',
  'statistics.limits.to': 'To',
  'statistics.limits.units': 'units',
  'statistics.limits.unlimited': 'Unlimited',
  'statistics.limits.used': 'Used',
  'statistics.limits.usedAmount': '{used} used',
  'statistics.limits.usedUnits': '{used} {unit} used',
  'voice.state.idle': 'No active wakewords',
});
