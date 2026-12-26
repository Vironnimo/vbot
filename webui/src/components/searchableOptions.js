import { optionDecorations } from '$lib/dropdownPanel.js';

export function optionKey(optionValue) {
  return `option:${optionValue}`;
}

export function groupKey(groupId) {
  return `group:${groupId}`;
}

export function normalizeOptions(items) {
  return items.map((option) => {
    if (typeof option === 'string') {
      return {
        value: option,
        label: option,
        searchText: option,
        searchKey: option.toLowerCase(),
        disabled: false,
        labelLead: '',
        ...optionDecorations(null),
      };
    }

    const label = option?.label ?? option?.value ?? '';
    const secondaryLabel = option?.secondaryLabel ?? '';
    const searchText =
      option?.searchText ?? `${label} ${secondaryLabel}`.trim();

    return {
      value: option?.value ?? '',
      label,
      disabled: Boolean(option?.disabled),
      // A leading part of `label` shown muted, e.g. a Model id's provider
      // path, so the rest of the label stands out.
      labelLead: labelLead(label, option?.labelLead),
      secondaryLabel,
      // Shown on the trigger in place of `label` while selected.
      triggerLabel: option?.triggerLabel ?? '',
      group: option?.group ?? '',
      searchText,
      searchKey: searchText.toLowerCase(),
      groupSearchKey: String(option?.group ?? '').toLowerCase(),
      // `{ active, toggle }`: the row offers a star next to its option.
      favorite: option?.favorite ?? null,
      ...optionDecorations(option),
    };
  });
}

function labelLead(label, lead) {
  return typeof lead === 'string' &&
    lead.length < label.length &&
    label.startsWith(lead)
    ? lead
    : '';
}

export function normalizeGroups(items) {
  const groups = (Array.isArray(items) ? items : [])
    .filter((group) => typeof group?.id === 'string' && group.id)
    .map((group) => [group.id, fallbackGroup(group.id, group)]);
  return new Map(groups);
}

function fallbackGroup(groupId, group = null) {
  return {
    id: groupId,
    label: group?.label ?? groupId,
    searchKey: String(group?.label ?? groupId).toLowerCase(),
    warning: typeof group?.warning === 'string' ? group.warning : '',
    ...optionDecorations(group),
  };
}

// One row per shown option and, in collapsible mode, one header row before
// each group's options; a closed group's options have no rows. While a
// search runs every group with a match is open and its header is only a
// label, so the arrow keys move through the matches alone.
export function buildTreeRows(
  items,
  { searching, expandedGroups, groupsById, listboxId },
) {
  const rows = [];
  const siblingCounts = Object.create(null);
  function addRow(row) {
    const parent = row.groupId || '';
    row.position = (siblingCounts[parent] ?? 0) + 1;
    siblingCounts[parent] = row.position;
    rows.push(row);
  }
  let openGroup = null;
  let lastGroup = null;
  items.forEach((option) => {
    const groupId = option.group;
    if (groupId && groupId !== lastGroup) {
      const expanded = searching || expandedGroups.includes(groupId);
      addRow({
        key: groupKey(groupId),
        kind: 'group',
        group: groupsById.get(groupId) ?? fallbackGroup(groupId),
        expanded,
        level: 1,
        navigable: !searching,
        domId: `${listboxId}-row-${rows.length}`,
      });
      openGroup = expanded ? groupId : null;
    }
    lastGroup = groupId;
    if (groupId && groupId !== openGroup) {
      return;
    }
    addRow({
      key: optionKey(option.value),
      kind: 'option',
      option,
      groupId,
      level: groupId ? 2 : 1,
      navigable: !option.disabled,
      domId: `${listboxId}-row-${rows.length}`,
    });
  });
  for (const row of rows) row.setSize = siblingCounts[row.groupId || ''];
  return rows;
}

export function filterOptions(items, query, { collapsibleGroups, groupsById }) {
  const normalizedQuery = query.trim().toLowerCase();

  if (!normalizedQuery) {
    return items;
  }

  // In collapsible mode a group's name matches all of its options.
  return items.filter(
    (option) =>
      option.searchKey.includes(normalizedQuery) ||
      (collapsibleGroups &&
        option.group &&
        (
          groupsById.get(option.group)?.searchKey ?? option.groupSearchKey
        ).includes(normalizedQuery)),
  );
}
