import { createAppSelection } from '../selection.svelte.js';
import { createAppChatNavigation } from '../chatNavigation.svelte.js';
import { createNavigator } from '$lib/navigation.svelte.js';

export function createSelectionHarness() {
  let selection;
  const dispose = $effect.root(() => {
    selection = createAppSelection({});
  });
  return { selection, dispose };
}

export function createChatNavigationHarness(selection) {
  const navigator = createNavigator({
    defaultView: 'chat',
    browserHistory: null,
    browserWindow: null,
  });
  let chat;
  const dispose = $effect.root(() => {
    navigator.start();
    chat = createAppChatNavigation({ navigator, selection });
    return () => navigator.destroy();
  });
  return { chat, navigator, dispose };
}
