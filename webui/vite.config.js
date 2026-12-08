import { Buffer } from 'node:buffer';
import path from 'node:path';
import { gzipSync } from 'node:zlib';

import { svelte } from '@sveltejs/vite-plugin-svelte';
import { defineConfig } from 'vite';
import { configDefaults } from 'vitest/config';

import { webuiBuildIdentity } from './scripts/webui-build-identity.mjs';
import { extensionSdkAliases } from './scripts/extension-sdk.mjs';

// These tests use native build plugins, load jsdom themselves, or pass DOM File
// objects across a realm boundary. Run them in their own Node processes.
const processTests = [
  'scripts/**/*.test.js',
  'src/widgets/**/*.test.js',
  'src/components/skills/__tests__/SkillInstallDialog.test.js',
  'src/components/ui/__tests__/FileDropZone.test.js',
];

export default defineConfig(() => {
  const shellModules = new Set();
  return {
    plugins: [
      svelte(),
      webuiBuildIdentity(),
      {
        name: 'group-webui-shell',
        apply: 'build',
        buildEnd() {
          shellModules.clear();
          const visit = (id) => {
            if (shellModules.has(id)) return;
            shellModules.add(id);
            this.getModuleInfo(id)?.importedIds.forEach(visit);
          };
          visit(
            path
              .resolve(import.meta.dirname, 'src/main.js')
              .replaceAll('\\', '/'),
          );
        },
      },
      {
        name: 'precompress-webui-assets',
        apply: 'build',
        generateBundle: {
          order: 'post',
          handler(_options, bundle) {
            for (const [fileName, asset] of Object.entries(bundle)) {
              if (!/^assets\/.+\.(js|css)$/.test(fileName)) continue;
              const source = asset.type === 'chunk' ? asset.code : asset.source;
              if (Buffer.byteLength(source) < 1024) continue;
              this.emitFile({
                type: 'asset',
                fileName: fileName + '.gz',
                source: gzipSync(source),
              });
            }
          },
        },
      },
    ],
    resolve: {
      alias: [
        ...extensionSdkAliases(),
        {
          find: '$lib',
          replacement: path.resolve(import.meta.dirname, 'src/lib'),
        },
      ],
    },
    test: {
      alias: [
        {
          // Vitest runs in Node, but our Svelte state models are browser code.
          find: /^svelte\/reactivity$/,
          replacement: path.resolve(
            import.meta.dirname,
            'node_modules/svelte/src/reactivity/index-client.js',
          ),
        },
      ],
      setupFiles: ['src/__tests__/environment.support.js'],
      // Recycle VM workers between test files before retained modules turn
      // the startup savings into memory pressure on development machines.
      vmMemoryLimit: '384MB',
      projects: [
        {
          extends: true,
          test: {
            name: 'webui',
            // Reuse the jsdom module in each worker. Test files still have
            // their own VM, window, module state, and mocks.
            pool: 'vmForks',
            exclude: [...configDefaults.exclude, ...processTests],
          },
        },
        {
          extends: true,
          test: { name: 'node-process', pool: 'forks', include: processTests },
        },
      ],
    },
    build: {
      chunkSizeWarningLimit: 800,
      minify: 'terser',
      rolldownOptions: {
        output: {
          // Third-party code lives in its own chunks so app releases no longer
          // invalidate the browser cache for unchanged libraries. markdown-it
          // gets a dedicated chunk because it is the largest library and only
          // grows with markdown features, never with app code. The @xterm and
          // tldts packages match no group on purpose: they are loaded through
          // dynamic import() and must remain separate on-demand chunks. Other
          // libraries are grouped by their actual consumers so a lazy view's
          // dependency (such as Cron's cronstrue) stays out of startup imports.
          codeSplitting: {
            groups: [
              {
                // Group the shell by its actual static imports. Shared primitives
                // otherwise become one tiny request per set of lazy consumers.
                name: (id) => {
                  if (!shellModules.has(id)) return null;
                  return id.includes('/node_modules/')
                    ? 'shell-vendor'
                    : 'shell';
                },
                priority: 15,
                includeDependenciesRecursively: false,
              },
              {
                name: 'markdown',
                test: /[\\/]node_modules[\\/](markdown-it|linkify-it|mdurl|uc\.micro|entities)[\\/]/,
                minSize: 0,
                entriesAware: true,
                priority: 20,
              },
              {
                name: 'vendor',
                test: /[\\/]node_modules[\\/](?!@xterm[\\/]|tldts(-core)?[\\/])/,
                minSize: 0,
                entriesAware: true,
                priority: 10,
              },
            ],
          },
        },
      },
    },
  };
});
