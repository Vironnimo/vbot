// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';

import { init, t } from '../../lib/i18n.js';
import {
  LOGS_RENDER_STEP,
  LOGS_WINDOW_MAX_ENTRIES,
} from '../../lib/logsView.js';
import { createStandaloneNavigation } from '../../lib/navigation.svelte.js';

const listLogsMock = vi.fn();
const readLogFileMock = vi.fn();
const readOlderLogEntriesMock = vi.fn();
const subscribeLogEventsMock = vi.fn();
const streamConnections = [];

vi.mock('svelte', async () => {
  return import('../../../node_modules/svelte/src/index-client.js');
});

vi.mock('$lib/api.js', async () => ({
  accessLossFromClose: (await import('$lib/api/accessLoss.js'))
    .accessLossFromClose,
  listLogs: (...args) => listLogsMock(...args),
  readLogFile: (...args) => readLogFileMock(...args),
  readOlderLogEntries: (...args) => readOlderLogEntriesMock(...args),
  subscribeLogEvents: (...args) => subscribeLogEventsMock(...args),
}));

const { default: LogsView } = await import('../LogsView.svelte');

describe('LogsView', () => {
  let mountedComponent;

  beforeEach(() => {
    document.body.innerHTML = '';
    init('en');
    mountedComponent = null;
    streamConnections.length = 0;

    listLogsMock.mockReset();
    readLogFileMock.mockReset();
    readOlderLogEntriesMock.mockReset();
    subscribeLogEventsMock.mockReset();
    subscribeLogEventsMock.mockImplementation((file, handlers = {}) => {
      const connection = createStreamConnection(file, handlers);
      streamConnections.push(connection);
      return connection;
    });
  });

  afterEach(async () => {
    if (mountedComponent) {
      await unmount(mountedComponent);
      mountedComponent = null;
    }

    document.body.innerHTML = '';
    vi.clearAllTimers();
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('loads the newest file by default, follows it live, and closes the stream on destroy', async () => {
    listLogsMock.mockResolvedValue({
      files: ['2026-05-11', '2026-05-10'],
      default_file: '2026-05-11',
    });
    readLogFileMock.mockResolvedValue({
      file: '2026-05-11',
      entries: [entry({ message: 'Ready' })],
      cursor: 'cursor-initial',
    });

    mountedComponent = mount(LogsView, { target: document.body });
    flushSync();

    await waitForCondition(
      () => subscribeLogEventsMock.mock.calls.length === 1,
    );

    expect(readLogFileMock).toHaveBeenCalledWith('2026-05-11');
    expect(subscribeLogEventsMock).toHaveBeenCalledWith(
      '2026-05-11',
      expect.any(Object),
      { cursor: 'cursor-initial' },
    );
    expect(document.body.textContent).toContain('Ready');
    expect(simpleTriggerLabel('logs-file')).toContain('2026-05-11');
    expect(buttonByText(t('common.refresh'))).toBeNull();
    // A tab of the Insights page, which supplies the page header.
    expect(document.querySelector('.logs-view .view-header')).toBeNull();
    const toolbar = document.querySelector('.logs-view .view-toolbar--stack');
    expect(toolbar).toBeTruthy();
    expect(toolbar.querySelector('.logs-view__filters')).toBeTruthy();
    expect(toolbar.querySelector('.logs-view__summary')).toBeTruthy();
    // Wide layouts show every filter inline, without a disclosure.
    expect(toolbar.querySelector('.logs-view__filters-toggle')).toBeNull();
    expect(document.getElementById('logs-filters').hidden).toBe(false);

    await unmount(mountedComponent);
    mountedComponent = null;
    expect(streamConnections[0].close).toHaveBeenCalledWith(
      1000,
      'logs-view-close',
    );
  });

  it('keeps search visible and folds the other filters behind a disclosure on phone width', async () => {
    const mediaQuery = stubMatchMedia(true);
    listLogsMock.mockResolvedValue({
      files: ['2026-05-11', '2026-05-10'],
      default_file: '2026-05-11',
    });
    readLogFileMock.mockResolvedValue({
      file: '2026-05-11',
      entries: [
        entry({ timestamp: '2026-05-11 09:00:00', message: 'Ready' }),
        entry({
          timestamp: '2026-05-11 09:02:00',
          level: 'error',
          message: 'Failed to boot',
        }),
      ],
      cursor: 'cursor-compact',
    });

    mountedComponent = mount(LogsView, { target: document.body });
    flushSync();
    await waitForCondition(() =>
      document.body.textContent.includes('Failed to boot'),
    );

    expect(window.matchMedia).toHaveBeenCalledWith('(max-width: 640px)');
    const toggle = document.querySelector('.logs-view__filters-toggle');
    const panel = document.getElementById('logs-filters');
    expect(toggle.textContent.trim()).toBe(t('logs.filters'));
    expect(toggle.getAttribute('aria-controls')).toBe('logs-filters');
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    expect(toggle.getAttribute('aria-label')).toBeNull();
    expect(panel.hidden).toBe(true);

    // Search stays outside the disclosure and is not counted as a change.
    const search = inputByLabel('Search');
    expect(panel.contains(search)).toBe(false);
    search.value = 'boot';
    search.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    expect(logEntryMessages()).toEqual(['Failed to boot']);
    expect(toggle.querySelector('.logs-view__filters-count')).toBeNull();
    search.value = '';
    search.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();

    toggle.click();
    flushSync();
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    expect(panel.hidden).toBe(false);

    openSimpleDropdown('logs-level-filter');
    selectSimpleOption('logs-level-filter', t('logs.level.error'));
    openSimpleDropdown('logs-sort-order');
    selectSimpleOption('logs-sort-order', t('logs.sort.oldest'));
    expect(logEntryMessages()).toEqual(['Failed to boot']);
    expect(toggle.getAttribute('aria-label')).toBe('Filters, 2 changed');
    expect(
      toggle.querySelector('.logs-view__filters-count').textContent.trim(),
    ).toBe('2');

    toggle.click();
    flushSync();
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    expect(panel.hidden).toBe(true);
    expect(logEntryMessages()).toEqual(['Failed to boot']);

    // Leaving phone width restores the inline toolbar with the same choices.
    mediaQuery.change(false);
    flushSync();
    expect(document.querySelector('.logs-view__filters-toggle')).toBeNull();
    const inlinePanel = document.getElementById('logs-filters');
    expect(inlinePanel.hidden).toBe(false);
    expect(inlinePanel.contains(inputByLabel('Search'))).toBe(true);
    expect(simpleTriggerLabel('logs-level-filter')).toBe(t('logs.level.error'));
    expect(simpleTriggerLabel('logs-sort-order')).toBe(t('logs.sort.oldest'));

    await unmount(mountedComponent);
    mountedComponent = null;
    expect(mediaQuery.removeEventListener).toHaveBeenCalledWith(
      'change',
      expect.any(Function),
    );
  });

  it('retries a failed catalog read and a listed file that vanished before opening', async () => {
    listLogsMock
      .mockRejectedValueOnce(new Error('catalog unavailable'))
      .mockResolvedValueOnce({
        files: ['removed.log'],
        default_file: 'removed.log',
      })
      .mockResolvedValueOnce({
        files: ['2026-05-11'],
        default_file: '2026-05-11',
      });
    readLogFileMock
      .mockRejectedValueOnce(new Error('file missing'))
      .mockResolvedValue({
        file: '2026-05-11',
        entries: [entry({ message: 'Recovered' })],
        cursor: 'cursor-recovered',
      });

    mountedComponent = mount(LogsView, { target: document.body });
    flushSync();

    await waitForCondition(() => buttonByText(t('common.retry')) !== null);
    expect(document.querySelector('.logs-view .empty-state')).toBeNull();
    expect(buttonByText(t('common.refresh'))).toBeNull();

    buttonByText(t('common.retry')).click();
    flushSync();

    await waitForCondition(() =>
      document.body.textContent.includes(t('logs.readError')),
    );
    expect(readLogFileMock).toHaveBeenLastCalledWith('removed.log');
    buttonByText(t('common.retry')).click();
    flushSync();

    await waitForCondition(() =>
      document.body.textContent.includes('Recovered'),
    );
    expect(buttonByText(t('common.retry'))).toBeNull();
    expect(buttonByText(t('common.refresh'))).toBeNull();
  });

  it('discovers new files from an empty catalog on opening and after retention', async () => {
    vi.useFakeTimers();
    vi.spyOn(Math, 'random').mockReturnValue(0.5);
    listLogsMock
      .mockResolvedValueOnce({ files: [], default_file: null })
      .mockRejectedValueOnce(new Error('catalog offline'))
      .mockRejectedValueOnce(new Error('still offline'))
      .mockResolvedValueOnce({
        files: ['first.log'],
        default_file: 'first.log',
      })
      .mockResolvedValueOnce({ files: ['next.log'], default_file: 'next.log' });
    readLogFileMock.mockImplementation(async (file) => ({
      file,
      entries: [entry({ message: file })],
      cursor: file,
    }));
    mountedComponent = mount(LogsView, { target: document.body });
    flushSync();
    await waitForCondition(
      () => document.body.textContent.includes(t('logs.emptyTitle')),
      40,
      true,
    );
    await vi.advanceTimersByTimeAsync(1_000);
    buttonByText(t('common.retry')).click();
    await vi.advanceTimersByTimeAsync(0);
    expect(listLogsMock).toHaveBeenCalledTimes(3);
    await vi.advanceTimersByTimeAsync(4_000);
    expect(logEntryMessages()).toEqual(['first.log']);

    streamConnections[0].emitOpen();
    streamConnections[0].emitEvent({
      type: 'catalog',
      file: 'first.log',
      files: [],
      default_file: null,
    });
    flushSync();
    expect(logEntryMessages()).toEqual([]);
    expect(streamConnections[0].close).toHaveBeenCalledOnce();
    await vi.advanceTimersByTimeAsync(1_000);
    expect(logEntryMessages()).toEqual(['next.log']);

    // Retention can also replace the selected file directly with a file
    // that disappears before its first read.
    streamConnections[1].emitOpen();
    readLogFileMock.mockRejectedValueOnce(new Error('missing'));
    listLogsMock.mockResolvedValueOnce({
      files: ['latest.log'],
      default_file: 'latest.log',
    });
    streamConnections[1].emitEvent({
      type: 'catalog',
      file: 'next.log',
      files: ['gone.log'],
      default_file: 'gone.log',
    });
    await vi.advanceTimersByTimeAsync(0);
    expect(logEntryMessages()).toEqual([]);
    expect(streamConnections[1].close).toHaveBeenCalledOnce();
    await vi.advanceTimersByTimeAsync(1_000);
    expect(logEntryMessages()).toEqual(['latest.log']);
    expect(streamConnections[2].file).toBe('latest.log');
  });

  it('filters and sorts entries locally through simple dropdown controls', async () => {
    listLogsMock.mockResolvedValue({
      files: ['2026-05-11'],
      default_file: '2026-05-11',
    });
    readLogFileMock.mockResolvedValue({
      file: '2026-05-11',
      entries: [
        entry({
          timestamp: '2026-05-11 09:00:00',
          level: 'info',
          message: 'Ready',
        }),
        entry({
          timestamp: '2026-05-11 09:01:00',
          level: 'warn',
          message: 'Config drift',
        }),
        entry({
          timestamp: '2026-05-11 09:02:00',
          level: 'error',
          message: 'Failed to boot',
        }),
      ],
    });

    mountedComponent = mount(LogsView, { target: document.body });
    flushSync();
    await waitForCondition(() =>
      document.body.textContent.includes('Failed to boot'),
    );

    expect(logEntryMessages()).toEqual([
      'Failed to boot',
      'Config drift',
      'Ready',
    ]);

    const initialReadCalls = readLogFileMock.mock.calls.length;

    openSimpleDropdown('logs-level-filter');
    expect(simpleOptionLabels('logs-level-filter')).toEqual([
      t('logs.level.all'),
      t('logs.level.error'),
      t('logs.level.info'),
      t('logs.level.warn'),
    ]);
    selectSimpleOption('logs-level-filter', t('logs.level.error'));

    await waitForCondition(() => !document.body.textContent.includes('Ready'));
    expect(document.body.textContent).toContain('Failed to boot');
    expect(document.body.textContent).not.toContain('Config drift');

    inputByLabel('Search').value = 'boot';
    inputByLabel('Search').dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();

    openSimpleDropdown('logs-level-filter');
    selectSimpleOption('logs-level-filter', t('logs.level.all'));
    inputByLabel('Search').value = '';
    inputByLabel('Search').dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();

    openSimpleDropdown('logs-sort-order');
    expect(simpleOptionLabels('logs-sort-order')).toEqual([
      t('logs.sort.newest'),
      t('logs.sort.oldest'),
    ]);
    selectSimpleOption('logs-sort-order', t('logs.sort.oldest'));

    expect(readLogFileMock.mock.calls.length).toBe(initialReadCalls);
    expect(logEntryMessages()).toEqual([
      'Ready',
      'Config drift',
      'Failed to boot',
    ]);
    expect(simpleTriggerLabel('logs-sort-order')).toBe(t('logs.sort.oldest'));
  });

  it('switches files, resubscribes to the selected file only, and resets a level it lacks', async () => {
    listLogsMock.mockResolvedValue({
      files: ['2026-05-11', '2026-05-10'],
      default_file: '2026-05-11',
    });
    readLogFileMock.mockImplementation(async (file) => ({
      file,
      entries: [
        entry({
          level: file === '2026-05-11' ? 'warn' : 'info',
          message: `Loaded ${file}`,
        }),
      ],
      next_before: 1,
      cursor: `cursor-${file}`,
    }));

    mountedComponent = mount(LogsView, { target: document.body });
    flushSync();
    await waitForCondition(
      () => subscribeLogEventsMock.mock.calls.length === 1,
    );

    const warn = t('logs.level.warn');
    openSimpleDropdown('logs-level-filter');
    selectSimpleOption('logs-level-filter', warn);
    expect(simpleTriggerLabel('logs-level-filter')).toBe(warn);

    const firstConnection = streamConnections[0];
    readLogFileMock.mockRejectedValueOnce(new Error('server unavailable'));
    openSimpleDropdown('logs-file');
    selectSimpleOption('logs-file', '2026-05-10');
    await waitForCondition(() => buttonByText(t('common.retry')) !== null);

    expect(logEntryMessages()).toEqual([]);
    expect(buttonByText(t('logs.loadOlder'))).toBeNull();
    expect(document.body.textContent).not.toContain(t('logs.fileEmptyTitle'));

    buttonByText(t('common.retry')).click();
    await waitForCondition(
      () => subscribeLogEventsMock.mock.calls.length === 2,
    );

    expect(firstConnection.close).toHaveBeenCalledWith(1000, 'logs-view-close');
    expect(readLogFileMock).toHaveBeenCalledWith('2026-05-10');
    expect(subscribeLogEventsMock).toHaveBeenLastCalledWith(
      '2026-05-10',
      expect.any(Object),
      { cursor: 'cursor-2026-05-10' },
    );
    expect(logEntryMessages()).toEqual(['Loaded 2026-05-10']);

    const allLevels = t('logs.level.all');
    expect(simpleTriggerLabel('logs-level-filter')).toBe(allLevels);
    openSimpleDropdown('logs-level-filter');
    expect(simpleOptionLabels('logs-level-filter')).toEqual([
      allLevels,
      t('logs.level.info'),
    ]);
  });

  it('renders dense rows with level tones and applies live append events without extra reads', async () => {
    listLogsMock.mockResolvedValue({
      files: ['2026-05-11'],
      default_file: '2026-05-11',
    });
    readLogFileMock.mockResolvedValue({
      file: '2026-05-11',
      entries: [
        entry({ message: 'Ready' }),
        entry({ level: 'critical', message: 'Halted' }),
      ],
      cursor: 'cursor-reconnect',
    });

    mountedComponent = mount(LogsView, { target: document.body });
    flushSync();
    await waitForCondition(() => streamConnections.length === 1);
    const initialReadCalls = readLogFileMock.mock.calls.length;

    streamConnections[0].emitOpen();
    const failed = entry({
      level: 'error',
      message: 'Failed',
      continuation: 'Traceback line',
    });
    streamConnections[0].emitEvent({
      type: 'append',
      file: '2026-05-11',
      from_offset: failed.offset,
      entries: [failed],
    });
    flushSync();

    await waitForCondition(() => logEntryMessages().includes('Failed'));

    const rows = Array.from(document.querySelectorAll('.logs-entry'));
    const errorRow = rows[0];

    // Critical entries share the error tone.
    expect(
      rows.map((row) =>
        ['error', 'warn', 'info', 'neutral'].find((tone) =>
          row.classList.contains(`logs-entry--${tone}`),
        ),
      ),
    ).toEqual(['error', 'error', 'info']);
    expect(
      [...rows[1].querySelectorAll('span[class^="logs-entry__"]')].map(
        (cell) => cell.className.split(' ')[0],
      ),
    ).toEqual([
      'logs-entry__timestamp',
      'logs-entry__level',
      'logs-entry__logger',
      'logs-entry__message',
      'logs-entry__summary',
    ]);
    // A multi-line entry shows its header message and a line count; the
    // continuation stays folded until the row is expanded.
    expect(
      errorRow.querySelector('.logs-entry__summary').textContent.trim(),
    ).toBe('Failed');
    expect(errorRow.querySelector('.logs-entry__more').textContent).toBe(
      t('logs.moreLinesOne'),
    );
    expect(document.body.textContent).not.toContain('Traceback line');
    expect(document.body.querySelector('select')).toBeNull();
    expect(document.body.textContent).toContain(t('logs.stream.connected'));
    expect(readLogFileMock.mock.calls.length).toBe(initialReadCalls);
  });

  it('expands an entry in place and keeps it expanded across live appends', async () => {
    const continuation =
      'Traceback (most recent call last):\n  File "app.py", line 3, in run';
    listLogsMock.mockResolvedValue({
      files: ['2026-05-11'],
      default_file: '2026-05-11',
    });
    const runFailed = entry({
      level: 'error',
      message: 'Run failed',
      continuation,
    });
    readLogFileMock.mockResolvedValue({
      file: '2026-05-11',
      entries: [runFailed],
      cursor: 'cursor-expand',
    });

    mountedComponent = mount(LogsView, { target: document.body });
    flushSync();
    await waitForCondition(() => streamConnections.length === 1);

    const row = document.querySelector('.logs-entry');
    const toggle = row.querySelector('.logs-entry__toggle');
    expect(row.querySelector('.logs-entry__more').textContent).toBe(
      t('logs.moreLines', { count: 2 }),
    );
    expect(toggle.getAttribute('aria-label')).toBe('Entry details');
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    expect(row.querySelector('.logs-entry__detail')).toBeNull();

    toggle.click();
    flushSync();
    const detail = row.querySelector('.logs-entry__detail');
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    expect(toggle.getAttribute('aria-controls')).toBe(detail.id);
    expect(detail.tagName).toBe('PRE');
    expect(detail.textContent).toBe(`Run failed\n${continuation}`);

    // Clicks inside the expanded text are for reading and selecting.
    detail.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    flushSync();
    expect(row.querySelector('.logs-entry__detail')).toBeTruthy();

    // Newest first: a live append lands above without collapsing the row,
    // also when it replaces the row's entry with a longer version of it.
    streamConnections[0].emitEvent({
      type: 'append',
      file: '2026-05-11',
      from_offset: runFailed.offset,
      entries: [
        { ...runFailed, continuation: `${continuation}\n    raise Error` },
        entry({ message: 'Recovered' }),
      ],
    });
    flushSync();
    expect(logEntryMessages()).toEqual(['Recovered', 'Run failed']);
    const rows = document.querySelectorAll('.logs-entry');
    expect(rows[1]).toBe(row);
    expect(row.querySelector('.logs-entry__detail').textContent).toBe(
      `Run failed\n${continuation}\n    raise Error`,
    );

    // A drag that selected text in the row is not a toggle.
    const timestamp = row.querySelector('.logs-entry__timestamp');
    vi.spyOn(window, 'getSelection').mockReturnValue({
      toString: () => '09:00',
    });
    timestamp.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    flushSync();
    expect(row.querySelector('.logs-entry__detail')).toBeTruthy();

    // A plain click anywhere on the row toggles it.
    window.getSelection.mockReturnValue({ toString: () => '' });
    timestamp.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    flushSync();
    expect(row.querySelector('.logs-entry__detail')).toBeNull();
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    expect(toggle.hasAttribute('aria-controls')).toBe(false);

    rows[0]
      .querySelector('.logs-entry__message')
      .dispatchEvent(new MouseEvent('click', { bubbles: true }));
    flushSync();
    expect(rows[0].querySelector('.logs-entry__detail').textContent).toBe(
      'Recovered',
    );
  });

  it('shows the file named by the place and records file switches in it', async () => {
    listLogsMock.mockResolvedValue({
      files: ['2026-05-11', '2026-05-10'],
      default_file: '2026-05-11',
    });
    const pending = Promise.withResolvers();
    readLogFileMock
      .mockReturnValueOnce(pending.promise)
      .mockImplementation(async (file) => ({
        file,
        entries: [entry({ message: `Loaded ${file}` })],
        cursor: `cursor-${file}`,
      }));
    const navigation = createStandaloneNavigation(['2026-05-10']);

    mountedComponent = mount(LogsView, {
      target: document.body,
      props: { navigation },
    });
    flushSync();
    await waitForCondition(() => readLogFileMock.mock.calls.length === 1);
    expect(readLogFileMock).toHaveBeenCalledWith('2026-05-10');
    expect(readLogFileMock).not.toHaveBeenCalledWith('2026-05-11');

    // The empty place shows the default file even if the opening read is stuck.
    navigation.navigate([]);
    await waitForCondition(() => logEntryMessages()[0] === 'Loaded 2026-05-11');
    pending.resolve({
      file: '2026-05-10',
      entries: [entry({ message: 'stale' })],
    });
    await pending.promise;
    flushSync();
    expect(navigation.place).toEqual(['2026-05-11']);
    expect(logEntryMessages()).toEqual(['Loaded 2026-05-11']);
    expect(streamConnections).toHaveLength(1);

    openSimpleDropdown('logs-file');
    selectSimpleOption('logs-file', '2026-05-10');
    expect(navigation.place).toEqual(['2026-05-10']);
    await waitForCondition(() => logEntryMessages()[0] === 'Loaded 2026-05-10');
  });

  it('updates the file catalog live without changing a valid selection', async () => {
    listLogsMock.mockResolvedValue({
      files: ['2026-05-11', '2026-05-10'],
      default_file: '2026-05-11',
    });
    readLogFileMock.mockResolvedValue({
      file: '2026-05-11',
      entries: [entry({ message: 'Ready' })],
      cursor: 'cursor-catalog',
    });

    mountedComponent = mount(LogsView, { target: document.body });
    flushSync();
    await waitForCondition(() => streamConnections.length === 1);
    const initialReadCalls = readLogFileMock.mock.calls.length;

    streamConnections[0].emitEvent({
      type: 'catalog',
      file: '2026-05-11',
      files: ['2026-05-12', '2026-05-11', '2026-05-10'],
      default_file: '2026-05-12',
    });
    flushSync();

    expect(simpleTriggerLabel('logs-file')).toContain('2026-05-11');
    expect(readLogFileMock).toHaveBeenCalledTimes(initialReadCalls);

    openSimpleDropdown('logs-file');
    expect(simpleOptionLabels('logs-file')).toContain('2026-05-12');
  });

  it('shows a fallback stream error message when the error event has no message', async () => {
    listLogsMock.mockResolvedValue({
      files: ['2026-05-11'],
      default_file: '2026-05-11',
    });
    readLogFileMock.mockResolvedValue({
      file: '2026-05-11',
      entries: [entry({ message: 'Ready' })],
      cursor: 'cursor-reconnect',
    });

    mountedComponent = mount(LogsView, { target: document.body });
    flushSync();
    await waitForCondition(() => streamConnections.length === 1);

    streamConnections[0].emitError(new Event('error'));
    flushSync();

    expect(
      document.querySelector('.logs-view .banner--warn[aria-live="polite"]'),
    ).toBeTruthy();
    expect(document.body.textContent).not.toContain('undefined');
  });

  it('copies the verbatim log line to the clipboard from the per-row copy button', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    });

    const rawLine =
      '2026-05-11 09:00:00 [INFO] vbot.core - Ready - with - dashes';
    listLogsMock.mockResolvedValue({
      files: ['2026-05-11'],
      default_file: '2026-05-11',
    });
    readLogFileMock.mockResolvedValue({
      file: '2026-05-11',
      entries: [
        entry({
          logger_name: 'vbot.core',
          message: 'Ready - with - dashes',
          raw: rawLine,
        }),
      ],
      cursor: 'cursor-copy',
    });

    mountedComponent = mount(LogsView, { target: document.body });
    flushSync();
    await waitForCondition(() =>
      document.body.textContent.includes('Ready - with - dashes'),
    );

    const copyButton = document.querySelector('.logs-entry .logs-entry__copy');
    expect(copyButton).toBeTruthy();
    expect(copyButton.getAttribute('aria-label')).toBe('Copy log line');

    copyButton.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    await waitForCondition(() => writeText.mock.calls.length === 1);

    // The full source line is copied verbatim, not the reconstructed/truncated
    // preview shown in the row.
    expect(writeText).toHaveBeenCalledWith(rawLine);
    expect(document.querySelector('.logs-entry__detail')).toBeNull();
    await waitForCondition(
      () => copyButton.getAttribute('aria-label') === 'Copied',
    );
  });

  it('labels each part of a split entry, including its header on an older page, when copying', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    });
    const file = '2026-05-11';
    const head = entry({
      offset: 50,
      message: 'Start',
      fragment: true,
      raw: '2026-05-11 09:00:00 [INFO] vbot.server.app - Start',
    });
    const part = (offset, raw) =>
      entry({
        offset,
        raw,
        message: raw,
        timestamp: '',
        logger_name: '',
        level: 'unknown',
        fragment: true,
      });
    const middle = part(100, '🔍');
    const end = part(104, 'End');
    listLogsMock.mockResolvedValue({ files: [file], default_file: file });
    readLogFileMock.mockResolvedValue({
      file,
      entries: [end],
      next_before: end.offset,
      cursor: 'cursor-split',
    });
    readOlderLogEntriesMock
      .mockResolvedValueOnce({
        file,
        entries: [middle],
        next_before: middle.offset,
      })
      .mockResolvedValueOnce({
        file,
        entries: [head],
        next_before: head.offset,
      })
      .mockResolvedValueOnce({
        file,
        entries: [entry({ offset: 0 })],
        next_before: null,
      });
    mountedComponent = mount(LogsView, { target: document.body });
    flushSync();
    await waitForCondition(() => streamConnections.length === 1);
    expect(
      document.querySelector('.logs-entry__copy').getAttribute('aria-label'),
    ).toBe(t('logs.copyFragment'));
    for (const [index, piece] of [end, middle, head].entries()) {
      await waitForCondition(() => logEntryMessages().length === index + 1);
      const copy = [...document.querySelectorAll('.logs-entry__copy')].at(-1);
      expect(copy.getAttribute('aria-label')).toBe(t('logs.copyFragment'));
      copy.click();
      await waitForCondition(
        () => copy.getAttribute('aria-label') === t('logs.fragmentCopied'),
      );
      expect(writeText).toHaveBeenLastCalledWith(piece.raw);
      buttonByText(t('logs.loadOlder')).click();
    }
    await waitForCondition(() => logEntryMessages().length === 4);
    const complete = [...document.querySelectorAll('.logs-entry__copy')].at(-1);
    expect(complete.getAttribute('aria-label')).toBe(t('logs.copyEntry'));
    expect(document.querySelectorAll('.logs-entry__fragment')).toHaveLength(3);
  });

  it('loads older entries past the oldest row and retries a failed load', async () => {
    listLogsMock.mockResolvedValue({
      files: ['2026-05-11'],
      default_file: '2026-05-11',
    });
    const newest = entry({ message: 'Newest page' });
    readLogFileMock.mockResolvedValue({
      file: '2026-05-11',
      entries: [newest],
      next_before: newest.offset,
      cursor: 'cursor-older',
    });
    readOlderLogEntriesMock
      .mockRejectedValueOnce(new Error('server unavailable'))
      .mockResolvedValue({
        file: '2026-05-11',
        entries: [{ ...entry({ message: 'Older page' }), offset: 1 }],
        next_before: null,
      });

    mountedComponent = mount(LogsView, { target: document.body });
    flushSync();
    await waitForCondition(() => streamConnections.length === 1);

    // Newest first: the control follows the oldest row.
    const scroll = document.querySelector('.logs-view__scroll');
    const listControl = buttonByText(t('logs.loadOlder'));
    expect(scroll.lastElementChild.contains(listControl)).toBe(true);
    expect(scroll.querySelector('[role="list"]').contains(listControl)).toBe(
      false,
    );

    // Without a match among the loaded entries, the empty state offers it.
    setSearch('older');
    const emptyControl = buttonByText(t('logs.loadOlder'));
    expect(emptyControl.closest('.empty-state')).toBeTruthy();

    emptyControl.click();
    await waitForCondition(() => buttonByText(t('common.retry')) !== null);
    expect(readOlderLogEntriesMock).toHaveBeenCalledWith(
      '2026-05-11',
      newest.offset,
      { cursor: 'cursor-older' },
    );
    expect(document.body.textContent).toContain(t('logs.olderError'));

    buttonByText(t('common.retry')).click();
    await waitForCondition(() => logEntryMessages().includes('Older page'));
    setSearch('');
    expect(logEntryMessages()).toEqual(['Newest page', 'Older page']);
    // The file start is shown: nothing older to load, no error left.
    expect(buttonByText(t('logs.loadOlder'))).toBeNull();
    expect(buttonByText(t('common.retry'))).toBeNull();

    streamConnections[0].emitEvent({
      file: '2026-05-11',
      type: 'reset',
      next_before: newest.offset,
      cursor: 'cursor-replaced',
      entries: [newest],
    });
    flushSync();
    buttonByText(t('logs.loadOlder')).click();
    await waitForCondition(() => logEntryMessages().includes('Older page'));
    expect(readOlderLogEntriesMock).toHaveBeenLastCalledWith(
      '2026-05-11',
      newest.offset,
      { cursor: 'cursor-replaced' },
    );

    // One page may hold more matches than the list currently renders.
    const count = LOGS_RENDER_STEP + 1;
    streamConnections[0].emitEvent({
      file: '2026-05-11',
      type: 'reset',
      next_before: null,
      entries: Array.from({ length: count }, (_, index) => ({
        ...entry({ message: `loaded ${index}` }),
        offset: index + 1,
      })),
    });
    flushSync();
    const summary = () =>
      document.querySelector('.logs-view__summary').textContent;
    expect(summary()).toContain(
      t('logs.resultsCount', { shown: LOGS_RENDER_STEP, count }),
    );
    setSearch('loaded');
    expect(summary()).toContain(
      t('logs.matchesCount', { shown: LOGS_RENDER_STEP, count }),
    );
    buttonByText(t('logs.loadOlder')).click();
    flushSync();
    expect(logEntryMessages()).toHaveLength(count);
    expect(summary()).toContain(
      t('logs.matchesCount', { shown: count, count }),
    );

    // A search with no hits still explains when older rows cannot be loaded.
    setSearch('never matches');
    streamConnections[0].emitEvent({
      file: '2026-05-11',
      type: 'reset',
      next_before: 1,
      entries: Array.from({ length: LOGS_WINDOW_MAX_ENTRIES }, (_, i) => ({
        offset: i + 1,
      })),
    });
    flushSync();
    expect(
      document.querySelector('.empty-state .logs-view__older-note'),
    ).toBeTruthy();
  });

  it('reconnects with backoff after the live stream closes, also across a failed attempt', async () => {
    vi.useFakeTimers();
    // Pin reconnect jitter to its midpoint so the attempts fire at exactly the
    // base delays this test advances by.
    vi.spyOn(Math, 'random').mockReturnValue(0.5);
    const catalog = { files: ['2026-05-11'], default_file: '2026-05-11' };
    listLogsMock
      .mockResolvedValueOnce(catalog)
      .mockRejectedValueOnce(new Error('server unavailable'))
      .mockResolvedValue(catalog);
    readLogFileMock
      .mockResolvedValueOnce({
        file: '2026-05-11',
        entries: [entry({ message: 'Before restart' })],
        cursor: 'cursor-before-restart',
      })
      .mockRejectedValueOnce(new Error('log unavailable'))
      .mockResolvedValue({
        file: '2026-05-11',
        entries: [entry({ message: 'After restart' })],
        cursor: 'cursor-after-restart',
      });

    mountedComponent = mount(LogsView, { target: document.body });
    flushSync();
    await waitForCondition(() => streamConnections.length === 1, 40, true);

    const reconnecting = t('logs.stream.reconnecting');
    streamConnections[0].emitClose();
    flushSync();
    expect(document.body.textContent).toContain(reconnecting);

    await vi.advanceTimersByTimeAsync(1000);
    flushSync();
    expect(listLogsMock).toHaveBeenCalledTimes(2);
    expect(document.body.textContent).toContain(reconnecting);

    // Retry now reaches the catalog, but the selected file still cannot be read.
    buttonByText(t('common.retry')).click();
    await vi.advanceTimersByTimeAsync(0);
    expect(document.body.textContent).toContain(reconnecting);
    expect(document.body.textContent).toContain(t('logs.readError'));
    await vi.advanceTimersByTimeAsync(4_000);
    await waitForCondition(() => streamConnections.length === 2, 40, true);
    expect(listLogsMock).toHaveBeenCalledTimes(4);
    expect(readLogFileMock).toHaveBeenCalledTimes(3);
    expect(document.body.textContent).toContain('After restart');
    expect(subscribeLogEventsMock).toHaveBeenLastCalledWith(
      '2026-05-11',
      expect.any(Object),
      { cursor: 'cursor-after-restart' },
    );

    // A refused credential stays refused: the access gate takes over, the
    // stream does not reconnect.
    streamConnections[1].emitClose({ code: 4401 });
    flushSync();
    await vi.advanceTimersByTimeAsync(60_000);
    expect(streamConnections).toHaveLength(2);
    expect(listLogsMock).toHaveBeenCalledTimes(4);
    expect(document.body.textContent).not.toContain(reconnecting);
  });

  it('reconnects a silent socket and keeps it alive while heartbeats arrive', async () => {
    vi.useFakeTimers();
    vi.spyOn(Math, 'random').mockReturnValue(0.5);
    const file = '2026-05-11';
    listLogsMock.mockResolvedValue({ files: [file], default_file: file });
    readLogFileMock.mockResolvedValue({ file, entries: [], cursor: 'cursor' });
    mountedComponent = mount(LogsView, { target: document.body });
    flushSync();
    await waitForCondition(() => streamConnections.length === 1, 40, true);

    const stream = streamConnections[0];
    stream.emitOpen();
    await vi.advanceTimersByTimeAsync(25_000);
    stream.emitEvent({ type: 'heartbeat' });
    await vi.advanceTimersByTimeAsync(59_999);
    expect(stream.close).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    expect(stream.close).toHaveBeenCalledOnce();
    await vi.advanceTimersByTimeAsync(1_000);
    expect(streamConnections).toHaveLength(2);
  });

  it('retires pending or failed recovery when another file is selected', async () => {
    vi.useFakeTimers();
    vi.spyOn(Math, 'random').mockReturnValue(0.5);
    const [first, second] = ['2026-05-11', '2026-05-10'];
    const catalog = { files: [first, second], default_file: first };
    const recovery = Promise.withResolvers();
    listLogsMock
      .mockResolvedValueOnce(catalog)
      .mockReturnValueOnce(recovery.promise);
    readLogFileMock.mockImplementation(async (file) => ({
      file,
      entries: [entry({ message: file })],
      cursor: `cursor-${file}`,
    }));
    const navigation = createStandaloneNavigation();
    mountedComponent = mount(LogsView, {
      target: document.body,
      props: { navigation },
    });
    flushSync();
    await waitForCondition(() => streamConnections.length === 1, 40, true);
    streamConnections[0].emitClose();
    await vi.advanceTimersByTimeAsync(1_000);
    expect(listLogsMock).toHaveBeenCalledTimes(2);

    navigation.navigate([second]);
    flushSync();
    await waitForCondition(() => streamConnections.length === 2, 40, true);
    recovery.resolve(catalog);
    await vi.advanceTimersByTimeAsync(0);
    expect(streamConnections[1].close).not.toHaveBeenCalled();
    expect(readLogFileMock.mock.calls).toEqual([[first], [second]]);
    expect(navigation.place).toEqual([second]);

    // A previous reconnect error must not offer a second Retry for a
    // different selection, even if the new file cannot be read either.
    listLogsMock.mockRejectedValueOnce(new Error('catalog unavailable'));
    streamConnections[1].emitOpen();
    streamConnections[1].emitClose();
    await vi.advanceTimersByTimeAsync(1_000);
    expect(document.body.textContent).toContain('catalog unavailable');
    readLogFileMock.mockRejectedValueOnce(new Error('file unavailable'));
    navigation.navigate([first]);
    await vi.advanceTimersByTimeAsync(0);
    expect(document.body.textContent).toContain('file unavailable');
    expect(document.body.textContent).not.toContain('catalog unavailable');
    listLogsMock.mockResolvedValueOnce(catalog);
    buttonByText(t('common.retry')).click();
    flushSync();
    expect(buttonByText(t('common.retry'))).toBeNull();
    await vi.advanceTimersByTimeAsync(0);
    expect(logEntryMessages()).toEqual([first]);
  });
});

