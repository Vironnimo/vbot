// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mount, unmount, flushSync } from 'svelte';
import { init, t } from '../../../lib/i18n.js';
import { inspectDebugBody } from '../../../lib/debugView.js';

vi.mock(
  'svelte',
  async () => import('../../../../node_modules/svelte/src/index-client.js'),
);
const { default: DebugBody } = await import('../DebugBody.svelte');

let component;
beforeEach(() => {
  init('en');
  document.body.innerHTML = '';
});
afterEach(async () => {
  if (component) await unmount(component);
  component = null;
  vi.restoreAllMocks();
});
function render(body) {
  component = mount(DebugBody, {
    target: document.body,
    props: { inspection: inspectDebugBody(body) },
  });
  flushSync();
}
function tab(id) {
  document.querySelector(`[id$="-tab-${id}"]`).click();
  flushSync();
}
function find(value) {
  const input = document.querySelector('input[type="search"]');
  input.value = value;
  input.dispatchEvent(new Event('input', { bubbles: true }));
  flushSync();
  return input;
}

describe('DebugBody', () => {
  it('decodes strings for reading, lazily expands nested fields and keeps raw bytes of text', () => {
    const raw =
      ' {"instructions":"First line\\nSecond line","messages":[{"role":"user","content":"<script>alert(1)</script>"}],"number":9007199254740993}  ';
    render(raw);
    expect(document.querySelector('.json-string').textContent).toBe(
      'First line\nSecond line',
    );
    expect(document.querySelector('.json-children')).toBeNull();
    const node = document.querySelector('details');
    node.open = true;
    node.dispatchEvent(new Event('toggle'));
    flushSync();
    expect(document.querySelector('.json-children')).not.toBeNull();
    expect(document.querySelector('script')).toBeNull();
    expect(
      document.querySelector('.json-leaf:last-child pre').textContent,
    ).toBe('9007199254740993');
    tab('formatted');
    find('9007199254740993');
    expect(document.querySelector('mark').textContent).toBe('9007199254740993');
    tab('raw');
    expect(document.querySelector('.body-content pre').textContent).toBe(raw);
  });

  it('reads token values such as Model ids as code and multi-word strings as prose', () => {
    render(
      '{"model":"gpt-5.6-luna","url":"https://example.test/v1","instructions":"Answer briefly.\\nThen stop.","empty":"","quotes":"\\"\\""}',
    );
    const leaf = (name) =>
      Array.from(document.querySelectorAll('.json-leaf')).find(
        (item) => item.querySelector('.json-key').textContent === name,
      );
    const isCode = (name) =>
      leaf(name).querySelector('pre').classList.contains('json-string--code');
    expect(leaf('model').querySelector('pre').textContent).toBe('gpt-5.6-luna');
    expect(isCode('model')).toBe(true);
    expect(isCode('url')).toBe(true);
    expect(isCode('empty')).toBe(true);
    expect(leaf('empty').querySelector('em').textContent).toBe(
      t('debug.emptyString'),
    );
    expect(leaf('quotes').querySelector('pre').textContent).toBe('""');
    expect(isCode('instructions')).toBe(false);
  });

  it('finds and navigates exact matches without removing any captured content', () => {
    const raw =
      'event: delta\r\ndata: {"text":"needle"}\r\n\r\ndata: needle\n\ndata: [DONE]\n\n';
    render(raw);
    const input = find('needle');
    const pre = document.querySelector('.body-content pre');
    expect(pre.textContent).toBe(raw);
    expect(pre.querySelector('mark').previousSibling.textContent).toBe(
      raw.slice(0, raw.indexOf('needle')),
    );
    input.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
    );
    flushSync();
    expect(pre.querySelector('mark').previousSibling.textContent).toBe(
      raw.slice(0, raw.lastIndexOf('needle')),
    );
    find('not present');
    expect(pre.querySelector('mark')).toBeNull();
    expect(pre.textContent).toBe(raw);
  });

  it('finds decoded values in closed branches and searches Raw literally', () => {
    const raw =
      '{"nested":{"proposal":"Caf\\u00e9 Nord","approved":"Café Nord"}}';
    render(raw);
    const input = find('Café Nord');
    expect(
      document
        .querySelector('[id$="-tab-readable"]')
        .getAttribute('aria-selected'),
    ).toBe('true');
    const found = () =>
      document
        .querySelector('mark')
        .closest('.json-leaf')
        .querySelector('.json-key').textContent;
    expect(found()).toBe('proposal');
    input.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
    );
    flushSync();
    expect(found()).toBe('approved');
    find('proposal');
    const branch = document.querySelector('details');
    branch.open = false;
    branch.dispatchEvent(new Event('toggle'));
    flushSync();
    expect(document.querySelector('mark')).toBeNull();
    input.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
    );
    flushSync();
    expect(document.querySelector('mark').textContent).toBe('proposal');
    find('nonexistent');
    expect(document.querySelector('mark')).toBeNull();
    tab('raw');
    find('Café Nord');
    expect(document.querySelector('mark').previousSibling.textContent).toBe(
      raw.slice(0, raw.indexOf('Café Nord')),
    );
    expect(document.querySelector('.body-content pre').textContent).toBe(raw);
  });

  it('copies the original body from every representation', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    });
    const raw = '{ "a" : "one\\ntwo" }';
    render(raw);
    document.querySelector('[aria-label="Copy raw body"]').click();
    await Promise.resolve();
    expect(writeText).toHaveBeenLastCalledWith(raw);
    tab('formatted');
    document.querySelector('.copy-button').click();
    await Promise.resolve();
    expect(writeText).toHaveBeenLastCalledWith(raw);
  });

  it('preserves non-JSON and WebSocket aggregates and supports wrapping without rewriting them', () => {
    const raw = '{"type":"delta"}\n{"type":"done"}\n';
    render(raw);
    expect(document.querySelector('[role="tablist"]')).toBeNull();
    const pre = document.querySelector('.body-content pre');
    expect(pre.textContent).toBe(raw);
    expect(pre.parentElement.getAttribute('role')).toBe('region');
    document.querySelector('[role="switch"]').click();
    flushSync();
    expect(pre.classList.contains('body-wrapped')).toBe(false);
    expect(pre.textContent).toBe(raw);
  });

  it.each([
    ['[]', () => t('debug.arrayRoot', { count: 0 })],
    ['{}', () => t('debug.objectRoot', { count: 0 })],
    ['{"0":"item"}', () => t('debug.objectRoot', { count: 1 })],
    ['["item"]', () => t('debug.arrayRoot', { count: 1 })],
  ])('names the readable JSON root and full size of %s', (raw, label) => {
    render(raw);
    expect(document.querySelector('.body-content').textContent).toContain(
      label(),
    );
  });

  it('can reach fields beyond the initial rendering batch', () => {
    render(JSON.stringify(Array.from({ length: 55 }, (_, i) => `field-${i}`)));
    expect(document.querySelectorAll('.json-leaf')).toHaveLength(50);
    find('field-54');
    expect(document.querySelector('mark').textContent).toBe('field-54');
    expect(document.querySelectorAll('.json-leaf')).toHaveLength(51);
    find('');
    document.querySelector('.body-content button').click();
    flushSync();
    expect(document.querySelectorAll('.json-leaf')).toHaveLength(55);
    expect(document.querySelector('.body-content').textContent).toContain(
      'field-54',
    );
  });
});
