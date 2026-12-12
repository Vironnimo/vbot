// Quick tooltip: one shared `#app-tooltip` element for every `use:tooltip`
// anchor. See lib/tooltip.js for the content, placement and interaction
// contract.

import { clipsContent, normalizePlacement } from './geometry.js';
import {
  FLOATING_HOVER_CLOSE_DELAY_MS,
  TOOLTIP_SHOW_DELAY_MS,
  TOOLTIP_SKIP_DELAY_MS,
  addDescribedBy,
  createFloatingLayer,
  createHoverExit,
  isInside,
  isKeyboardModality,
  removeDescribedBy,
  trackInputModality,
} from './layers.js';

const TOOLTIP_ID = 'app-tooltip';
const EMPTY_CONTENT = Object.freeze({
  text: '',
  title: '',
  badge: null,
  legend: [],
  rows: [],
  mono: false,
  placement: 'top',
  selectable: false,
  whenTruncated: false,
  alignTo: '',
});

function normalizeText(value) {
  return value == null ? '' : String(value).trim();
}

const ROW_TONES = new Set(['success', 'warning', 'danger', 'muted']);

function normalizeRows(rows) {
  if (!Array.isArray(rows)) {
    return [];
  }
  return rows
    .map((row) => ({
      label: normalizeText(row?.label),
      value: normalizeText(row?.value),
      lead: normalizeText(row?.lead),
      trail: normalizeText(row?.trail),
      aside: normalizeText(row?.aside),
      note: normalizeText(row?.note),
      icon: normalizeIcon(row?.icon),
      divider: row?.divider === true,
      mono: row?.mono === true,
      tone: ROW_TONES.has(row?.tone) ? row.tone : '',
    }))
    .filter((row) => row.value);
}

function normalizeBadge(badge) {
  const label = normalizeText(badge?.label);
  if (!label) {
    return null;
  }
  return { label, tone: ROW_TONES.has(badge.tone) ? badge.tone : '' };
}

function normalizeIcon(icon) {
  if (!icon || typeof icon !== 'object' || !Array.isArray(icon.shapes)) {
    return null;
  }
  return {
    viewBox: normalizeText(icon.viewBox),
    attrs: { ...icon.attrs },
    shapes: icon.shapes
      .filter((shape) => Array.isArray(shape) && typeof shape[0] === 'string')
      .map(([tag, attrs]) => [tag, { ...attrs }]),
  };
}

function normalizeLegend(legend) {
  if (!Array.isArray(legend)) {
    return [];
  }
  return legend
    .map((entry) => ({
      label: normalizeText(entry?.label),
      icon: normalizeIcon(entry?.icon),
    }))
    .filter((entry) => entry.label);
}

/**
 * A string is a plain label; an object may carry structure and options; a
 * function returns either and is called each time the tooltip shows, so
 * relative times stay current and long lists build no content up front.
 */
export function normalizeTooltipContent(value) {
  if (typeof value === 'function') {
    return normalizeTooltipContent(value());
  }
  if (value === null || typeof value !== 'object') {
    const text = normalizeText(value);
    return text ? { ...EMPTY_CONTENT, text } : EMPTY_CONTENT;
  }
  return {
    text: normalizeText(value.text),
    title: normalizeText(value.title),
    badge: normalizeBadge(value.badge),
    legend: normalizeLegend(value.legend),
    rows: normalizeRows(value.rows),
    mono: value.mono === true,
    placement:
      value.placement === 'pointer'
        ? 'pointer'
        : normalizePlacement(value.placement),
    selectable: value.selectable === true,
    whenTruncated: value.whenTruncated === true,
    alignTo: typeof value.alignTo === 'string' ? value.alignTo.trim() : '',
  };
}

function isEmpty(content) {
  return (
    !content.text &&
    !content.title &&
    content.legend.length === 0 &&
    content.rows.length === 0
  );
}

function contentKey(content) {
  return JSON.stringify(content);
}

function textBlock(tag, className, text) {
  const element = document.createElement(tag);
  element.className = className;
  element.textContent = text;
  return element;
}

const SVG_NS = 'http://www.w3.org/2000/svg';

function svgElement(tag, attrs) {
  const element = document.createElementNS(SVG_NS, tag);
  for (const [name, value] of Object.entries(attrs)) {
    element.setAttribute(name, String(value));
  }
  return element;
}

