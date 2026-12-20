import { onMount } from 'svelte';
import { init } from '@vbot/extension-sdk/lib/i18n.js';
import { createExtensionPageClient } from '@vbot/extension-sdk/client';
import { applyExtensionTheme } from '@vbot/extension-sdk/lib/extensionTheme.js';
import { setApplicationTimeZone } from '@vbot/extension-sdk/lib/dateTimePrefs.svelte.js';
import { createExtensionModelCatalog } from '@vbot/extension-sdk/lib/extensionModelCatalog.svelte.js';
import { failureText, newRequestId } from './presentation.js';

export function createFactoryPageModel(bridgeClient) {
  const client = bridgeClient ?? createExtensionPageClient();
  const modelCatalog = createExtensionModelCatalog(client, { modelOnly: true });
  let route = $state('');
  let catalog = $state({});
  let factories = $state([]);
  let factory = $state(null);
  let members = $state([]);
  let jobs = $state([]);
  let needsAttention = $state([]);
  let running = $state([]);
  let upcoming = $state([]);
  let recentRuns = $state([]);
  let selectedRun = $state(null);
  let detail = $state(null);
  let assignments = $state([]);
  let blockedAssignments = $state([]);
  let decisions = $state([]);
  let approvals = $state([]);
  let reviews = $state([]);
  let nextAssignments = $state('');
  let assignmentPages = 1;
  let drafts = $state({});
  let validated = $state(false);
  let loading = $state(true);
  let error = $state('');
  let refreshError = $state('');
  let pending = $state('');
  let connected = false;
  let disposed = false;
  let generation = 0;
  let refreshPromise = null;
  let refreshAgain = false;
  let fullRefresh = false;
  let pickers = 0;
  let heldCatalog = null;

  const parts = $derived(route.split('/').filter(Boolean).map(decodePart));
  const view = $derived(
    ['job-run', 'assignment'].includes(parts[0])
      ? parts[0]
      : parts[0] === 'factory'
        ? parts[2] || 'overview'
        : 'overview',
  );
  const runId = $derived(parts[0] === 'job-run' ? parts[1] || '' : '');
  const assignmentId = $derived(parts[0] === 'assignment' ? parts[1] : '');
  const projectId = $derived(
    parts[0] === 'project'
      ? parts[1] || ''
      : factory?.project_id || catalog.projects?.[0]?.id || '',
  );
  const factoryId = $derived(
    parts[0] === 'factory'
      ? parts[1] || ''
      : detail?.assignment.factory_id ||
          selectedRun?.factory_id ||
          factory?.id ||
          '',
  );

  const call = (operation, args = {}) => client.operation(operation, args);

  function decodePart(part) {
    try {
      return decodeURIComponent(part ?? '');
    } catch {
      return '';
    }
  }

  function pickerOpen(open) {
    pickers = Math.max(0, pickers + (open ? 1 : -1));
    if (!pickers && heldCatalog) {
      catalog = heldCatalog;
      heldCatalog = null;
    }
  }

  async function loadCatalog() {
    const result = await call('catalog');
    if (disposed) return;
    const nextCatalog = {
      ...(result.catalog ?? result ?? {}),
      ...(result.triggers_available !== undefined
        ? { triggers_available: result.triggers_available }
        : {}),
    };
    // The CLI also uses this operation. Avoid keeping its abbreviated Model
    // rows in the page and its view memory alongside the live picker catalog.
    delete nextCatalog.models;
    if (pickers) heldCatalog = nextCatalog;
    else catalog = nextCatalog;
  }

  function refresh({ full = false } = {}) {
    refreshAgain = true;
    fullRefresh ||= full;
    if (refreshPromise) return refreshPromise;
    refreshPromise = (async () => {
      while (refreshAgain && !disposed) {
        refreshAgain = false;
        const readCatalog = fullRefresh;
        fullRefresh = false;
        const token = ++generation;
        const currentRoute = route;
        try {
          if (readCatalog || !catalog.projects) await loadCatalog();
          const nextFactories = [];
          let after = '';
          do {
            const page = await call('factory.list', {
              limit: 100,
              ...(after ? { after } : {}),
            });
            nextFactories.push(...page.factories);
            after = page.next_after;
          } while (after);

          let nextRun = null;
          let nextDetail = null;
          if (parts[0] === 'job-run' && parts[1]) {
            const runResult = await call('job_run.get', { run_id: parts[1] });
            nextRun = runResult.run
              ? { ...runResult.run, review: runResult.review }
              : null;
          } else if (assignmentId) {
            nextDetail = await call('assignment.get', {
              assignment_id: assignmentId,
            });
          }

          const targetFactoryId =
            parts[0] === 'factory'
              ? parts[1]
              : nextDetail?.assignment.factory_id ||
                nextRun?.factory_id ||
                nextFactories.find((item) =>
                  parts[0] === 'project'
                    ? item.project_id === parts[1]
                    : item.state !== 'archived',
                )?.id ||
                (parts[0] !== 'project' ? nextFactories[0]?.id : '') ||
                '';

          let dashboard = null;
          if (targetFactoryId) {
            dashboard = await call('dashboard.get', {
              factory_id: targetFactoryId,
              recent_limit: 20,
              upcoming_limit: 10,
            });
            for (let n = 1; n < assignmentPages && dashboard.next_after; n++) {
              const page = await call('assignment.list', {
                factory_id: targetFactoryId,
                after: dashboard.next_after,
              });
              dashboard.assignments.push(...page.assignments);
              dashboard.next_after = page.next_after;
            }
          }

          if (disposed || currentRoute !== route || token !== generation) {
            refreshAgain = !disposed;
            continue;
          }

          factories = nextFactories;
          selectedRun = nextRun;
          detail = nextDetail;
          factory = dashboard?.factory ?? null;
          members = dashboard?.members ?? [];
          jobs = dashboard?.jobs ?? [];
          needsAttention = dashboard?.needs_attention ?? [];
          running = dashboard?.running ?? [];
          upcoming = dashboard?.upcoming ?? [];
          recentRuns = dashboard?.recent_runs ?? [];
          assignments = dashboard?.assignments ?? [];
          blockedAssignments = dashboard?.blocked_assignments ?? [];
          nextAssignments = dashboard?.next_after ?? '';
          decisions = dashboard?.decisions ?? [];
          approvals = dashboard?.approvals ?? [];
          reviews = dashboard?.reviews ?? [];
          validated = true;
          refreshError = '';
          remember();
        } catch (cause) {
          if (!disposed && currentRoute === route) {
            validated = false;
            if (
              cause?.code === 'not_found' ||
              cause?.code === 'assignment_not_found' ||
              cause?.code === 'factory_not_found'
            ) {
              await client.replaceRoute('');
            } else {
              refreshError = failureText(cause);
            }
          }
        } finally {
          if (!disposed && currentRoute === route) loading = false;
        }
      }
    })().finally(() => {
      refreshPromise = null;
    });
    return refreshPromise;
  }

  // The frame starts empty on every visit; the host keeps what the page showed
  // last (client.viewMemory), so a revisit of the same place renders it at
  // once and the first refresh updates it silently.
  function remember() {
    client.viewMemory?.write({
      route,
      catalog,
      factories,
      factory,
      members,
      jobs,
      needsAttention,
      running,
      upcoming,
      recentRuns,
      selectedRun,
      drafts,
      assignments,
      blockedAssignments,
      decisions,
      approvals,
      reviews,
    });
  }

  function restore(place) {
    // Private detail is fetched on demand and never part of the starting picture.
    if (assignmentId) return false;
    const saved = client.viewMemory?.read();
    if (!saved || saved.route !== place) return false;
    catalog = saved.catalog ?? {};
    factories = saved.factories ?? [];
    factory = saved.factory ?? null;
    members = saved.members ?? [];
    jobs = saved.jobs ?? [];
    needsAttention = saved.needsAttention ?? [];
    running = saved.running ?? [];
    upcoming = saved.upcoming ?? [];
    recentRuns = saved.recentRuns ?? [];
    selectedRun = saved.selectedRun ?? null;
    assignments = saved.assignments ?? [];
    blockedAssignments = saved.blockedAssignments ?? [];
    decisions = saved.decisions ?? [];
    approvals = saved.approvals ?? [];
    reviews = saved.reviews ?? [];
    return true;
  }

  async function applyRoute(next, { initial = false } = {}) {
    const valid =
      next === '' ||
      next === '/' ||
      /^\/project\/[^/]+$/.test(next) ||
      /^\/factory\/[^/]+(?:\/(?:jobs|team|settings))?$/.test(next) ||
      /^\/factory\/[^/]+\/assignment\/new$/.test(next) ||
      /^\/assignment\/[^/]+(?:\/(?:decision|participant)\/[^/]+)?$/.test(
        next,
      ) ||
      /^\/job-run\/[^/]+$/.test(next);
    if (!valid) {
      await client.replaceRoute('');
      next = '';
    }
    const normalized = next === '/' ? '' : next;
    if (!initial && route === normalized) return;
    const sameAssignment = Boolean(
      assignmentId &&
      normalized.split('/')[1] === 'assignment' &&
      decodePart(normalized.split('/')[2]) === detail?.assignment.id,
    );
    if (initial) drafts = client.viewMemory?.read()?.drafts ?? {};
    assignmentPages = 1;
    route = normalized;
    error = '';
    if (sameAssignment && validated) return;
    validated = false;
    refreshError = '';
    detail = null;
    selectedRun = null;
    factory = null;
    loading = !(initial && restore(normalized));
    // View memory can predate Projects registered while this page was away.
    await refresh({ full: initial });
  }

  async function navigate(next) {
    if (next === route) return;
    try {
      await client.pushRoute(next);
    } catch (cause) {
      if (!disposed) error = failureText(cause);
    }
  }

  async function mutate(operation, args = {}) {
    if (pending || !validated) return null;
    const place = route;
    pending = operation;
    error = '';
    try {
      const result = await call(operation, args);
      if (disposed) return null;
      await refresh({
        full: ['factory.create', 'member.create', 'member.add'].includes(
          operation,
        ),
      });
      return result;
    } catch (cause) {
      if (!disposed && route === place) {
        error = failureText(cause);
        await refresh();
      }
      return null;
    } finally {
      if (!disposed) pending = '';
    }
  }

  // Keep the receipt with the exact displayed version and payload. The page
  // never resends a mutation on its own, even after a lost bridge reply.
  function draft(key) {
    return drafts[key]?.text ?? '';
  }

  function editDraft(key, text) {
    drafts[key] = { ...drafts[key], text };
  }

  async function submit(key, operation, args) {
    if (pending || !validated) return null;
    const fingerprint = JSON.stringify(args);
    const previous = drafts[key];
    const requestId =
      previous?.fingerprint === fingerprint
        ? previous.requestId
        : newRequestId();
    drafts[key] = { ...previous, fingerprint, requestId };
    remember();
    const result = await mutate(operation, { ...args, request_id: requestId });
    if (result && drafts[key]?.text === previous?.text) {
      delete drafts[key];
      remember();
    }
    return result;
  }

  async function openSession({ agent_id, session_id, project_id }) {
    try {
      await client.openSession({ agent_id, session_id, project_id });
    } catch (cause) {
      if (!disposed) error = failureText(cause);
    }
  }

  async function resolveAssignment({ assignment_id }) {
    if (!assignment_id || disposed || parts[3] !== 'new') return;
    try {
      await client.replaceRoute(
        '/assignment/' + encodeURIComponent(assignment_id),
      );
    } catch (cause) {
      if (!disposed) error = failureText(cause);
    }
  }

  async function openExternal(url) {
    const place = route;
    error = '';
    try {
      await client.openExternalUrl(url);
    } catch (cause) {
      if (!disposed && route === place) error = failureText(cause);
    }
  }

  function acceptFactory(record) {
    if (record && factory?.id === record.id) {
      factory = { ...factory, ...record };
    }
  }

  function acceptMember(record) {
    if (record) {
      members = members.map((item) =>
        item.id === record.id ? { ...item, ...record } : item,
      );
    }
  }

  async function openAgentProfile(agentId, incarnation, targetFactoryId) {
    if (!agentId || !incarnation) return;
    try {
      await client.openAgent(agentId, {
        expectedIncarnation: incarnation,
        ...(targetFactoryId ? { relatedScope: targetFactoryId } : {}),
      });
      await refresh({ full: true });
    } catch (cause) {
      if (!disposed) error = failureText(cause);
    }
  }

  onMount(() => {
    const offContext = client.onContext((context) => {
      applyExtensionTheme(context.theme);
      setApplicationTimeZone(context.timezone ?? null);
      document.documentElement.lang = init(context.locale);
      const initialLoad = !connected;
      connected = true;
      void applyRoute(context.route ?? '', { initial: initialLoad });
    });
    const offInvalidation = client.onInvalidation(({ change } = {}) => {
      if (!change) validated = false;
      if (
        !change ||
        [
          'factories',
          'members',
          'jobs',
          'job_runs',
          'assignments',
          'decisions',
          'board',
          'reviews',
          'topics',
          'agents',
          'permissions_approvals',
        ].includes(change.resource)
      ) {
        void refresh({ full: !change || change.resource === 'agents' });
      }
    });
    return () => {
      disposed = true;
      generation++;
      offContext();
      offInvalidation();
      if (!bridgeClient) client.dispose();
    };
  });

  return {
    client,
    modelCatalog,
    call,
    mutate,
    draft,
    editDraft,
    submit,
    openSession,
    openExternal,
    resolveAssignment,
    refresh,
    navigate,
    pickerOpen,
    openAgentProfile,
    acceptFactory,
    acceptMember,
    get route() {
      return route;
    },
    get view() {
      return view;
    },
    get runId() {
      return runId;
    },
    get decisionId() {
      return parts[2] === 'decision' ? parts[3] : '';
    },
    get participantId() {
      return parts[2] === 'participant' ? parts[3] : '';
    },
    get detail() {
      return detail;
    },
    get blockedAssignments() {
      return blockedAssignments;
    },
    get assignments() {
      return assignments;
    },
    get moreAssignments() {
      return Boolean(nextAssignments);
    },
    loadMoreAssignments() {
      assignmentPages++;
      return refresh();
    },
    get decisions() {
      return decisions;
    },
    get approvals() {
      return approvals;
    },
    get reviews() {
      return reviews;
    },
    get validated() {
      return validated;
    },
    get projectId() {
      return projectId;
    },
    get factoryId() {
      return factoryId;
    },
    get catalog() {
      return catalog;
    },
    get factories() {
      return factories;
    },
    get factory() {
      return factory;
    },
    get members() {
      return members;
    },
    get jobs() {
      return jobs;
    },
    get needsAttention() {
      return needsAttention;
    },
    get running() {
      return running;
    },
    get upcoming() {
      return upcoming;
    },
    get recentRuns() {
      return recentRuns;
    },
    get selectedRun() {
      return selectedRun;
    },
    get loading() {
      return loading;
    },
    get error() {
      return error;
    },
    get refreshError() {
      return refreshError;
    },
    get pending() {
      return pending;
    },
  };
}
