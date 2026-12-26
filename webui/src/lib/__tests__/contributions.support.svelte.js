import { createAppSetup } from '../../app/setup.svelte.js';

// Exercise the shared startup and layout Settings read in its Svelte scope.
export function createLayoutSetup() {
  let setup;
  const dispose = $effect.root(() => {
    setup = createAppSetup({ modelsRefreshToken: 0, setupRefreshToken: 0 });
    return () => setup.destroy();
  });
  return { setup, dispose };
}
