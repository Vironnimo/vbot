import { readFileSync } from 'node:fs';
import { JSDOM } from 'jsdom';
import { expect, it } from 'vitest';

const asset = (name) =>
  readFileSync(
    new URL(`../../../../resources/widgets/${name}`, import.meta.url),
    'utf8',
  );

it('restores sent controls and render errors when the widget mounts again', async () => {
  const posts = [];
  const list = (name) => `<select name="${name}" multiple>
    <option>a</option><option>b</option><option>a,b</option>
  </select>`;
  const dom = new JSDOM(
    `<script data-libraries="{}">${asset('runtime.js')}</script>
    <script>${asset('bridge.js')}</script>
    <vbot-range name="gap" value="12"></vbot-range>
    ${list('rooms')}${list('rooms')}${list('rooms')}
    ${list('same')}${list('same')}`,
    {
      runScripts: 'dangerously',
      pretendToBeVisual: true,
      beforeParse(window) {
        window.postMessage = (message) => posts.push(message);
      },
    },
  );
  try {
    const { window } = dom;
    const sent = {
      gap: 12,
      widget_error: 'Chart failed',
      rooms: [['a', 'b'], [], ['a,b']],
      same: ['a', 'b'],
    };
    window.dispatchEvent(
      new window.MessageEvent('message', {
        source: window,
        data: {
          type: 'vbot-widget-init',
          nonce: 'n',
          state: sent,
          labels: { unknownError: 'Render diagnostic' },
        },
      }),
    );
    await new Promise((resolve) => window.requestAnimationFrame(resolve));
    await new Promise((resolve) => window.setTimeout(resolve, 20));
    const reports = posts.filter((m) => m.type === 'vbot-widget-state');
    // The store holds the error as sent; a report without it would count as a
    // change the user never made.
    expect(reports.at(-1).state).toEqual(sent);
    window.dispatchEvent(new window.Event('unhandledrejection'));
    await new Promise((resolve) => window.setTimeout(resolve, 40));
    expect(posts.at(-1).state.widget_error).toBe(
      'Chart failed\nRender diagnostic',
    );
  } finally {
    dom.window.close();
  }
});
