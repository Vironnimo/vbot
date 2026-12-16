// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const STORAGE_KEY = 'vbot.clientConnectionId';

// A fresh module per test resets the module-level id cache.
const loadClientIdentity = () => import('../clientIdentity.js');

describe('clientIdentity', () => {
  beforeEach(() => {
    vi.resetModules();
    sessionStorage.clear();
    window.history.replaceState({}, '', '/');
  });

  afterEach(() => {
    localStorage.clear();
  });

  it('reuses one id in the document without writing it to storage', async () => {
    const { resolveClientConnectionId } = await loadClientIdentity();

    const id = resolveClientConnectionId();

    expect(id).toBeTruthy();
    expect(resolveClientConnectionId()).toBe(id);
    expect(sessionStorage.getItem(STORAGE_KEY)).toBeNull();
  });

  it('mints a new id on another document load with the same tab storage', async () => {
    sessionStorage.setItem(STORAGE_KEY, 'copied-tab-seed');
    const firstDocument = await loadClientIdentity();
    const firstId = firstDocument.resolveClientConnectionId();

    vi.resetModules();
    const nextDocument = await loadClientIdentity();
    const nextId = nextDocument.resolveClientConnectionId();

    expect(firstId).not.toBe('copied-tab-seed');
    expect(nextId).not.toBe('copied-tab-seed');
    expect(nextId).not.toBe(firstId);
    expect(sessionStorage.getItem(STORAGE_KEY)).toBe('copied-tab-seed');
  });

  it('ignores an id in localStorage, which every tab shares', async () => {
    localStorage.setItem(STORAGE_KEY, 'shared-across-tabs');
    const { resolveClientConnectionId } = await loadClientIdentity();

    expect(resolveClientConnectionId()).not.toBe('shared-across-tabs');
  });

  it.each([
    ['/', 'browser'],
    ['/?accessor=desktop', 'desktop'],
    ['/?quick_chat=1', 'desktop'],
  ])(
    'reports the accessor of a window loaded at %s as %s',
    async (url, type) => {
      window.history.replaceState({}, '', url);
      const { resolveAccessorType } = await loadClientIdentity();

      expect(resolveAccessorType()).toBe(type);
    },
  );
});
