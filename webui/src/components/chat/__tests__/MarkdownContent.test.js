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
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  function mountMarkdown(props, context) {
    mountedComponent = mount(MarkdownContent, {
      target: document.body,
      props: { class: 'msg-markdown', ...props },
      context,
    });
    flushSync();
  }

  it('loads one external image on request separately from its enclosing link, including in Reasoning', () => {
    mountMarkdown({
      source:
        '[![Diagram](https://img.example.org/%zz.png)](https://docs.example.org/100%) ' +
        '![](https://other.example.org/%FF.png) ![local](/api/files/raw.signature) ' +
        '[unknown](/api/files/raw.signature) ![not a file](/api/auth/status) ' +
        `[encoded](/%61pi/files/bad%) ![encoded](${window.location.origin}/%61pi/status/%FF) ` +
        '[login](https://user@example.com/) ![bad](https://user:pass@example.com/)',
      reasoning: true,
    });
    const buttons = document.querySelectorAll('button[data-external-image]');
    expect([...buttons].map((button) => button.dataset.externalImage)).toEqual([
      'https://img.example.org/%25zz.png',
      'https://other.example.org/%FF.png',
    ]);
    const load = buttons[0];
    load.focus();
    load.dispatchEvent(new Event('pointerenter'));
    expect(load.textContent).toContain('img.example.org');
    expect(load.closest('a')).toBeNull();
    expect(document.querySelectorAll('a')).toHaveLength(1);
    expect(document.querySelector('a').href).toBe(
      'https://docs.example.org/100%25',
    );
    expect(document.querySelector('img')).toBeNull();
    load.click();
    expect(document.querySelectorAll('img')).toHaveLength(1);
    const image = document.querySelector('img');
    expect(image.src).toBe('https://img.example.org/%25zz.png');
    expect(image.referrerPolicy).toBe('no-referrer');
    image.dispatchEvent(new Event('error'));
    expect(document.querySelector('img')).toBeNull();
    expect(load.textContent).toContain('img.example.org');
    load.click();
    expect(document.querySelector('img').src).toBe(image.src);
  });

  it('never applies an image load decision to a different streaming target', () => {
    const props = reactiveProps({
      source: '![one](https://img.example.org/a)',
      class: 'msg-markdown',
      streaming: true,
    });
    mountedComponent = mount(MarkdownContent, { target: document.body, props });
    flushSync();
    document.querySelector('[data-external-image]').click();
    const image = document.querySelector('img');
    expect(image.src).toBe('https://img.example.org/a');
    props.source += ' and more text';
    flushSync();
    expect(document.querySelector('img')).toBe(image);
    props.source = '![one](https://img.example.org/b)';
    props.streaming = false;
    flushSync();
    expect(document.querySelector('img')).toBeNull();
    document.querySelector('[data-external-image]').click();
    expect(document.querySelector('img').src).toBe('https://img.example.org/b');
  });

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
      'Stable paragraph.\n\n```js\nconst answer = 42;\n```\n\n[site.html](/api/files/site.sig "original.html")\n\n';
    const props = reactiveProps({
      source: prefix + 'Growing',
      fileLinks: [
        {
          url: '/api/files/site.sig',
          filename: 'site.html',
          kind: 'html',
          path: 'real.html',
        },
      ],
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
    const menu = document.querySelector('.file-menu');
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
    expect(document.querySelector('.file-menu')).toBe(menu);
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
    expect(document.querySelector('.file-menu')).toBe(menu);
    expect(document.activeElement).toBe(link);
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
    expect(document.querySelector('.file-menu')).toBeNull();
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

  it('only decorates matching files and trusts their metadata over link text or titles', async () => {
    mountMarkdown({
      source:
        '[Website](/api/files/site.sig)\n\n[report.html](/api/files/pdf.sig "wrong.md")\n\n[forged.html](/api/files/forged.sig) [remote.html](https://example.com/site.html) [another name](/api/files/site.sig)',
      fileLinks: [
        {
          url: '/api/files/site.sig',
          filename: 'site.html',
          kind: 'html',
          remote: true,
        },
        {
          url: '/api/files/pdf.sig',
          filename: 'actual.pdf',
          kind: 'pdf',
          attachment: true,
        },
        {
          url: '/api/files/site.sig',
          filename: 'site.html',
          kind: 'html',
          remote: true,
          label: 'another name',
        },
      ],
    });
    const cards = document.querySelectorAll('.file-link.card');
    expect(cards).toHaveLength(2);
    expect(cards[0].textContent).toContain('site.html');
    expect(
      [...document.querySelectorAll('a[href="/api/files/site.sig"]')].map(
        (link) => link.textContent,
      ),
    ).toEqual(['Website', 'another name']);
    expect(cards[0].textContent).toContain(t('chat.fileLink.remote'));
    expect(cards[1].textContent).toContain(
      'actual.pdf · ' + t('chat.fileLink.attachment'),
    );
    expect(document.querySelector('a[href*="forged"]')).toBeNull();
    expect(document.querySelector('a[href^="https:"]')).not.toBeNull();
    const toggle = cards[1].querySelector('.file-menu');
    toggle.click();
    flushSync();
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    expect(document.querySelector('[role="menu"]').textContent).not.toContain(
      t('files.copyPath'),
    );
    expect(document.querySelector('[role="menu"]').textContent).not.toContain(
      t('split.showPreview'),
    );
    toggle
      .querySelector('svg')
      .dispatchEvent(new MouseEvent('pointerdown', { bubbles: true }));
    flushSync();
    toggle.click();
    flushSync();
    expect(document.querySelector('[role="menu"]')).toBeNull();
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    toggle.click();
    flushSync();
    expect(document.querySelector('[role="menu"]')).not.toBeNull();
    await unmount(mountedComponent);
    mountedComponent = null;
    expect(document.querySelector('[role="menu"]')).toBeNull();
  });

  it('keeps disabled file labels in prose and reserves cards for standalone missing images', () => {
    vi.useFakeTimers();
    mountMarkdown({
      source:
        'See [Rules](#vbot:file-unavailable) and **[Detail](#vbot:image-unavailable)**.\n[Map](#vbot:image-unavailable)\n[Start](#vbot:image-unavailable)\n[Book](#vbot:file-too-large)',
      placeholders: true,
    });
    expect(document.querySelector('img, a, button, [src]')).toBeNull();
    const disabled = [
      ...document.querySelectorAll('[role=link][aria-disabled=true]'),
    ];
    expect(disabled.map((node) => node.textContent.trim())).toEqual([
      'Rules',
      'Detail',
      'Book',
    ]);
    const cards = [...document.querySelectorAll('[role=img]')];
    expect(cards.map((node) => node.querySelector('bdi').textContent)).toEqual([
      'Map',
      'Start',
    ]);
    expect(cards[0].textContent).toContain(t('chat.image.unavailable'));
    disabled[0].focus();
    vi.advanceTimersByTime(TOOLTIP_SHOW_DELAY_MS);
    expect(document.querySelector('#app-tooltip').textContent).toContain(
      t('chat.fileLink.unavailable'),
    );
    expect(disabled[2].getAttribute('aria-label')).toContain(
      t('chat.fileLink.tooLarge'),
    );
  });

  it('opens only the projected section and keeps its label separate from its location', () => {
    const file = {
      url: '/api/files/ideas.sig#what-happens-on-track',
      heading: 'what-happens-on-track',
      filename: 'Racing-Ideas.md',
      kind: 'text',
      path: '/game/Racing-Ideas.md',
    };
    const onPreviewFile = vi.fn();
    mountMarkdown(
      {
        source:
          'See [Racing-Ideas.md](/api/files/ideas.sig#what-happens-on-track) and [other](/api/files/ideas.sig#unverified).',
        fileLinks: [file],
      },
      new Map([['chatFiles', { onPreviewFile }]]),
    );
    expect(document.querySelectorAll('a')).toHaveLength(1);
    const link = document.querySelector('a');
    expect(link.textContent).toBe(file.filename);
    link.click();
    expect(onPreviewFile).toHaveBeenCalledWith(file, expect.any(Function));
  });

  it('keeps the original path and download available even if a video cannot play', async () => {
    vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {});
    vi.spyOn(HTMLMediaElement.prototype, 'load').mockImplementation(() => {});
    const path = String.raw`C:\Exports\Final film (1).mp4`;
    mountMarkdown({
      source: '[song](/api/files/audio.sig)\n\n![film](/api/files/video.sig)',
      fileLinks: [
        { url: '/api/files/audio.sig', filename: 'song.ogg', kind: 'audio' },
        {
          url: '/api/files/video.sig',
          filename: 'Final film (1).mp4',
          kind: 'video',
          path,
        },
      ],
    });
    expect(document.querySelector('.audio-player')).not.toBeNull();
    expect(document.querySelector('video').getAttribute('src')).toBe(
      '/api/files/video.sig',
    );
    expect(
      document.querySelectorAll('button[aria-label^="Download "]'),
    ).toHaveLength(2);
    expect(document.querySelector('img')).toBeNull();
    document.querySelector('video').dispatchEvent(new Event('error'));
    flushSync();
    expect(document.querySelector('video')).toBeNull();
    expect(document.body.textContent).toContain(path);
    expect(
      document.querySelector(
        `button[aria-label="${t('chat.fileLink.showInExplorer')}"]`,
      ),
    ).toBeNull();
    document
      .querySelector(`button[aria-label="${t('files.copyPath')}"]`)
      .click();
    await flushAsync();
    expect(writeText).toHaveBeenCalledExactlyOnceWith(path);
  });

  it('keeps the path selectable and reports a denied clipboard write', async () => {
    const path = '/exports/film.mp4';
    const onToast = vi.fn();
    writeText.mockRejectedValueOnce(new Error('denied'));
    mountMarkdown(
      {
        source: '[film](/api/files/film.sig)',
        fileLinks: [
          {
            url: '/api/files/film.sig',
            filename: 'film.mp4',
            kind: 'video',
            path,
          },
        ],
      },
      new Map([['chatFiles', { onToast }]]),
    );
    document
      .querySelector(`button[aria-label="${t('files.copyPath')}"]`)
      .click();
    await flushAsync();
    expect(onToast).toHaveBeenCalledExactlyOnceWith({
      title: t('files.pathCopyFailed'),
      variant: 'error',
    });
    expect(document.body.textContent).toContain(path);
  });

  it('reveals only local originals using the Desktop capability and the server path', async () => {
    const path = String.raw`C:\Output\real file.txt`;
    const showInExplorer = vi
      .fn()
      .mockResolvedValueOnce({ opened: true })
      .mockRejectedValueOnce(new Error('show_in_explorer_failed'));
    const onToast = vi.fn();
    vi.stubGlobal('pywebview', { api: { showInExplorer } });
    const files = [
      { path },
      { path, remote: true },
      { path, attachment: true },
      { path: String.raw`\\host\share\test.txt` },
    ].map((item, i) => ({
      ...item,
      filename: 'real file.txt',
      kind: 'text',
      url: `/api/files/doc${i}.sig`,
    }));
    mountMarkdown(
      {
        source: files
          .map(({ url }) => `[other.txt](${url} "C:/misleading.txt")`)
          .join('\n\n'),
        fileLinks: files,
      },
      new Map([
        ['desktopCapabilities', () => ({ showInExplorer: true })],
        ['chatFiles', { onToast }],
      ]),
    );
    const label = t('chat.fileLink.showInExplorer');
    const buttons = document.querySelectorAll(`button[aria-label="${label}"]`);
    expect(buttons).toHaveLength(1);
    buttons[0].click();
    await flushAsync();
    expect(showInExplorer).toHaveBeenCalledExactlyOnceWith(path);
    expect(onToast).not.toHaveBeenCalled();

    document.querySelector('.file-menu').click();
    flushSync();
    Array.from(document.querySelectorAll('[role="menuitem"]'))
      .find((item) => item.textContent.trim() === label)
      .click();
    await flushAsync();
    expect(showInExplorer).toHaveBeenCalledTimes(2);
    expect(onToast).toHaveBeenCalledWith(
      expect.objectContaining({ variant: 'error' }),
    );
  });

  it.each([
    [
      '/api/files/report.sig',
      String.raw`C:\Users\Viro\Überblick &quot; [final] (1).md`,
    ],
    ['/api/files/report2.sig', '/home/user/Reports/quote " & < >.pdf'],
  ])(
    'shows the original path on hover and focus for %s',
    async (href, path) => {
      vi.useFakeTimers();
      mountMarkdown({
        source: `[report](${href} "wrong.html")`,
        fileLinks: [{ url: href, filename: 'actual.pdf', kind: 'pdf', path }],
      });
      const link = document.querySelector('a');
      expect(link.getAttribute('href')).toBe(href);
      expect(link.hasAttribute('title')).toBe(false);
      expect(
        document.querySelector('.file-menu').getAttribute('aria-haspopup'),
      ).toBe('menu');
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
