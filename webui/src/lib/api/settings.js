import { rpc, requireNonEmptyString, requirePlainObject } from './transport.js';
import { trackSettingsResponse } from '../settingsResponseOrder.js';

export function getSettings(options = {}) {
  return trackSettingsResponse(
    rpc('settings.get', { include_timezones: false }, options),
  );
}

// Timezone names come from this server's tzdata and need one read per page.
// Retire a failed request so opening Preferences again or clicking Retry works.
let settingsTimezones;

export function listSettingsTimezones() {
  settingsTimezones ??= rpc('settings.timezones').catch((error) => {
    settingsTimezones = undefined;
    throw error;
  });
  return settingsTimezones;
}

export function updateSettings(settings, options = {}) {
  requirePlainObject(
    settings,
    'Settings update must be an object',
    'settings.update',
  );
  return trackSettingsResponse(
    rpc('settings.update', { ...settings, include_timezones: false }, options),
  );
}

export function setServiceKey(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Service key payload must be an object',
    'settings.set_service_key',
  );
  return trackSettingsResponse(
    rpc(
      'settings.set_service_key',
      { ...params, include_timezones: false },
      options,
    ),
  );
}

// Named credentials of the server's Secret Store: `secrets.list` reports
// names, states and sources, never a value; a value enters only through
// `setCredential`.
export function listCredentials(options = {}) {
  return rpc('secrets.list', {}, options);
}

export function setCredential(name, value, options = {}) {
  requireNonEmptyString(
    name,
    'Credential name must be a non-empty string',
    'secrets.set',
  );
  requireNonEmptyString(
    value,
    'Credential value must be a non-empty string',
    'secrets.set',
  );
  return rpc('secrets.set', { name, value }, options);
}

export function unsetCredential(name, options = {}) {
  requireNonEmptyString(
    name,
    'Credential name must be a non-empty string',
    'secrets.unset',
  );
  return rpc('secrets.unset', { name }, options);
}
