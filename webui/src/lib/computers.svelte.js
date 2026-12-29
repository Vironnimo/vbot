import { getContext, setContext } from 'svelte';
import { listComputers } from './api.js';
import { t } from './i18n.js';

const COMPUTERS_CONTEXT = Symbol('computers');
const WAKEWORD_ROUTING = 'extension:wakeword:routing';
const PHONE_CONTROL = 'extension:android:use';

function phoneCapabilityLabel(name) {
  switch (name) {
    case 'extension:android:files':
      return t('computers.phone.files');
    case 'extension:android:calendar':
      return t('computers.phone.calendar');
    case 'extension:android:contacts':
      return t('computers.phone.contacts');
    case 'extension:android:status':
      return t('computers.phone.status');
    case 'extension:android:location':
      return t('computers.phone.location');
    case 'extension:android:clock':
      return t('computers.phone.clock');
    case 'extension:android:map':
      return t('computers.phone.map');
    case PHONE_CONTROL:
      return t('computers.phone.use');
    default:
      return t('computers.phone.other');
  }
}

export function phoneControlActive(computer) {
  return computer.online && computer.capabilities?.includes(PHONE_CONTROL);
}

// Mirrors the server: only an absent grant list allows just the default. A
// stored list can omit the default, for example a Sub-Agent whose Parent
// revoked it; the default then stays pinned but is not allowed.
export function normalizeExecution(value) {
  const computerId =
    typeof value?.computer_id === 'string' && value.computer_id
      ? value.computer_id
      : 'server';
  const ids = Array.isArray(value?.allowed_computer_ids)
    ? value.allowed_computer_ids.filter((id) => typeof id === 'string' && id)
    : [computerId];
  return {
    computer_id: computerId,
    allowed_computer_ids: ids.filter((id, index) => ids.indexOf(id) === index),
  };
}

export function sshLocation(directory) {
  if (!directory) return '';
  const path =
    directory.platform === 'windows'
      ? directory.path.replace(/^\/([A-Za-z]:)(?:\/|$)/, '$1/')
      : directory.path;
  return `${directory.host}:${path}`;
}

export function computerName(computer) {
  return (
    computer?.name ||
    (computer?.id === 'server' ? t('computers.server') : computer?.id || '')
  );
}

export function computerDescription(computer) {
  if (!computer?.known) return t('computers.availabilityUnknown');
  if (computer.platform === 'android') {
    // A disconnected phone can retain an expired, temporary offer in the catalog.
    const labels = (computer.capabilities ?? []).map(phoneCapabilityLabel);
    return t('computers.phone.description', {
      capabilities: !computer.online
        ? t('computers.offline')
        : labels.length
          ? labels.join(', ')
          : t('computers.noCapabilities'),
    });
  }
  // Wakeword destinations are independent of Computer sharing.
  const capabilities = (computer.capabilities ?? []).filter(
    (name) => name !== WAKEWORD_ROUTING,
  );
  const customCapabilities = capabilities.filter(
    (name) =>
      typeof name === 'string' && !['terminal', 'computer_use'].includes(name),
  );
  let description;
  if (customCapabilities.length) {
    const labels = capabilities.map((name) => {
      if (name === 'terminal') return 'Terminal';
      if (name === 'computer_use') return 'Computer Use';
      return name;
    });
    description = t('computers.capabilitiesEnabled', {
      capabilities: labels.join(', '),
    });
  } else if (
    capabilities.includes('terminal') &&
    capabilities.includes('computer_use')
  ) {
    description = t('computers.terminalAndComputerUse');
  } else if (capabilities.includes('terminal')) {
    description = t('computers.terminalOnly');
  } else if (capabilities.includes('computer_use')) {
    description = t('computers.computerUseOnly');
  } else {
    description = t('computers.noCapabilities');
  }
  return computer.online
    ? description
    : t('computers.offlineCapabilities', { capabilities: description });
}

