(() => {
  'use strict';
  const urls = JSON.parse(document.currentScript.dataset.libraries);
  const embedded = document.getElementById('vbot-local-libraries');
  const sources = embedded ? JSON.parse(embedded.textContent) : null;
  const loading = new Map();
  const view = [];
  let labels;
  let pendingUnknownError = false;
  let sequence = 0;
  const uid = () => 'vbot-widget-' + ++sequence;
  const el = (tag, text) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    return node;
  };
  function library(name) {
    if (!loading.has(name)) {
      loading.set(
        name,
        new Promise((resolve, reject) => {
          if (!urls[name])
            return reject(new Error(labels.libraries?.[name]?.missing ?? name));
          const script = el('script');
          if (sources?.[name]) {
            script.textContent = sources[name];
            document.head.append(script);
            resolve();
            return;
          }
          script.onload = resolve;
          script.onerror = () =>
            reject(new Error(labels.libraries?.[name]?.loadFailed ?? name));
          script.src = urls[name];
          document.head.append(script);
        }),
      );
    }
    return loading.get(name);
  }
  function errorAt(target, error) {
    const message = String(
      error?.message || error || labels?.unknownError || new Error().name,
    ).slice(0, 500);
    const alert = el('div', message);
    alert.className = 'widget-error';
    alert.setAttribute('role', 'alert');
    (target || document.body)?.append(alert);
    window.dispatchEvent(
      new CustomEvent('vbot-widget-error', { detail: message }),
    );
  }
  // Authored scripts may run before there is a body or a localized default error.
  function scriptError(error) {
    if (!error && !labels) {
      pendingUnknownError = true;
    } else if (document.body) errorAt(document.body, error);
    else
      document.addEventListener(
        'DOMContentLoaded',
        () => errorAt(document.body, error),
        { once: true },
      );
  }
  window.addEventListener('error', (event) => {
    if (event.message) scriptError(event.message);
  });
  window.addEventListener('unhandledrejection', (event) =>
    scriptError(event.reason),
  );
  function letter(index) {
    let name = '';
    do {
      name = String.fromCharCode(65 + (index % 26)) + name;
      index = Math.floor(index / 26) - 1;
    } while (index >= 0);
    return name;
  }
  function panels(group, index, initial, siblings) {
    const compare = group?.localName !== 'vbot-tabs';
    const attribute = compare ? 'data-variant' : 'data-tab';
    // A panel's own content, such as a button styled with data-variant, stays
    // inside that panel.
    const sections =
      siblings ??
      Array.from(group.querySelectorAll('[' + attribute + ']')).filter(
        (panel) =>
          panel.localName !== 'template' &&
          panel.parentElement.closest(
            '[' + attribute + '],vbot-compare,vbot-tabs',
          ) === group,
      );
    sections.forEach((section) => {
      section.hidden = false;
    });
    if (sections.length < 2) return;
    const nav = el('div');
    nav.className = 'widget-tablist';
    nav.setAttribute('role', 'tablist');
    nav.setAttribute(
      'aria-label',
      group?.getAttribute('aria-label') ||
        (compare ? labels.alternatives : labels.tabs) ||
        group?.localName ||
        'vbot-compare',
    );
    const buttons = sections.map((section, i) => {
      const name = section.getAttribute(attribute).trim();
      const button = el('button', compare ? letter(i) + ' · ' + name : name);
      button.type = 'button';
      button.id = uid();
      button.setAttribute('role', 'tab');
      if (!section.id) section.id = uid();
      button.setAttribute('aria-controls', section.id);
      section.setAttribute('role', 'tabpanel');
      section.setAttribute('aria-labelledby', button.id);
      section.tabIndex = 0;
      nav.append(button);
      button.addEventListener('click', () => select(i));
      button.addEventListener('keydown', (event) => {
        const next = {
          Home: 0,
          End: sections.length - 1,
          ArrowRight: (i + 1) % sections.length,
          ArrowLeft: (i + sections.length - 1) % sections.length,
        }[event.key];
        if (next === undefined) return;
        event.preventDefault();
        select(next);
        buttons[next].focus();
      });
      return button;
    });
    function select(active) {
      view[index] = active;
      buttons.forEach((button, i) => {
        sections[i].hidden = i !== active;
        button.tabIndex = i === active ? 0 : -1;
        button.setAttribute('aria-selected', String(i === active));
      });
      document.dispatchEvent(new Event('vbot-view-change'));
    }
    if (group) group.prepend(nav);
    else sections[0].before(nav);
    select(buttons[initial] ? initial : 0);
  }
  // A custom element, so its input exists before the widget's own scripts run.
  function range(host) {
    if (host.querySelector('input')) return;
    const input = el('input');
    input.type = 'range';
    for (const attr of ['name', 'min', 'max', 'step', 'value']) {
      if (host.hasAttribute(attr))
        input.setAttribute(attr, host.getAttribute(attr));
    }
    const unit = host.getAttribute('unit') || '';
    const label = el('label', host.getAttribute('label') || input.name);
    input.id = uid();
    label.htmlFor = input.id;
    const output = el('output');
    output.htmlFor.add(input.id);
    const update = () => {
      output.value = input.value + unit;
      if (/^[a-zA-Z][\w-]*$/.test(input.name))
        document.documentElement.style.setProperty(
          '--' + input.name,
          output.value,
        );
    };
    input.addEventListener('input', update);
    host.append(label, output, input);
    const presets = (host.getAttribute('presets') || '')
      .split(',')
      .map((v) => v.trim())
      .filter(Boolean);
    if (presets.length) {
      const row = el('div');
      row.className = 'row';
      for (const value of presets) {
        if (!Number.isFinite(Number(value))) continue;
        const button = el('button', value + unit);
        button.type = 'button';
        button.addEventListener('click', () => {
          input.value = value;
          input.dispatchEvent(new Event('input', { bubbles: true }));
          input.dispatchEvent(new Event('change', { bubbles: true }));
        });
        row.append(button);
      }
      host.append(row);
    }
    update();
  }
  function visual(node, render) {
    const target = el('div');
    target.className = 'widget-visual';
    node.after(target);
    node.hidden = true;
    // Hidden panels have no width. Start their visual when first revealed.
    let started = false;
    const observer = new ResizeObserver(async () => {
      if (!target.clientWidth || started) return;
      started = true;
      observer.disconnect();
      try {
        await render(target);
      } catch (error) {
        errorAt(target, error);
      }
    });
    observer.observe(target);
  }
  function start({ theme, view: previous, lang, labels: hostLabels }) {
    const root = document.documentElement;
    labels = hostLabels ?? {};
    if (pendingUnknownError) {
      pendingUnknownError = false;
      errorAt(document.body);
    }
    if (lang) root.lang = lang;
    for (const [name, value] of Object.entries(theme || {})) {
      if (name.startsWith('--') && typeof value === 'string' && value)
        root.style.setProperty(name, value);
    }
    const groups = document.querySelectorAll('vbot-compare,vbot-tabs');
    groups.forEach((group, i) => panels(group, i, previous?.[i]));
    const siblings = Array.from(
      document.querySelectorAll('section[data-variant]'),
    ).filter((section) => !section.closest('vbot-compare,vbot-tabs'));
    if (
      siblings.length > 1 &&
      siblings.every(
        (section) => section.parentElement === siblings[0].parentElement,
      )
    ) {
      panels(null, groups.length, previous?.[groups.length], siblings);
    }
    document.querySelectorAll('[data-tooltip]').forEach((node) => {
      node.title = node.dataset.tooltip;
      if (!node.hasAttribute('aria-description'))
        node.setAttribute('aria-description', node.title);
      if (node.tabIndex < 0) node.tabIndex = 0;
      node.addEventListener('keydown', (event) => {
        if (event.key === 'Escape') node.blur();
      });
    });
    document.querySelectorAll('script[data-vega-lite]').forEach((node) =>
      visual(node, async (target) => {
        await library('chart');
        await window.vbotChart.render(target, JSON.parse(node.textContent));
      }),
    );
    document.querySelectorAll('pre.mermaid').forEach((node) =>
      visual(node, async (target) => {
        await library('mermaid');
        const style = getComputedStyle(root);
        const color = (key) => style.getPropertyValue(key).trim();
        window.mermaid.initialize({
          startOnLoad: false,
          securityLevel: 'strict',
          suppressErrorRendering: true,
          theme: 'base',
          themeVariables: {
            darkMode: true,
            primaryColor: color('--surface-2'),
            primaryTextColor: color('--text'),
            primaryBorderColor: color('--border'),
            lineColor: color('--muted'),
            secondaryColor: color('--surface'),
            tertiaryColor: color('--surface-2'),
            fontFamily: style.fontFamily,
          },
        });
        const { svg } = await window.mermaid.render(uid(), node.textContent);
        target.innerHTML = svg;
      }),
    );
    if (document.querySelector('[data-lucide]')) {
      library('icons')
        .then(() => window.lucide.createIcons())
        .catch((error) => errorAt(document.body, error));
    }
  }
  if (!customElements.get('vbot-range')) {
    customElements.define(
      'vbot-range',
      class extends HTMLElement {
        connectedCallback() {
          range(this);
        }
        // Built on first use too, for engines that connect it after the next script.
        get value() {
          range(this);
          return this.querySelector('input').value;
        }
        set value(value) {
          range(this);
          const input = this.querySelector('input');
          input.value = value;
          input.dispatchEvent(new Event('input', { bubbles: true }));
        }
      },
    );
  }
  window.vbotComponents = Object.freeze({ start, view });
})();
