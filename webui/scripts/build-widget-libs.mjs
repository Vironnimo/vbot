// These classic scripts run inside an opaque-origin widget, separately from the app.
import { createHash } from 'node:crypto';
import { mkdir, readFile, readdir, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { gzipSync } from 'node:zlib';
import { build } from 'vite';

const root = path.resolve(import.meta.dirname, '..');
const dist = path.join(root, 'dist');
const assets = path.join(dist, 'assets', 'widgets');
await mkdir(assets, { recursive: true });
const manifest = {};
async function publish(name, content, extension = '.js') {
  const hash = createHash('sha256').update(content).digest('hex').slice(0, 8);
  const filename = name + '-' + hash + extension;
  await writeFile(path.join(assets, filename), content);
  if (extension === '.js')
    await writeFile(path.join(assets, filename + '.gz'), gzipSync(content));
  manifest[name] = filename;
}
const result = await build({
  configFile: false,
  build: {
    write: false,
    lib: {
      entry: path.join(root, 'src/widgets/chart.js'),
      name: 'vbotChart',
      formats: ['iife'],
    },
    minify: 'terser',
  },
});
await publish(
  'chart',
  result[0].output.find((item) => item.type === 'chunk').code,
);
await publish(
  'mermaid',
  await readFile(path.join(root, 'node_modules/mermaid/dist/mermaid.min.js')),
);
await publish(
  'icons',
  await readFile(path.join(root, 'node_modules/lucide/dist/umd/lucide.min.js')),
);
// The chat's own typeface, the default for widget text.
await publish(
  'font',
  await readFile(path.join(root, 'src/styles/fonts/geist-sans-variable.woff2')),
  '.woff2',
);
await writeFile(
  path.join(dist, 'widget-libraries.json'),
  JSON.stringify(manifest),
);

// Include the licenses of the distributed JS and its dependencies in offline installations.
const lock = JSON.parse(
  await readFile(path.join(root, 'package-lock.json'), 'utf8'),
);
const notices = [];
for (const [dir, pkg] of Object.entries(lock.packages)) {
  if (!dir || pkg.dev || pkg.link) continue;
  const installed = path.join(root, dir);
  let files;
  try {
    files = await readdir(installed, { withFileTypes: true });
  } catch (error) {
    if (pkg.optional && error.code === 'ENOENT') continue;
    throw error;
  }
  const licenses = files.filter(
    (file) =>
      file.isFile() &&
      /^(licen[sc]e|copying|notice|third.party.notices)([._-]|$)/i.test(
        file.name,
      ),
  );
  const name = dir.slice(
    dir.lastIndexOf('node_modules/') + 'node_modules/'.length,
  );
  notices.push(
    name + ' ' + pkg.version + ' (' + (pkg.license || 'see notice') + ')',
  );
  for (const file of licenses)
    notices.push(await readFile(path.join(installed, file.name), 'utf8'));
}
await writeFile(
  path.join(assets, 'third-party-notices.txt'),
  notices.join('\n\n'),
);
