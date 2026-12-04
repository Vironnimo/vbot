import { existsSync, readFileSync, rmSync } from 'node:fs';
import { resolve } from 'node:path';
import { execFileSync } from 'node:child_process';
import { gunzipSync } from 'node:zlib';

import { afterEach, describe, expect, it } from 'vitest';

const webuiRoot = resolve(import.meta.dirname, '..', '..');
const projectRoot = resolve(webuiRoot, '..');
const fixtureRoot = resolve(
  projectRoot,
  'tests',
  'fixtures',
  'extension-pages',
);
const fixtureOwners = ['alpha', 'beta'];

function pageBuild(owner) {
  return resolve(fixtureRoot, owner, 'web');
}

afterEach(() => {
  for (const owner of fixtureOwners)
    rmSync(pageBuild(owner), { recursive: true, force: true });
});

describe('build-extension-pages', () => {
  it('emits each fixture with relative hashed assets and matching gzip variants', () => {
    execFileSync(process.execPath, ['scripts/build-extension-pages.mjs'], {
      cwd: webuiRoot,
      stdio: 'pipe',
    });

    for (const owner of fixtureOwners) {
      const build = pageBuild(owner);
      const html = readFileSync(resolve(build, 'page.html'), 'utf8');
      const imports = Array.from(
        html.matchAll(/(?:src|href)="\.\/assets\/([^"]+\.(?:js|css))"/g),
        (match) => match[1],
      );

      expect(imports).toEqual(
        expect.arrayContaining([
          expect.stringMatching(/\.js$/),
          expect.stringMatching(/\.css$/),
        ]),
      );
      expect(imports).toHaveLength(2);
      for (const asset of imports) {
        const path = resolve(build, 'assets', asset);
        const bytes = readFileSync(path);
        if (bytes.length >= 1024)
          expect(gunzipSync(readFileSync(path + '.gz')).equals(bytes)).toBe(
            true,
          );
      }
      expect(html).not.toMatch(/(?:src|href)="\/assets\//);
      const script = imports.find((asset) => asset.endsWith('.js'));
      expect(readFileSync(resolve(build, 'assets', script), 'utf8')).toContain(
        'vbot.extension.init',
      );
    }
    // Check the production page too: shared CSS must not import fonts that its
    // opaque-origin CSP blocks, and every bundled font must actually ship.
    const swarmBuild = resolve(projectRoot, 'resources/extensions/swarm/web');
    const swarmHtml = readFileSync(resolve(swarmBuild, 'page.html'), 'utf8');
    // Shared chunks can add stylesheets before the page stylesheet. Check the
    // complete initial CSS, including the fonts needed before any lazy view.
    const stylesheets = Array.from(
      swarmHtml.matchAll(/href="(\.\/assets\/[^"]+\.css)"/g),
      (match) => match[1],
    );
    const css = stylesheets
      .map((stylesheet) =>
        readFileSync(resolve(swarmBuild, stylesheet), 'utf8'),
      )
      .join('\n');
    expect(css).not.toMatch(/fonts\.(googleapis|gstatic)\.com/);
    expect(
      readFileSync(resolve(swarmBuild, 'fonts/OFL.txt'), 'utf8'),
    ).toContain('SIL OPEN FONT LICENSE');
    const fonts = [
      ...new Set(
        Array.from(
          css.matchAll(/url\((?:["']?)([^)"']+\.woff2)(?:["']?)\)/g),
          (match) => match[1],
        ),
      ),
    ];
    expect(fonts).toHaveLength(3);
    for (const font of fonts)
      expect(existsSync(resolve(swarmBuild, 'assets', font))).toBe(true);
  }, 30_000);
});
