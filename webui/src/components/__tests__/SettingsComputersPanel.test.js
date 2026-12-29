// @vitest-environment jsdom

import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';

import { init, t } from '../../lib/i18n.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';

const api = vi.hoisted(() => ({
  removeComputer: vi.fn(),
  getPhoneAgents: vi.fn(),
  setPhoneAgent: vi.fn(),
}));
vi.mock(
  'svelte',
  async () => import('../../../node_modules/svelte/src/index-client.js'),
);
vi.mock('$lib/api.js', () => api);
const { default: Panel } =
  await import('../settings/SettingsComputersPanel.svelte');
const { default: Host } = await import('./ComputerContextHost.support.svelte');

let component;
let listed;

async function waitForCondition(check, attempts = 50) {
  for (let attempt = 0; attempt < attempts; attempt += 1) {
    flushSync();
    if (check()) return;
    await new Promise((resolve) => setTimeout(resolve, 0));
  }
  throw new Error('Condition was not met');
}

beforeEach(() => {
  init('en');
  listed = [
    { id: 'server', name: 'Server', online: true, capabilities: ['terminal'] },
    {
      id: 'pc_laptop',
      name: 'Laptop',
      online: true,
      capabilities: ['printer'],
    },
    { id: 'pc_old', name: 'Old PC', online: false, capabilities: [] },
  ];
  api.removeComputer.mockReset();
});

afterEach(() => {
  if (component) unmount(component);
  component = null;
  document.body.innerHTML = '';
});

const removeButton = (name) =>
  document.querySelector(
    `button[aria-label="${t('computers.remove.aria', { name })}"]`,
  );

it('loads the reconnected catalog while the previous connection still has a pending read', async () => {
  let catalog;
  const stale = Promise.withResolvers();
  const read = vi
    .fn()
    .mockReturnValueOnce(stale.promise)
    .mockResolvedValue({ computers: listed });
  component = mount(Host, {
    target: document.body,
    props: {
      component: Panel,
      readComputers: read,
      onCatalog: (value) => (catalog = value),
    },
  });
  flushSync();
  expect(read).toHaveBeenCalledOnce();
  const refresh = catalog.refresh({ replacePending: true });
  expect(read).toHaveBeenCalledTimes(2);
  await refresh;
  stale.resolve({ computers: [] });
  await stale.promise;
  flushSync();
  expect(document.body.textContent).toContain('Laptop');
  expect(read).toHaveBeenCalledTimes(2);
});

it('manages Android access by Agent identity, including when nothing is shared', async () => {
  const phone = {
    id: 'pc_pixel',
    name: 'Pixel',
    platform: 'android',
    online: true,
    capabilities: [],
  };
  const agent = {
    id: 'alex',
    name: 'Alex',
    created_at: '2026-10-21T09:00:00Z',
  };
  let allowed = false;
  const componentProps = reactiveProps({ agentsRefreshToken: 0 });
  const current = () => ({ agents: [{ ...agent, allowed }] });
  api.getPhoneAgents.mockImplementation(async () => current());
  api.setPhoneAgent.mockImplementation(async (_id, _agent, next) => {
    allowed = next;
    return current();
  });
  let catalog;
  component = mount(Host, {
    target: document.body,
    props: {
      component: Panel,
      componentProps,
      readComputers: async () => ({ computers: [...listed, { ...phone }] }),
      onCatalog: (value) => (catalog = value),
    },
  });
  const action = (label, name = 'Alex') =>
    document.querySelector(`button[aria-label="${t(label, { name })}"]`);
  await waitForCondition(() => action('computers.phone.manageAria', 'Pixel'));
  expect(document.body.textContent).toContain('Android');
  action('computers.phone.manageAria', 'Pixel').click();
  await waitForCondition(() => action('computers.phone.allowAria'));
  const dialog = document.querySelector('[role="dialog"]');
  const sharing = () => dialog.querySelector('[role="status"]').textContent;
  expect(sharing()).toContain(t('computers.noCapabilities'));
  expect(api.getPhoneAgents).toHaveBeenCalledWith(phone.id, expect.anything());
  phone.capabilities = [
    'extension:android:status',
    'extension:android:location',
    'extension:android:clock',
    'extension:android:map',
    'extension:android:use',
  ];
  await catalog.refresh();
  await waitForCondition(() => dialog.querySelector('[role="alert"]'));
  expect(sharing()).toContain(t('computers.phone.status'));
  expect(sharing()).toContain(t('computers.phone.location'));
  expect(sharing()).toContain(t('computers.phone.clock'));
  expect(sharing()).toContain(t('computers.phone.map'));
  expect(sharing()).toContain(t('computers.phone.use'));
  expect(document.body.textContent).not.toContain('extension:android:');
  action('computers.phone.allowAria').click();
  await waitForCondition(() => action('computers.phone.revokeAria'));
  expect(api.setPhoneAgent).toHaveBeenLastCalledWith(
    phone.id,
    { ...agent, allowed: false },
    true,
  );
  action('computers.phone.revokeAria').click();
  await waitForCondition(() => action('computers.phone.allowAria'));
  expect(api.setPhoneAgent).toHaveBeenLastCalledWith(
    phone.id,
    { ...agent, allowed: true },
    false,
  );

  allowed = true;
  phone.online = false;
  await catalog.refresh();
  await waitForCondition(() => action('computers.phone.revokeAria'));
  expect(sharing()).toContain(t('computers.offline'));
  expect(dialog.querySelector('[role="alert"]')).toBeNull();
  expect(document.body.textContent).not.toContain(t('computers.phone.use'));
  expect(removeButton('Pixel')).toBeTruthy();

  api.getPhoneAgents.mockResolvedValue({ agents: [] });
  componentProps.agentsRefreshToken++;
  await waitForCondition(() =>
    document.body.textContent.includes(t('computers.phone.empty')),
  );
  expect(action('computers.phone.revokeAria')).toBeNull();
});

it('removes only offline Desktop computers after confirmation', async () => {
  const onToast = vi.fn();
  api.removeComputer.mockImplementation(async (id) => {
    listed = listed.filter((computer) => computer.id !== id);
    return { removed: id };
  });
  component = mount(Host, {
    target: document.body,
    props: {
      component: Panel,
      componentProps: { onToast },
      readComputers: async () => ({ computers: listed }),
    },
  });
  await waitForCondition(() => document.body.textContent.includes('Old PC'));
  expect(document.body.textContent).not.toContain('Server');
  expect(removeButton('Laptop')).toBeNull();
  expect(document.body.textContent).toContain('printer enabled');

  removeButton('Old PC').click();
  flushSync();
  [...document.querySelectorAll('button')]
    .find(
      (button) => button.textContent.trim() === t('computers.remove.confirm'),
    )
    .click();
  await waitForCondition(() => !document.body.textContent.includes('Old PC'));
  expect(api.removeComputer).toHaveBeenCalledWith('pc_old');
  expect(onToast).toHaveBeenCalledWith({
    title: t('computers.remove.done', { name: 'Old PC' }),
    variant: 'success',
  });
  expect(document.body.textContent).toContain('Laptop');
});
