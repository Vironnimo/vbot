// @vitest-environment jsdom
import { setImmediate } from 'node:timers/promises';
import { afterEach, expect, it, vi } from 'vitest';
import { mount, unmount, flushSync } from 'svelte';
import { fromStore, writable } from 'svelte/store';
import TextPreview from '../TextPreview.svelte';
import { init, t } from '../../../lib/i18n.js';

vi.mock(
  'svelte',
  async () => import('../../../../node_modules/svelte/src/index-client.js'),
);
vi.mock(
  'svelte/store',
  async () =>
    import('../../../../node_modules/svelte/src/store/index-client.js'),
);

let component;
afterEach(async () => {
  if (component) await unmount(component);
  component = null;
  document.body.innerHTML = '';
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

async function settle() {
  flushSync();
  await setImmediate();
  flushSync();
}

function show(
  fetch,
  location = { url: '/api/files/test.signature#L2', line: 2 },
) {
  init('en');
  vi.stubGlobal('fetch', fetch);
  const file = fromStore(writable({ filename: 'example.js', ...location }));
  const onDownload = vi.fn();
  component = mount(TextPreview, {
    target: document.body,
    props: {
      get file() {
        return file.current;
      },
      onDownload,
    },
  });
  return { file, onDownload };
}

const button = (key) =>
  document.querySelector('button[aria-label="' + t(key) + '"]');

it('marks a one-based line as literal text and keeps download after a stale jump or failure', async () => {
  vi.spyOn(HTMLElement.prototype, 'offsetTop', 'get').mockImplementation(
    function () {
      return this.hasAttribute('aria-current') ? 480 : 0;
    },
  );
  const fetch = vi
    .fn()
    .mockResolvedValueOnce(new Response('one\r\n<img src="x">\r\nthree'))
    .mockResolvedValueOnce(new Response('one'))
    .mockResolvedValueOnce(new Response(null, { status: 404 }));
  const { file, onDownload } = show(fetch);
  await settle();
  expect(fetch).toHaveBeenCalledWith(
    '/api/files/test.signature?download=true',
    expect.objectContaining({
      headers: { Range: expect.stringMatching(/^bytes=0-\d+$/) },
    }),
  );
  expect(document.querySelector('[aria-current]').textContent).toBe(
    '<img src="x">',
  );
  expect(document.querySelector('[role=region]').scrollTop).toBe(480);
  expect(document.querySelector('img')).toBeNull();
  button('preview.reload').click();
  await settle();
  expect(document.querySelector('[aria-current]')).toBeNull();
  expect(document.querySelector('[role=status]').textContent).toContain('2');
  button('preview.reload').click();
  await settle();
  expect(document.querySelector('[role=alert]')).not.toBeNull();
  button('preview.download').click();
  expect(onDownload).toHaveBeenCalledWith(file.current);
});

it('finds a formatted Markdown heading beyond the first page and follows it on reload', async () => {
  const heading = 'what-happens-on-track';
  const title = '## What **happens** on [track](docs/road.md)?';
  const fetch = vi
    .fn()
    .mockResolvedValueOnce(
      new Response(
        '~~~\r\n# What happens on track\r\n~~~\r\n' +
          '\r\n'.repeat(2000) +
          title,
      ),
    )
    .mockResolvedValueOnce(new Response('What happens on track\n==='))
    .mockResolvedValueOnce(new Response('# Something else'));
  show(fetch, {
    filename: 'Racing-Ideas.md',
    url: '/api/files/test.signature#' + heading,
    heading,
  });
  await settle();
  const current = () => document.querySelector('[aria-current]');
  expect(current().dataset.line).toBe('2004');
  expect(current().textContent).toBe(title);
  expect(document.querySelectorAll('[data-line]')).toHaveLength(2000);
  expect(document.querySelector('[role=region] a')).toBeNull();
  button('preview.reload').click();
  await settle();
  expect(current().dataset.line).toBe('1');
  button('preview.reload').click();
  await settle();
  expect(current()).toBeNull();
  expect(document.querySelector('[role=status]').textContent).toContain(
    heading,
  );
  expect(document.querySelector('[role=region]').textContent).toContain(
    '# Something else',
  );
});

it('numbers Unicode duplicate headings without reusing an explicit suffix', async () => {
  const fetch = vi
    .fn()
    .mockResolvedValueOnce(
      new Response('## Überblick\n# Überblick-1\n## ÜBERBLICK'),
    );
  show(fetch, {
    filename: 'Plan.md',
    url: '/api/files/test.signature#%C3%BCberblick-2',
    heading: 'überblick-2',
  });
  await settle();
  expect(fetch.mock.calls[0][0]).toBe(
    '/api/files/test.signature?download=true',
  );
  expect(document.querySelector('[aria-current]').dataset.line).toBe('3');
});

it('aborts superseded reads and clips an oversized response even when Range is ignored', async () => {
  const first = Promise.withResolvers();
  const fetch = vi
    .fn()
    .mockReturnValueOnce(first.promise)
    .mockImplementationOnce((_url, { headers }) => {
      const length = Number(headers.Range.split('-')[1]);
      return new Response('a'.repeat(length - 1) + 'äSECRET');
    });
  const { file } = show(fetch);
  await settle();
  file.current = {
    url: '/api/files/copy.signature',
    filename: 'result.txt',
    attachment: true,
  };
  await settle();
  expect(fetch.mock.calls[0][1].signal.aborted).toBe(true);
  first.resolve(new Response('OLD'));
  await settle();
  expect(document.querySelector('[role=status]').textContent).toContain(
    t('preview.textPartial'),
  );
  expect(/^a+$/.test(document.querySelector('[role=region]').textContent)).toBe(
    true,
  );
  expect(button('preview.reload')).toBeNull();
});

it('distinguishes an empty file from binary data under a text filename', async () => {
  const fetch = vi
    .fn()
    .mockResolvedValueOnce(
      new Response(null, {
        status: 416,
        headers: { 'Content-Range': 'bytes */0' },
      }),
    )
    .mockResolvedValueOnce(new Response('one\0two'));
  show(fetch, { url: '/api/files/test.signature' });
  await settle();
  expect(document.querySelector('[role=status]').textContent).toContain(
    t('preview.textEmpty'),
  );
  button('preview.reload').click();
  await settle();
  expect(document.querySelector('[role=alert]').textContent).toContain(
    t('preview.textUnavailable'),
  );
});
