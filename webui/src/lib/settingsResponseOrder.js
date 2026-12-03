// A Settings invalidation and an HTTP response can arrive in either order.
// Record when a read or write started so a late reply can reconcile the newer change.
let order = 0;
const requests = new WeakMap();

export function settingsInvalidationOrder() {
  return ++order;
}

export async function trackSettingsResponse(request) {
  const started = ++order;
  const response = await request;
  if (response && typeof response === 'object') requests.set(response, started);
  return response;
}

export function predatesSettingsInvalidation(response, invalidation) {
  return invalidation > (requests.get(response) ?? 0);
}
