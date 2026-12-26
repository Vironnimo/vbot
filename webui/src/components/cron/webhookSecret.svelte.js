import { getCronWebhookSecret, rotateCronWebhookSecret } from '$lib/api.js';
import { t } from '$lib/i18n.js';

export function createWebhookSecret(context, getSelectedJobId) {
  const state = $state({ value: '', busy: false, showRotateConfirm: false });
  let revision = 0;

  // Invalidate pending reads even if the user returns to the same job.
  function forgetSecret() {
    revision++;
    state.value = '';
    state.showRotateConfirm = false;
  }

  async function loadSecret(action) {
    const jobId = getSelectedJobId();
    const requestedRevision = revision;
    if (!jobId || state.busy) return;
    state.busy = true;
    try {
      const result =
        action === 'rotate'
          ? await rotateCronWebhookSecret(jobId)
          : await getCronWebhookSecret(jobId);
      if (
        !context.destroyed &&
        jobId === getSelectedJobId() &&
        revision === requestedRevision
      ) {
        state.value = typeof result?.secret === 'string' ? result.secret : '';
      }
      if (action === 'rotate') context.showToast(t('cron.webhook.rotated'));
    } catch (error) {
      context.showToast(
        action === 'rotate' ? t('cron.errors.rotate') : t('cron.errors.secret'),
        'error',
        error,
      );
    } finally {
      state.busy = false;
    }
  }

  async function toggleWebhookSecret() {
    if (state.value) {
      state.value = '';
      return;
    }
    return loadSecret('show');
  }

  function requestRotateSecret() {
    if (getSelectedJobId() && !state.busy) state.showRotateConfirm = true;
  }

  function cancelRotateSecret() {
    state.showRotateConfirm = false;
  }

  async function confirmRotateSecret() {
    state.showRotateConfirm = false;
    return loadSecret('rotate');
  }

  return {
    state,
    forgetSecret,
    toggleWebhookSecret,
    requestRotateSecret,
    cancelRotateSecret,
    confirmRotateSecret,
  };
}
