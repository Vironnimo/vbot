import { describe, expect, it, vi } from 'vitest';

import {
  breadcrumbTrail,
  browseStartPaths,
  completeTypedPath,
  createListingCache,
  extendPrefix,
  filterEntries,
  joinPath,
  listingErrorReason,
  listingPathFor,
  matchingEntries,
  parentPath,
  sameServerPath,
  splitTypedPath,
  toNativePath,
  trimTrailingSeparator,
} from '../pathPicker.js';

const dir = (name, extra = {}) => ({ name, kind: 'directory', ...extra });
const file = (name, extra = {}) => ({ name, kind: 'file', ...extra });

describe('typed text', () => {
  it.each([
    ['C:\\Users\\Vi', { parent: 'C:\\Users\\', prefix: 'Vi' }],
    ['/home/u/pro', { parent: '/home/u/', prefix: 'pro' }],
    ['~/', { parent: '~/', prefix: '' }],
    ['npx', { parent: '', prefix: 'npx' }],
  ])('splits %j into directory part and name prefix', (text, expected) => {
    expect(splitTypedPath(text)).toEqual(expected);
  });

  it.each([
    ['C:\\Users\\', {}, 'C:/Users'],
    ['C:\\', {}, 'C:/'],
    ['/', {}, '/'],
    ['/home//u/', {}, '/home/u'],
    ['~/', {}, '~'],
    ['\\\\host\\share\\', {}, '//host/share'],
    // Relative text names nothing without a root, absolute text nothing with one.
    ['src/', {}, null],
    // Links (the Skill install source) never complete.
    ['https://example.com/skills/', {}, null],
    ['', {}, null],
    ['', { root: 'C:/repo' }, ''],
    ['docs\\./guides/', { root: 'C:/repo' }, 'docs/guides'],
    ['../', { root: 'C:/repo' }, null],
    ['C:/other/', { root: 'C:/repo' }, null],
  ])('lists %j with %j as %j', (parent, options, expected) => {
    expect(listingPathFor(parent, options)).toBe(expected);
  });

  it('offers matching entries case-insensitively, including hidden ones', () => {
    const entries = [
      file('Readme.md'),
      dir('src'),
      dir('.git', { hidden: true }),
      dir('scripts'),
      file('.env', { hidden: true }),
      dir('Secrets', { hidden: true }),
    ];
    const names = (list) => list.map((entry) => entry.name);

    expect(names(matchingEntries(entries, 's', { mode: 'directory' }))).toEqual(
      ['scripts', 'Secrets', 'src'],
    );
    expect(names(matchingEntries(entries, 'r', { mode: 'file' }))).toEqual([
      'Readme.md',
    ]);
    expect(names(matchingEntries(entries, '.', { mode: 'any' }))).toEqual([
      '.git',
      '.env',
    ]);
    expect(names(matchingEntries(entries, '', { mode: 'file' }))).toEqual([
      '.git',
      'scripts',
      'Secrets',
      'src',
      '.env',
      'Readme.md',
    ]);
  });

  it.each([
    ['C:\\Us', dir('Users'), 'C:\\Users\\'],
    ['/home/u/pr', dir('projects'), '/home/u/projects/'],
    ['/etc/ho', file('hosts'), '/etc/hosts'],
    ['', dir('C:/'), 'C:/'],
  ])('completes %j with %j to %j', (text, entry, expected) => {
    expect(completeTypedPath(text, entry)).toBe(expected);
  });

  it.each([
    ['C:/work/', 'C:/work'],
    ['C:\\Users\\me\\\\', 'C:\\Users\\me'],
    ['/home//', '/home'],
    ['~/', '~'],
    ['\\\\host\\share\\', '\\\\host\\share'],
    ['docs/', 'docs'],
    ['C:\\', 'C:\\'],
    ['C:/', 'C:/'],
    ['/', '/'],
    ['~', '~'],
  ])('leaves %j as %j', (text, expected) => {
    expect(trimTrailingSeparator(text)).toBe(expected);
  });

  it.each([
    ['C:/work/', 'C:/work', true],
    ['c:\\work', 'C:/work/', true],
    ['\\\\host\\share\\team', '//host/share/team', true],
    ['/srv/data/', '/srv/data', true],
    ['C:/work', 'C:/Work', false],
    ['/srv/a\\b', '/srv/a/b', false],
  ])('compares %j with %j as the same folder: %j', (left, right, same) => {
    expect(sameServerPath(left, right)).toBe(same);
  });

  it('extends the prefix to what every match shares', () => {
    expect(extendPrefix([dir('project-a'), dir('Project-b')], 'p')).toBe(
      'project-',
    );
    expect(extendPrefix([dir('src'), dir('scripts')], 's')).toBe('s');
    expect(extendPrefix([dir('Straße-A'), dir('STRASSE-B')], 'strasse')).toBe(
      'Straße-',
    );
    expect(extendPrefix([dir('Straße'), dir('Strand')], 'str')).toBe('Stra');
    expect(extendPrefix([dir('Straße'), dir('Strasbourg')], 'stra')).toBe(
      'stra',
    );
  });
});

