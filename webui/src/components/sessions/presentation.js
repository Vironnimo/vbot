import { asText as asSharedText } from '$lib/values.js';
import { activeLocaleTag, t } from '$lib/i18n.js';
import { formatMoment } from '$lib/timeText.js';
import {
  sessionActivityLabel as activityLabel,
  sessionActivityText,
} from '$lib/sessionActivity.js';
import {
  sessionDisplayName,
  sessionParentReference,
} from '$lib/sessionListView.js';
import { sessionKindIcon } from './kindIcons.js';

export const autofocusRename = (node) => {
  node.focus();
  node.select();
};

// Session details prefer the right of the list and can fall back above or
// below the row on narrow screens. The row already shows the
// name (and the Agent in the all-Agents list); the card adds when the Session
// was active and created, its Channel and the Session it descends from. A
// parent or fork source leads with its name when the loaded list knows it,
// otherwise with its Agent, followed by its id. `agents` is the roster
// ({address, name}) used to name Agents; `sessions` the loaded Session list;
// `projectName` the Project of a pinned row shown outside its Project's group.
// A by-Project group's card: its full name and how many Sessions it holds
// under the current filters, which the "Show more" button leaves out.
export function projectGroupHoverDetails(group) {
  return {
    title: group.name,
    rows: [
      {
        label: t('sessions.projects.sessionCount'),
        value: String(group.totalCount),
      },
    ],
    placement: 'right',
  };
}

export function sessionHoverDetails(
  session,
  {
    ownerName = session.owner_name,
    projectName = '',
    sessions = [],
    agents = [],
    nowMs = Date.now(),
  } = {},
) {
  const lastActive = formatMoment(
    session.last_active_at ?? session.created_at,
    { nowMs },
  );
  const created = session.created_at
    ? formatMoment(session.created_at, { nowMs })
    : '';
  const rows = [
    ...(ownerName
      ? [{ label: t('sessions.details.agent'), value: ownerName }]
      : []),
    ...(projectName
      ? [{ label: t('sessions.details.project'), value: projectName }]
      : []),
    {
      label: t('sessions.last_active'),
      value: lastActive || t('common.unknown'),
    },
  ];
  // A Session started and last active within the same minute reads the same
  // moment twice.
  if (created && created !== lastActive) {
    rows.push({ label: t('sessions.details.created'), value: created });
  }
  if (session.source_channel_id) {
    rows.push({
      label: t('sessions.source_channel'),
      value: session.source_channel_id,
      mono: true,
    });
  }
  const origin = sessionParentReference(session);
  if (origin) {
    rows.push(
      ...originRows(origin, {
        label:
          origin.kind === 'fork'
            ? t('sessions.details.forkedFrom')
            : t('sessions.subagent_parent'),
        sessions,
        agents,
      }),
    );
  }

  // The row's marker gives way to its "..." button while the row is hovered
  // or focused, so the card shows that icon with its meaning, and the other
  // kinds its origin rows do not already name.
  const legend = sessionKinds(session)
    .filter(
      ({ kind }, index) =>
        index === 0 || (kind !== 'fork' && kind !== 'subagent'),
    )
    .map((kind) => ({ icon: sessionKindIcon(kind), label: kind.label }));
  return {
    title: session.display_name || sessionDisplayName(session),
    ...(legend.length > 0 ? { legend } : {}),
    rows,
    placement: 'right',
  };
}

function originRows(origin, { label, sessions, agents }) {
  const address = origin.project_id
    ? `${origin.agent_id}@${origin.project_id}`
    : origin.agent_id;
  const agentName =
    agents.find((agent) => agent?.address === address)?.name || address;
  const known = sessions.find(
    (candidate) =>
      candidate?.id === origin.session_id &&
      (!candidate.agent_address || candidate.agent_address === address),
  );
  if (known) {
    return [
      {
        label,
        value: t('sessions.details.originValue', {
          session: known.display_name || sessionDisplayName(known),
          agent: agentName,
        }),
      },
    ];
  }
  return [
    {
      label,
      value: t('sessions.details.originOfAgent', { agent: agentName }),
    },
    {
      label: t('sessions.details.originId'),
      value: origin.session_id,
      mono: true,
    },
  ];
}

// A working or waiting Session row's work in words: "Working" or what it
// waits for ("Waiting for 2 Sub-Agents").
export function sessionActivityLabel(session) {
  return activityLabel(rowWork(session));
}

