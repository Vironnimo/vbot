export default Object.freeze({
  // Shared Agent Secret vocabulary (lib/agentSecrets.js, secrets/SecretFieldInput.svelte)

  // Composer Secret form (chat/SecretGiveForm.svelte)

  // Pending Secret requests (chat/SecretRequests.svelte)

  // Tool rows (chat/ToolSecretsUsed.svelte)

  // Settings -> Secrets (settings/SettingsAgentSecretsPanel.svelte,
  // AgentSecretEditor.svelte, AgentSecretSources.svelte)
  'settings.agentSecrets.title': 'Secrets',
  'settings.pages.secretsDescription':
    'Manage Agent Secrets, connected password managers, and the credentials vBot uses for services.',
  'settings.agentSecrets.count': '{count} stored',
  'settings.agentSecrets.help':
    'An Agent writes a reference such as {{secret:GITHUB_TOKEN}} where the value belongs; vBot inserts the value only where the Secret allows it and masks it in output.',
  'settings.agentSecrets.add': 'Add secret',
  'settings.agentSecrets.empty':
    'No Secrets yet. Add one here or type /secret in a chat.',
  'settings.agentSecrets.listLabel': 'Agent Secrets',
  'settings.agentSecrets.loadError': 'Secrets could not be loaded.',
  'settings.agentSecrets.until': 'Until {time}',
  'settings.agentSecrets.untilOption': 'Until a date',
  'settings.agentSecrets.sourceAvailable': 'Unlocked',
  'settings.agentSecrets.sourceLocked': 'Locked',
  'settings.agentSecrets.sourceUnavailable': 'Unavailable',
  'settings.agentSecrets.editAria': 'Edit {name}',
  'settings.agentSecrets.deleteAria': 'Delete {name}',
  'settings.agentSecrets.detailsAria': 'Details of {name}',
  'settings.agentSecrets.reference': 'Reference',
  'settings.agentSecrets.source': 'Password manager',
  'settings.agentSecrets.fields': 'Fields',
  'settings.agentSecrets.reveal': 'Reveal',
  'settings.agentSecrets.revealAria': 'Reveal {field} of {name}',
  'settings.agentSecrets.hideAria': 'Hide {field} of {name}',
  'settings.agentSecrets.revealError': '{name} could not be revealed.',
  'settings.agentSecrets.agents': 'Agents',
  'settings.agentSecrets.agentsHelp': 'The Agents that may use this Secret.',
  'settings.agentSecrets.noAgents': 'No Agents yet.',
  'settings.agentSecrets.noGrants': 'No Agent yet',
  'settings.agentSecrets.sessionOnly': 'The Agent of one Session',
  'settings.agentSecrets.sinks': 'Where vBot may insert it',
  'settings.agentSecrets.sinksHelp':
    'Elsewhere vBot refuses the Tool call that uses it.',
  'settings.agentSecrets.noSinks': 'Nowhere',
  'settings.agentSecrets.recentUses': 'Recent uses',
  'settings.agentSecrets.noUses': 'Not used since vBot started',
  'settings.agentSecrets.addTitle': 'Add secret',
  'settings.agentSecrets.editTitle': 'Edit {name}',
  'settings.agentSecrets.bindTitle': 'Use “{title}” as a Secret',
  'settings.agentSecrets.keepValue': 'Leave empty to keep the current value.',
  'settings.agentSecrets.boundValues':
    'The values come from {source}; change them there.',
  'settings.agentSecrets.bindFields': 'Fields',
  'settings.agentSecrets.bindFieldsHelp':
    'vBot reads the chosen fields from {source} each time a value is needed.',
  'settings.agentSecrets.bindFieldsRequired': 'Choose at least one field.',
  'settings.agentSecrets.concealed': 'hidden',
  'settings.agentSecrets.expiryDate': 'Expiry date',
  'settings.agentSecrets.expiryTime': 'Expiry time',
  'settings.agentSecrets.expiryRequired': 'Choose the date and time.',
  'settings.agentSecrets.expiryPast': 'Choose a time in the future.',
  'settings.agentSecrets.saveError': 'The Secret could not be saved.',
  'settings.agentSecrets.created': '{name} added.',
  'settings.agentSecrets.updated': '{name} saved.',
  'settings.agentSecrets.deleteTitle': 'Delete {name}?',
  'settings.agentSecrets.deleteBody':
    'Agents can no longer use {reference}. A password manager entry it came from stays.',
  'settings.agentSecrets.deleteError': 'The Secret could not be deleted.',
  'settings.agentSecrets.deleted': '{name} deleted.',
  'settings.agentSecrets.sourcesTitle': 'Password managers',
  'settings.agentSecrets.sourcesHelp':
    'Bind an entry as a Secret; vBot reads its values only while the password manager is unlocked.',
  'settings.agentSecrets.sourcesEmpty':
    'No password manager connected. Extensions add them.',
  'settings.agentSecrets.unlock': 'Unlock',
  'settings.agentSecrets.unlockAria': 'Unlock {source}',
  'settings.agentSecrets.unlockTitle': 'Unlock {source}',
  'settings.agentSecrets.unlocked': '{source} unlocked.',
  'settings.agentSecrets.unlockError': 'The password manager did not unlock.',
  'settings.agentSecrets.lock': 'Lock',
  'settings.agentSecrets.lockAria': 'Lock {source}',
  'settings.agentSecrets.locked': '{source} locked.',
  'settings.agentSecrets.lockError': 'The password manager did not lock.',
  'settings.agentSecrets.browse': 'Browse',
  'settings.agentSecrets.browseAria': 'Browse {source}',
  'settings.agentSecrets.browseTitle': 'Entries of {source}',
  'settings.agentSecrets.browseHelp':
    'Choose an entry to use as a Secret. Hidden values stay in the password manager.',
  'settings.agentSecrets.container': 'Folder',
  'settings.agentSecrets.allContainers': 'All folders',
  'settings.agentSecrets.entriesLabel': 'Entries',
  'settings.agentSecrets.entriesEmpty': 'No entries here.',
  'settings.agentSecrets.entriesError': 'The entries could not be listed.',
  'settings.agentSecrets.useEntry': 'Use as Secret',
  'settings.agentSecrets.useEntryAria': 'Use {title} as a Secret',
});
