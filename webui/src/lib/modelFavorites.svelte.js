// The user's favorite Models, shared by every Model picker of this window.
//
// A favorite names a Model id, so all Connection rows of a Model share it. The
// store runs on what its page configures: the app uses the RPC API, an Extension
// page its page client; an unconfigured page has no favorites and no stars.
//
import { SvelteMap } from 'svelte/reactivity';
import { t } from './i18n.js';

// `stars` follow every change at once. `listed` decides which Models a picker
// puts first and keeps visible: it waits while a picker is open, so a click on a
// star never moves the rows under the pointer.

let transport = $state.raw(null);
let stars = $state.raw([]);
let listed = $state.raw([]);
let orderHolds = 0;
let readRevision = 0;

function settle() {
  if (orderHolds === 0) listed = stars;
}

function apply(models) {
  stars = Array.isArray(models) ? models : [];
  settle();
}

// `load()` answers `{models}`, `save(model, favorite)` the same; `onError(message)`
// tells the user that a change failed. `null` clears the store.
export function configureModelFavorites(next) {
  // Saves may still settle after the page closes or changes its client.
  // A retired client must neither block new reads nor publish its reply.
  transport = next && { api: next, pending: new SvelteMap(), refresh: false };
  readRevision += 1;
  apply([]);
}

export async function loadModelFavorites() {
  if (!transport) return;
  if (transport.pending.size) {
    transport.refresh = true;
    return;
  }
  const revision = ++readRevision;
  try {
    const result = await transport.api.load();
    if (revision === readRevision) apply(result?.models);
  } catch {
    // An older server has no favorites; a failed read keeps the last answer.
  }
}

function setStar(model, favorite) {
  if (stars.includes(model) === favorite) return;
  stars = favorite
    ? [...stars, model]
    : stars.filter((entry) => entry !== model);
  settle();
}

// Repeated clicks on one star reach the server in order. A failed write
// keeps its last confirmed state even if the recovery read also fails.
async function save(current, model, favorite, previous) {
  const before = previous ? (await previous)?.active : !favorite;
  if (current !== transport) return;
  try {
    const result = await current.api.save(model, favorite);
    return { active: favorite, models: result?.models };
  } catch {
    if (current !== transport) return;
    current.refresh = true;
    current.api.onError?.(t('dropdown.favoriteFailed'));
    return { active: before };
  }
}

async function toggle(model) {
  const current = transport;
  if (!current) return;
  const favorite = !stars.includes(model);
  setStar(model, favorite);
  readRevision += 1;
  // Overlapping saves and invalidations can arrive in any order. Only a
  // read after the last write can settle the whole list in that case.
  const { pending } = current;
  if (pending.size) current.refresh = true;
  const writing = save(current, model, favorite, pending.get(model));
  pending.set(model, writing);
  const result = await writing;
  if (current !== transport || pending.get(model) !== writing) return;
  pending.delete(model);
  setStar(model, result.active);
  if (pending.size) return;
  if (current.refresh) {
    current.refresh = false;
    await loadModelFavorites();
  } else apply(result.models);
}

// Option fields of a Model. `active` draws the star, `listed` is what the
// order and the suitability filter go by.
export function modelFavoriteFields(modelId) {
  if (!transport || typeof modelId !== 'string' || !modelId) return {};
  return {
    favorite: {
      active: stars.includes(modelId),
      listed: listed.includes(modelId),
      toggle: () => toggle(modelId),
    },
  };
}

export function favoritesFirst(options) {
  return [
    ...options.filter((option) => option.favorite?.listed),
    ...options.filter((option) => !option.favorite?.listed),
  ];
}

// While a picker shows its rows; the returned function ends the hold.
export function holdModelFavoriteOrder() {
  orderHolds += 1;
  let held = true;
  return () => {
    if (!held) return;
    held = false;
    orderHolds -= 1;
    settle();
  };
}
