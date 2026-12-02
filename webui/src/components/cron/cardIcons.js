// The icons of a Schedule row's details card, as data ({ viewBox, attrs,
// shapes }) for the shared tooltip renderer. Each stands for one fixed line
// of the card, so a reader finds the next Run or the last result at the same
// place on every card.

const LINE = {
  fill: 'none',
  stroke: 'currentColor',
  'stroke-width': '1.4',
  'stroke-linecap': 'round',
  'stroke-linejoin': 'round',
};

const lineIcon = (shapes) => ({ viewBox: '0 0 14 14', attrs: LINE, shapes });

export const CARD_ICONS = Object.freeze({
  // A time-based trigger: cron, interval, once, Calendar event.
  calendar: lineIcon([
    ['rect', { x: '1.75', y: '2.75', width: '10.5', height: '9.5', rx: '1.5' }],
    ['path', { d: 'M1.75 5.75h10.5M4.75 1.5v2.5M9.25 1.5v2.5' }],
  ]),
  // A trigger from outside: webhook, email, program task, server start.
  trigger: lineIcon([['path', { d: 'M7.75 1.5 3 8h4l-.75 4.5L11 6H7z' }]]),
  next: lineIcon([
    ['circle', { cx: '7', cy: '7', r: '5.25' }],
    ['path', { d: 'M7 4.25V7l2 1.25' }],
  ]),
  received: lineIcon([
    ['path', { d: 'M1.75 8.25h3l1 1.5h2.5l1-1.5h3' }],
    [
      'path',
      { d: 'M3.25 3h7.5l1.5 5.25v3a1 1 0 0 1-1 1h-8.5a1 1 0 0 1-1-1v-3z' },
    ],
  ]),
  watch: lineIcon([
    [
      'path',
      { d: 'M1.25 7S3.25 3 7 3s5.75 4 5.75 4-2 4-5.75 4-5.75-4-5.75-4z' },
    ],
    ['circle', { cx: '7', cy: '7', r: '1.75' }],
  ]),
  // A watching job's last check.
  checked: lineIcon([
    ['path', { d: 'M11.6 6.4A4.65 4.65 0 1 1 10.2 3.4' }],
    ['path', { d: 'M10.4 1.5v2.15H8.25' }],
  ]),
  success: lineIcon([
    ['circle', { cx: '7', cy: '7', r: '5.25' }],
    ['path', { d: 'm4.75 7.1 1.5 1.5 3-3.1' }],
  ]),
  failed: lineIcon([
    ['circle', { cx: '7', cy: '7', r: '5.25' }],
    ['path', { d: 'm5.1 5.1 3.8 3.8M8.9 5.1 5.1 8.9' }],
  ]),
  warning: lineIcon([
    ['path', { d: 'M7 1.75 12.5 11.5h-11z' }],
    ['path', { d: 'M7 5.5v2.5M7 9.75v.01' }],
  ]),
  waiting: lineIcon([
    ['circle', { cx: '7', cy: '7', r: '5.25', 'stroke-dasharray': '2 2.1' }],
  ]),
  agent: lineIcon([
    ['circle', { cx: '7', cy: '4.75', r: '2.5' }],
    ['path', { d: 'M2.25 12.5c.6-2.4 2.5-3.75 4.75-3.75s4.15 1.35 4.75 3.75' }],
  ]),
});
