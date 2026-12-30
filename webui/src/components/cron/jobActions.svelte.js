import { SvelteSet } from 'svelte/reactivity';
import {
  disableCronJob,
  enableCronJob,
  retryCronDelivery,
  markCronRead,
  convertCronToReminder,
  deleteCronJob,
} from '$lib/api.js';
import { CRON_STATUS_ACTIVE, trackCronRequest } from '$lib/cronView.js';
import { t } from '$lib/i18n.js';
import { isTerminalJob, reportCronChange } from './presentation.js';

export function createJobActions(
  context,
  { autosaveContext, onChanged, onConverted, onDeleted },
) {
  // Only the row with a pending mutation needs its controls disabled.
  const state = $state({
    mutatingJobId: '',
    convertingJobId: '',
    deleteConfirmJob: null,
  });

  // The change is authoritative even if the following list read fails.
  // Actions on different rows can overlap and cross an Agent rename.
  const requests = new SvelteSet();
  async function changeJob(job, submit) {
    const request = trackCronRequest({ agent_id: job.agent_id });
    requests.add(request);
    try {
      const result = await submit(job.id);
      const saved = result?.job ?? result;
      if (saved?.id === job.id)
        onChanged(job.id, () => request.resolveJob(saved));
      return result;
    } finally {
      requests.delete(request);
    }
  }

  async function retryDelivery(job, delivery = null) {
    if (!job?.id || state.mutatingJobId) return false;
    state.mutatingJobId = job.id;
    try {
      const result = await changeJob(
        job,
        delivery
          ? (id) => retryCronDelivery(id, { delivery })
          : retryCronDelivery,
      );
      reportCronChange(context.onToast, result, {
        id: job.id,
        title: delivery
          ? t('cron.delivery.rebound', {
              count: result.rebound_notifications ?? 0,
            })
          : undefined,
      });
      await context.loadJobs({ silent: true });
      return true;
    } catch (error) {
      context.showToast(t('cron.delivery.retryError'), 'error', error);
      return false;
    } finally {
      state.mutatingJobId = '';
    }
  }

  async function acknowledgeAlert(job) {
    if (!job?.id || !job.unread_alert?.at || state.mutatingJobId) return;
    state.mutatingJobId = job.id;
    try {
      // A newer alert may already be waiting while the list refreshes.
      const result = await markCronRead(job.id, {
        alert_at: job.unread_alert.at,
      });
      if (result?.unread_alert_at === null)
        onChanged(job.id, (row) =>
          row.unread_alert?.at === job.unread_alert.at
            ? { ...row, unread_alert: null }
            : row,
        );
      reportCronChange(context.onToast, result, { id: job.id });
      await context.loadJobs({ silent: true });
    } catch (error) {
      context.showToast(t('cron.alert.acknowledgeError'), 'error', error);
    } finally {
      state.mutatingJobId = '';
    }
  }

  async function toggleJob(job) {
    if (!job?.id || isTerminalJob(job)) return;

    state.mutatingJobId = job.id;

    try {
      const active = job.status === CRON_STATUS_ACTIVE;
      const result = await changeJob(
        job,
        active ? disableCronJob : enableCronJob,
      );
      reportCronChange(context.onToast, result, {
        id: job.id,
        title: active
          ? t('cron.messages.disabled')
          : t('cron.messages.enabled'),
      });
      await context.loadJobs({ silent: true });
    } catch (error) {
      context.showToast(t('cron.errors.toggle'), 'error', error);
    } finally {
      state.mutatingJobId = '';
    }
  }

  function convertToReminder(job) {
    if (!job?.can_convert_to_reminder || state.mutatingJobId) return;
    return autosaveContext.requestTransition(async () => {
      if (
        state.mutatingJobId ||
        !context.jobs.find((item) => item.id === job.id)
          ?.can_convert_to_reminder
      )
        return;
      state.mutatingJobId = job.id;
      state.convertingJobId = job.id;
      try {
        const result = await changeJob(job, convertCronToReminder);
        if (!context.destroyed) onConverted(job.id);
        reportCronChange(context.onToast, result, {
          id: job.id,
          title: t('calendar.converted'),
        });
        await context.loadJobs({ silent: true, external: true });
      } catch (error) {
        context.showToast(t('calendar.errors.convert'), 'error', error);
      } finally {
        state.convertingJobId = '';
        state.mutatingJobId = '';
      }
    });
  }

  function deleteJob(job) {
    if (!job?.id) {
      return;
    }
    state.deleteConfirmJob = job;
  }

  function cancelDeleteJob() {
    state.deleteConfirmJob = null;
  }

  async function confirmDeleteJob() {
    const job = state.deleteConfirmJob;
    state.deleteConfirmJob = null;
    if (!job?.id) {
      return;
    }

    state.mutatingJobId = job.id;

    try {
      const result = await deleteCronJob(job.id);
      if (!context.destroyed) onDeleted(job.id);
      reportCronChange(context.onToast, result, {
        id: job.id,
        title: t('cron.messages.deleted'),
      });
      await context.loadJobs({ silent: true });
    } catch (error) {
      context.showToast(t('cron.errors.delete'), 'error', error);
    } finally {
      state.mutatingJobId = '';
    }
  }

  return {
    state,
    renameAgent(oldId, newId) {
      for (const request of requests) request.renameAgent(oldId, newId);
    },
    retryDelivery,
    acknowledgeAlert,
    toggleJob,
    convertToReminder,
    deleteJob,
    cancelDeleteJob,
    confirmDeleteJob,
  };
}
