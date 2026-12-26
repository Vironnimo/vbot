export function elementHasLayout(element) {
  return element.getBoundingClientRect().height > 0 || element.offsetHeight > 0;
}

// One observer measures the column and its mounted rows. Keep each row's
// model with its observation across a Session change and the next render.
export function createRowMeasurements(
  container,
  content,
  { handleResize, onWidthChanged, queueContentChanged },
) {
  // Mounted row element -> { id, model }.
  const observedRows = new Map();
  // A remounted image row can briefly lose its intrinsic image sizes even
  // from the browser cache. Keep its known height until those images settle.
  const reservedRows = new Set();
  let contentWidth = content?.getBoundingClientRect().width;
  const resizeObserver =
    typeof ResizeObserver === 'function'
      ? new ResizeObserver(handleResize)
      : null;
  resizeObserver?.observe(container);
  if (content) {
    resizeObserver?.observe(content);
    content.addEventListener('load', handleImageSettled, true);
    content.addEventListener('error', handleImageSettled, true);
  }

  // Observes rows that mounted since the last update and measures them at
  // once, so the window decision after this update already knows them.
  function observeRows(model, layoutReady) {
    if (!content) {
      return;
    }
    for (const element of observedRows.keys()) {
      if (!element.isConnected) {
        resizeObserver?.unobserve(element);
        observedRows.delete(element);
        reservedRows.delete(element);
      }
    }
    for (const element of content.children) {
      const id = element.dataset?.timelineItemId;
      if (id === undefined) {
        continue;
      }
      const observed = observedRows.get(element);
      if (observed?.id === id && observed.model === model) {
        continue;
      }
      if (!observed) {
        resizeObserver?.observe(element);
      }
      observedRows.set(element, { id, model });
      if (layoutReady) {
        const height = model.measuredHeight(id);
        if (height > 0 && hasPendingImages(element)) {
          element.style.minHeight = `${height}px`;
          reservedRows.add(element);
        }
        model.setMeasured(id, element.getBoundingClientRect().height);
      }
    }
  }

  function syncWidth(model) {
    if (!resizeObserver) contentWidth = content?.getBoundingClientRect().width;
    if (!model.setWidth(contentWidth)) return false;
    releaseReservedRows();
    // ResizeObserver need not include every row in this delivery. Seed the
    // new width from all mounted rows and discard every offscreen height.
    measureMountedRows(model);
    return true;
  }

  function measureResize(entries, model) {
    const column = entries.find((entry) => entry.target === content);
    if (column) {
      contentWidth =
        column.borderBoxSize?.[0]?.inlineSize ??
        content.getBoundingClientRect().width;
    }
    if (!model) return;
    if (syncWidth(model)) onWidthChanged();
    for (const entry of entries) {
      const row = observedRows.get(entry.target);
      if (!row) {
        continue;
      }
      row.model.setMeasured(
        row.id,
        entry.borderBoxSize?.[0]?.blockSize ??
          entry.target.getBoundingClientRect().height,
      );
    }
  }

  function measureMountedRows(model) {
    for (const [element, row] of observedRows) {
      if (row.model === model && element.isConnected) {
        model.setMeasured(row.id, element.getBoundingClientRect().height);
      }
    }
    model.refreshEstimates();
  }

  function hasPendingImages(element) {
    return Array.from(element.querySelectorAll('img')).some(
      (image) => !image.complete,
    );
  }

  function handleImageSettled(event) {
    if (event.target?.tagName !== 'IMG') return;
    const row = event.target.closest('[data-timeline-item-id]');
    const observed = observedRows.get(row);
    if (!observed || !row.isConnected) return;
    if (reservedRows.has(row) && !hasPendingImages(row)) {
      row.style.minHeight = '';
      reservedRows.delete(row);
    }
    // Learn the loaded size before a queued window update can unmount this
    // row using its pre-load height; ResizeObserver may deliver afterward.
    observed.model.setMeasured(observed.id, row.getBoundingClientRect().height);
    queueContentChanged();
  }

  function releaseReservedRows() {
    for (const row of reservedRows) row.style.minHeight = '';
    reservedRows.clear();
  }

  function destroy() {
    resizeObserver?.disconnect();
    content?.removeEventListener('load', handleImageSettled, true);
    content?.removeEventListener('error', handleImageSettled, true);
    releaseReservedRows();
    observedRows.clear();
  }

  return {
    observeRows,
    measureResize,
    syncWidth,
    releaseReservedRows,
    destroy,
  };
}
