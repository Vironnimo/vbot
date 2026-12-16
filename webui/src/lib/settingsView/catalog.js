import { t } from '$lib/i18n.js';

// Navigation follows user tasks; editor components do not define pages. A
// section's optional `help` is the "?" beside its title, the place for what
// would otherwise be a section description.
const sections = [
  {
    id: 'appearance',
    label: () => t('settings.appearance.title'),
  },
  {
    id: 'session_titles',
    label: () => t('settings.sessionTitles.title'),
  },
  {
    id: 'preferences',
    label: () => t('settings.preferences.title'),
  },
  {
    id: 'notifications',
    label: () => t('settings.notifications.title'),
    help: () => t('settings.notifications.help'),
  },
  {
    id: 'providers',
    label: () => t('settings.providers.title'),
  },
  {
    id: 'voice_controls',
    label: () => t('settings.sections.wakeword'),
  },
  {
    id: 'speech_models',
    label: () => t('settings.sections.speechModels'),
  },
  {
    id: 'live_voice_model',
    label: () => t('settings.sections.liveVoice'),
  },
  {
    id: 'microphone',
    label: () => t('settings.sections.microphone'),
  },
  {
    id: 'desktop_dictation',
    label: () => t('settings.sections.desktopDictation'),
  },
  {
    id: 'recall',
    label: () => t('settings.sections.recall'),
  },
  { id: 'external_history', label: () => t('external.title') },
  {
    id: 'reflection',
    label: () => t('settings.reflection.title'),
  },
  {
    id: 'librarian',
    label: () => t('settings.librarian.title'),
  },
  {
    id: 'web_search',
    label: () => t('settings.webSearch.title'),
  },
  { id: 'web_fetch', label: () => t('settings.webFetch.title') },
  {
    id: 'media_models',
    label: () => t('settings.sections.mediaModels'),
  },
  {
    id: 'decision_model',
    label: () => t('settings.sections.decisionModel'),
  },
  {
    id: 'subagents',
    label: () => t('settings.sections.delegation'),
  },
  { id: 'channels', label: () => t('settings.channels.title') },
  {
    id: 'extensions',
    label: () => t('settings.extensions.title'),
  },
  {
    id: 'credentials',
    label: () => t('settings.credentials.title'),
  },
  {
    id: 'agent_secrets',
    label: () => t('settings.agentSecrets.listLabel'),
  },
  { id: 'server', label: () => t('settings.sections.server') },
  { id: 'access', label: () => t('settings.sections.access') },
  { id: 'computers', label: () => t('computers.settingsTitle') },
  {
    id: 'desktop_connection',
    label: () => t('settings.desktop.connection.title'),
  },
  {
    id: 'desktop_quick_chat',
    label: () => t('settings.quickChat.title'),
    help: () => t('settings.quickChat.help'),
  },
  { id: 'computer_sharing', label: () => t('computers.sharingTitle') },
  {
    id: 'archive_retention',
    label: () => t('settings.archive.retentionTitle'),
  },
  { id: 'archive_entries', label: () => t('archive.listLabel') },
  { id: 'debug_capture', label: () => t('debug.captureAndStorage') },
  { id: 'debug_traces', label: () => t('debug.traceList') },
  {
    id: 'debug_speech',
    label: () => t('debug.speech.title'),
    help: () => t('debug.speech.description'),
  },
];
export const panelById = new Map(
  sections.map((section) => [section.id, section]),
);
export const modelTasksBySection = {
  speech_models: ['speech_to_text', 'text_to_speech'],
  media_models: [
    'image_understanding',
    'image_generation',
    'video_generation',
    'music_generation',
  ],
  decision_model: ['decision'],
};
export function settingsPages(desktopCapabilities) {
  return [
    {
      id: 'general',
      label: () => t('settings.pages.general'),
      description: () => t('settings.pages.generalDescription'),
      // Everyday display first, the time zone among it; the setup guide is
      // rarely revisited.
      sections: [
        'appearance',
        'session_titles',
        'notifications',
        'preferences',
      ],
    },
    {
      id: 'providers',
      label: () => t('settings.providers.title'),
      description: () => t('settings.pages.providersDescription'),
      sections: ['providers'],
    },
    {
      id: 'voice',
      label: () => t('settings.voice.title'),
      description: () => t('settings.pages.voiceDescription'),
      // The voice features first: the Wakeword where the Desktop offers it,
      // Live voice (its shortcut among it), dictation. Then their setup,
      // chosen once: the speech Models, then the microphone with the
      // recording format. Without a Desktop the Wakeword row is only a
      // notice and sits above that setup's last section.
      sections: [
        ...(desktopCapabilities?.wakeword ? ['voice_controls'] : []),
        'live_voice_model',
        ...(desktopCapabilities?.dictation ? ['desktop_dictation'] : []),
        'speech_models',
        ...(desktopCapabilities?.wakeword ? [] : ['voice_controls']),
        'microphone',
      ],
    },
    {
      id: 'memory',
      label: () => t('settings.pages.memory'),
      description: () => t('settings.pages.memoryDescription'),
      sections: ['reflection', 'librarian', 'recall', 'external_history'],
    },
    {
      id: 'tools',
      label: () => t('settings.pages.tools'),
      description: () => t('settings.pages.toolsDescription'),
      sections: [
        'web_search',
        'web_fetch',
        'media_models',
        'decision_model',
        'subagents',
      ],
    },
    {
      id: 'integrations',
      label: () => t('settings.pages.integrations'),
      description: () => t('settings.pages.integrationsDescription'),
      sections: ['channels', 'extensions'],
    },
    {
      id: 'secrets',
      label: () => t('settings.agentSecrets.title'),
      description: () => t('settings.pages.secretsDescription'),
      sections: ['agent_secrets', 'credentials'],
    },
    {
      id: 'archive',
      label: () => t('settings.archive.title'),
      description: () => t('settings.pages.archiveDescription'),
      // The retention period first, then the archived items; an item opens
      // as a sub-page of this page in place of everything else.
      sections: ['archive_retention', 'archive_entries'],
      subPages: 'archive_entries',
    },
    {
      id: 'system',
      label: () => t('settings.pages.system'),
      description: () => t('settings.pages.systemDescription'),
      sections: [
        'server',
        'access',
        'computers',
        ...(desktopCapabilities?.serverSelection ? ['desktop_connection'] : []),
        ...(desktopCapabilities?.quickChat ? ['desktop_quick_chat'] : []),
        ...(desktopCapabilities?.computerSharing ? ['computer_sharing'] : []),
      ],
    },
    {
      id: 'debug',
      label: () => t('debug.title'),
      description: () => t('debug.inspectorSubtitle'),
      sections: ['debug_capture', 'debug_speech', 'debug_traces'],
      subPages: 'debug_traces',
    },
  ];
}
