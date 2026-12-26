import { onDestroy } from 'svelte';
import { inspectSkill } from '$lib/api.js';

// An inventory change can require another read of the open package. Keep
// its content visible only while the original owner still matches.
export function createSkillInspection(loadInventory) {
  let inspected = $state(null);
  let inspectLoading = $state(false);
  let inspectError = $state('');
  let inspectVersion = 0;
  let disposed = false;
  onDestroy(() => {
    disposed = true;
    inspectVersion++;
  });

  function clear() {
    inspected = null;
    inspectError = '';
    inspectLoading = false;
    inspectVersion++;
  }

  function inspectedPackage(entry) {
    return (
      inspected?.id === entry.id &&
      inspected.ownerBinding?.expected_incarnation ===
        entry.ownerBinding?.expected_incarnation
    );
  }

  async function inspect(entry, refresh) {
    const quiet = refresh && inspectedPackage(entry);
    if (!quiet) inspected = null;
    const version = ++inspectVersion;
    inspectLoading = true;
    inspectError = '';
    try {
      const result = await inspectSkill(entry.id, entry.ownerBinding);
      if (!disposed && version === inspectVersion) {
        inspected = { ...result, ownerBinding: entry.ownerBinding };
        inspectError = '';
        if (!quiet && entry.status === 'last_scanned') {
          await loadInventory(entry.id);
        }
      }
    } catch (error) {
      if (!disposed && version === inspectVersion) {
        inspected = null;
        inspectError = error.message;
      }
    } finally {
      if (!disposed && version === inspectVersion) inspectLoading = false;
    }
  }

  return {
    get inspected() {
      return inspected;
    },
    get loading() {
      return inspectLoading;
    },
    get error() {
      return inspectError;
    },
    canEdit(entry) {
      return !disposed && !inspectLoading && inspectedPackage(entry);
    },
    inspect,
    clear,
  };
}
