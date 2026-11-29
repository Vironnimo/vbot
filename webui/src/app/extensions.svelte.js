import { listExtensionPages, listExtensionContributions } from '$lib/api.js';
import { onDestroy, onMount, tick } from 'svelte';
import { t } from '$lib/i18n.js';
import { EXTENSION_THEME_TOKENS } from '$lib/extensionTheme.js';
import { catalogEntries } from '$lib/values.js';

export function createAppExtensions(context) {
  let extensionPages = $state([]);
  let contributions = $state([]);
  let apiCapabilities = $state({ version: null, features: [] });

  let pageLoad = null;
  let contributionLoad = null;
  let disposed = false;

  let extensionPagesRefreshQueued = false;
  let extensionInvalidationQueued = false;
  let contributionDeclarationsQueued = false;

  // Whether descriptors were requested before. The first load finds every
  // subscriber holding what it read when it mounted; each later load follows
  // a reconnect or an Extension layer change.
  let extensionPagesRequested = false;

  // Every WebUI surface that shows Extension data subscribes here: the open
  // Extension page (`ExtensionPage.svelte`), the pending-input requests
  // (`ExtensionRequests.svelte`) and declarative contribution sources.
  // Each listener filters what concerns it.
  const invalidationListeners = [];

  let invalidationRevision = 0;

  let extensionPageTheme = $state({});

  const refreshExtensionPageTheme = () => {
    const styles = getComputedStyle(document.documentElement);
    Object.assign(extensionPageTheme, {
      mode: styles.colorScheme === 'light' ? 'light' : 'dark',
      ...Object.fromEntries(
        Object.entries(EXTENSION_THEME_TOKENS).map(([name, token]) => [
          name,
          styles.getPropertyValue(token).trim(),
        ]),
      ),
    });
  };

  const allNavigationItems = $derived([
    ...context.navigationItems,
    ...extensionPages
      .filter((page) => page.navigation !== false)
      .map((page) => ({
        id: page.route,
        label: () => page.title,
        icon: page.icon,
        section: 'main',
      })),
  ]);

  // A global reset has neither owner nor change. A named change without an
  // owner identifies public core data. An owner names the Extension
  // whose data changed, and `change` the records (`{resource, ids,
  // revision}` from `ExtensionHost.publish_change`).
  function invalidate(owner, change = null, serviceResource = null) {
    const invalidation = Object.freeze({
      owner,
      change,
      serviceResource,
      revision: ++invalidationRevision,
    });
    for (const listener of [...invalidationListeners]) listener(invalidation);
  }

  function subscribeInvalidations(listener) {
    invalidationListeners.push(listener);
    return () => {
      const index = invalidationListeners.indexOf(listener);
      if (index >= 0) invalidationListeners.splice(index, 1);
    };
  }

  // A scoped Extension change: data the owner shows changed, while its page
  // descriptors did not, so they are not fetched again.
  function publishChange(scope) {
    if (scope.resource === 'page_badges') {
      void loadExtensionPages({ invalidate: false });
      return;
    }
    invalidate(scope.owner, {
      resource: scope.resource,
      ids: scope.ids,
      revision: scope.revision,
    });
  }

  // Data-only publications retain the Resource identity and dependency names;
  // they never fetch the Page or Contribution declaration catalogs.
  function publishResourceChange(event) {
    if (
      !event ||
      !['owner', 'epoch', 'resource', 'local_resource'].every(
        (key) => typeof event[key] === 'string' && event[key],
      ) ||
      !Number.isSafeInteger(event.revision) ||
      event.revision < 0 ||
      !Array.isArray(event.services) ||
      !event.services.every((name) => typeof name === 'string' && name)
    )
      return;
    const serviceResource = Object.freeze({
      owner: event.owner,
      epoch: event.epoch,
      local_resource: event.local_resource,
      services: Object.freeze([...event.services]),
    });
    invalidate(
      event.owner,
      { resource: event.resource, ids: [], revision: event.revision },
      serviceResource,
    );
  }

  async function loadPageDescriptors(signal) {
    const result = await listExtensionPages({ signal });
    if (signal.aborted) return false;
    extensionPages = catalogEntries(
      result?.pages,
      (page) => {
        if (
          typeof page?.extension !== 'string' ||
          !page.extension ||
          typeof page.page !== 'string' ||
          !page.page ||
          typeof page.title !== 'string' ||
          page.route !== `extension:${page.extension}:${page.page}`
        )
          return null;
        return page.route;
      },
      'Extension page',
    );
    context.onPagesLoaded?.();
    return true;
  }

  function applyUiDeclarations(result) {
    // An unavailable catalog restores built-ins instead of keeping an
    // Extension replacement whose registration may have been retired.
    contributions = Array.isArray(result?.contributions)
      ? catalogEntries(
          result.contributions,
          (item) => (typeof item?.surface === 'string' ? item.id : null),
          'Extension contribution',
        )
      : [];
    apiCapabilities = {
      version: result?.api_version ?? null,
      features: Array.isArray(result?.features) ? result.features : [],
    };
  }

  // A slow Contribution read cannot delay a Page reload or its invalidation.
  async function loadContributionDeclarations(replacePending) {
    if (disposed) return;
    if (replacePending) contributionLoad?.abort();
    contributionDeclarationsQueued = true;
    if (contributionLoad && !contributionLoad.signal.aborted) return;
    const controller = new AbortController();
    contributionLoad = controller;
    const { signal } = controller;
    while (contributionDeclarationsQueued && !signal.aborted) {
      contributionDeclarationsQueued = false;
      try {
        const declarations = await listExtensionContributions({ signal });
        // Let the shell apply the snapshots that arrived with this read
        // before mounting source controls for the new declarations.
        await tick();
        if (!signal.aborted) applyUiDeclarations(declarations);
      } catch {
        if (!signal.aborted) applyUiDeclarations(null);
      }
    }
    if (contributionLoad === controller) contributionLoad = null;
  }

  // Page descriptors load on every `connection_ready`, the first included,
  // and after an Extension reload. A connection replaces retired reads;
  // changes on the same connection coalesce into one follow-up request.
  const loadExtensionPages = async ({
    invalidate: shouldInvalidate = true,
    replacePending = false,
  } = {}) => {
    if (disposed) return false;
    if (replacePending) pageLoad?.controller.abort();
    if (shouldInvalidate)
      void Promise.resolve().then(() =>
        loadContributionDeclarations(replacePending),
      );
    extensionInvalidationQueued ||= shouldInvalidate;
    if (pageLoad && !pageLoad.controller.signal.aborted) {
      extensionPagesRefreshQueued = true;
      return pageLoad.promise;
    }
    const request = { controller: new AbortController(), promise: null };
    const { signal } = request.controller;
    const load = async () => {
      let updated = false;
      do {
        extensionPagesRefreshQueued = false;
        const invalidateSubscribers = extensionInvalidationQueued;
        extensionInvalidationQueued = false;
        const reload = extensionPagesRequested;
        extensionPagesRequested = true;
        try {
          updated = (await loadPageDescriptors(signal)) || updated;
        } catch {
          // Keep the last usable Page catalog until a later read succeeds.
        }
        if (signal.aborted) return false;
        if (reload && invalidateSubscribers) {
          // A replaced descriptor reloads its page first. Independently of
          // catalog success, retained pages and the other Extension surfaces
          // must catch up after a reconnect or an Extension reload.
          await tick();
          if (signal.aborted) return false;
          invalidate(null);
        }
      } while (extensionPagesRefreshQueued);
      return updated;
    };
    pageLoad = request;
    request.promise = load().finally(() => {
      if (pageLoad === request) pageLoad = null;
    });
    return request.promise;
  };

  onDestroy(() => {
    disposed = true;
    pageLoad?.controller.abort();
    contributionLoad?.abort();
  });

  const pageIndicators = $derived(
    Object.fromEntries(
      extensionPages
        .filter((page) => Number.isInteger(page.badge) && page.badge > 0)
        .map((page) => [
          page.route,
          {
            count: page.badge,
            tone: 'unread',
            label: t('extensions.page.attentionCount', { count: page.badge }),
          },
        ]),
    ),
  );

  function notify(notification) {
    if (
      typeof notification?.extension !== 'string' ||
      typeof notification.page_id !== 'string' ||
      typeof notification.title !== 'string' ||
      notification.title.length > 200 ||
      typeof notification.body !== 'string' ||
      notification.body.length > 2000 ||
      typeof notification.route !== 'string' ||
      notification.route.length > 1024 ||
      (notification.key != null &&
        (typeof notification.key !== 'string' || notification.key.length > 128))
    )
      return;
    const route = notification.route;
    if (
      route &&
      (!route.startsWith('/') ||
        /[\\?#%\p{C}]/u.test(route) ||
        route
          .slice(1)
          .split('/')
          .some((part) => !part || part === '.' || part === '..'))
    )
      return;
    let toastId;
    toastId = context.showToast({
      title: notification.title,
      message: notification.body,
      variant: 'info',
      key:
        notification.key == null
          ? undefined
          : JSON.stringify([
              'extension',
              notification.extension,
              notification.key,
            ]),
      actions: [
        {
          label: t('extensions.page.open'),
          onClick: async () => {
            let page = extensionPages.find(
              (page) =>
                page.extension === notification.extension &&
                page.page === notification.page_id,
            );
            if (!page) {
              await loadExtensionPages({ invalidate: false });
              page = extensionPages.find(
                (page) =>
                  page.extension === notification.extension &&
                  page.page === notification.page_id,
              );
            }
            if (page) {
              context.openPage(
                page.route,
                route ? route.slice(1).split('/') : [],
              );
              context.dismissToast(toastId);
            }
          },
        },
      ],
    });
  }

  onMount(() => {
    refreshExtensionPageTheme();
    const themeObserver = new MutationObserver(refreshExtensionPageTheme);
    themeObserver.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ['class', 'style'],
    });
    const onExtensionPage = (event) => {
      const target = event.detail;
      if (
        target?.kind === 'open_extension_page' &&
        extensionPages.some(
          (page) =>
            page.extension === target.extension &&
            page.page === target.page &&
            page.route === target.route,
        )
      ) {
        context.selectView(target.route);
      }
    };
    window.addEventListener('vbot-extension-page', onExtensionPage);

    return () => {
      themeObserver.disconnect();
      window.removeEventListener('vbot-extension-page', onExtensionPage);
    };
  });
  return {
    get extensionPages() {
      return extensionPages;
    },
    get contributions() {
      return contributions;
    },
    get apiCapabilities() {
      return apiCapabilities;
    },
    publicChange(kind) {
      if (typeof kind === 'string' && kind !== 'extensions')
        invalidate(null, {
          resource: kind,
          ids: [],
          revision: invalidationRevision + 1,
        });
    },
    subscribeInvalidations,
    publishChange,
    publishResourceChange,
    notify,
    get pageIndicators() {
      return pageIndicators;
    },
    get extensionPageTheme() {
      return extensionPageTheme;
    },
    get allNavigationItems() {
      return allNavigationItems;
    },
    get loadExtensionPages() {
      return loadExtensionPages;
    },
  };
}
