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
  const mutating = new SvelteSet();
  const state = $state({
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
    if (!job?.id || mutating.size) return false;
    mutating.add(job.id);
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
      mutating.delete(job.id);
    }
  }

  async function acknowledgeAlert(job) {
    if (!job?.id || !job.unread_alert?.at || mutating.size) return;
    mutating.add(job.id);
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
      mutating.delete(job.id);
    }
  }

  async function toggleJob(job) {
    if (!job?.id || isTerminalJob(job) || mutating.has(job.id)) return;

    mutating.add(job.id);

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
      mutating.delete(job.id);
    }
  }

  function convertToReminder(job) {
    if (!job?.can_convert_to_reminder || mutating.size) return;
    const revision = job.reminder_revision;
    return autosaveContext.requestTransition(async () => {
      if (mutating.size) return;
      if (
        context.jobs.find((item) => item.id === job.id)?.reminder_revision !==
        revision
      ) {
        context.showToast(t('calendar.errors.conversionChanged'), 'error');
        return;
      }
      mutating.add(job.id);
      state.convertingJobId = job.id;
      try {
        const result = await changeJob(job, (id) =>
          convertCronToReminder(id, revision),
        );
        if (!context.destroyed) onConverted(job.id);
        reportCronChange(context.onToast, result, {
          id: job.id,
          title: t('calendar.converted'),
        });
        await context.loadJobs({ silent: true, external: true });
      } catch (error) {
        if (error?.code === 'settings_conflict') {
          context.showToast(t('calendar.errors.conversionChanged'), 'error');
          await context.loadJobs({ silent: true, external: true });
        } else {
          context.showToast(t('calendar.errors.convert'), 'error', error);
        }
      } finally {
        state.convertingJobId = '';
        mutating.delete(job.id);
      }
    });
  }

  function deleteJob(job) {
    if (!job?.id || mutating.has(job.id)) {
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
    if (!job?.id || mutating.has(job.id)) {
      return;
    }

    mutating.add(job.id);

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
      mutating.delete(job.id);
    }
  }

  return {
    state,
    isMutating(id) {
      return id === undefined ? mutating.size > 0 : mutating.has(id);
    },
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
