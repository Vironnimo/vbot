// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';

import { init } from '../../../lib/i18n.js';
import { reactiveProps } from '../../__tests__/reactiveProps.support.svelte.js';

vi.mock('svelte', async () => {
  return import('../../../../node_modules/svelte/src/index-client.js');
});

const listProjects = vi.fn();

const { default: PathField } = await import('../PathField.svelte');

const dir = (name, extra = {}) => ({
  name,
  kind: 'directory',
  link: false,
  hidden: false,
  ...extra,
});
const file = (name) => ({ name, kind: 'file', link: false, hidden: false });
const listingFailure = (reason) =>
  Object.assign(new Error(reason), {
    code: 'domain_error',
    details: { code: 'domain_error', data: { reason } },
  });
const refusal = () =>
  Object.assign(new Error('leads outside the listing root'), {
    code: 'invalid_request',
    details: { code: 'invalid_request' },
  });

// A fake server: listings by path; a listed Error is thrown.
function fakeServer(listings, separator = '\\') {
  return vi.fn(async ({ path }) => {
    const listing = listings[path ?? 'places'];
    if (listing instanceof Error) throw listing;
    if (!listing) throw listingFailure('not_found');
    return { path, parent: null, truncated: false, separator, ...listing };
  });
}

describe('PathField', () => {
  let mounted;
  let props;

  beforeEach(() => {
    vi.useFakeTimers();
    document.body.innerHTML = '';
    init('en');
    listProjects.mockReset();
  });

  afterEach(async () => {
    if (mounted) await unmount(mounted);
    mounted = null;
    vi.useRealTimers();
    vi.unstubAllGlobals();
    document.body.innerHTML = '';
  });

  function render(initial) {
    props = reactiveProps({
      value: '',
      onInput: (next) => {
        props.value = next;
      },
      ...initial,
    });
    mounted = mount(PathField, {
      target: document.body,
      props,
      context: new Map([['pathServices', { listProjects }]]),
    });
    flushSync();
    return document.body.querySelector('input');
  }

  async function settle() {
    await vi.advanceTimersByTimeAsync(200);
    flushSync();
  }

  function type(input, text) {
    input.value = text;
    input.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
  }

  function press(target, key, options = {}) {
    const event = new KeyboardEvent('keydown', {
      key,
      bubbles: true,
      cancelable: true,
      ...options,
    });
    target.dispatchEvent(event);
    flushSync();
    return event;
  }

  const suggestions = () =>
    [...document.body.querySelectorAll('.path-field__option')].map((option) =>
      option.textContent.trim(),
    );

  it('completes typed folders from the server, one listed folder at a time', async () => {
    const listDirectory = fakeServer({
      'C:/': {
        entries: [
          dir('Users'),
          dir('Windows'),
          dir('$Recycle.Bin', { hidden: true }),
        ],
      },
      'C:/Users': { entries: [dir('me'), dir('Public')] },
      'C:/Users/me': { entries: [] },
    });
    const callerKeydown = vi.fn();
    const onSelect = vi.fn();
    const input = render({ listDirectory, onkeydown: callerKeydown, onSelect });
    input.focus();

    type(input, 'npx');
    await settle();
    expect(listDirectory).not.toHaveBeenCalled();

    type(input, 'C:\\u');
    type(input, 'C:\\us');
    await settle();
    expect(listDirectory).toHaveBeenCalledTimes(1);
    expect(listDirectory).toHaveBeenCalledWith({
      path: 'C:/',
      include_files: false,
      prefix: 'us',
    });
    expect(suggestions()).toEqual(['Users/']);
    expect(input.getAttribute('aria-expanded')).toBe('true');

    // Tab takes the only match and lists inside it at once.
    expect(press(input, 'Tab').defaultPrevented).toBe(true);
    expect(props.value).toBe('C:\\Users\\');
    await settle();
    expect(suggestions()).toEqual(['me/', 'Public/']);

    // Enter without a highlighted suggestion stays the caller's.
    press(input, 'Enter');
    expect(callerKeydown).toHaveBeenCalledTimes(1);

    press(input, 'ArrowDown');
    expect(input.getAttribute('aria-activedescendant')).toBe(
      document.body.querySelector('.path-field__option').id,
    );
    for (const composing of [{ isComposing: true }, { keyCode: 229 }]) {
      expect(press(input, 'Enter', composing).defaultPrevented).toBe(false);
      expect(press(input, 'Escape', composing).defaultPrevented).toBe(false);
      expect(props.value).toBe('C:\\Users\\');
      expect(suggestions()).toEqual(['me/', 'Public/']);
      expect(callerKeydown).toHaveBeenCalledTimes(1);
    }
    expect(press(input, 'Enter').defaultPrevented).toBe(true);
    expect(props.value).toBe('C:\\Users\\me\\');
    expect(callerKeydown).toHaveBeenCalledTimes(1);

    // The complete listing of the folder answers every typed prefix.
    type(input, 'C:\\Users\\P');
    await settle();
    expect(suggestions()).toEqual(['Public/']);
    expect(listDirectory).toHaveBeenCalledTimes(3);
    expect(press(input, 'Escape').defaultPrevented).toBe(true);
    expect(suggestions()).toEqual([]);
    expect(press(input, 'Escape').defaultPrevented).toBe(false);

    // Tab stays in the field while it offers folders without a longer shared
    // start; with nothing offered it moves on.
    type(input, 'C:\\');
    await settle();
    expect(press(input, 'Tab').defaultPrevented).toBe(true);
    expect(suggestions()).toEqual(['$Recycle.Bin/', 'Users/', 'Windows/']);
    press(input, 'Escape');
    expect(press(input, 'Tab').defaultPrevented).toBe(false);

    // Leaving the field drops a completed folder's separator, not a root's.
    type(input, 'C:\\Users\\me\\');
    input.blur();
    flushSync();
    expect(props.value).toBe('C:\\Users\\me');
    input.focus();
    type(input, 'C:\\');
    input.blur();
    flushSync();
    expect(props.value).toBe('C:\\');
    expect(onSelect).not.toHaveBeenCalled();
  });

  it('keeps Unicode prefix matches on fresh and cached listings', async () => {
    const listDirectory = fakeServer({
      '/': { entries: [dir('Straße'), dir('Straße-West')] },
    });
    const input = render({ listDirectory });
    input.focus();
    type(input, '/STRASSE');
    await settle();
    expect(suggestions()).toEqual(['Straße/', 'Straße-West/']);
    type(input, '/Straße-W');
    await settle();
    expect(suggestions()).toEqual(['Straße-West/']);
    expect(listDirectory).toHaveBeenCalledOnce();
  });

  it.each([
    [100, false, '/Jobs-'],
    [100, true, '/J'],
    [1, true, '/J'],
  ])(
    'uses all %i results for Tab unless truncated (%s)',
    async (count, truncated, expected) => {
      const entries = Array.from({ length: count }, (_, i) =>
        dir(`Jobs-A${String(i).padStart(3, '0')}`),
      );
      if (!truncated) entries.push(dir('Jobs-B'));
      const input = render({
        listDirectory: fakeServer({ '/': { entries, truncated } }),
      });
      input.focus();
      type(input, '/J');
      await settle();
      press(input, 'Tab');
      expect(props.value).toBe(expected);
      await settle();
      press(input, 'ArrowDown');
      press(input, 'Tab');
      expect(props.value).toBe('/Jobs-A000/');
    },
  );

  it('shows the end of a long path while the field has no focus', async () => {
    let reportResize;
    vi.stubGlobal(
      'ResizeObserver',
      class {
        constructor(callback) {
          reportResize = callback;
        }
        observe() {}
        disconnect() {}
      },
    );
    const input = render({ value: 'C:\\Users\\me' });
    let scrolled = 0;
    Object.defineProperty(input, 'scrollWidth', {
      configurable: true,
      value: 640,
    });
    Object.defineProperty(input, 'scrollLeft', {
      configurable: true,
      get: () => scrolled,
      set: (next) => {
        scrolled = next;
      },
    });

    props.value = 'D:\\work\\a-folder-with-a-long-name';
    flushSync();
    expect(scrolled).toBe(640);

    // Typing keeps the caret's place; leaving the field shows the end again.
    input.focus();
    scrolled = 0;
    type(input, 'D:\\work\\a-folder-with-a-long-name\\sub');
    expect(scrolled).toBe(0);
    input.blur();
    await vi.advanceTimersByTimeAsync(0);
    expect(scrolled).toBe(640);

    // A field that changes width keeps showing the end.
    scrolled = 0;
    reportResize();
    expect(scrolled).toBe(640);
  });

  it.each(['typing', 'loaded value'])(
    'shows only the current listing after %s and explains read failures',
    async (change) => {
      let finishSlow;
      const listDirectory = vi.fn(({ path }) => {
        if (path === '/slow') {
          return new Promise((resolve) => {
            finishSlow = () => resolve({ entries: [dir('stale')] });
          });
        }
        if (path === '/root')
          return Promise.reject(listingFailure('unreadable'));
        return Promise.resolve({ entries: [dir('fresh')] });
      });
      const input = render({ listDirectory });
      input.focus();

      type(input, '/slow/s');
      await settle();
      if (change === 'typing') type(input, '/fast/');
      else {
        props.value = '/fast/';
        flushSync();
      }
      await settle();
      finishSlow();
      await settle();
      expect(suggestions()).toEqual(change === 'typing' ? ['fresh/'] : []);
      if (change === 'loaded value') {
        press(input, 'ArrowDown');
        await settle();
        expect(suggestions()).toEqual(['fresh/']);
      }

      type(input, '/root/');
      expect(suggestions()).toEqual([]);
      expect(press(input, 'Tab').defaultPrevented).toBe(false);
      expect(props.value).toBe('/root/');
      await settle();
      expect(document.body.querySelector('.path-field__note').textContent).toBe(
        'vBot is not allowed to read this folder.',
      );
    },
  );

  it('uses the new listing source after Escape at the same path', async () => {
    const onSelect = vi.fn();
    const input = render({
      value: '/dr/',
      mode: 'file',
      listDirectory: fakeServer({ '/dr': { entries: [file('old.txt')] } }),
      onSelect,
    });
    input.focus();
    press(input, 'ArrowDown');
    await settle();
    expect(suggestions()).toEqual(['old.txt']);
    press(input, 'Escape');

    props.listDirectory = fakeServer({ '/dr': { entries: [file('new.txt')] } });
    flushSync();
    press(input, 'ArrowDown');
    await settle();
    expect(suggestions()).toEqual(['new.txt']);
    press(input, 'Tab');
    expect(onSelect).toHaveBeenCalledExactlyOnceWith('/dr/new.txt');
  });

  it.each(['root', 'disabled'])(
    'retires a browser and its pending listing when %s changes',
    async (change) => {
      const pending = Promise.withResolvers();
      const listDirectory = vi.fn(async ({ path }) => ({
        path,
        entries: [dir('old-folder')],
      }));
      const onInput = vi.fn();
      render({ value: 'folder', root: 'C:/old', listDirectory, onInput });
      document.querySelector('.path-field__browse').click();
      await settle();
      expect(
        document.querySelector('.path-browser__row').textContent,
      ).toContain('old-folder');
      const changeContext = () => {
        if (change === 'root') props.root += '-new';
        else props.disabled = true;
        flushSync();
      };
      changeContext();
      expect(document.querySelector('.path-browser')).toBeNull();
      expect(onInput).not.toHaveBeenCalled();

      // A retired initial read must not start parent-folder fallback after
      // closing; that read still belongs to the previous filesystem context.
      props.disabled = false;
      flushSync();
      listDirectory.mockImplementationOnce(() => pending.promise);
      document.querySelector('.path-field__browse').click();
      await settle();
      changeContext();
      pending.reject(listingFailure('not_found'));
      await settle();
      expect(document.querySelector('.path-browser')).toBeNull();
      expect(listDirectory).toHaveBeenCalledTimes(2);
      expect(onInput).not.toHaveBeenCalled();
    },
  );

  it('browses from the places to a chosen folder in the server separators', async () => {
    listProjects.mockResolvedValue({
      projects: [
        { project_id: 'vbot', display_name: 'vBot', cwd: 'C:\\work\\vBot' },
        {
          project_id: 'remote',
          cwd: '/srv/shop',
          ssh_directory: { host: 'devbox', path: '/srv/shop' },
        },
      ],
    });
    const listDirectory = fakeServer({
      places: {
        path: '',
        entries: [dir('C:/'), dir('D:/')],
        home: 'C:/Users/me',
      },
      'C:/work/vBot': {
        entries: [dir('webui'), dir('.git', { hidden: true })],
      },
      'C:/work/vBot/webui': { entries: [] },
    });
    render({ listDirectory, projectShortcuts: true });

    document.body.querySelector('.path-field__browse').click();
    await settle();
    const dialog = document.body.querySelector('.modal.path-browser');
    const rows = () =>
      [...dialog.querySelectorAll('.path-browser__row')].map((row) =>
        row.textContent.replace(/\s+/g, ' ').trim(),
      );
    expect(dialog.querySelector('.modal-title').textContent).toBe(
      'Choose a folder',
    );
    expect(rows()).toEqual([
      'Home C:\\Users\\me',
      'C:\\',
      'D:\\',
      'vBot C:\\work\\vBot',
    ]);

    // The trail scrolls to its end, the open folder.
    const trail = dialog.querySelector('.path-browser__trail');
    let trailScroll = 0;
    Object.defineProperties(trail, {
      scrollWidth: { value: 480, configurable: true },
      scrollLeft: {
        get: () => trailScroll,
        set: (next) => {
          trailScroll = next;
        },
        configurable: true,
      },
    });

    // Rows and crumbs a click replaces hand keyboard focus to the list.
    const list = dialog.querySelector('[role="listbox"]');
    const clickWithFocus = (element) => {
      element.focus();
      element.click();
    };
    clickWithFocus(dialog.querySelectorAll('.path-browser__row')[3]);
    await settle();
    expect(document.activeElement).toBe(list);
    expect(trailScroll).toBe(480);
    expect(listDirectory).toHaveBeenLastCalledWith({
      path: 'C:/work/vBot',
      include_files: false,
    });
    expect(
      [...dialog.querySelectorAll('.path-browser__crumb')].map((crumb) =>
        crumb.textContent.trim(),
      ),
    ).toEqual(['Places', 'C:', 'work', 'vBot']);
    expect(rows()).toEqual(['webui']);
    dialog.querySelector('[aria-label="View options"]').click();
    await settle();
    document.querySelector('[role="menuitem"]').click();
    flushSync();
    expect(rows()).toEqual(['.git', 'webui']);

    // A filter highlights its first match, and Enter opens it.
    const filter = dialog.querySelector('.path-browser__filter');
    filter.focus();
    type(filter, 'WE');
    expect(
      dialog.querySelector('.path-browser__row.active').textContent.trim(),
    ).toBe('webui');
    press(filter, 'Enter');
    await settle();
    expect(dialog.querySelector('.path-browser__state').textContent).toContain(
      'This folder has no subfolders.',
    );
    expect(document.activeElement).toBe(filter);

    clickWithFocus(
      [...dialog.querySelectorAll('button.path-browser__crumb')].find(
        (crumb) => crumb.textContent.trim() === 'vBot',
      ),
    );
    await settle();
    expect(document.activeElement).toBe(list);
    const webui = dialog.querySelectorAll('.path-browser__row')[1];
    webui.focus();
    webui.dispatchEvent(new MouseEvent('dblclick', { bubbles: true }));
    await settle();
    expect(document.activeElement).toBe(list);
    expect(dialog.querySelector('.path-browser__choice').textContent).toBe(
      'C:\\work\\vBot\\webui',
    );
    dialog.querySelector('.modal-footer .btn-primary').click();
    flushSync();
    expect(props.value).toBe('C:\\work\\vBot\\webui');
    expect(document.body.querySelector('.path-browser')).toBeNull();
  });

  it.each(['file', 'directory'])(
    'uses the server separator for the first pasted POSIX %s completion',
    async (mode) => {
      const entry = mode === 'file' ? file : dir;
      const listDirectory = fakeServer(
        {
          places: { entries: [dir('/')] },
          '/work': { entries: [entry('ab\\plan')] },
          // The wrongly split folder may be absent or contain a tempting match.
          '/work/ab':
            mode === 'file'
              ? { entries: [file('plan')] }
              : listingFailure('not_found'),
          '/work/ab\\plan': { entries: [] },
        },
        '/',
      );
      const onSelect = vi.fn();
      const input = render({ mode, listDirectory, onSelect });
      input.focus();
      type(input, '/work/ab\\pl');
      await settle();
      expect(listDirectory.mock.calls.map(([params]) => params.path)).toEqual([
        null,
        '/work',
      ]);
      expect(suggestions()).toEqual([
        mode === 'file' ? 'ab\\plan' : 'ab\\plan/',
      ]);
      expect(listDirectory).toHaveBeenLastCalledWith({
        path: '/work',
        prefix: 'ab\\pl',
        include_files: mode === 'file',
      });
      if (mode === 'file') press(input, 'Tab');
      else document.querySelector('.path-field__option').click();
      await settle();
      if (mode === 'file')
        expect(onSelect).toHaveBeenCalledExactlyOnceWith('/work/ab\\plan');
      else
        expect(listDirectory).toHaveBeenLastCalledWith({
          path: '/work/ab\\plan',
          include_files: false,
        });
      input.blur();
      flushSync();
      expect(props.value).toBe('/work/ab\\plan');
    },
  );

  it('keeps a possible literal backslash on blur before the first server reply', () => {
    const input = render({ listDirectory: fakeServer({}, '/') });
    input.focus();
    type(input, '/work/plan\\');
    input.blur();
    flushSync();
    expect(props.value).toBe('/work/plan\\');
  });

  it('uses the current relative Windows path when a pending separator read settles', async () => {
    const places = Promise.withResolvers();
    const listDirectory = fakeServer({
      docs: { entries: [file('plan')] },
    }).mockReturnValueOnce(places.promise);
    const input = render({ root: 'C:/work', mode: 'file', listDirectory });
    input.focus();
    type(input, 'old\\pl');
    await settle();
    type(input, 'docs\\pl');
    await settle();
    places.resolve({ separator: '\\', entries: [] });
    await settle();
    expect(listDirectory).toHaveBeenCalledTimes(2);
    expect(listDirectory).toHaveBeenLastCalledWith({
      root: 'C:/work',
      path: 'docs',
      prefix: 'pl',
      include_files: true,
    });
    press(input, 'Tab');
    expect(props.value).toBe('docs\\plan');
  });

  it.each(['file', 'directory'])(
    'preserves a POSIX %s ending in literal backslashes on confirmation and blur',
    async (mode) => {
      const entry = mode === 'file' ? file : dir;
      const name = 'Plan\\\\';
      const onSelect = vi.fn();
      const input = render({
        value: '/work',
        mode,
        onSelect,
        listDirectory: fakeServer(
          {
            '/work': { entries: [entry('Plan'), entry(name)] },
            [`/work/${name}`]: { entries: [] },
          },
          '/',
        ),
      });
      document.querySelector('.path-field__browse').click();
      await settle();
      const row = [...document.querySelectorAll('.path-browser__row')].find(
        (row) => row.textContent.includes(name),
      );
      if (mode === 'directory')
        row.dispatchEvent(new MouseEvent('dblclick', { bubbles: true }));
      else row.click();
      await settle();
      document
        .querySelector('.path-browser .modal-footer .btn-primary')
        .click();
      await settle();
      expect(onSelect).toHaveBeenCalledExactlyOnceWith(`/work/${name}`);
      input.focus();
      input.blur();
      flushSync();
      expect(props.value).toBe(`/work/${name}`);
      input.focus();
      type(input, '/work/Pl');
      await settle();
      const suggestion = [
        ...document.querySelectorAll('.path-field__option'),
      ].find((option) => option.textContent.includes(name));
      suggestion.click();
      await settle();
      expect(props.value).toBe(
        `/work/${name}${mode === 'directory' ? '/' : ''}`,
      );
      if (mode === 'directory')
        expect(props.listDirectory).toHaveBeenLastCalledWith({
          path: `/work/${name}`,
          include_files: false,
        });
      input.blur();
      flushSync();
      expect(props.value).toBe(`/work/${name}`);
    },
  );

  it('starts an empty field at the nearest folder of its start path that lists', async () => {
    const listDirectory = fakeServer({
      places: { path: '', entries: [dir('C:/')] },
      'C:/repos': { entries: [dir('moved'), dir('other')] },
      'C:/repos/moved': { entries: [] },
      '//host/share/team': listingFailure('timeout'),
    });
    const input = render({ listDirectory, startPath: 'C:\\repos\\gone' });
    input.focus();

    // ArrowDown offers the folder; taking it lists inside it.
    press(input, 'ArrowDown');
    await settle();
    expect(suggestions()).toEqual(['C:\\repos\\']);
    expect(props.value).toBe('');
    press(input, 'Tab');
    expect(props.value).toBe('C:\\repos\\');
    await settle();
    expect(suggestions()).toEqual(['moved/', 'other/']);

    // Browse opens there while the field is empty.
    type(input, '');
    input.blur();
    const browse = async () => {
      listDirectory.mockClear();
      document.body.querySelector('.path-field__browse').click();
      await settle();
      const dialog = document.body.querySelector('.modal.path-browser');
      const opened = [...dialog.querySelectorAll('.path-browser__crumb')].map(
        (crumb) => crumb.textContent.trim(),
      );
      dialog.querySelector('.modal-footer .btn-secondary').click();
      flushSync();
      return [opened, listDirectory.mock.calls.map(([params]) => params.path)];
    };
    expect(await browse()).toEqual([
      ['Places', 'C:', 'repos'],
      ['C:/repos/gone', 'C:/repos'],
    ]);

    // A folder that does not answer ends the search: its parents would not.
    props.startPath = '\\\\host\\share\\team';
    flushSync();
    expect(await browse()).toEqual([['Places'], ['//host/share/team', null]]);
  });

  it.each(['field', 'trail during loading'])(
    'keeps POSIX backslashes when starting from the %s, filtering and navigating',
    async (source) => {
      const folder = '/work/Plan\\';
      const child = '\\details\\';
      const opening = Promise.withResolvers();
      const listDirectory = fakeServer(
        {
          places: { entries: [dir('/')] },
          [folder]: { entries: [dir(child), dir('details')] },
          [`${folder}/${child}`]: { entries: [] },
        },
        '/',
      );
      if (source !== 'field')
        listDirectory.mockReturnValueOnce(opening.promise);
      const input = render({
        value: source === 'field' ? folder : '',
        listDirectory,
      });
      document.querySelector('.path-field__browse').click();
      await settle();
      if (source !== 'field') {
        press(document.querySelector('.path-browser [role="listbox"]'), 'l', {
          ctrlKey: true,
        });
        await settle();
        const trail = document.querySelector('.path-browser__path');
        type(trail, folder);
        press(trail, 'Enter');
        await settle();
        opening.resolve({ separator: '/', entries: [] });
        await settle();
      }
      expect(
        listDirectory.mock.calls.map(([params]) => params.path).slice(-2),
      ).toEqual([null, folder]);
      const filter = document.querySelector('.path-browser__filter');
      type(filter, '\\');
      await settle();
      expect(document.querySelector('.path-browser__path')).toBeNull();
      expect(
        document.querySelector('.path-browser__row.active').textContent.trim(),
      ).toBe(child);
      press(filter, 'l', { ctrlKey: true });
      await settle();
      const path = document.querySelector('.path-browser__path');
      type(path, child);
      press(path, 'Enter');
      await settle();
      expect(listDirectory).toHaveBeenLastCalledWith({
        path: `${folder}/${child}`,
        include_files: false,
      });
      document
        .querySelector('.path-browser .modal-footer .btn-secondary')
        .click();
      props.value = '';
      props.startPath = folder;
      flushSync();
      input.focus();
      press(input, 'ArrowDown');
      await settle();
      press(input, 'Tab');
      expect(props.value).toBe(`${folder}/`);
    },
  );

  it('lists every folder anew and makes a new folder where it browses', async () => {
    const listings = {
      'C:/work': { entries: [dir('New folder'), dir('repo')] },
      'C:/work/repo': { entries: [] },
    };
    const listDirectory = fakeServer(listings);
    const createDirectory = vi.fn(async ({ path, name }) => {
      if (name === 'repo') throw listingFailure('exists');
      listings[path].entries.push(dir(name));
      return { path: `${path}/${name}` };
    });
    render({ listDirectory, createDirectory, value: 'C:\\work\\repo' });

    document.body.querySelector('.path-field__browse').click();
    await settle();
    const dialog = document.body.querySelector('.modal.path-browser');
    const rows = () =>
      [...dialog.querySelectorAll('.path-browser__row')].map((row) =>
        row.textContent.trim(),
      );
    const button = (label) => dialog.querySelector(`[aria-label="${label}"]`);
    const list = dialog.querySelector('[role="listbox"]');

    // A folder made outside the dialog shows once its folder opens again.
    press(list, 'Backspace');
    await settle();
    expect(rows()).toEqual(['New folder', 'repo']);
    press(list, 'Enter');
    await settle();
    listings['C:/work'].entries.push(dir('outside'));
    press(list, 'Backspace');
    await settle();
    expect(rows()).toEqual(['New folder', 'outside', 'repo']);

    // The new folder's name avoids the listed ones; a taken name stays editable.
    button('New folder').click();
    await settle();
    const name = dialog.querySelector('.path-browser__new input');
    expect(name.value).toBe('New folder (2)');
    expect(document.activeElement).toBe(name);
    type(name, 'repo');
    press(name, 'Enter');
    await settle();
    expect(
      dialog.querySelector('.path-browser__new [role="alert"]').textContent,
    ).toBe('Something with this name already exists here.');

    // Escape closes the row, not the dialog.
    expect(press(name, 'Escape').defaultPrevented).toBe(true);
    expect(dialog.querySelector('.path-browser__new')).toBeNull();
    expect(document.body.querySelector('.path-browser')).not.toBeNull();

    button('New folder').click();
    await settle();
    const again = dialog.querySelector('.path-browser__new input');
    type(again, '  drafts ');
    press(again, 'Enter');
    await settle();
    expect(createDirectory).toHaveBeenLastCalledWith({
      path: 'C:/work',
      name: 'drafts',
    });
    expect(
      dialog.querySelector('.path-browser__row.active').textContent.trim(),
    ).toBe('drafts');
    dialog.querySelector('.modal-footer .btn-primary').click();
    flushSync();
    expect(props.value).toBe('C:\\work\\drafts');

    // File mode has nothing to put into an empty folder, and a field with
    // its own listing makes no folders through the app's API.
    props.mode = 'file';
    flushSync();
    document.body.querySelector('.path-field__browse').click();
    await settle();
    expect(document.body.querySelector('[aria-label="New folder"]')).toBeNull();
  });

  it('confirms the selected files with Enter after moving only the focus', async () => {
    const onSelectMany = vi.fn();
    render({
      mode: 'file',
      root: 'C:/repo',
      listDirectory: fakeServer({ '': { entries: [file('a'), file('b')] } }),
      onSelectMany,
    });
    document.querySelector('.path-field__browse').click();
    await settle();
    const list = document.querySelector('.path-browser [role="listbox"]');
    press(list, 'Home');
    press(list, 'ArrowDown', { ctrlKey: true });
    expect(
      document
        .getElementById(list.getAttribute('aria-activedescendant'))
        .textContent.trim(),
    ).toBe('b');
    expect(
      list.querySelector('[aria-selected="true"]').textContent.trim(),
    ).toBe('a');
    press(list, 'Enter');
    expect(onSelectMany).toHaveBeenCalledExactlyOnceWith(['a']);
  });

  it('creates a file inside the chosen root, selects it and reopens the remembered folder', async () => {
    const entries = [file('before.md')];
    const listDirectory = fakeServer({
      '': { entries: [dir('docs')] },
      docs: { entries },
    });
    const createFile = vi.fn(async ({ name }) => {
      entries.push(file(name));
      return { path: 'docs/' + name };
    });
    const onSelectMany = vi.fn();
    render({
      mode: 'file',
      root: 'C:/repo',
      rememberLocation: 'project-files',
      createFile,
      listDirectory,
      onSelectMany,
    });
    const browse = () => document.querySelector('.path-field__browse').click();
    browse();
    await settle();
    document.querySelector('.path-browser__row').click();
    await settle();
    document.querySelector('[aria-label="New"]').click();
    await settle();
    document.querySelector('[role="menuitem"]').click();
    await settle();
    const name = document.querySelector('.path-browser__new input');
    type(name, 'after.md');
    press(name, 'Enter');
    await settle();
    expect(createFile).toHaveBeenCalledExactlyOnceWith({
      root: 'C:/repo',
      path: 'docs',
      name: 'after.md',
    });
    expect(
      document
        .querySelector('[aria-selected="true"].path-browser__row')
        ?.textContent.trim(),
    ).toBe('after.md');
    document.querySelector('.path-browser .modal-footer .btn-primary').click();
    flushSync();
    expect(onSelectMany).toHaveBeenCalledExactlyOnceWith(['docs/after.md']);
    listDirectory.mockClear();
    browse();
    await settle();
    expect(listDirectory.mock.calls.map(([p]) => p.path)).toEqual(['docs']);
    expect(document.querySelector('.path-browser__row.active')).toBeNull();
    localStorage.clear();
  });

  it('lets an explicit path win over fallback while the initial folder loads', async () => {
    const opening = Promise.withResolvers();
    const entered = Promise.withResolvers();
    const listDirectory = vi.fn().mockReturnValueOnce(opening.promise);
    render({ value: '/missing', listDirectory });
    document.querySelector('.path-field__browse').click();
    await settle();
    press(document.querySelector('.path-browser [role="listbox"]'), 'l', {
      ctrlKey: true,
    });
    await settle();
    const path = document.querySelector('.path-browser__path');
    type(path, '/new');
    listDirectory.mockImplementation(({ path }) =>
      path === '/new'
        ? entered.promise
        : Promise.resolve({ path, separator: '/', entries: [] }),
    );
    press(path, 'Enter');
    await settle();
    opening.reject(listingFailure('not_found'));
    await settle();
    expect(document.activeElement).toBe(path);
    entered.resolve({ path: '/new', separator: '/', entries: [] });
    await settle();
    expect(document.querySelector('.path-browser__path')).toBeNull();
    expect(
      document
        .querySelector('.path-browser [aria-current="location"]')
        .textContent.trim(),
    ).toBe('new');
  });

  it('opens a typed or pasted path from the trail', async () => {
    const listDirectory = fakeServer({
      places: { path: '', entries: [dir('C:/')] },
      'C:/work': { entries: [dir('repo'), file('notes.md')] },
      'C:/work/repo': { entries: [] },
      'C:/work/notes.md': listingFailure('not_a_directory'),
    });
    render({ listDirectory, mode: 'any' });

    document.body.querySelector('.path-field__browse').click();
    await settle();
    const dialog = document.body.querySelector('.modal.path-browser');
    const crumbs = () =>
      [...dialog.querySelectorAll('.path-browser__crumb')].map((crumb) =>
        crumb.textContent.trim(),
      );
    const list = dialog.querySelector('[role="listbox"]');

    // Ctrl+L turns the trail into a field; a missing folder keeps it open.
    press(list, 'l', { ctrlKey: true });
    await settle();
    const path = () => dialog.querySelector('.path-browser__path');
    expect(document.activeElement).toBe(path());
    type(path(), 'C:\\work\\gone');
    press(path(), 'Enter');
    await settle();
    expect(dialog.querySelector('[role="alert"]').textContent).toBe(
      'This folder does not exist.',
    );
    // The field stays for another try, over the places that were open.
    expect(path().value).toBe('C:\\work\\gone');
    expect(
      [...dialog.querySelectorAll('.path-browser__row')].map((row) =>
        row.textContent.trim(),
      ),
    ).toEqual(['C:\\']);

    // A late response cannot replace a newer edit or reopen a canceled path.
    const replaced = Promise.withResolvers();
    listDirectory.mockReturnValueOnce(replaced.promise);
    type(path(), 'C:\\work');
    press(path(), 'Enter');
    type(path(), 'C:\\other');
    type(path(), 'C:\\work');
    replaced.resolve({ path: 'C:/work', separator: '\\', entries: [] });
    await settle();
    expect(path().value).toBe('C:\\work');
    expect(crumbs()).toEqual([]);

    const canceled = Promise.withResolvers();
    listDirectory.mockReturnValueOnce(canceled.promise);
    press(path(), 'Enter');
    press(path(), 'Escape');
    canceled.resolve({ path: 'C:/work', separator: '\\', entries: [] });
    await settle();
    expect(crumbs()).toEqual(['Places']);
    press(list, 'l', { ctrlKey: true });
    await settle();

    // A file opens its folder with the file highlighted.
    type(path(), 'C:\\work\\notes.md');
    press(path(), 'Enter');
    await settle();
    expect(path()).toBeNull();
    expect(crumbs()).toEqual(['Places', 'C:', 'work']);
    expect(
      dialog.querySelector('.path-browser__row.active').textContent.trim(),
    ).toBe('notes.md');

    // A path pasted into the filter goes to the trail's field.
    const filter = dialog.querySelector('.path-browser__filter');
    filter.focus();
    type(filter, 'C:\\work\\repo');
    await settle();
    expect(filter.value).toBe('');
    expect(path().value).toBe('C:\\work\\repo');
    press(path(), 'Enter');
    await settle();
    expect(crumbs()).toEqual(['Places', 'C:', 'work', 'repo']);

    // A relative path starts at the open folder; the server resolves `..`.
    press(dialog.querySelector('[role="listbox"]'), 'l', { ctrlKey: true });
    await settle();
    type(path(), '..');
    press(path(), 'Enter');
    await settle();
    expect(listDirectory).toHaveBeenLastCalledWith({
      path: 'C:/work/repo/..',
      include_files: true,
    });
  });

  it('keeps a root, opens at the value and returns files relative to it', async () => {
    const onSelect = vi.fn();
    const listDirectory = fakeServer(
      {
        'docs/a.md': listingFailure('not_a_directory'),
        docs: {
          entries: [dir('locked'), dir('out'), file('a.md'), file('b.md')],
        },
        'docs/locked': listingFailure('unreadable'),
        'docs/out': refusal(),
      },
      '/',
    );
    render({
      listDirectory,
      mode: 'file',
      root: 'C:/work/vBot',
      value: 'docs/a.md',
      onSelect,
      browseLabel: 'Add file',
    });

    expect(
      document.querySelector('.path-field__browse').textContent.trim(),
    ).toBe('Add file');
    document.body.querySelector('.path-field__browse').click();
    await settle();
    const dialog = document.body.querySelector('.modal.path-browser');
    const crumbs = () =>
      [...dialog.querySelectorAll('.path-browser__crumb')].map((crumb) =>
        crumb.textContent.trim(),
      );
    expect(listDirectory).toHaveBeenCalledWith({
      path: 'docs',
      root: 'C:/work/vBot',
      include_files: true,
    });
    expect(crumbs()).toEqual(['vBot', 'docs']);
    expect(
      dialog.querySelector('.path-browser__row.active').textContent.trim(),
    ).toBe('a.md');

    // A link out of the root fails for good; an unreadable folder may not.
    const list = dialog.querySelector('[role="listbox"]');
    const alert = () => dialog.querySelector('[role="alert"]');
    press(list, 'ArrowUp');
    press(list, 'Enter');
    await settle();
    expect(alert().textContent).toContain(
      'This folder lies outside C:/work/vBot, so it cannot be opened here.',
    );
    expect(alert().querySelector('button')).toBeNull();
    press(list, 'Backspace');
    await settle();
    press(list, 'ArrowUp');
    press(list, 'Enter');
    await settle();
    expect(alert().textContent).toContain(
      'vBot is not allowed to read this folder.',
    );
    expect(alert().querySelector('button').textContent.trim()).toBe('Retry');
    press(list, 'Backspace');
    await settle();
    expect(crumbs()).toEqual(['vBot', 'docs']);

    dialog.querySelectorAll('.path-browser__row')[3].click();
    flushSync();
    expect(onSelect).not.toHaveBeenCalled();
    dialog.querySelector('.modal-footer .btn-primary').click();
    flushSync();
    expect(props.value).toBe('docs/b.md');
    expect(onSelect).toHaveBeenCalledExactlyOnceWith('docs/b.md');
  });
});
