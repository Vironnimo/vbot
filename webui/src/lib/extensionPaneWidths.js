// Pane widths of Extension pages. A page frame has no browser storage of its
// own, so the host keeps each owner's widths in its own `localStorage` and
// sends them with the page's init; the page reports a new width through the
// one-way `vbot.extension.pane.width` message.

const PANE_KEY = /^[A-Za-z0-9._-]{1,128}$/;
const MAX_PANE_WIDTH = 4096;
const MAX_PANES_PER_OWNER = 32;

export const validPaneWidth = (key, width) =>
  typeof key === 'string' &&
  PANE_KEY.test(key) &&
  Number.isSafeInteger(width) &&
  width > 0 &&
  width <= MAX_PANE_WIDTH;

const ownerPrefix = (owner) => `vbot.extensionPane.${owner}:`;

// The owner's stored widths, as the page's init carries them.
export function readPaneWidths(owner) {
  const widths = {};
  try {
    const prefix = ownerPrefix(owner);
    for (let index = 0; index < localStorage.length; index += 1) {
      const name = localStorage.key(index);
      if (!name?.startsWith(prefix)) continue;
      const key = name.slice(prefix.length);
      const width = Number(localStorage.getItem(name));
      if (validPaneWidth(key, width)) widths[key] = width;
      if (Object.keys(widths).length >= MAX_PANES_PER_OWNER) break;
    }
  } catch {
    // Without storage the page starts at its default widths.
  }
  return widths;
}

// Stores a width the page reported; an owner keeps at most 32 panes.
export function writePaneWidth(owner, key, width) {
  if (!validPaneWidth(key, width)) return;
  try {
    const name = ownerPrefix(owner) + key;
    if (
      localStorage.getItem(name) === null &&
      Object.keys(readPaneWidths(owner)).length >= MAX_PANES_PER_OWNER
    )
      return;
    localStorage.setItem(name, String(width));
  } catch {
    // Storage is optional; the page keeps the width until it reloads.
  }
}
