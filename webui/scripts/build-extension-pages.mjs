import { existsSync, mkdtempSync, readdirSync, rmSync } from 'node:fs';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { build } from 'vite';
import {
  buildExtensionSdk,
  extensionSdkAliases,
  packExtensionSdk,
} from './extension-sdk.mjs';

const root = resolve(import.meta.dirname, '..', '..');
const roots = [
  resolve(root, 'resources', 'extensions'),
  resolve(root, 'tests', 'fixtures', 'extension-pages'),
];

const pages = roots.flatMap((parent) =>
  existsSync(parent)
    ? readdirSync(parent, { withFileTypes: true })
        .filter((item) => item.isDirectory())
        .map((item) => resolve(parent, item.name, 'ui', 'page.html'))
        .filter(existsSync)
    : [],
);

// Keep the SDK that Vite reads (including its build helper and font license)
// and the SDK we ship together, even if a standalone SDK rebuild is running.
const sdkDirectory = mkdtempSync(
  resolve(root, 'webui/node_modules/.vbot-extension-sdk-'),
);
try {
  buildExtensionSdk({ output: sdkDirectory });
  const { extensionPageConfig } = await import(
    pathToFileURL(resolve(sdkDirectory, 'build.mjs')).href
  );
  for (const entry of pages) {
    const ui = resolve(entry, '..');
    await build({
      ...extensionPageConfig({ entry, outDir: resolve(ui, '..', 'web') }),
      resolve: {
        alias: [
          ...extensionSdkAliases(sdkDirectory),
          { find: '$lib', replacement: resolve(root, 'webui', 'src', 'lib') },
          {
            find: 'svelte/internal/client',
            replacement: resolve(
              root,
              'webui',
              'node_modules',
              'svelte',
              'src',
              'internal',
              'client',
              'index.js',
            ),
          },
          {
            find: 'svelte/internal/disclose-version',
            replacement: resolve(
              root,
              'webui',
              'node_modules',
              'svelte',
              'src',
              'internal',
              'disclose-version.js',
            ),
          },
          {
            find: 'svelte/reactivity',
            replacement: resolve(
              root,
              'webui',
              'node_modules',
              'svelte',
              'src',
              'reactivity',
              'index-client.js',
            ),
          },
          {
            find: 'svelte',
            replacement: resolve(
              root,
              'webui',
              'node_modules',
              'svelte',
              'src',
              'index-client.js',
            ),
          },
        ],
      },
    });
  }

  packExtensionSdk({ directory: sdkDirectory });
} finally {
  rmSync(sdkDirectory, { recursive: true, force: true });
}