function iconElement(icon) {
  const svg = svgElement('svg', {
    ...icon.attrs,
    viewBox: icon.viewBox,
    'aria-hidden': 'true',
  });
  svg.append(...icon.shapes.map(([tag, attrs]) => svgElement(tag, attrs)));
  return svg;
}

function toneClass(prefix, tone) {
  return tone ? `${prefix}--${tone}` : '';
}

function joinClasses(...names) {
  return names.filter(Boolean).join(' ');
}

function titleBlock(content) {
  const title = textBlock('div', 'app-tooltip__title', '');
  title.append(textBlock('span', 'app-tooltip__title-text', content.title));
  if (content.badge) {
    title.classList.add('app-tooltip__title--badge');
    title.append(
      textBlock(
        'span',
        joinClasses(
          'app-tooltip__badge',
          toneClass('app-tooltip__badge', content.badge.tone),
        ),
        content.badge.label,
      ),
    );
  }
  return title;
}

// The term: the label, or the icon with the label kept for assistive
// technology only.
function rowTerm(row) {
  if (!row.icon) {
    return textBlock('dt', 'app-tooltip__label', row.label);
  }
  const term = textBlock(
    'dt',
    joinClasses(
      'app-tooltip__label',
      'app-tooltip__icon',
      toneClass('app-tooltip__icon', row.tone),
    ),
    '',
  );
  term.append(iconElement(row.icon));
  if (row.label) {
    term.append(textBlock('span', 'app-tooltip__hidden-label', row.label));
  }
  return term;
}

// The value with its muted lead before and trail after, a code-like aside at
// the row end and a muted note on its own line below.
function rowValue(row) {
  const value = textBlock(
    'dd',
    joinClasses(
      'app-tooltip__value',
      row.mono ? 'app-tooltip__mono' : '',
      toneClass('app-tooltip__value', row.tone),
      row.label || row.icon ? '' : 'app-tooltip__value--full',
      row.aside ? 'app-tooltip__value--aside' : '',
    ),
    '',
  );
  const main = row.aside ? textBlock('span', 'app-tooltip__main', '') : value;
  if (row.lead) {
    main.append(textBlock('span', 'app-tooltip__lead', row.lead));
  }
  main.append(document.createTextNode(row.value));
  if (row.trail) {
    main.append(textBlock('span', 'app-tooltip__trail', ` · ${row.trail}`));
  }
  if (row.aside) {
    value.append(main, textBlock('span', 'app-tooltip__aside', row.aside));
  }
  if (row.note) {
    value.append(textBlock('span', 'app-tooltip__note', row.note));
  }
  return value;
}

// Rows split into groups at each `divider`, one list per group.
function rowLists(rows) {
  const groups = [];
  for (const row of rows) {
    if (groups.length === 0 || row.divider) {
      groups.push([]);
    }
    groups.at(-1).push(row);
  }
  return groups.map((group) => {
    const list = document.createElement('dl');
    list.className = group.some((row) => row.icon)
      ? 'app-tooltip__rows app-tooltip__rows--icons'
      : 'app-tooltip__rows';
    for (const row of group) {
      if (row.label || row.icon) {
        list.append(rowTerm(row));
      }
      list.append(rowValue(row));
    }
    return list;
  });
}

// Title, then the legend, the free text and the label/value rows.
function renderContent(element, content) {
  const blocks = [];
  if (content.title) {
    blocks.push(titleBlock(content));
  }
  if (content.legend.length > 0) {
    const legend = document.createElement('div');
    legend.className = 'app-tooltip__legend';
    for (const entry of content.legend) {
      const item = document.createElement('div');
      item.className = 'app-tooltip__legend-item';
      if (entry.icon) {
        item.append(iconElement(entry.icon));
      }
      item.append(textBlock('span', '', entry.label));
      legend.append(item);
    }
    blocks.push(legend);
  }
  if (content.text) {
    blocks.push(
      textBlock(
        'div',
        content.mono
          ? 'app-tooltip__text app-tooltip__mono'
          : 'app-tooltip__text',
        content.text,
      ),
    );
  }
  if (content.rows.length > 0) {
    blocks.push(...rowLists(content.rows));
  }
  element.replaceChildren(...blocks);
  element.classList.toggle(
    'app-tooltip--rich',
    Boolean(content.title) ||
      content.legend.length > 0 ||
      content.rows.length > 0,
  );
  element.dataset.selectable = String(content.selectable);
}