function stubMatchMedia(initialMatches) {
  const listeners = new Set();
  const query = {
    matches: initialMatches,
    media: '(max-width: 640px)',
    addEventListener: vi.fn((type, listener) => listeners.add(listener)),
    removeEventListener: vi.fn((type, listener) => listeners.delete(listener)),
    change(matches) {
      query.matches = matches;
      for (const listener of listeners) {
        listener({ matches });
      }
    },
  };
  vi.stubGlobal(
    'matchMedia',
    vi.fn(() => query),
  );
  return query;
}

function createStreamConnection(file, handlers) {
  return {
    file,
    handlers,
    close: vi.fn(() => {
      handlers.onClose?.();
    }),
    emitOpen() {
      handlers.onOpen?.();
    },
    emitEvent(event) {
      handlers.onEvent?.(event);
    },
    emitError(error) {
      handlers.onError?.(error);
    },
    emitClose(event = {}) {
      handlers.onClose?.(event);
    },
  };
}

// Entries get increasing byte offsets in the order they are created.
let nextEntryOffset = 0;

function entry(overrides = {}) {
  nextEntryOffset += 100;
  return {
    offset: nextEntryOffset,
    timestamp: '2026-05-11 09:00:00',
    level: 'info',
    logger_name: 'vbot.server.app',
    message: 'Ready',
    continuation: '',
    raw: '2026-05-11 09:00:00 [INFO] vbot.server.app - Ready',
    ...overrides,
  };
}

