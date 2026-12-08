// The width of a sidebar the user can resize. Each pane keeps its own width
// under its key: dragging updates it live, `save` persists it once the change
// is complete, and the stored value comes back the next time the pane shows.
//
// A storage is `{read(key) -> number | null, write(key, width)}`, optionally
// with `subscribe(listener) -> unsubscribe` when its stored values can arrive
// later (an Extension page receives them with its bridge init). The default
// is the browser's `localStorage`; missing or blocked storage leaves the pane
// usable at its default width.

export const SECONDARY_PANE_WIDTH = { min: 216, default: 216, max: 480 };

export const browserPaneStorage = {
  read(key) {
    try {
      const stored = Number(localStorage.getItem(key));
      return stored > 0 ? stored : null;
    } catch {
      return null;
    }
  },
  write(key, width) {
    try {
      localStorage.setItem(key, String(width));
    } catch {
      // Storage is optional; the width stays usable in memory.
    }
  },
};

export function createPaneWidth({
  key,
  bounds = SECONDARY_PANE_WIDTH,
  storage = browserPaneStorage,
}) {
  const clamp = (value) =>
    Math.round(Math.max(bounds.min, Math.min(bounds.max, value)));
  // The width set in this page; null follows the stored value.
  let width = $state(null);
  // Bumped when the storage reports new stored values.
  let revision = $state(0);

  const stored = () => {
    void revision;
    const value = Number(storage.read(key));
    return Number.isFinite(value) && value > 0 ? value : bounds.default;
  };

  return {
    bounds,
    get value() {
      return clamp(width ?? stored());
    },
    set(next) {
      if (Number.isFinite(next)) {
        width = clamp(next);
      }
    },
    save() {
      storage.write(key, this.value);
    },
    reset() {
      width = bounds.default;
      this.save();
    },
    // Follows the storage's later values until the user sets one here.
    follow() {
      return (
        storage.subscribe?.(() => {
          revision += 1;
        }) ?? (() => {})
      );
    },
  };
}