let tooltipElement = null;
let activeAnchor = null;
let activeContent = EMPTY_CONTENT;
let activeContentKey = '';
let showTimer = null;
let showTimerOwner = null;
let labelCloseTimer = null;
let lastPointerLeavePosition = null;
// The latest pointer position over a tooltip anchor, for the 'pointer'
// placement; null while the tooltip shows for keyboard focus.
let pointerPosition = null;
let lastHiddenAt = null;
// The innermost anchor handles a bubbling focusin; enclosing anchors skip it.
const handledFocusEvents = new WeakSet();
// Anchor node -> its hover entry, so leaving a nested anchor (a status dot
// inside a list row) hands the tooltip back to the enclosing one.
const anchorEntries = new WeakMap();

// One set of listeners per document or shadow root. Native enter/leave fire
// on each crossed element; bubbling events reach nested anchors inside out.
const anchorRoots = new WeakMap();
const anchorEvents = [
  'pointerenter',
  'pointerleave',
  'pointermove',
  'pointerdown',
  'focusin',
  'focusout',
];

function routeDirectEvent(event) {
  if (
    !event.bubbles ||
    event.type === 'pointerenter' ||
    event.type === 'pointerleave'
  ) {
    const entry = anchorEntries.get(event.target);
    if (entry?.host === event.currentTarget) entry[event.type](event);
  }
}

function routeBubblingEvent(event) {
  if (
    !event.bubbles ||
    (event.type === 'pointermove' && !activeAnchor && !showTimerOwner)
  )
    return;
  for (const element of event.composedPath()) {
    if (element === event.currentTarget) break;
    const entry = anchorEntries.get(element);
    if (entry?.host === event.currentTarget) entry[event.type](event);
  }
}

function registerAnchor(node, handlers) {
  const root = node.getRootNode();
  const host = root instanceof ShadowRoot ? root : node.ownerDocument;
  const count = anchorRoots.get(host) ?? 0;
  if (!count) {
    for (const type of anchorEvents) {
      host.addEventListener(type, routeDirectEvent, true);
      if (type !== 'pointerenter' && type !== 'pointerleave')
        host.addEventListener(type, routeBubblingEvent);
    }
  }
  anchorRoots.set(host, count + 1);
  anchorEntries.set(node, { host, ...handlers });
  return () => {
    anchorEntries.delete(node);
    const remaining = anchorRoots.get(host) - 1;
    if (remaining) {
      anchorRoots.set(host, remaining);
    } else {
      for (const type of anchorEvents) {
        host.removeEventListener(type, routeDirectEvent, true);
        if (type !== 'pointerenter' && type !== 'pointerleave')
          host.removeEventListener(type, routeBubblingEvent);
      }
      anchorRoots.delete(host);
    }
  };
}

// The node the bubble is placed against: the anchor, or the element inside it
// that `alignTo` selects (a list row's name).
function positionAnchor() {
  if (!activeAnchor) return null;
  if (activeContent.alignTo) {
    return activeAnchor.querySelector(activeContent.alignTo) ?? activeAnchor;
  }
  // A Session status dot owns its own tooltip, but its whole row must stay clear.
  if (activeContent.placement === 'right') {
    const sidebar = activeAnchor.closest('[data-floating-beside]');
    if (sidebar) {
      for (
        let parent = activeAnchor.parentElement;
        parent && parent !== sidebar;
        parent = parent.parentElement
      ) {
        if (anchorEntries.has(parent)) return parent;
      }
    }
  }
  return activeAnchor;
}

const tooltipLayer = createFloatingLayer({
  kind: 'tooltip',
  anchor: () => activeAnchor,
  positionAnchor,
  element: () => tooltipElement,
  placement: () => activeContent.placement,
  pointer: () => pointerPosition,
  onDismiss: () => hideTooltip(),
});

const selectableExit = createHoverExit({
  anchor: () => activeAnchor,
  element: () => tooltipElement,
  onClose: () => hideTooltip(),
});

function ensureTooltipElement() {
  if (!tooltipElement) {
    tooltipElement = document.createElement('div');
    tooltipElement.className = 'floating-tooltip app-tooltip';
    tooltipElement.id = TOOLTIP_ID;
    tooltipElement.setAttribute('role', 'tooltip');
    tooltipElement.dataset.floatingOpen = 'false';
    // Only selectable tooltips receive the pointer (styles/app/hints.css).
    tooltipElement.addEventListener('pointerenter', () =>
      selectableExit.cancel(),
    );
    tooltipElement.addEventListener('pointerleave', (event) => {
      if (activeContent.selectable) {
        selectableExit.leave(event, 'anchor');
      }
    });
  }
  if (!tooltipElement.isConnected) {
    document.body.appendChild(tooltipElement);
  }
  return tooltipElement;
}

