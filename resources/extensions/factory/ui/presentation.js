import { t, activeLocaleTag } from '@vbot/extension-sdk/lib/i18n.js';
import { formatDateTimeInApplicationZone } from '@vbot/extension-sdk/lib/dateTimePrefs.svelte.js';

export const copy = (value) => JSON.parse(JSON.stringify(value));

export function assignmentRoute(id, { decision, participant } = {}) {
  const root = '/assignment/' + encodeURIComponent(id);
  if (decision) return root + '/decision/' + encodeURIComponent(decision);
  if (participant)
    return root + '/participant/' + encodeURIComponent(participant);
  return root;
}

export function webUrl(value) {
  try {
    const url = new URL(value);
    return (
      ['https:', 'http:'].includes(url.protocol) &&
      !url.username &&
      !url.password
    );
  } catch {
    return false;
  }
}

// The host opens external references. The isolated page must keep its place.
export function evidenceLinks(node, open) {
  function follow(event) {
    const link = event.target.closest('a[href]');
    if (!link) return;
    event.preventDefault();
    const url = link.getAttribute('href');
    if (webUrl(url)) void open(url);
  }
  node.addEventListener('click', follow);
  return { destroy: () => node.removeEventListener('click', follow) };
}

export function workStateLabel(state) {
  switch (state) {
    case 'active':
      return t('factory.state.active');
    case 'paused':
      return t('factory.state.paused');
    case 'draft':
      return t('factory.assignment.draft');
    case 'blocked':
      return t('factory.assignment.blocked');
    case 'stopped':
      return t('factory.assignment.stopped');
    case 'superseded':
      return t('factory.decision.superseded');
    case 'answered':
      return t('factory.decision.answered');
    case 'retired':
      return t('factory.decision.retired');
    case 'pending':
      return t('factory.review.pending');
    case 'bound':
      return t('factory.run.status.queued');
    case 'reviewing':
      return t('factory.run.status.running');
    case 'resolved':
      return t('factory.review.resolved');
    case 'delivered':
      return t('factory.review.delivered');
    case 'addressed':
      return t('factory.decision.addressed');
    default:
      return runStateLabel(state);
  }
}

export const replyKey = (run) => 'job:' + run.id + ':' + run.attempt;

export function replyToJob(model, run) {
  const key = replyKey(run);
  const text = model.draft(key).trim();
  if (!text || run.finishing || !run.attempt) return;
  return model.submit(key, 'job_run.reply', {
    run_id: run.id,
    attempt: run.attempt,
    text,
  });
}

export function failureText(cause) {
  switch (cause?.code) {
    case 'factory_unavailable':
      return t('factory.error.unavailable');
    case 'project_not_found':
      return t('factory.error.projectMissing');
    case 'invalid_job':
      return cause?.message || t('factory.error.invalidJob');
    case 'invalid_schedule':
      return cause?.message || t('factory.error.invalidSchedule');
    case 'revision_conflict':
    case 'factory_conflict':
    case 'stale_revision':
      return t('factory.error.conflict');
    case 'factory_archived':
      return t('factory.error.factoryArchived');
    case 'factory_paused':
      return t('factory.error.factoryPaused');
    case 'member_unavailable':
      return cause?.message || t('factory.error.memberUnavailable');
    case 'trigger_not_found':
      return t('factory.error.triggerMissing');
    case 'triggers_unavailable':
      return t('factory.error.triggersUnavailable');
    case 'missing_field':
    case 'missing_text':
      return t('factory.error.required');
    case 'not_found':
    case 'factory_not_found':
      return t('factory.error.notFound');
    default:
      return cause?.message || t('factory.error.requestFailed');
  }
}

export const projectName = (catalog, id) =>
  catalog?.projects?.find((project) => project.id === id)?.name || id;

export function timestamp(value) {
  return value
    ? formatDateTimeInApplicationZone(value, activeLocaleTag(), {
        dateStyle: 'medium',
        timeStyle: 'short',
      })
    : '';
}

export function runStateLabel(state) {
  switch (state) {
    case 'queued':
      return t('factory.run.status.queued');
    case 'running':
      return t('factory.run.status.running');
    case 'needs_attention':
      return t('factory.run.status.needs_attention');
    case 'done':
      return t('factory.run.status.done');
    case 'failed':
      return t('factory.run.status.failed');
    case 'cancelled':
      return t('factory.run.status.cancelled');
    default:
      return state ?? '';
  }
}

export function runOriginLabel(origin) {
  switch (origin) {
    case 'manual':
      return t('factory.run.origin.manual');
    case 'leader':
      return t('factory.run.origin.leader');
    case 'schedule':
      return t('factory.run.origin.schedule');
    case 'webhook':
      return t('factory.run.origin.webhook');
    case 'public_tool':
      return t('factory.run.origin.public_tool');
    default:
      return origin ?? '';
  }
}

export function memberLabel(members, memberId) {
  if (!memberId) return t('factory.jobs.leaderDefault');
  const member = (members || []).find((item) => item.id === memberId);
  if (!member) return memberId;
  return (
    member.agent_name ||
    member.name ||
    member.role ||
    member.agent_id ||
    memberId
  );
}

export function hasEnabledTrigger(job) {
  return Boolean(
    job?.enabled &&
    (job.triggers || []).some((trigger) => trigger.enabled !== false),
  );
}

export function summaryPreview(text) {
  if (!text) return '';
  return String(text)
    .replace(/```[\s\S]*?```/g, (block) =>
      block.replace(/^```[^\n]*\n?/, '').replace(/```$/, ''),
    )
    .replace(/!\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
    .replace(/(^|\n)\s{0,3}#{1,6}\s+/g, '$1')
    .replace(/(^|\n)\s*[-*+]\s+/g, '$1')
    .replace(/(^|\n)\s*>\s?/g, '$1')
    .replace(/`([^`]+)`/g, '$1')
    .replace(/(\*\*|__)(.*?)\1/g, '$2')
    .replace(/\*([^*]+)\*/g, '$1')
    .replace(/(^|[\s(])_([^_]+)_(?=$|[\s.,;:!?)])/g, '$1$2')
    .replace(/\s+/g, ' ')
    .trim();
}

export function newRequestId() {
  return (
    globalThis.crypto?.randomUUID?.() ??
    `${Date.now()}-${Math.random().toString(36).slice(2)}`
  );
}
