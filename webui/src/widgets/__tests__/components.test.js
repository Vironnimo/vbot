import { readFileSync } from 'node:fs';
import { JSDOM } from 'jsdom';
import { expect, it } from 'vitest';

const source = readFileSync(
  new URL('../../../../resources/widgets/runtime.js', import.meta.url),
  'utf8',
);

it.each(['vbot-compare', 'div'])(
  'keeps designs in %s distinct from an adjustable value',
  (wrapper) => {
    const dom = new JSDOM(
      `<script data-libraries="{}">${source}</script>
    <button data-variant="primary">Save</button><button data-variant="secondary">Cancel</button>
    <vbot-compare><section data-variant="Solo">One design</section></vbot-compare>
    <${wrapper}><section data-variant="List">List</section><section data-variant="Cards">Cards</section></${wrapper}>
    <vbot-range name="gap" label="Spacing" value="12" unit="px" presets="8,20"></vbot-range>`,
      { runScripts: 'dangerously' },
    );
    try {
      const { window } = dom;
      const { document } = window;
      window.vbotComponents.start({ view: [null, 1] });
      expect(document.querySelectorAll('[role=tablist]')).toHaveLength(1);
      expect(
        document.querySelector('button[data-variant=secondary]').hidden,
      ).toBe(false);
      const [first, second] = document.querySelectorAll('[role=tab]');
      expect(second.textContent).toBe('B · Cards');
      expect(second.getAttribute('aria-selected')).toBe('true');
      second.dispatchEvent(
        new window.KeyboardEvent('keydown', { key: 'Home' }),
      );
      expect(first.getAttribute('aria-selected')).toBe('true');
      document.querySelector('vbot-range button:last-child').click();
      expect(document.querySelector('input[name=gap]').valueAsNumber).toBe(20);
      expect(document.querySelector('output').value).toBe('20px');
      expect(document.documentElement.style.getPropertyValue('--gap')).toBe(
        '20px',
      );
      expect(window.vbotComponents.view[1]).toBe(0);
    } finally {
      dom.window.close();
    }
  },
);