// The status card of a working or waiting Session row: its work and the span
// so far ("Waiting for 1 command · 4m 12s").
export function sessionActivityDetails(session, { nowMs = Date.now() } = {}) {
  return {
    text: sessionActivityText(rowWork(session), nowMs),
    placement: 'right',
  };
}

function rowWork(session) {
  return {
    state: session.activity_state,
    workStartedAt: session.work_started_at,
    waitingFor: session.waiting_for,
  };
}

// The latest result matching the Session policy can precede the latest unread Run.
export function unreadRunDetails(session, { nowMs = Date.now() } = {}) {
  const status = asText(session.unread_marker?.status);
  return {
    text: t('sessions.unreadCompletionHint'),
    rows: [
      {
        label: t('sessions.details.runResult'),
        value: RUN_STATUS_LABELS[status]?.() ?? status,
        tone: RUN_STATUS_TONES[status],
      },
      {
        label: t('sessions.details.runFinished'),
        value: formatMoment(session.unread_marker?.completed_at, { nowMs }),
      },
    ],
    placement: 'right',
  };
}

const RUN_STATUS_LABELS = {
  completed: () => t('chat.runStatus.completed'),
  failed: () => t('chat.runStatus.failed'),
  cancelled: () => t('chat.runStatus.cancelled'),
  interrupted: () => t('chat.runStatus.interrupted'),
};

const RUN_STATUS_TONES = {
  completed: 'success',
  failed: 'danger',
  cancelled: 'warning',
  interrupted: 'warning',
};

export const resolvePlatformLabel = (platform) => {
  if (platform === 'telegram') {
    return t('sessions.platform_telegram');
  }
  if (platform === 'discord') {
    return t('sessions.platform_discord');
  }
  const normalizedPlatform = asText(platform);
  if (!normalizedPlatform) {
    return t('sessions.platform_channel');
  }
  return `${normalizedPlatform.slice(0, 1).toUpperCase()}${normalizedPlatform.slice(1)}`;
};

const REFLECTION_RUN_KINDS = [
  'memory_reflection',
  'skill_reflection',
  'reflection',
];

// List the most specific markers first. Run kinds cover the whole Session,
// so an Automation can appear here even when the user started the chat.
export function sessionKinds(session) {
  const kinds = REFLECTION_RUN_KINDS.filter((runKind) =>
    session.run_kinds.includes(runKind),
  ).map((runKind) => ({
    kind: runKind,
    label: t(`sessions.runKind.${runKind}`),
  }));
  if (session.is_subagent_session) {
    kinds.push({ kind: 'subagent', label: t('chat.subagent.label') });
  }
  if (session.platform) {
    kinds.push({
      kind: `platform-${session.platform}`,
      platform: session.platform,
      label: resolvePlatformLabel(session.platform),
    });
  }
  if (session.run_kinds.includes('cron')) {
    kinds.push({ kind: 'cron', label: t('sessions.runKind.cron') });
  }
  if (session.is_fork) {
    kinds.push({ kind: 'fork', label: t('sessions.fork') });
  }
  return kinds;
}

// The one marker icon a row shows: its most specific kind.
export function sessionMarker(session) {
  return sessionKinds(session)[0] ?? null;
}

export function asText(value) {
  return asSharedText(value).trim();
}

// A refused delete names, in the user's words, what still runs in the Session;
// other refusals keep the server's explanation.
export function sessionDeleteErrorText(error) {
  if (error?.code === 'session_busy') return t('sessions.delete_busy');
  if (error?.code === 'session_in_use') {
    const references = Array.isArray(error.details?.data?.references)
      ? error.details.data.references
      : [];
    const names = references.map(sessionReferenceText).filter(Boolean);
    if (names.length > 0) {
      return t('sessions.delete_in_use', { references: formatList(names) });
    }
  }
  return error?.message || t('sessions.delete_error');
}

function sessionReferenceText(reference) {
  const name = asText(reference?.name);
  if (reference?.kind === 'cron') {
    return t('sessions.reference_cron', { name });
  }
  if (reference?.kind === 'bootstrap') {
    return t('sessions.reference_bootstrap', { name });
  }
  return '';
}

function formatList(items) {
  try {
    return new Intl.ListFormat(activeLocaleTag(), {
      style: 'long',
      type: 'conjunction',
    }).format(items);
  } catch {
    return items.join(', ');
  }
}