// Warm-up: while one tooltip is visible, or shortly after it hid, moving to
// another anchor shows the next one without a new dwell.
function tooltipIsWarm() {
  if (!tooltipElement?.isConnected) {
    return false;
  }
  if (activeAnchor) {
    return true;
  }
  if (lastHiddenAt === null) {
    return false;
  }
  const elapsed = Date.now() - lastHiddenAt;
  return elapsed >= 0 && elapsed < TOOLTIP_SKIP_DELAY_MS;
}

function cancelClose() {
  if (labelCloseTimer !== null) {
    clearTimeout(labelCloseTimer);
    labelCloseTimer = null;
  }
  selectableExit.cancel();
}

// Labels let the pointer pass through, so their short linger only smooths the
// move to a neighbouring anchor; selectable tooltips close by pointer exit.
function closeOnLeave(event) {
  cancelClose();
  if (!activeAnchor) {
    return;
  }
  if (activeContent.selectable) {
    selectableExit.leave(event, 'layer');
    return;
  }
  labelCloseTimer = setTimeout(() => {
    labelCloseTimer = null;
    hideTooltip();
  }, FLOATING_HOVER_CLOSE_DELAY_MS);
}

function hideTooltip() {
  cancelPendingShow();
  cancelClose();
  if (activeAnchor) {
    removeDescribedBy(activeAnchor, TOOLTIP_ID);
    activeAnchor = null;
  }
  if (tooltipElement?.dataset.floatingOpen === 'true') {
    tooltipElement.dataset.floatingOpen = 'false';
    lastHiddenAt = Date.now();
  }
  tooltipLayer.hide();
}

// Only the instance that scheduled a pending show may cancel it: streaming
// re-renders constantly destroy unrelated tooltip anchors (remounted code-block
// copy buttons, replaced tool values), and their cleanup must never kill the
// show timer of the node the pointer is actually dwelling on.
function cancelPendingShow() {
  if (showTimer !== null) {
    clearTimeout(showTimer);
    showTimer = null;
    showTimerOwner = null;
  }
}

function clearOwnPendingShow(owner) {
  if (showTimer !== null && showTimerOwner === owner) {
    cancelPendingShow();
  }
}

function renderActiveContent(content) {
  const key = contentKey(content);
  if (key === activeContentKey) {
    return;
  }
  activeContent = content;
  activeContentKey = key;
  tooltipElement.scrollTop = 0;
  renderContent(tooltipElement, content);
}

function showTooltip(anchor, content, { instant = false } = {}) {
  cancelPendingShow();
  cancelClose();
  const element = ensureTooltipElement();
  if (activeAnchor && activeAnchor !== anchor) {
    removeDescribedBy(activeAnchor, TOOLTIP_ID);
  }
  activeAnchor = anchor;
  renderActiveContent(content);
  // A warm hand-off moves the bubble without replaying its entry motion.
  element.dataset.floatingInstant = String(instant);
  element.dataset.floatingOpen = 'true';
  addDescribedBy(anchor, TOOLTIP_ID);
  tooltipLayer.show();
}

function enclosingAnchorEntry(node, target) {
  for (
    let current = target instanceof Node ? target : null;
    current;
    current = current.parentNode
  ) {
    if (current === node) {
      return null;
    }
    const entry = anchorEntries.get(current);
    if (entry && current.contains(node)) {
      return entry;
    }
  }
  return null;
}

/**
 * Svelte action: show the shared quick tooltip on hover/focus. `content` is
 * a string label or an object (see lib/tooltip.js); empty content disables
 * it, so conditional hints can pass '' safely.
 */
