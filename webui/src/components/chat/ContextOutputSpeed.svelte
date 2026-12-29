<script>
  // The Session's last measured streaming rate and first-token latency in the
  // context card. Until the first rate, only the latest latency shows.
  import { formatDurationMs } from '$lib/chatTimelinePresentation/time.js';
  import { activeLocaleTag, t } from '$lib/i18n.js';

  let { speed = null, latency = null } = $props();

  function speedText(rate) {
    const digits = rate < 10 ? 1 : 0;
    return t('chat.sessionSettings.speedValue', {
      rate: rate.toLocaleString(activeLocaleTag(), {
        maximumFractionDigits: digits,
        minimumFractionDigits: digits,
      }),
    });
  }

  const measured = $derived(
    speed?.basis === 'streaming' && speed.output_tokens_per_second > 0,
  );
  const sample = $derived(measured ? speed : latency);
  const parts = $derived.by(() => {
    const result = [];
    if (measured) {
      const value = speedText(speed.output_tokens_per_second);
      result.push(
        speed.estimated
          ? t('chat.sessionSettings.approximateValue', { value })
          : value,
      );
    }
    const provider = sample?.provider?.output_tokens_per_second;
    if (Number.isFinite(provider)) {
      result.push(
        t('chat.sessionSettings.providerSpeed', { speed: speedText(provider) }),
      );
    }
    if (Number.isFinite(sample?.first_token_ms)) {
      result.push(
        t('chat.sessionSettings.latencyValue', {
          duration: formatDurationMs(sample.first_token_ms),
        }),
      );
    }
    return result;
  });
</script>

{#if parts.length}
  <p class="output-speed">
    <strong>{t('chat.sessionSettings.speed')}</strong>
    <span>{parts.join(' · ')}</span>
  </p>
{/if}

<style>
  .output-speed {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    gap: 0 12px;
    margin: 10px 0 0;
    color: var(--text-med);
    font-size: var(--fs-label-sm);
    font-variant-numeric: tabular-nums;
  }
  strong {
    color: var(--text-hi);
    font-weight: 600;
  }
</style>