describe('listed paths', () => {
  it.each([
    ['C:/', 'Users', 'C:/Users'],
    ['/', 'home', '/home'],
    ['/home', 'u', '/home/u'],
    ['', 'docs', 'docs'],
    ['docs', 'a.md', 'docs/a.md'],
  ])('joins %j and %j', (base, name, expected) => {
    expect(joinPath(base, name)).toBe(expected);
  });

  it.each([
    ['C:/Users', {}, 'C:/'],
    ['C:/', {}, null],
    ['/home', {}, '/'],
    ['/', {}, null],
    ['//host/share/x', {}, '//host/share'],
    ['//host/share', {}, null],
    ['docs/guides', { relative: true }, 'docs'],
    ['docs', { relative: true }, ''],
    ['', { relative: true }, null],
  ])('gives %j the parent %j', (path, options, expected) => {
    expect(parentPath(path, options)).toBe(expected);
  });

  it('writes paths in the server OS separators', () => {
    expect(toNativePath('C:/Users/me', '\\')).toBe('C:\\Users\\me');
    expect(toNativePath('/home/me', '/')).toBe('/home/me');
  });

  it.each([
    [
      'C:/Users/me',
      {},
      [
        ['C:', 'C:/'],
        ['Users', 'C:/Users'],
        ['me', 'C:/Users/me'],
      ],
    ],
    [
      '/srv/data',
      {},
      [
        ['/', '/'],
        ['srv', '/srv'],
        ['data', '/srv/data'],
      ],
    ],
    [
      '//host/share/team',
      {},
      [
        ['//host/share', '//host/share'],
        ['team', '//host/share/team'],
      ],
    ],
    [
      'docs/guides',
      { root: 'C:/work/vBot' },
      [
        ['vBot', ''],
        ['docs', 'docs'],
        ['guides', 'docs/guides'],
      ],
    ],
  ])('builds the breadcrumbs of %j', (path, options, expected) => {
    expect(
      breadcrumbTrail(path, options).map((crumb) => [crumb.label, crumb.path]),
    ).toEqual(expected);
  });

  it('filters the dialog list by substring and the hidden toggle', () => {
    const entries = [
      file('notes.txt'),
      dir('Docs'),
      dir('.cache', { hidden: true }),
      file('docker.yml'),
    ];
    const names = (list) => list.map((entry) => entry.name);

    expect(names(filterEntries(entries, 'DO'))).toEqual(['Docs', 'docker.yml']);
    expect(names(filterEntries([dir('Hauptstraße')], 'STRASS'))).toEqual([
      'Hauptstraße',
    ]);
    expect(names(filterEntries(entries, '', { showHidden: false }))).toEqual([
      'Docs',
      'docker.yml',
      'notes.txt',
    ]);
    expect(names(filterEntries(entries, ''))).toEqual([
      '.cache',
      'Docs',
      'docker.yml',
      'notes.txt',
    ]);
    expect(names(filterEntries(entries, '.ca', { showHidden: false }))).toEqual(
      ['.cache'],
    );
  });

  it('sorts numbered names naturally', () => {
    const names = filterEntries([dir('v10'), dir('v9'), dir('v1')]).map(
      (entry) => entry.name,
    );
    expect(names).toEqual(['v1', 'v9', 'v10']);
  });
});

describe('opening the dialog', () => {
  it.each([
    [
      'C:\\repo\\app',
      {},
      [
        { path: 'C:/repo/app', highlight: '' },
        { path: 'C:/repo', highlight: 'app' },
        { path: 'C:/', highlight: 'repo' },
      ],
    ],
    ['C:\\', {}, [{ path: 'C:/', highlight: '' }]],
    ['npx', {}, []],
    ['', {}, []],
    [
      'docs/a.md',
      { root: 'C:/repo' },
      [
        { path: 'docs/a.md', highlight: '' },
        { path: 'docs', highlight: 'a.md' },
        { path: '', highlight: 'docs' },
      ],
    ],
    ['C:/elsewhere/a.md', { root: 'C:/repo' }, []],
    [
      '\\docs/Plan\\',
      { root: '/repo', nativeSeparator: '/' },
      [
        { path: '\\docs/Plan\\', highlight: '' },
        { path: '\\docs', highlight: 'Plan\\' },
        { path: '', highlight: '\\docs' },
      ],
    ],
  ])('tries %j with %j at %j', (value, options, expected) => {
    expect(browseStartPaths(value, options)).toEqual(expected);
  });

  it.each([
    [
      { code: 'domain_error', details: { data: { reason: 'unreadable' } } },
      'unreadable',
    ],
    [
      { code: 'domain_error', details: { data: { reason: 'timeout' } } },
      'timeout',
    ],
    [{ code: 'invalid_request', details: {} }, 'invalid'],
    [new Error('offline'), 'failed'],
  ])('reads the listing failure %j as %j', (error, expected) => {
    expect(listingErrorReason(error)).toBe(expected);
  });
});

