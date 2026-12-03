import { onDestroy, untrack } from 'svelte';
import { SvelteSet } from 'svelte/reactivity';
import { loadCronActivity } from '$lib/api.js';
import { createCoalescedRefresh } from '$lib/sessionInvalidation.js';

// The shell owns the counter even while Schedules is closed. The same snapshot
// feeds its rows; it contains counts and read cursors, never transcripts.
export function createScheduleActivity(context) {
  let jobs = $state.raw({});
  let jobsJSON = '{}';
  let unreadSessions = new SvelteSet();
  let changedDuringRead;
  let count = $state(0);
  let error = $state('');
  let hasSchedules = true;
  let disposed = false;
  let retryTimer;
  const refresher = createCoalescedRefresh(async () => {
    if (context.unavailable) return false;
    changedDuringRead = new SvelteSet();
    try {
      const response = await loadCronActivity();
      if (disposed) return false;
      const next = response.jobs ?? {};
      const serialized = JSON.stringify(next);
      if (serialized !== jobsJSON) {
        jobsJSON = serialized;
        jobs = next;
        unreadSessions = new SvelteSet(
          Object.values(next).flatMap((job) =>
            (job.unread_sessions ?? []).map(sessionKey),
          ),
        );
      }
      hasSchedules = Object.keys(next).length > 0;
      if ([...changedDuringRead].some((key) => unreadSessions.has(key)))
        refresher.schedule(['schedules']);
      count = response.notification_count;
      error = '';
      clearTimeout(retryTimer);
      return true;
    } catch (failure) {
      if (!disposed) {
        error = failure.message;
        clearTimeout(retryTimer);
        retryTimer = setTimeout(() => refresher.schedule(['schedules']), 10000);
      }
      return false;
    } finally {
      changedDuringRead = null;
    }
  });
  $effect(() => {
    void context.refreshToken;
    void context.connection;
    if (context.unavailable) return;
    untrack(() => refresher.schedule(['schedules']));
  });
  function sessionChanged(scope, workChanged = false) {
    if (
      disposed ||
      context.unavailable ||
      (!hasSchedules && !changedDuringRead)
    )
      return;
    // Archives, restores, renames and edited History can change even the count
    // of already-read Runs. Exact ordinary Session updates carry no such change.
    if (
      !scope?.session_id ||
      scope.deleted_session_id ||
      scope.schedule_id ||
      scope.history === 'replaced'
    ) {
      refresher.schedule(['schedules']);
    } else if (scope.read_run_id || workChanged) {
      const key = sessionKey(scope);
      if (unreadSessions.has(key)) refresher.schedule(['schedules']);
      // A read or work change can race the first snapshot containing this
      // Session's newly unread result. Check it once the snapshot returns.
      else changedDuringRead?.add(key);
    }
  }
  onDestroy(() => {
    disposed = true;
    clearTimeout(retryTimer);
    refresher.destroy();
  });
  return {
    get jobs() {
      return jobs;
    },
    get count() {
      return count;
    },
    get error() {
      return error;
    },
    sessionChanged,
    refresh: () => refresher.run(['schedules']),
  };
}

function sessionKey(scope) {
  return JSON.stringify([
    scope.project_id ?? null,
    scope.agent_id,
    scope.session_id,
  ]);
}
