import { tick } from 'svelte';
import { loadComponent } from '$lib/lazyContent.js';
import { settingsPanelLoaders } from '$lib/settingsView/panelLoaders.js';

// Visited editors retain their drafts. Editors added only to complete the
// search index live until the search ends.
export function createSettingsPanels(pageNavigation, readPages, isLoading) {
  let visitedPages = $state({});
  let searchPages = $state({});
  let searchLoading = $state(false);
  let searchLoadError = $state(false);
  // Keep editors the user has actually opened, including drafts and sign-ins.
  $effect(() => {
    visitedPages[pageNavigation.activePageId] = true;
  });

  $effect(() => {
    if (!pageNavigation.searchActive || isLoading()) return;
    const remaining = [...readPages()];
    const pending = [];
    let current = true;
    searchLoading = true;
    searchLoadError = false;

    // Quick searches can use the current page immediately. Let the browser
    // handle input between other pages, without a slow import holding them up.
    let timer = setTimeout(nextPage, 100);
    function nextPage() {
      const page = remaining.shift();
      searchPages[page.id] = true;
      for (const id of page.sections) {
        pending.push(
          Promise.resolve(loadComponent(settingsPanelLoaders[id])).catch(() => {
            if (current) searchLoadError = true;
          }),
        );
      }
      if (remaining.length) {
        timer = setTimeout(nextPage, 0);
      } else {
        void Promise.all(pending).then(async () => {
          await tick();
          if (current) {
            pageNavigation.refreshSearchResults();
            searchLoading = false;
          }
        });
      }
    }
    return () => {
      current = false;
      clearTimeout(timer);
      searchPages = {};
    };
  });

  return {
    get searching() {
      return searchLoading;
    },
    get failed() {
      return searchLoadError;
    },
    shouldMount(pageId) {
      return (
        visitedPages[pageId] ||
        pageNavigation.activePageId === pageId ||
        searchPages[pageId]
      );
    },
  };
}
