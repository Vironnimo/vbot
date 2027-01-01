<script>
  import { t } from '$lib/i18n.js';
</script>

<!-- The mark of a pinned Session at the end of its row. -->
<span class="session-pin" role="img" aria-label={t('sessions.pinned')}>
  <svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true">
    <path
      d="M6 2.5h4M6.75 2.5l-.5 4.25L4 9.5h8L9.75 6.75l-.5-4.25M8 9.5v4"
      fill="none"
      stroke="currentColor"
      stroke-width="1.5"
      stroke-linecap="round"
      stroke-linejoin="round"
    />
  </svg>
</span>
