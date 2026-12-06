import { t } from './i18n.js';

// The closed "Commands at Session start" row of Agents and Projects counts
// the non-blank lines it will run.
export function contextCommandsSummary(text) {
  const count = String(text ?? '')
    .split('\n')
    .filter((line) => line.trim()).length;
  if (count === 0) return t('contextCommands.none');
  if (count === 1) return t('contextCommands.one');
  return t('contextCommands.count', { count });
}
