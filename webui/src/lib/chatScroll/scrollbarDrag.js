// Changing the scroll extent under a native thumb can lose whole stretches
// of the drag in WebView2. Keep the browser's track stable. The real column
// inside it still lays out freely as the window measures new rows.
export function startScrollbarDrag(container, content, event, finish) {
  if (
    event.target !== container ||
    event.button !== 0 ||
    event.pointerType === 'touch' ||
    container.clientWidth >= container.offsetWidth
  )
    return null;
  const bounds = container.getBoundingClientRect();
  const x = event.clientX - bounds.left;
  if (
    x >= container.clientLeft &&
    x < container.clientLeft + container.clientWidth
  )
    return null;

  const travel = container.scrollHeight - container.clientHeight;
  if (travel <= 0) return null;
  const range = content.parentElement;
  const height = content.getBoundingClientRect().height;
  range.style.height = `${height}px`;
  range.dataset.dragging = '';

  // A native scrollbar owns the pointer until release, possibly outside
  // the element. A lost release must not freeze the next interaction.
  const view = container.ownerDocument.defaultView;
  const controller = new AbortController();
  const options = { capture: true, signal: controller.signal };
  const gutter = container.offsetWidth - container.clientWidth;
  let endpoint = null;
  let releaseFrame = null;
  function release(pointer) {
    if (pointer.pointerId !== event.pointerId || releaseFrame !== null) return;
    // WebView2 can omit the final step altogether. Only a drag into the
    // end of the track or beyond it has an unambiguous destination. Leave
    // arrow clicks and releases in the middle to the native scrollbar.
    if (
      pointer.type === 'pointerup' &&
      Math.abs(pointer.clientX - event.clientX) <= gutter
    ) {
      const dy = pointer.clientY - event.clientY;
      if (dy >= gutter && pointer.clientY >= bounds.bottom - gutter)
        endpoint = 'bottom';
      if (dy <= -gutter && pointer.clientY <= bounds.top + gutter)
        endpoint = 'top';
    }
    // The last compositor scroll can arrive after pointerup. Changing the
    // range first would apply that delta to a different point in the list.
    // A press without motion may never produce scrollend.
    container.addEventListener('scrollend', finish, {
      signal: controller.signal,
    });
    releaseFrame = requestAnimationFrame(() => {
      releaseFrame = requestAnimationFrame(finish);
    });
  }
  view.addEventListener('pointerup', release, options);
  view.addEventListener('pointercancel', release, options);
  view.addEventListener(
    'pointermove',
    (pointer) => {
      if (!pointer.buttons) release(pointer);
    },
    options,
  );
  view.addEventListener('blur', finish, { signal: controller.signal });

  // At fraction f of the track, show fraction f of the current column's
  // travel. Moving the column keeps native scrollTop entirely browser-owned.
  let shift = 0;
  function align() {
    const top = container.scrollTop;
    const fraction = Math.min(1, Math.max(0, top / travel));
    const next = fraction * (height - content.getBoundingClientRect().height);
    if (next !== shift) {
      shift = next;
      content.style.marginTop = `${shift}px`;
    }
    return top - shift;
  }

  return {
    align,
    get endpoint() {
      return endpoint;
    },
    clear() {
      if (releaseFrame !== null) cancelAnimationFrame(releaseFrame);
      controller.abort();
      content.style.marginTop = '';
      range.style.height = '';
      delete range.dataset.dragging;
    },
  };
}
