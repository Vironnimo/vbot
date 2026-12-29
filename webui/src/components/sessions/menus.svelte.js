import { tick } from 'svelte';
import { computePanelPosition } from '$lib/dropdownPanel.js';
import { t } from '$lib/i18n.js';
import { sessionActivityKey } from '$lib/sessionActivity.js';
import { contextMenuAnchor } from '../ui/contextMenu.js';
import { createSessionActions } from './actions.svelte.js';
import { asText } from './presentation.js';

// The drawer and Recent Sessions share the menu and action lifecycles. Each
// list supplies its own refresh and the Chat area to notify after a change.
export function createSessionRowMenu(context) {
  const actions = createSessionActions(context);
  let current = $state.raw(null);
  const addressOf = (session) =>
    session.agent_address || asText(context.agentId);
  const keyFor = (session) =>
    sessionActivityKey(addressOf(session), session.id);

  // Project group menus in the drawer use the same ContextMenu.
  function open(menu) {
    context.closeFilterMenu?.();
    current = menu;
  }

  function openRow(session, event) {
    if (event.defaultPrevented) return;
    event.preventDefault();
    const { otherArea } = context;
    const openElsewhere = otherArea
      ? [
          {
            id: 'open-in-other-area',
            label: otherArea.label,
            group: 'open',
            onSelect: () =>
              otherArea.open({
                agentAddress: addressOf(session),
                sessionId: session.id,
                subAgent: session.is_subagent_session === true,
              }),
          },
        ]
      : [];

    open({
      rowKey: keyFor(session),
      ...contextMenuAnchor(event),
      label: t('sessions.actions'),
      items: [
        ...openElsewhere,
        {
          id: 'pin',
          label: session.pinned_at ? t('sessions.unpin') : t('sessions.pin'),
          onSelect: () => actions.togglePin(session),
        },
        {
          id: 'rename',
          label: t('sessions.rename'),
          onSelect: () => actions.startRename(session),
        },
        {
          id: 'compaction-policy',
          label: t('sessions.compactionPolicy'),
          onSelect: () => actions.startPolicyEdit(session),
        },
        {
          id: 'delete',
          label: t('sessions.delete'),
          danger: true,
          group: 'delete',
          onSelect: () => actions.requestDelete(session),
        },
      ],
    });
  }

  return {
    actions,
    keyFor,
    isEditing: (session) =>
      actions.editingSessionId === session.id &&
      actions.editingAgentAddress === addressOf(session),
    get current() {
      return current;
    },
    open,
    openRow,
    close() {
      current = null;
    },
  };
}

// The filter dropdown of the drawer header: a portaled panel of toggles,
// positioned below its trigger. Row actions use the shared ContextMenu.
export function createSessionMenus() {
  let filterMenuOpen = $state(false);

  let filterMenuTriggerElement = $state(null);

  let filterMenuElement = $state(null);

  let filterMenuStyle = $state('visibility: hidden;');

  let filterMenuPlacement = $state('bottom');

  const SESSION_FILTER_MENU_WIDTH = 230;

  const toggleFilterMenu = async (triggerElement) => {
    if (filterMenuOpen) {
      closeFilterMenu();
      return;
    }

    filterMenuOpen = true;
    filterMenuTriggerElement = triggerElement;
    filterMenuStyle = 'visibility: hidden;';
    await tick();
    updateFilterMenuPosition();
  };

  const closeFilterMenu = () => {
    filterMenuOpen = false;
    filterMenuTriggerElement = null;
    filterMenuElement = null;
    filterMenuStyle = 'visibility: hidden;';
    filterMenuPlacement = 'bottom';
  };

  const updateFilterMenuPosition = () => {
    if (!filterMenuOpen || !filterMenuTriggerElement || !filterMenuElement) {
      return;
    }

    const panelRect = filterMenuElement.getBoundingClientRect();
    const { placement, left, width, verticalRule, optionsMaxHeight } =
      computePanelPosition(filterMenuTriggerElement, {
        contentHeight: filterMenuElement.scrollHeight || panelRect.height,
        panelWidth: panelRect.width || SESSION_FILTER_MENU_WIDTH,
        horizontalAlign: 'end',
      });

    filterMenuPlacement = placement;
    filterMenuStyle = [
      `left: ${left}px`,
      verticalRule,
      `width: ${width}px`,
      `max-height: ${optionsMaxHeight}px`,
    ].join('; ');
  };
  return {
    get filterMenuOpen() {
      return filterMenuOpen;
    },
    set filterMenuOpen(value) {
      filterMenuOpen = value;
    },
    get filterMenuElement() {
      return filterMenuElement;
    },
    set filterMenuElement(value) {
      filterMenuElement = value;
    },
    get filterMenuStyle() {
      return filterMenuStyle;
    },
    set filterMenuStyle(value) {
      filterMenuStyle = value;
    },
    get filterMenuPlacement() {
      return filterMenuPlacement;
    },
    set filterMenuPlacement(value) {
      filterMenuPlacement = value;
    },
    get toggleFilterMenu() {
      return toggleFilterMenu;
    },
    get closeFilterMenu() {
      return closeFilterMenu;
    },
  };
}
