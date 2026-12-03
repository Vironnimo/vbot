// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';

import { compileSessionReferences } from '../../../lib/sessionReferences.js';
import { init, t } from '../../../lib/i18n.js';
import { reactiveProps } from '../../__tests__/reactiveProps.support.svelte.js';
import { TOOLTIP_SHOW_DELAY_MS } from '../../../lib/tooltip.js';

vi.mock('svelte', async () => {
  return import('../../../../node_modules/svelte/src/index-client.js');
});

const { default: MarkdownContent } = await import('../MarkdownContent.svelte');

describe('MarkdownContent', () => {
  let mountedComponent;
  let writeText;

  beforeEach(() => {
    document.body.innerHTML = '';
    init('en');
    mountedComponent = null;
    writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    });
  });

  afterEach(async () => {
    if (mountedComponent) {
      await unmount(mountedComponent);
      mountedComponent = null;
    }
    document.body.innerHTML = '';
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  function mountMarkdown(props) {
    mountedComponent = mount(MarkdownContent, {
      target: document.body,
      props: { class: 'msg-markdown', ...props },
    });
    flushSync();
  }

  it('links only registered Session references in message prose and keeps them current during streaming', () => {
    const open = vi.fn();
    const numeric = {
      prefix: '#',
      fragment: '#post/',
      label: 'Board',
      first: 0,
      last: 1,
    };
    const named = {
      prefix: '@',
      fragment: '#member/',
      label: 'Participant',
      names: [
        ['Áda $', 'id-á'],
        ['Áda', 'id-a'],
      ],
    };
    const invalid = { ...named, names: [['bad', '\ud800']] };
    const options = reactiveProps({
      references: compileSessionReferences([numeric, named, invalid], open),
    });
    const props = reactiveProps({
      source:
        'See #0 @ÁDA $ @Áda. [earlier](#post/001) [outside #0](https://example.com) `#0` "#1" noise#1 id@Áda #2',
      streaming: true,
      class: 'msg-markdown',
    });
    mountedComponent = mount(MarkdownContent, {
      target: document.body,
      props,
      context: new Map([
        ['sessionMarkdownReferences', () => options.references],
      ]),
    });
    flushSync();
    const links = () => [
      ...document.querySelectorAll('[data-session-reference]'),
    ];
    expect(links().map((link) => link.textContent)).toEqual([
      '#0',
      '@ÁDA $',
      '@Áda',
      'earlier',
    ]);
    links()[1].dispatchEvent(new Event('pointerover', { bubbles: true }));
    expect(open).not.toHaveBeenCalled();
    links()[1].click();
    expect(open).toHaveBeenCalledExactlyOnceWith('#member/id-%C3%A1');
    links()[3].click();
    expect(open).toHaveBeenLastCalledWith('#post/1');
    props.source += ' then #2';
    options.references = compileSessionReferences(
      [{ ...numeric, first: 2, last: 2 }],
      open,
    );
    flushSync();
    expect(links().map((link) => link.textContent)).toEqual(['#2', '#2']);
    links()[1].click();
    expect(open).toHaveBeenLastCalledWith('#post/2');
  });

  it.each([
    [
      'its declared language',
      '```python\ndef answer():\n    return 42\n```',
      'python',
      'def answer():\n    return 42\n',
    ],
    [
      'the plain-text label without a language',
      '```\nplain\n```',
      t('chat.codeLanguagePlain'),
      'plain\n',
    ],
  ])(
    'labels a fenced code block with %s and copies only the code',
    async (_case, source, language, code) => {
      mountMarkdown({ source });

      expect(document.querySelector('.msg-code__language').textContent).toBe(
        language,
      );
      const copyButton = document.querySelector('.msg-code__copy');
      expect(copyButton.getAttribute('aria-label')).toBe(t('chat.copyCode'));
      copyButton.click();
      await flushAsync();
      expect(writeText).toHaveBeenCalledWith(code);
    },
  );

  it('preserves streaming paragraphs, code controls and focused file links while reconciling Markdown changes', async () => {
    const prefix =
      'Stable paragraph.\n\n```js\nconst answer = 42;\n```\n\n[site.html](/api/files/site "original.html")\n\n';
    const props = reactiveProps({
      source: prefix + 'Growing',
      streaming: true,
      class: 'msg-markdown',
      caret: true,
    });
    const decorated = [];
    const references = { decorate: (root) => decorated.push(root.textContent) };
    mountedComponent = mount(MarkdownContent, {
      target: document.body,
      props,
      context: new Map([['sessionMarkdownReferences', () => references]]),
    });
    flushSync();
    const paragraph = document.querySelector('p');
    const copy = document.querySelector('.msg-code__copy');
    const link = document.querySelector('[data-delivered-file]');
    const external = document.querySelector('[data-file-external]');
    const tail =
      document.querySelector('.msg-markdown').lastElementChild
        .previousElementSibling;
    const text = tail.firstChild;
    link.focus();
    decorated.length = 0;
    props.source += ' answer';
    flushSync();
    expect(document.querySelector('p')).toBe(paragraph);
    expect(document.querySelector('.msg-code__copy')).toBe(copy);
    expect(document.querySelector('[data-file-external]')).toBe(external);
    expect(document.activeElement).toBe(link);
    expect(decorated.join('')).toContain('Growing answer');
    expect(decorated.join('')).not.toContain('Stable paragraph');
    expect(decorated.join('')).not.toContain('const answer = 42');
    expect(tail.firstChild).toBe(text);
    expect(text.data).toBe('Growing answer');
    copy.click();
    await flushAsync();
    expect(writeText).toHaveBeenCalledWith('const answer = 42;\n');

    props.source = props.source.replace('original.html', 'renamed.html');
    flushSync();
    expect(document.querySelector('[data-delivered-file]')).toBe(link);
    expect(link.dataset.filePath).toBe('renamed.html');
    props.source = props.source.replace(' "renamed.html"', '');
    flushSync();
    expect(link.dataset.filePath).toBe('');
    expect(link.hasAttribute('title')).toBe(false);

    // A reconnect can replace just the text that confirmed the preceding
    // list was over. The replacement's second item belongs to that list.
    props.source = '- alpha\n\ntext';
    flushSync();
    props.source = '- alpha\n\n- beta';
    flushSync();
    expect(document.querySelectorAll('.msg-markdown ul')).toHaveLength(1);
    expect(
      [...document.querySelectorAll('.msg-markdown li')].map((item) =>
        item.textContent.trim(),
      ),
    ).toEqual(['alpha', 'beta']);

    // A later reference can revise earlier Markdown. Reconcile that structure,
    // and clean removed controls without weakening the renderer's escaping.
    props.source =
      '[reference][ref]\n\n[ref]: https://example.com\n\n<script>alert(1)</script>';
    props.streaming = false;
    props.caret = false;
    flushSync();
    await flushAsync();
    expect(document.querySelector('a').getAttribute('href')).toBe(
      'https://example.com',
    );
    expect(document.querySelector('script')).toBeNull();
    expect(document.querySelector('.msg-markdown').textContent).toContain(
      '<script>alert(1)</script>',
    );
    expect(document.querySelector('[data-file-external]')).toBeNull();
    expect(document.querySelector('.msg-code__copy')).toBeNull();
    expect(document.querySelector('.streaming-caret')).toBeNull();
  });

  it('withholds code copy while a streaming fence is incomplete', () => {
    mountMarkdown({ source: '```js\nconst partial = true;', streaming: true });

    expect(document.querySelector('.msg-code__language').textContent).toBe(
      'js',
    );
    expect(document.querySelector('.msg-code__copy')).toBeNull();
  });

  it('keeps delivered HTML as a link with one external hint and no menu button', async () => {
    mountMarkdown({
      source:
        '[site.HTML](/api/files/signed-token) [report.pdf](/api/files/pdf-token) [remote.html](https://example.com/site.html)',
    });
    expect(document.querySelectorAll('[data-file-external]')).toHaveLength(1);
    expect(document.querySelector('button')).toBeNull();
    const external = document.querySelector('[data-file-external]');
    expect(external.getAttribute('href')).toBe('/api/files/signed-token');
    expect(external.target).toBe('_blank');
    expect(external.rel).toContain('noopener');
    expect(external.getAttribute('aria-label')).toContain('site.HTML');
    const menu = document.querySelector(
      'a[data-preview-file]:not([data-file-external])',
    );
    expect(menu.dataset.previewFile).toBe('/api/files/signed-token');
    expect(menu.dataset.fileName).toBe('site.HTML');
    expect(menu.getAttribute('aria-haspopup')).toBe('menu');
    await unmount(mountedComponent);
    mountedComponent = null;
    expect(document.querySelector('[data-file-external]')).toBeNull();
  });

  it.each([
    [
      '/api/files/report-token',
      String.raw`C:\Users\Viro\Überblick &quot; [final] (1).md`,
    ],
    [
      `${window.location.origin}/api/files/report-token?download=true`,
      '/home/user/Reports/quote " & < >.pdf',
    ],
  ])(
    'shows the original path on hover and focus for %s',
    async (href, path) => {
      vi.useFakeTimers();
      const title = path
        .replaceAll('\\', '\\\\')
        .replaceAll('&', '&amp;')
        .replaceAll('"', '&quot;')
        .replaceAll('<', '&lt;')
        .replaceAll('>', '&gt;');
      mountMarkdown({ source: `[report](${href} "${title}")` });
      const link = document.querySelector('a');
      expect(link.getAttribute('href')).toBe(href);
      expect(link.dataset.filePath).toBe(path);
      expect(link.hasAttribute('title')).toBe(false);
      expect(link.getAttribute('aria-haspopup')).toBe('menu');
      expect(link.dataset.previewFile).toBeUndefined();
      expect(document.querySelector('[data-file-external]')).toBeNull();
      link.dispatchEvent(new Event('pointerenter'));
      vi.advanceTimersByTime(TOOLTIP_SHOW_DELAY_MS);
      const hint = document.querySelector('[role="tooltip"]');
      expect(hint.querySelector('.app-tooltip__text').textContent).toBe(path);
      // It also says how to reach the file actions menu.
      expect(hint.querySelector('dd').textContent).toBe(
        t('chat.fileLink.actionsHint'),
      );
      link.dispatchEvent(new Event('pointerleave'));
      link.focus();
      vi.advanceTimersByTime(TOOLTIP_SHOW_DELAY_MS);
      expect(link.getAttribute('aria-describedby')).toBe('app-tooltip');
      await unmount(mountedComponent);
      mountedComponent = null;
      expect(
        document.querySelector('#app-tooltip[data-floating-open="true"]'),
      ).toBeNull();
    },
  );

  function hoverHint(link) {
    link.dispatchEvent(new Event('pointerenter'));
    vi.advanceTimersByTime(TOOLTIP_SHOW_DELAY_MS);
    return document.querySelector('#app-tooltip[data-floating-open="true"]');
  }

  it.each([
    [
      'its address',
      '[docs](https://example.com/guide)',
      'https://example.com/guide',
      '',
    ],
    [
      'the address a link text disguises',
      '[https://bank.example](https://evil.example/login)',
      'https://evil.example/login',
      '',
    ],
    [
      'the address and title of a foreign file-shaped link',
      '[foreign](https://example.com/api/files/token "Web title")',
      'https://example.com/api/files/token',
      'Web title',
    ],
    [
      'the resolved address of a relative link',
      '[relative](/docs/guide)',
      `${window.location.origin}/docs/guide`,
      '',
    ],
  ])('shows %s on hover', (_case, source, address, title) => {
    vi.useFakeTimers();
    mountMarkdown({ source });
    const link = document.querySelector('a');
    expect(link.hasAttribute('title')).toBe(false);
    expect(link.dataset.deliveredFile).toBeUndefined();
    const hint = hoverHint(link);
    expect(hint.querySelector('.app-tooltip__text').textContent).toBe(address);
    expect(hint.dataset.selectable).toBe('true');
    expect(hint.querySelector('.app-tooltip__title')?.textContent ?? '').toBe(
      title,
    );
  });

  it.each([
    ['a bare URL that already spells its address', 'https://example.com/a'],
    ['a link within the page, whose host owns its hint', '[post](#post/4)'],
  ])('shows no hint for %s', (_case, source) => {
    vi.useFakeTimers();
    mountMarkdown({ source });
    expect(hoverHint(document.querySelector('a'))).toBeNull();
  });
});

async function flushAsync() {
  for (let index = 0; index < 5; index += 1) {
    await Promise.resolve();
    flushSync();
  }
}