// A selected computer remains present even when it is absent from the latest
// catalog. A failed read never changes a Session's chosen execution target.
export function computersWithSelection(computers, ids = []) {
  const result = [...computers];
  for (const id of ['server', ...ids]) {
    if (!result.some((computer) => computer.id === id)) {
      result.push({
        id,
        name: '',
        known: false,
        online: false,
        capabilities: [],
      });
    }
  }
  // A Desktop connected only for Wakeword has no Session work to offer.
  // Keep existing selections visible so the user can change or revoke them.
  return result.filter(
    (computer) =>
      computer.platform !== 'android' &&
      (ids.includes(computer.id) ||
        computer.capabilities?.length !== 1 ||
        computer.capabilities[0] !== WAKEWORD_ROUTING),
  );
}

export function computerOptions(computers, selected = [], capability = null) {
  return computersWithSelection(computers, selected).map((computer) => ({
    value: computer.id,
    label: computerName(computer),
    secondaryLabel: computerDescription(computer),
    disabled: Boolean(
      capability &&
      computer.known &&
      !computer.capabilities.includes(capability),
    ),
  }));
}

// The computer a conversation's execution policy names, with its state; a
// policy that is not known yet names none.
export function executionLabel(value, computers) {
  if (!value) return t('computers.sessionUnknown');
  const policy = normalizeExecution(value);
  const selected = computersWithSelection(computers, [policy.computer_id]).find(
    (computer) => computer.id === policy.computer_id,
  );
  if (!policy.allowed_computer_ids.includes(policy.computer_id)) {
    return t('computers.selectedRevoked', { name: computerName(selected) });
  }
  return selected?.known && !selected.online
    ? t('computers.selectedOffline', { name: computerName(selected) })
    : computerName(selected);
}

// True when a known policy reaches beyond the server alone, the default.
export function executionLeavesServer(value) {
  if (!value) return false;
  const { computer_id, allowed_computer_ids } = normalizeExecution(value);
  return (
    computer_id !== 'server' ||
    allowed_computer_ids.some((id) => id !== 'server')
  );
}

export function createComputers({ read = listComputers } = {}) {
  let computers = $state([]);
  let loaded = $state(false);
  let error = $state('');
  let reading = $state(false);
  let disposed = false;
  let pending = null;

  function refresh({ replacePending = false } = {}) {
    if (disposed) return Promise.resolve();
    if (pending && !replacePending) {
      pending.again = true;
      return pending.promise;
    }
    pending?.controller.abort();
    const request = {
      controller: new AbortController(),
      again: false,
      promise: null,
    };
    pending = request;
    request.promise = drain(request);
    return request.promise;
  }

  async function drain(request) {
    const { signal } = request.controller;
    reading = true;
    try {
      do {
        request.again = false;
        try {
          const result = await read({ signal });
          if (signal.aborted) return;
          computers = (Array.isArray(result?.computers) ? result.computers : [])
            .filter(
              (computer) => typeof computer?.id === 'string' && computer.id,
            )
            .map((computer) => ({
              ...computer,
              known: true,
              online: computer.online === true,
              capabilities: Array.isArray(computer.capabilities)
                ? computer.capabilities
                : [],
            }));
          loaded = true;
          error = '';
        } catch {
          if (!signal.aborted) error = t('computers.loadError');
        }
      } while (request.again && !signal.aborted);
    } finally {
      if (pending === request) {
        pending = null;
        reading = false;
      }
    }
  }

  return {
    get computers() {
      return computers;
    },
    get loaded() {
      return loaded;
    },
    get error() {
      return error;
    },
    get reading() {
      return reading;
    },
    refresh,
    destroy() {
      disposed = true;
      pending?.controller.abort();
    },
  };
}

export function provideComputers(catalog) {
  setContext(COMPUTERS_CONTEXT, catalog);
  return catalog;
}

export function useComputers() {
  return getContext(COMPUTERS_CONTEXT) ?? null;
}
