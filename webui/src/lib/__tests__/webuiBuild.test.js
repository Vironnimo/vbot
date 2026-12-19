import { describe, expect, it, vi } from 'vitest';

import { isWebuiOutdated } from '../webuiBuild.js';
import { webuiBuildIdentity } from '../../../scripts/webui-build-identity.mjs';

it('stamps a deterministic identity for the unstamped page and emitted files', () => {
  function stamp(source, chunk = 'app-a.js') {
    const page = { type: 'asset', source };
    const emitFile = vi.fn();
    webuiBuildIdentity().generateBundle.handler.call(
      { emitFile },
      {},
      { 'index.html': page, [chunk]: { type: 'chunk' } },
    );
    const id = JSON.parse(emitFile.mock.calls[0][0].source).build_id;
    expect(page.source).toContain(`content="${id}"`);
    return id;
  }
  const html = '<head><title>vBot</title></head>';
  expect(stamp(new TextEncoder().encode(html))).toBe(stamp(html));
  expect(stamp(html.replace('vBot', 'Other'))).not.toBe(stamp(html));
  expect(stamp(html, 'app-b.js')).not.toBe(stamp(html));
});

describe('isWebuiOutdated', () => {
  it.each([
    ['a page without a build id', null, 'served', false],
    ['the build the server serves', 'same', 'same', false],
    ['another build than the server serves', 'loaded', 'served', true],
    ['a server that names no build', 'loaded', null, false],
  ])('judges %s', async (_label, loaded, served, outdated) => {
    const getServedBuild = vi.fn().mockResolvedValue(served);

    await expect(isWebuiOutdated(getServedBuild, loaded)).resolves.toBe(
      outdated,
    );
    expect(getServedBuild).toHaveBeenCalledTimes(loaded === null ? 0 : 1);
  });
});
