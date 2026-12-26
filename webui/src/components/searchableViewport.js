import { optionKey } from './searchableOptions.js';

// Mount complete runs of up to 16 rows, retaining stable keys for live updates.
export function chunkOptions(sections) {
  const ungroupedSize = sections.reduce(
    (size, section) => size + (section.label ? 0 : section.items.length),
    0,
  );
  let ungroupedStart = 0;
  return sections.map((section, index) => {
    const chunks = [];
    const startOffset = section.label ? 0 : ungroupedStart;
    if (!section.label) ungroupedStart += section.items.length;
    for (let start = 0; start < section.items.length; start += 16) {
      const items = section.items.slice(start, start + 16);
      // A favorite toggle publishes fresh options in the same order. Keep the
      // measured height and mounted DOM for these same rows under the pointer.
      const key = JSON.stringify([
        index,
        section.label ?? null,
        items.map((row) => row.key ?? optionKey(row.option.value)),
      ]);
      chunks.push({
        key,
        items,
        heading: Boolean(section.label && !start),
        separated: Boolean(
          section.label && !start && sections[index - 1]?.label,
        ),
        start: startOffset + start,
      });
    }
    return {
      index,
      label: section.label,
      setSize: section.label ? section.items.length : ungroupedSize,
      chunks,
    };
  });
}

export function visibleSections(
  chunkSections,
  { viewportHeight, scrollOffset, chunkHeights, activeChunk },
) {
  const windows = [];
  const heightInView = viewportHeight || 200;
  let offset = 0;
  let skippedSections = 0;
  for (const { index, label, setSize, chunks } of chunkSections) {
    const parts = [];
    let skipped = 0;
    for (const chunk of chunks) {
      const height =
        chunkHeights.get(chunk.key) ??
        chunk.items.length * 32 + (chunk.heading ? 28 : 0);
      const end = offset + height;
      // Overscan one viewport to keep wheel and touch scrolling continuous.
      if (
        chunk === activeChunk ||
        (end >= scrollOffset - heightInView &&
          offset <= scrollOffset + 2 * heightInView)
      ) {
        if (skipped) parts.push({ key: 'gap-' + chunk.key, height: skipped });
        skipped = 0;
        parts.push({ key: chunk.key, chunk });
      } else {
        skipped += height;
      }
      offset = end;
    }
    if (!parts.length) {
      skippedSections += skipped;
      continue;
    }
    if (skippedSections) {
      windows.push({ key: 'gap-' + index, height: skippedSections });
      skippedSections = 0;
    }
    if (skipped) parts.push({ key: 'tail', height: skipped });
    windows.push({ key: 'section-' + index, label, setSize, parts });
  }
  if (skippedSections) windows.push({ key: 'tail', height: skippedSections });
  return windows;
}
