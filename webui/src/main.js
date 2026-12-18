import { mount } from 'svelte';
import { isQuickChatWindow } from './lib/desktopBridge.js';
import App from './App.svelte';
import AccessGate from './components/access/AccessGate.svelte';

// Only Desktop's second window supplies the private Quick Chat bridge. Keep
// its Chat independent of the main window's selection, navigation and dialogs.
mount(AccessGate, {
  target: document.getElementById('app'),
  props: isQuickChatWindow()
    ? { loadApp: () => import('./components/chat/QuickChat.svelte') }
    : { App },
});
