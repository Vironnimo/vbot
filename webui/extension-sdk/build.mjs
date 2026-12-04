import { Buffer } from 'node:buffer';
import { readFileSync } from 'node:fs';
import { dirname, isAbsolute, relative, resolve, sep } from 'node:path';
import { fileURLToPath } from 'node:url';
import { gzipSync } from 'node:zlib';
import { svelte } from '@sveltejs/vite-plugin-svelte';

/** Build a portable page with the same Svelte and asset policy as bundled pages. */
export function extensionPageConfig({
  entry = 'ui/page.html',
  outDir = 'web',
} = {}) {
  const absoluteEntry = resolve(entry);
  const absoluteOutput = resolve(outDir);
  const entryFromOutput = relative(absoluteOutput, absoluteEntry);
  if (
    !isAbsolute(entryFromOutput) &&
    entryFromOutput !== '..' &&
    !entryFromOutput.startsWith(`..${sep}`)
  )
    throw new Error('Extension build output must not contain its source entry');
  return {
    root: dirname(absoluteEntry),
    base: './',
    plugins: [
      svelte({
        // Keep SDK component CSS hashes stable across package install paths
        // and the private SDK snapshots used by bundled page builds.
        dynamicCompileOptions({ filename }) {
          if (resolve(filename).startsWith(import.meta.dirname + sep))
            return { rootDir: import.meta.dirname };
        },
      }),
      {
        name: 'vbot-extension-font-license',
        generateBundle() {
          this.emitFile({
            type: 'asset',
            fileName: 'fonts/OFL.txt',
            source: readFileSync(
              fileURLToPath(new URL('./dist/fonts/OFL.txt', import.meta.url)),
            ),
          });
        },
      },
      {
        name: 'vbot-precompress-extension-assets',
        generateBundle: {
          order: 'post',
          handler(_options, bundle) {
            for (const [fileName, asset] of Object.entries(bundle)) {
              if (!/^assets\/[^/]+-[A-Za-z0-9_-]{8}\.(js|css)$/.test(fileName))
                continue;
              const source = asset.type === 'chunk' ? asset.code : asset.source;
              const size = Buffer.byteLength(source);
              if (size < 1024) continue;
              const compressed = gzipSync(source);
              if (compressed.length < size)
                this.emitFile({
                  type: 'asset',
                  fileName: fileName + '.gz',
                  source: compressed,
                });
            }
          },
        },
      },
    ],
    publicDir: false,
    build: {
      outDir: absoluteOutput,
      emptyOutDir: true,
      copyPublicDir: false,
      minify: 'terser',
      rolldownOptions: { input: absoluteEntry },
    },
  };
}
