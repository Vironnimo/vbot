// Page recordings and Desktop dictation pause a Live call. The Desktop bridge
// tracks only the page recordings, since native dictation has its own hold.

const listeners = new Set();
const pageListeners = new Set();
let claims = 0;
let pageClaims = 0;

function notify(subscribers, inUse) {
  for (const listener of subscribers) {
    try {
      listener(inUse);
    } catch {
      // One failing listener does not keep the others from hearing it.
    }
  }
}

function changeClaims(delta, fromPage) {
  const wasInUse = claims > 0;
  const pageWasInUse = pageClaims > 0;
  claims += delta;
  if (fromPage) pageClaims += delta;
  const pageInUse = pageClaims > 0;
  const inUse = claims > 0;
  if (pageWasInUse !== pageInUse) notify(pageListeners, pageInUse);
  if (wasInUse !== inUse) notify(listeners, inUse);
}

// Claim the microphone for one recording; the returned release is idempotent.
export function claimMicrophone({ fromPage = true } = {}) {
  changeClaims(1, fromPage);
  let released = false;
  return () => {
    if (released) return;
    released = true;
    changeClaims(-1, fromPage);
  };
}

export function microphoneInUse({ pageOnly = false } = {}) {
  return pageOnly ? pageClaims > 0 : claims > 0;
}

// Calls `listener(inUse)` whenever recordings start or all of them end;
// returns the unsubscribe function.
export function onMicrophoneUse(listener, { pageOnly = false } = {}) {
  const subscribers = pageOnly ? pageListeners : listeners;
  subscribers.add(listener);
  return () => subscribers.delete(listener);
}
