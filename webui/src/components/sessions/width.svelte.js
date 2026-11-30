// The Session list's width: one preference every Chat area's drawer shares,
// so resizing one list resizes the other's too.
import { createPaneWidth } from '../../lib/paneWidth.svelte.js';

export const sessionListWidth = createPaneWidth({
  key: 'vbot.chat.sessionListWidth',
  bounds: { min: 220, default: 260, max: 480 },
});
