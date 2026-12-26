import {
  disableCronJob,
  enableCronJob,
  retryCronDelivery,
  markCronRead,
  convertCronToReminder,
  deleteCronJob,
} from '$lib/api.js';
import { CRON_STATUS_ACTIVE } from '$lib/cronView.js';
import { t } from '$lib/i18n.js';
import { isTerminalJob } from './presentation.js';

export function createJobActions(
  context,
  { autosaveContext, onConverted, onDeleted },
) {
  // Only the row with a pending mutation needs its controls disabled.
  const state = $state({
    mutatingJobId: '',
    convertingJobId: '',
    deleteConfirmJob: null,
  });

  async function retryDelivery(job, delivery = null) {
    if (!job?.id || state.mutatingJobId) return false;
    state.mutatingJobId = job.id;
    try {
      if (delivery) {
        const result = await retryCronDelivery(job.id, { delivery });
        context.showToast(
          t('cron.delivery.rebound', {
            count: result.rebound_notifications ?? 0,
          }),
          'success',
        );
      } else await retryCronDelivery(job.id);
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
      await markCronRead(job.id, { alert_at: job.unread_alert.at });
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
      if (job.status === CRON_STATUS_ACTIVE) {
        await disableCronJob(job.id);
        context.showToast(t('cron.messages.disabled'));
      } else {
        await enableCronJob(job.id);
        context.showToast(t('cron.messages.enabled'));
      }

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
        const { job: converted } = await convertCronToReminder(job.id);
        if (!context.destroyed) onConverted(job.id, converted);
        await context.loadJobs({ silent: true, external: true });
        context.showToast(t('calendar.converted'));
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
      await deleteCronJob(job.id);
      context.showToast(t('cron.messages.deleted'));
      await context.loadJobs({ silent: true });
      onDeleted(job.id);
    } catch (error) {
      context.showToast(t('cron.errors.delete'), 'error', error);
    } finally {
      state.mutatingJobId = '';
    }
  }

  return {
    state,
    retryDelivery,
    acknowledgeAlert,
    toggleJob,
    convertToReminder,
    deleteJob,
    cancelDeleteJob,
    confirmDeleteJob,
  };
}