describe('createListingCache', () => {
  it('lists each directory once, failures included, until refreshed', async () => {
    const listDirectory = vi
      .fn()
      .mockRejectedValueOnce(new Error('slow share'))
      .mockResolvedValue({ entries: [] });
    const cache = createListingCache(listDirectory);
    const params = { path: '//host/share', include_files: false };

    await expect(cache.list(params)).rejects.toThrow('slow share');
    await expect(cache.list({ ...params })).rejects.toThrow('slow share');
    await expect(cache.list({ ...params, prefix: 'x' })).rejects.toThrow(
      'slow share',
    );
    expect(listDirectory).toHaveBeenCalledTimes(1);

    await expect(cache.list(params, { refresh: true })).resolves.toEqual({
      entries: [],
    });
    await cache.list({ ...params, include_files: true });
    expect(listDirectory).toHaveBeenCalledTimes(3);
  });

  it('keeps a complete listing when a concurrent folder read fails', async () => {
    const old = Promise.withResolvers();
    const listing = { entries: [dir('Alpen')] };
    const read = vi
      .fn()
      .mockReturnValueOnce(old.promise)
      .mockResolvedValueOnce(listing);
    const cache = createListingCache(read);
    const list = (prefix) => cache.list({ path: '/home', prefix });
    const pending = list('a');
    await expect(list('al')).resolves.toBe(listing);
    old.reject(new Error('timeout'));
    await expect(pending).rejects.toThrow();
    await expect(list('al')).resolves.toBe(listing);
    await expect(list('alpe')).resolves.toBe(listing);
    await expect(list('b')).rejects.toThrow();
    expect(read).toHaveBeenCalledTimes(2);
  });

  it('answers a longer name prefix from a complete listing, not a cut one', async () => {
    const listDirectory = vi.fn(async ({ prefix }) => ({
      entries: [],
      truncated: prefix === 'p',
    }));
    const cache = createListingCache(listDirectory);
    const folder = { path: 'C:/', include_files: false };

    for (const prefix of ['p', 'pr', 'PRO', 'pro', 'q', 'Maß', 'MASSE']) {
      await cache.list({ ...folder, prefix });
    }
    expect(listDirectory.mock.calls.map(([params]) => params.prefix)).toEqual([
      'p',
      'pr',
      'q',
      'Maß',
    ]);
  });

  it.each(['wide', 'narrow'])(
    'respects a truncated prefix even if the %s request settles last',
    async (last) => {
      const wide = Promise.withResolvers();
      const narrow = Promise.withResolvers();
      const cut = { entries: [dir('Albatros'), dir('Alpen')], truncated: true };
      const fresh = { entries: [dir('Almond')] };
      const cache = createListingCache(
        vi
          .fn()
          .mockReturnValueOnce(wide.promise)
          .mockReturnValueOnce(narrow.promise)
          .mockResolvedValueOnce(fresh),
      );
      const list = (prefix) => cache.list({ path: '/home', prefix });
      const broad = list('a');
      const exact = list('al');
      const old = { entries: [dir('Alpen'), dir('Alpenland')] };
      if (last === 'wide') {
        narrow.resolve(cut);
        await exact;
        wide.resolve(old);
      } else {
        wide.resolve(old);
        await broad;
        narrow.resolve(cut);
      }
      await Promise.all([broad, exact]);
      await expect(list('al')).resolves.toBe(cut);
      await expect(list('alm')).resolves.toBe(fresh);
    },
  );

  it('uses the longest complete prefix when concurrent listings differ', async () => {
    const listing = { entries: [dir('Alpen')] };
    const cache = createListingCache(
      vi
        .fn()
        .mockResolvedValueOnce({ entries: [] })
        .mockResolvedValueOnce(listing),
    );
    const list = (prefix) => cache.list({ path: '/home', prefix });
    await Promise.all([list('a'), list('al')]);
    await expect(list('al')).resolves.toBe(listing);
    await expect(list('alp')).resolves.toBe(listing);
  });
});
