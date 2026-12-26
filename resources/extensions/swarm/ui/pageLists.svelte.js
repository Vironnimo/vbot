import { failureText } from './failureText.js';
import { page } from './pagePresentation.js';
import { mergeProfiles } from './pageRefresh.js';

// `list` followed by the entries of `more` it does not hold yet.
function appendNew(list, more) {
  const known = new Set(list.map((item) => item.id));
  return [...list, ...more.filter((item) => !known.has(item.id))];
}

// Profile refreshes preserve newer revisions and creations that passed the read.
// Runs are ordered by the server, so a reload replaces the visible list.
export function createSwarmPageLists(host) {
  let profiles = $state([]);
  let swarms = $state([]);
  const profilePage = $state({ cursor: null, loading: false });
  const swarmPage = $state({ cursor: null, loading: false });

  let profilesRequest = null;
  let lastProfilesRead = null;
  let swarmsRequest = 0;

  const currentProfile = (id) => profiles.find((item) => item.id === id);

  async function loadProfiles() {
    const request = { createdIds: [] };
    profilesRequest = request;
    const wanted = profiles.length;
    try {
      let result = await host.call('profiles.list', { limit: 100 });
      let loadedProfiles = mergeProfiles([], page(result));
      const missing = (id) =>
        id && !loadedProfiles.some((item) => item.id === id);
      // After the initial list, a direct route stays pending through both
      // profiles.get and the catalog read, before it becomes the selection.
      const routeNeedsProfile = () => {
        if (!lastProfilesRead) return false;
        const id = host.pendingProfileId;
        return id !== 'new' && missing(id);
      };
      while (
        result.cursor &&
        (loadedProfiles.length < wanted ||
          missing(host.selectedProfileId) ||
          routeNeedsProfile())
      ) {
        if (host.disposed || request !== profilesRequest) return;
        result = await host.call('profiles.list', {
          limit: 100,
          cursor: result.cursor,
        });
        loadedProfiles = mergeProfiles(loadedProfiles, page(result));
      }
      if (host.disposed || request !== profilesRequest) return;
      applyProfiles(loadedProfiles, { reload: request });
      profilePage.cursor = result.cursor ?? null;
      lastProfilesRead = request;
      host.profilesLoaded();
    } finally {
      if (request === profilesRequest) profilesRequest = null;
    }
  }

  function applyProfiles(rows, { reload, selectId } = {}) {
    profiles = reload
      ? mergeProfiles(rows, profiles, reload.createdIds)
      : mergeProfiles(profiles, rows);
    host.profilesChanged({ reload: !!reload, selectId });
  }

  function savedProfile(profile, { created, selectId }) {
    if (created) profilesRequest?.createdIds.push(profile.id);
    applyProfiles([profile], { selectId });
  }

  async function loadSwarms() {
    const request = ++swarmsRequest;
    const result = await host.call('swarms.list', { limit: 100 });
    if (host.disposed || request !== swarmsRequest) return;
    swarms = page(result);
    swarmPage.cursor = result.cursor ?? null;
  }

  // A profile page becomes stale when a reload commits. A Run page becomes
  // stale as soon as the next reload starts, even if that reload fails.
  async function loadMore(state, operation, generation, append) {
    if (!state.cursor || state.loading) return;
    const request = generation();
    state.loading = true;
    host.error = '';
    try {
      const result = await host.call(operation, {
        limit: 100,
        cursor: state.cursor,
      });
      if (host.disposed || request !== generation()) return;
      append(page(result));
      state.cursor = result.cursor ?? null;
    } catch (cause) {
      if (!host.disposed) host.error = failureText(cause);
    } finally {
      if (!host.disposed) state.loading = false;
    }
  }

  return {
    get profiles() {
      return profiles;
    },
    get swarms() {
      return swarms;
    },
    get lastProfilesRead() {
      return lastProfilesRead;
    },
    profilePage,
    swarmPage,
    currentProfile,
    applyProfiles,
    savedProfile,
    loadProfiles,
    loadSwarms,
    loadMoreProfiles() {
      return loadMore(
        profilePage,
        'profiles.list',
        () => lastProfilesRead,
        applyProfiles,
      );
    },
    loadMoreSwarms() {
      return loadMore(
        swarmPage,
        'swarms.list',
        () => swarmsRequest,
        (rows) => {
          swarms = appendNew(swarms, rows);
        },
      );
    },
  };
}
