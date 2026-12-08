import { existsSync, mkdtempSync, readdirSync, rmSync } from 'node:fs';
import { resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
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

export const extensionPageEntries = roots.flatMap((parent) =>
  existsSync(parent)
    ? readdirSync(parent, { withFileTypes: true })
        .filter((item) => item.isDirectory())
        .map((item) => resolve(parent, item.name, 'ui', 'page.html'))
        .filter(existsSync)
    : [],
);

export async function buildExtensionPages(sdkDirectory, pages) {
  const { extensionPageConfig } = await import(
    /* @vite-ignore */ pathToFileURL(resolve(sdkDirectory, 'build.mjs')).href
  );
  for (const { entry, outDir } of pages) {
    await build({
      ...extensionPageConfig({ entry, outDir }),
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
}

if (
  process.argv[1] &&
  fileURLToPath(import.meta.url) === resolve(process.argv[1])
) {
  // Compile and package from the same private SDK even during a standalone SDK rebuild.
  const sdkDirectory = mkdtempSync(
    resolve(root, 'webui/node_modules/.vbot-extension-sdk-'),
  );
  try {
    buildExtensionSdk({ output: sdkDirectory });
    const pages = extensionPageEntries.map((entry) => ({
      entry,
      outDir: resolve(entry, '..', '..', 'web'),
    }));
    await buildExtensionPages(sdkDirectory, pages);
    packExtensionSdk({ directory: sdkDirectory });
  } finally {
    rmSync(sdkDirectory, { recursive: true, force: true });
  }
}