function inputByLabel(label) {
  const element = document.body.querySelector(`[aria-label="${label}"]`);
  expect(element).toBeTruthy();
  return element;
}

function setSearch(value) {
  const search = inputByLabel('Search');
  search.value = value;
  search.dispatchEvent(new Event('input', { bubbles: true }));
  flushSync();
}

function buttonByText(text) {
  return (
    [...document.body.querySelectorAll('button')].find(
      (button) => button.textContent.trim() === text,
    ) ?? null
  );
}

function logEntryMessages() {
  return Array.from(document.querySelectorAll('.logs-entry__summary')).map(
    (element) => element.textContent.trim(),
  );
}

function openSimpleDropdown(id) {
  const trigger = getSimpleTrigger(id);
  trigger.dispatchEvent(new MouseEvent('click', { bubbles: true }));
  flushSync();
}

function selectSimpleOption(id, label) {
  const option = Array.from(
    getSimpleList(id)?.querySelectorAll('.dropdown-option') ?? [],
  ).find((item) => item.textContent.trim() === label);
  expect(option).toBeTruthy();
  option.dispatchEvent(new MouseEvent('click', { bubbles: true }));
  flushSync();
}

function simpleOptionLabels(id) {
  return Array.from(
    getSimpleList(id)?.querySelectorAll('.dropdown-option') ?? [],
  ).map((option) => option.textContent.trim());
}

function simpleTriggerLabel(id) {
  return (
    getSimpleTrigger(id)
      .querySelector('.dropdown-primitive__trigger-label')
      ?.textContent?.trim() ?? ''
  );
}

function getSimpleTrigger(id) {
  const trigger = document.body.querySelector(`button#${id}`);
  expect(trigger).toBeTruthy();
  return trigger;
}

function getSimpleList() {
  // The list is portaled to <body>; only the open dropdown renders one.
  return document.body.querySelector('.dropdown-primitive__list');
}

async function waitForCondition(check, attempts = 20, withTimers = false) {
  for (let index = 0; index < attempts; index += 1) {
    await Promise.resolve();
    if (withTimers) {
      await vi.advanceTimersByTimeAsync(0);
    } else {
      await new Promise((resolve) => setTimeout(resolve, 0));
    }
    flushSync();

    if (check()) {
      return;
    }
  }

  throw new Error('Timed out waiting for condition.');
}
