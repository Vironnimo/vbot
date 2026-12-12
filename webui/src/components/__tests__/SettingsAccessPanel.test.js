// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';

import { init, t } from '../../lib/i18n.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';

const api = vi.hoisted(() => ({
  getAuthStatus: vi.fn(),
  listDevices: vi.fn(),
  renameDevice: vi.fn(),
  revokeDevice: vi.fn(),
  revokeOtherDevices: vi.fn(),
  logOutDevice: vi.fn(),
  getPendingPairing: vi.fn(),
  getAndroidSetup: vi.fn(),
  approvePairing: vi.fn(),
  denyPairing: vi.fn(),
  signalAccessLoss: vi.fn(),
}));
vi.mock(
  'svelte',
  async () => import('../../../node_modules/svelte/src/index-client.js'),
);
vi.mock('$lib/api.js', () => ({
  ...api,
  ACCESS_LOSS_AUTH_REQUIRED: 'auth_required',
}));
const writeClipboardText = vi.hoisted(() => vi.fn());
vi.mock('$lib/clipboard.js', () => ({ writeClipboardText }));
const qrImage = vi.hoisted(() =>
  vi.fn(async () => 'data:image/gif;base64,AA=='),
);
vi.mock('$lib/qrImage.js', () => ({ qrImage }));
const { default: Panel } =
  await import('../settings/SettingsAccessPanel.svelte');

const SIGNED_IN = {
  mode: 'authenticated',
  mode_label: 'With login (internet)',
  authenticated: true,
  principal: 'device',
};
const LAPTOP = {
  id: 'dev-1',
  name: 'Firefox on Linux',
  kind: 'browser',
  created_at: '2026-10-01T08:00:00Z',
  last_used_at: '2026-10-17T09:30:00Z',
  last_client: '192.168.1.20',
  approved_by: 'host',
  current: true,
};
const PHONE = {
  id: 'dev-2',
  name: 'Phone',
  kind: 'browser',
  created_at: '2026-10-02T08:00:00Z',
  last_used_at: null,
  last_client: null,
  approved_by: 'dev-1',
  current: false,
};

let component;
let onToast;
let props;

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((done, fail) => {
    resolve = done;
    reject = fail;
  });
  return { promise, resolve, reject };
}

beforeEach(() => {
  document.body.innerHTML = '';
  init('en');
  vi.useFakeTimers();
  for (const fn of Object.values(api)) fn.mockReset();
  api.getAuthStatus.mockResolvedValue(SIGNED_IN);
  api.listDevices.mockResolvedValue({ devices: [LAPTOP, PHONE] });
  onToast = vi.fn();
});

afterEach(async () => {
  if (component) await unmount(component);
  component = null;
  vi.useRealTimers();
  document.body.innerHTML = '';
});

async function settle() {
  await vi.advanceTimersByTimeAsync(0);
  flushSync();
}

async function render() {
  props = reactiveProps({ onToast, devicesRefreshToken: 0 });
  component = mount(Panel, { target: document.body, props });
  await settle();
}

// Inside an open dialog, its buttons win over the page's.
function button(label) {
  const scope = document.querySelector('[role="dialog"]') ?? document;
  const match = [...scope.querySelectorAll('button')].find(
    (item) =>
      item.getAttribute('aria-label') === label ||
      item.textContent.trim() === label,
  );
  expect(match, `button ${label}`).toBeTruthy();
  return match;
}

async function click(label) {
  button(label).click();
  await settle();
}

async function type(id, value) {
  const input = document.getElementById(id);
  input.value = value;
  input.dispatchEvent(new Event('input', { bubbles: true }));
  await settle();
}

async function submit(formId) {
  document
    .getElementById(formId)
    .dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
  await settle();
}

const rows = () =>
  [...document.querySelectorAll('[role="listitem"]')].map((row) =>
    row.textContent.replace(/\s+/g, ' ').trim(),
  );

