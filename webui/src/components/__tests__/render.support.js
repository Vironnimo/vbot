import { setImmediate } from 'node:timers/promises';
import { flushSync } from 'svelte';

// Let immediately resolved RPCs and the resulting Svelte updates finish in
// one turn. Lazy imports and timers may still require another turn.
export async function waitForCondition(check, attempts = 20, delayMs = 0) {
  for (let index = 0; index < attempts; index += 1) {
    if (index === 0 && !delayMs) await setImmediate();
    else await new Promise((resolve) => setTimeout(resolve, delayMs));
    flushSync();
    if (check()) return;
  }

  throw new Error(`Timed out waiting for ${check}`);
}
