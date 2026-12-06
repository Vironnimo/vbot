import { sshLocation } from '$lib/computers.svelte.js';
import { t } from '$lib/i18n.js';
import { needsRePoint } from '$lib/projectsView.js';

const FORMAT_LABELS = Object.freeze({
  opencode: () => t('projects.format.opencode'),
  claude: () => t('projects.format.claude'),
  codex: () => 'Codex',
  copilot: () => 'GitHub Copilot',
  cursor: () => 'Cursor',
  gemini: () => 'Gemini CLI',
  shared: () => t('projects.sources.shared'),
});

export function formatLabel(formatKey) {
  return FORMAT_LABELS[formatKey] ? FORMAT_LABELS[formatKey]() : formatKey;
}

export function projectLocation(project) {
  return sshLocation(project?.ssh_directory) || project?.cwd || '';
}

/**
 * Details card of a Project list row: why it needs re-pointing (lead), the
 * complete repository path the row clips, and the id when a different name
 * leads. Selectable, so the path can be copied.
 */
export function projectRowDetails(project) {
  const name = project?.display_name || '';
  return {
    title: name || project?.project_id || '',
    text: needsRePoint(project) ? t('projects.rePoint.description') : '',
    rows: [
      {
        label: t('projects.details.repository'),
        value: projectLocation(project),
        mono: true,
      },
      {
        label: t('projects.details.id'),
        value:
          name && name !== project?.project_id ? project?.project_id || '' : '',
        mono: true,
      },
    ],
    placement: 'right',
    selectable: true,
  };
}

// The count on a closed sources part: how many of its sources are on.
export function sourceCountLabel(sources) {
  return t('projects.sources.count', {
    enabled: sources.filter((source) => source.enabled).length,
    total: sources.length,
  });
}
