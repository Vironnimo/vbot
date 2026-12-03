// Markdown rendering cost of a streamed assistant message.
//
// A mixed Markdown stream appends 100 characters at a time through one mounted
// renderer, which retains completed blocks for that message. A final-render
// operation parses the complete source once. Both exercise the production
// renderer without retaining drafts in the shared finished-document cache.
import { bench } from 'vitest';

import {
  createMarkdownStreamRenderer,
  renderMarkdownStreamingDocument,
} from '../markdown.js';
import {
  benchName,
  benchOptions,
  createRandom,
  markdownText,
} from './benchSupport.js';

const CHUNK_CHARS = 100;
const SIZES = [
  ['2k', 2_000],
  ['20k', 20_000],
];

let nonce = 0;

function uniqueSource(source) {
  nonce += 1;
  return `Draft ${nonce}\n\n${source}`;
}

for (const [label, size] of SIZES) {
  const source = markdownText(createRandom(size), size);
  const chunks = Math.ceil(source.length / CHUNK_CHARS);

  bench(
    benchName(`markdown.stream[${label}]`, {
      items: chunks,
      unit: 'chunk',
      chars: source.length,
      chunk_chars: CHUNK_CHARS,
    }),
    () => {
      const render = createMarkdownStreamRenderer();
      const streamed = uniqueSource(source);
      const start = streamed.length - source.length;
      for (let end = start + CHUNK_CHARS; ; end += CHUNK_CHARS) {
        render(streamed.slice(0, end));
        if (end >= streamed.length) break;
      }
    },
    benchOptions(),
  );

  bench(
    benchName(`markdown.render_final[${label}]`, { chars: source.length }),
    () => {
      renderMarkdownStreamingDocument(uniqueSource(source));
    },
    benchOptions(),
  );
}
// A long unfinished fence has blank lines inside one block. Measure it
// separately from the mixed prose workload with its short closed fences.
const openFence = '```js\n' + 'const thing = 12;\n\n'.repeat(1300);
const fenceChunk = 400;
bench(
  benchName('markdown.stream_open_fence[25k]', {
    items: Math.ceil(openFence.length / fenceChunk),
    unit: 'chunk',
    chars: openFence.length,
    chunk_chars: fenceChunk,
  }),
  () => {
    const render = createMarkdownStreamRenderer();
    for (
      let end = fenceChunk;
      end < openFence.length + fenceChunk;
      end += fenceChunk
    ) {
      render(openFence.slice(0, end));
    }
  },
  benchOptions(),
);
