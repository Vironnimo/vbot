(() => {
  'use strict';
  const SKIPPED = new Set([
    'button',
    'submit',
    'reset',
    'image',
    'file',
    'password',
  ]);
  let nonce = null;
  let custom = {};
  let initialSent = false;
  let scheduled = false;
  const kit = window.vbotComponents;
  let diagnostic = '';
  let lastHeight = -1;
  const post = (message) => {
    try {
      window.parent.postMessage(message, '*');
    } catch (_error) {
      /* detached */
    }
  };
  const plain = (value) => {
    try {
      return JSON.parse(JSON.stringify(value));
    } catch (_error) {
      return undefined;
    }
  };
  const controls = () =>
    Array.from(
      document.querySelectorAll('input[name], select[name], textarea[name]'),
    ).filter(
      (el) => el.name && !(el.tagName === 'INPUT' && SKIPPED.has(el.type)),
    );
  const single = (el) => {
    if (el.tagName === 'SELECT' && el.multiple) {
      return Array.from(el.selectedOptions, (option) => option.value);
    }
    if (
      el.tagName === 'INPUT' &&
      (el.type === 'range' || el.type === 'number')
    ) {
      return Number.isFinite(el.valueAsNumber) ? el.valueAsNumber : el.value;
    }
    return el.value;
  };
  const groupValue = (els) => {
    const first = els[0];
    if (first.tagName === 'INPUT' && first.type === 'radio') {
      const checked = els.find((el) => el.checked);
      return checked ? checked.value : null;
    }
    if (first.tagName === 'INPUT' && first.type === 'checkbox') {
      if (els.length === 1) return first.checked;
      return els.filter((el) => el.checked).map((el) => el.value);
    }
    const values = els.map(single);
    const same = values.every(
      (value) => JSON.stringify(value) === JSON.stringify(values[0]),
    );
    return same ? values[0] : values;
  };
  const collect = () => {
    const groups = new Map();
    for (const el of controls()) {
      if (!groups.has(el.name)) groups.set(el.name, []);
      groups.get(el.name).push(el);
    }
    const state = Object.create(null);
    for (const [name, els] of groups) state[name] = groupValue(els);
    const values = kit ? { ...custom, ...state } : Object.assign(state, custom);
    if (kit && diagnostic && initialSent) values.widget_error = diagnostic;
    return values;
  };
  const report = () => {
    scheduled = false;
    if (nonce === null) return;
    post({
      type: 'vbot-widget-state',
      nonce,
      state: collect(),
      view: kit?.view,
      initial: !initialSent,
    });
    const first = !initialSent;
    initialSent = true;
    if (first && diagnostic) schedule();
  };
  const schedule = () => {
    if (nonce === null || scheduled) return;
    scheduled = true;
    requestAnimationFrame(report);
  };
  const restoreField = (els, value) => {
    for (const [index, el] of els.entries()) {
      if (el.tagName === 'INPUT' && el.type === 'radio') {
        el.checked = el.value === String(value);
      } else if (el.tagName === 'INPUT' && el.type === 'checkbox') {
        el.checked = Array.isArray(value)
          ? value.map(String).includes(el.value)
          : Boolean(value);
      } else if (
        el.tagName === 'SELECT' &&
        el.multiple &&
        Array.isArray(value)
      ) {
        // Identical selections share one flat list. Different selections
        // are stored as one list per control, in document order.
        const chosen = (Array.isArray(value[index]) ? value[index] : value).map(
          String,
        );
        for (const option of el.options)
          option.selected = chosen.includes(option.value);
      } else if (value !== null && value !== undefined) {
        el.value = String(
          Array.isArray(value) ? (value[index] ?? value[0]) : value,
        );
      }
      el.dispatchEvent(new Event('input', { bubbles: true }));
      el.dispatchEvent(new Event('change', { bubbles: true }));
    }
  };
  const restore = (state) => {
    const groups = new Map();
    for (const el of controls()) {
      if (!groups.has(el.name)) groups.set(el.name, []);
      groups.get(el.name).push(el);
    }
    for (const [key, value] of Object.entries(state)) {
      if (kit && key === 'widget_error') continue;
      if (groups.has(key)) restoreField(groups.get(key), value);
      else custom[key] = value;
    }
    window.dispatchEvent(
      new CustomEvent('vbot-restore', { detail: plain(state) }),
    );
  };
  const measure = () => {
    if (nonce === null || !document.body) return;
    const style = getComputedStyle(document.body);
    const height = Math.ceil(
      document.body.offsetHeight +
        parseFloat(style.marginTop) +
        parseFloat(style.marginBottom),
    );
    if (height === lastHeight) return;
    lastHeight = height;
    post({ type: 'vbot-widget-size', nonce, height });
  };
  window.vbot = Object.freeze({
    setState(values) {
      const copy = plain(values);
      if (!copy || typeof copy !== 'object' || Array.isArray(copy)) return;
      Object.assign(custom, copy);
      schedule();
    },
    get state() {
      return plain(collect());
    },
  });
  document.addEventListener('input', schedule, true);
  if (kit) {
    document.addEventListener('click', schedule, true);
    document.addEventListener('vbot-view-change', schedule);
    window.addEventListener('vbot-widget-error', (event) => {
      // Keep every distinct error: two broken charts are two problems.
      const message = String(event.detail);
      if (!diagnostic.includes(message))
        diagnostic = (diagnostic ? diagnostic + '\n' : '') + message;
      diagnostic = diagnostic.slice(0, 1000);
      schedule();
    });
  }
  document.addEventListener('change', schedule, true);
  // Forms cannot submit (form-action 'none'); Enter in a field must not try.
  document.addEventListener('submit', (event) => event.preventDefault(), true);
  window.addEventListener('message', (event) => {
    const data = event.data;
    if (event.source !== window.parent || nonce !== null) return;
    if (
      !data ||
      data.type !== 'vbot-widget-init' ||
      typeof data.nonce !== 'string'
    )
      return;
    nonce = data.nonce;
    // An error the store holds stays part of the state: the widget's code is
    // unchanged, and its absence before a lazy chart renders again is no change.
    if (kit && typeof data.state?.widget_error === 'string')
      diagnostic = data.state.widget_error.slice(0, 1000);
    if (kit) kit.start(data);
    const state = data.state;
    if (state && typeof state === 'object' && !Array.isArray(state))
      restore(state);
    report();
    measure();
    if (typeof ResizeObserver === 'function')
      new ResizeObserver(measure).observe(document.body);
  });
  let hellos = 0;
  const hello = () => {
    if (nonce !== null || hellos >= 20) return;
    hellos += 1;
    post({ type: 'vbot-widget-hello' });
    setTimeout(hello, 500);
  };
  if (document.readyState === 'loading')
    document.addEventListener('DOMContentLoaded', hello);
  else hello();
})();