export function tooltip(node, content = '') {
  let contentSource = content;
  let currentContent = EMPTY_CONTENT;
  const releaseModality = trackInputModality();

  function available() {
    currentContent = normalizeTooltipContent(contentSource);
    return (
      !isEmpty(currentContent) &&
      (!currentContent.whenTruncated || clipsContent(node))
    );
  }

  function show(options) {
    showTooltip(node, currentContent, options);
  }

  function trackPointer(event) {
    pointerPosition =
      typeof event?.clientX === 'number' && typeof event.clientY === 'number'
        ? { x: event.clientX, y: event.clientY }
        : null;
  }

  // Streaming re-renders swap the hovered node for an identical replacement:
  // the browser fires leave + enter at the same pointer position without any
  // pointer movement. That re-entry is not a new hover intent, so the tooltip
  // shows immediately instead of restarting the dwell delay (which churn
  // faster than the delay would otherwise defeat forever).
  function isStationaryReentry(event) {
    return (
      lastPointerLeavePosition !== null &&
      event.clientX === lastPointerLeavePosition.x &&
      event.clientY === lastPointerLeavePosition.y
    );
  }

  function beginHover(event, { handoff = false } = {}) {
    if (!available()) {
      return;
    }
    trackPointer(event);
    if (activeAnchor === node) {
      cancelClose();
      return;
    }
    cancelPendingShow();
    if ((!handoff && isStationaryReentry(event)) || tooltipIsWarm()) {
      show({ instant: true });
      return;
    }
    showTimer = setTimeout(() => {
      showTimer = null;
      showTimerOwner = null;
      show();
    }, TOOLTIP_SHOW_DELAY_MS);
    showTimerOwner = node;
  }

  function handlePointerEnter(event) {
    // A held button means a drag or text selection is under way: stay quiet.
    if (event.pointerType === 'touch' || event.buttons) {
      return;
    }
    beginHover(event);
  }

  // A 'pointer' tooltip sticks to the cursor while it moves over the anchor;
  // a selectable one stays put so the pointer can travel onto it.
  function handlePointerMove(event) {
    if (event.pointerType === 'touch' || event.buttons) {
      return;
    }
    if (showTimerOwner === node) {
      trackPointer(event);
    } else if (
      activeAnchor === node &&
      activeContent.placement === 'pointer' &&
      !activeContent.selectable
    ) {
      trackPointer(event);
      tooltipLayer.position();
    }
  }

  function handlePointerLeave(event) {
    if (event.pointerType === 'touch') {
      return;
    }
    clearOwnPendingShow(node);
    const enclosing = enclosingAnchorEntry(node, event.relatedTarget);
    if (enclosing && !event.buttons) {
      enclosing.beginHover(event, { handoff: true });
      if (activeAnchor !== node) {
        return;
      }
    }
    if (
      typeof event.clientX === 'number' &&
      typeof event.clientY === 'number'
    ) {
      lastPointerLeavePosition = { x: event.clientX, y: event.clientY };
    }
    if (activeAnchor === node) {
      closeOnLeave(event);
    }
  }

  // Activating the control dismisses its hint; touch has no hover, so a tap
  // toggles the tooltip instead.
  function handlePointerDown(event) {
    if (event.pointerType === 'touch') {
      if (!available()) {
        return;
      }
      if (activeAnchor === node) {
        hideTooltip();
      } else {
        trackPointer(event);
        show();
      }
      return;
    }
    clearOwnPendingShow(node);
    if (activeAnchor === node) {
      hideTooltip();
    }
  }

  function handleFocusIn(event) {
    if (!available() || handledFocusEvents.has(event)) {
      return;
    }
    handledFocusEvents.add(event);
    if (isKeyboardModality()) {
      pointerPosition = null;
      show();
    }
  }

  function handleFocusOut(event) {
    if (isInside(node, event.relatedTarget)) {
      return;
    }
    clearOwnPendingShow(node);
    if (activeAnchor === node) {
      hideTooltip();
    }
  }

  const releaseAnchor = registerAnchor(node, {
    beginHover,
    pointerenter: handlePointerEnter,
    pointermove: handlePointerMove,
    pointerleave: handlePointerLeave,
    pointerdown: handlePointerDown,
    focusin: handleFocusIn,
    focusout: handleFocusOut,
  });

  return {
    update(nextContent = '') {
      contentSource = nextContent;
      if (activeAnchor !== node && showTimerOwner !== node) {
        return;
      }
      currentContent = normalizeTooltipContent(nextContent);
      if (isEmpty(currentContent)) {
        clearOwnPendingShow(node);
        if (activeAnchor === node) {
          hideTooltip();
        }
      } else if (activeAnchor === node && tooltipElement) {
        renderActiveContent(currentContent);
        tooltipLayer.position();
      }
    },
    destroy() {
      clearOwnPendingShow(node);
      if (activeAnchor === node) {
        hideTooltip();
      }
      releaseAnchor();
      releaseModality();
    },
  };
}
