import { mount } from 'svelte';
import { isQuickChatWindow } from './lib/clientIdentity.js';
import App from './App.svelte';
import AccessGate from './components/access/AccessGate.svelte';

// The access gate mounts the app once the server lets this page in.
function start(Component) {
  mount(AccessGate, {
    target: document.getElementById('app'),
    props: { App: Component },
  });
}

// Only Desktop's second window supplies the private Quick Chat bridge. Keep
// its Chat independent of the main window's selection, navigation and dialogs.
if (isQuickChatWindow()) {
  import('./components/chat/QuickChat.svelte').then(({ default: QuickChat }) =>
    start(QuickChat),
  );
} else {
  start(App);
}
