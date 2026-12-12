<script>
  import { t } from '$lib/i18n.js';
  import {
    isDesktopAccessor,
    openDesktopExternalUrl,
  } from '$lib/desktopBridge.js';
  import { formatAbsoluteTime } from '$lib/timeText.js';
  import Banner from '../ui/Banner.svelte';
  import CopyButton from '../ui/CopyButton.svelte';

  let {
    link,
    invite = false,
    expiresAt = '',
    botFather = false,
    children,
  } = $props();
  let openFailed = $state(false);
  let href = $derived(
    typeof link === 'string' && link.startsWith('https://t.me/') ? link : '',
  );
  let image = $derived(href && !botFather ? qrImage(href) : null);

  // The link contains a single-use credential. Generate the image in this
  // document so neither the credential nor the image leaves this browser.
  async function qrImage(value) {
    const { default: createCode } = await import('qrcode-generator');
    const code = createCode(0, 'M');
    code.addData(value);
    code.make();
    return code.createDataURL(5);
  }
  function open(event) {
    if (!isDesktopAccessor()) return;
    event.preventDefault();
    openFailed = false;
    void openDesktopExternalUrl(href).catch(() => {
      openFailed = true;
    });
  }
</script>

{#if href}
  <div class="telegram-link" class:telegram-link--simple={botFather}>
    {#if image}
      {#await image}
        <div class="telegram-link__space" aria-hidden="true"></div>
      {:then src}
        <img {src} width="174" height="174" alt={t('telegram.setup.linkQr')} />
      {:catch}
        <Banner variant="warn">{t('telegram.setup.qrError')}</Banner>
      {/await}
    {/if}
    <div class="telegram-link__description">
      {@render children?.()}
      <div class="telegram-link__actions">
        {#if invite}
          <code>{href}</code>
          <CopyButton
            text={href}
            variant="secondary"
            label={t('telegram.setup.copy')}
          />
        {:else}
          <a
            class={botFather ? 'btn-secondary' : 'btn-primary'}
            {href}
            target="_blank"
            rel="noopener noreferrer"
            referrerpolicy="no-referrer"
            onclick={open}
          >
            {botFather
              ? t('telegram.setup.botFather')
              : t('telegram.setup.open')}
            <svg
              width="14"
              height="14"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              stroke-width="2"
              stroke-linecap="round"
              stroke-linejoin="round"
              aria-hidden="true"
            >
              <path d="M7 17 17 7M7 7h10v10" />
            </svg>
          </a>
        {/if}
      </div>
      {#if expiresAt}
        <small
          >{t('telegram.setup.expires', {
            time: formatAbsoluteTime(expiresAt),
          })}</small
        >
      {/if}
    </div>
  </div>
  {#if openFailed}<Banner variant="error" role="alert"
      >{t('telegram.setup.openError')}</Banner
    >{/if}
{:else if link}
  <Banner variant="error" role="alert">{t('telegram.setup.linkError')}</Banner>
{/if}

<style>
  .telegram-link {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: var(--space-md);
  }
  .telegram-link img,
  .telegram-link__space {
    width: min(174px, 100%);
    height: auto;
    margin-inline: auto;
    border-radius: var(--r-md);
    aspect-ratio: 1;
    image-rendering: pixelated;
  }
  .telegram-link__description {
    display: grid;
    gap: 12px;
    flex: 1 1 210px;
    min-width: 0;
  }
  .telegram-link__actions {
    display: flex;
    gap: var(--space-sm);
    align-items: center;
    min-width: 0;
  }
  .telegram-link__actions a {
    text-decoration: none;
  }
  .telegram-link--simple .telegram-link__actions {
    order: -1;
  }
  code {
    padding: var(--space-sm);
    min-width: 0;
    border-radius: var(--r-md);
    background: var(--field-surface);
    font: var(--fs-label-sm)/1.4 var(--font-mono);
    color: var(--text-hi);
    overflow-wrap: anywhere;
    user-select: all;
  }
  small {
    color: var(--text-lo);
    font-size: var(--fs-label-sm);
  }
</style>