describe('Settings access panel', () => {
  it.each(['response', 'failure'])(
    'keeps a refreshed device list over an older %s',
    async (outcome) => {
      const staleDevices = deferred();
      const staleStatus = deferred();
      api.listDevices.mockReturnValueOnce(staleDevices.promise);
      api.getAuthStatus.mockReturnValueOnce(staleStatus.promise);
      await render();

      api.listDevices.mockResolvedValue({ devices: [LAPTOP] });
      props.devicesRefreshToken += 1;
      await settle();
      expect(rows()).toHaveLength(1);
      if (outcome === 'response') {
        staleDevices.resolve({ devices: [LAPTOP, PHONE] });
        staleStatus.resolve({ mode: 'lan', mode_label: 'Old access mode' });
      } else {
        staleDevices.reject(new Error('Old list error'));
        staleStatus.reject(new Error('Old status error'));
      }
      await settle();

      expect(rows()).toHaveLength(1);
      expect(rows()[0]).toContain(LAPTOP.name);
      expect(document.body.textContent).toContain(SIGNED_IN.mode_label);
      expect(document.body.textContent).not.toContain('Old');
    },
  );

  it('shows the mode and the devices, and signs this device out', async () => {
    api.logOutDevice.mockResolvedValue({ revoked: true });
    await render();

    expect(document.body.textContent).toContain('With login (internet)');
    expect(document.body.textContent).toContain('vbot application access show');
    const [laptop, phone] = rows();
    expect(laptop).toContain(t('settings.access.devices.thisDevice'));
    expect(laptop).toContain('from 192.168.1.20');
    expect(laptop).toContain(t('settings.access.devices.approvedByHost'));
    expect(phone).not.toContain(t('settings.access.devices.thisDevice'));
    expect(phone).toContain(
      t('settings.access.devices.approvedBy', { name: 'Firefox on Linux' }),
    );

    await click(t('settings.access.signOut.button'));
    await click(t('settings.access.signOut.confirm'));

    expect(api.logOutDevice).toHaveBeenCalledOnce();
    expect(api.signalAccessLoss).toHaveBeenCalledExactlyOnceWith(
      'auth_required',
    );
  });

  it('renames and removes a device and reloads the list', async () => {
    api.renameDevice.mockResolvedValue({});
    api.revokeDevice.mockResolvedValue({});
    await render();

    await click(t('settings.access.rename.aria', { name: 'Phone' }));
    await type('rename-device-name', '  Work phone ');
    await submit('rename-device-form');
    expect(api.renameDevice).toHaveBeenCalledExactlyOnceWith(
      'dev-2',
      'Work phone',
    );
    expect(onToast).toHaveBeenCalledWith(
      expect.objectContaining({ title: t('settings.access.rename.done') }),
    );

    await click(t('settings.access.revoke.aria', { name: 'Phone' }));
    await click(t('settings.access.revoke.confirm'));
    expect(api.revokeDevice).toHaveBeenCalledExactlyOnceWith('dev-2');
    expect(api.listDevices).toHaveBeenCalledTimes(3);
  });

  it('keeps a failed removal in its dialog', async () => {
    api.revokeDevice.mockRejectedValue(
      Object.assign(new Error('gone'), { code: 'device_not_found' }),
    );
    await render();

    await click(t('settings.access.revoke.aria', { name: 'Phone' }));
    await click(t('settings.access.revoke.confirm'));

    expect(document.querySelector('[role="alert"]').textContent).toContain(
      t('settings.access.error.deviceNotFound'),
    );
    expect(onToast).not.toHaveBeenCalled();
  });

  it('names ticket browsers removed with their issuer and warns when this window is affected', async () => {
    const desktop = {
      ...PHONE,
      id: 'desktop',
      name: 'Desktop',
      kind: 'desktop',
    };
    const firstBrowser = {
      ...PHONE,
      id: 'first-browser',
      name: 'Opened browser',
      via: 'ticket',
      approved_by: desktop.id,
    };
    const thisBrowser = {
      ...LAPTOP,
      via: 'ticket',
      approved_by: firstBrowser.id,
    };
    const separate = { ...PHONE, via: 'pairing', approved_by: desktop.id };
    api.listDevices.mockResolvedValue({
      devices: [desktop, firstBrowser, thisBrowser, separate],
    });
    await render();
    await click(t('settings.access.revoke.aria', { name: desktop.name }));

    const body = document.querySelector(
      '[role="dialog"] .modal-body',
    ).textContent;
    expect(body).toContain(t('settings.access.revoke.cascade'));
    expect(body).toContain(
      t('settings.access.revoke.browsers', {
        names: `${firstBrowser.name}, ${thisBrowser.name}`,
      }),
    );
    expect(body).toContain(t('settings.access.revoke.currentBrowser'));
    expect(body).not.toContain(separate.name);
    expect(api.revokeDevice).not.toHaveBeenCalled();
  });

  it('signs out every other device', async () => {
    api.revokeOtherDevices.mockResolvedValue({ revoked: ['dev-2'] });
    await render();

    await click(t('settings.access.revokeOthers.button'));
    expect(document.body.textContent).toContain(
      t('settings.access.revokeOthers.body'),
    );
    await click(t('settings.access.revokeOthers.confirm'));

    expect(api.revokeOtherDevices).toHaveBeenCalledOnce();
    expect(onToast).toHaveBeenCalledWith(
      expect.objectContaining({
        title: t('settings.access.revokeOthers.done', { count: 1 }),
      }),
    );
  });

  it('shares only Android setup data and still requires the pairing code and approval', async () => {
    const setup = {
      url: 'https://vbot.lan:8383/',
      certificate_sha256: 'ab'.repeat(32),
    };
    api.getAndroidSetup.mockResolvedValue({
      ...setup,
      token: 'must-stay-private',
    });
    api.getPendingPairing.mockResolvedValue({
      code: 'K7QM-4XPA',
      name: 'Pixel',
      kind: 'android',
      client: '203.0.113.7',
      requested_at: '2026-10-17T09:59:00Z',
      expires_in: 540,
    });
    api.approvePairing.mockResolvedValue({ name: 'Pixel' });
    await render();

    await click(t('settings.access.add.button'));
    expect(api.getAndroidSetup).not.toHaveBeenCalled();
    await click(t('settings.access.add.android'));
    expect(qrImage).toHaveBeenCalledExactlyOnceWith(JSON.stringify(setup));
    expect(document.body.textContent).toContain(setup.url);
    await click(t('settings.access.add.copySetup'));
    expect(writeClipboardText).toHaveBeenCalledExactlyOnceWith(
      JSON.stringify(setup),
    );
    expect(api.getPendingPairing).not.toHaveBeenCalled();
    await type('add-device-code', 'k7qm-4xpa');
    await submit('add-device-form');
    expect(api.getPendingPairing).toHaveBeenCalledExactlyOnceWith('K7QM-4XPA');
    expect(document.body.textContent).toContain('Pixel');
    expect(document.body.textContent).toContain(
      t('settings.access.kind.android'),
    );
    expect(document.body.textContent).toContain('203.0.113.7');
    expect(api.approvePairing).not.toHaveBeenCalled();

    await click(t('settings.access.add.approve'));
    expect(api.approvePairing).toHaveBeenCalledExactlyOnceWith('K7QM-4XPA');
    expect(onToast).toHaveBeenCalledWith(
      expect.objectContaining({
        title: t('settings.access.add.approved', { name: 'Pixel' }),
      }),
    );
    expect(document.getElementById('add-device-code')).toBeNull();
    // The new device appears once the server reports it, never on a timer.
    await vi.advanceTimersByTimeAsync(10_000);
    expect(api.listDevices).toHaveBeenCalledTimes(1);
    props.devicesRefreshToken = 1;
    await settle();
    expect(api.listDevices).toHaveBeenCalledTimes(2);
  });

  it('tells an unknown pairing code apart', async () => {
    api.getPendingPairing.mockRejectedValue(
      Object.assign(new Error('unknown'), { code: 'pairing_not_found' }),
    );
    await render();

    await click(t('settings.access.add.button'));
    await type('add-device-code', 'AAAA-BBBB');
    await submit('add-device-form');

    expect(document.body.textContent).toContain(
      t('settings.access.add.notFound'),
    );
    expect(api.approvePairing).not.toHaveBeenCalled();
  });

  it('explains that nobody signs in on a home-network server', async () => {
    api.getAuthStatus.mockResolvedValue({
      mode: 'lan',
      mode_label: 'Home network without login',
      authenticated: true,
      principal: 'open',
    });
    api.listDevices.mockResolvedValue({ devices: [] });
    await render();

    expect(document.body.textContent).toContain('Home network without login');
    expect(
      [...document.querySelectorAll('[data-help-text]')].map(
        (hint) => hint.dataset.helpText,
      ),
    ).toContain(t('settings.access.devices.descriptionOpen'));
    expect(document.body.textContent).toContain(
      t('settings.access.devices.emptyOpen'),
    );
    expect(document.body.textContent).not.toContain(
      t('settings.access.add.button'),
    );
  });
});
