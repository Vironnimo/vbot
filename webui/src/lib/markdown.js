import markdownit from 'markdown-it';
import { reasoningMarkdownSource } from './markdown/reasoning.js';

export { reasoningMarkdownSource };

const md = markdownit({
  html: false,
  // Chat output is conversational: a single newline is an intentional line
  // break ("one number per line" lists), not a soft wrap to collapse.
  breaks: true,
  linkify: true,
  typographer: false,
});

// In prose, link only complete HTTP(S) URLs. Explicit Markdown can also
// name a page or a local reference, but cannot launch a protocol handler.
md.linkify
  .set({ fuzzyLink: false, fuzzyEmail: false, fuzzyIP: false })
  .add('ftp:', null)
  .add('//', null)
  .add('mailto:', null);

const defaultValidate = md.validateLink;
md.validateLink = (href) =>
  defaultValidate(href) &&
  !/^[/\\]{2}/.test(href) &&
  (!/^[a-z][a-z\d.+-]*:/i.test(href) || /^https?:\/\//i.test(href));

// Cached and streaming Markdown never carry a loadable image source. The
// mounted view has the message's verified files and the user's load gesture.
const renderImage = md.renderer.rules.image;
md.renderer.rules.image = (tokens, idx, options, env, self) => {
  const token = tokens[idx];
  token.attrs[token.attrIndex('src')][0] = 'data-markdown-image';
  return renderImage(tokens, idx, options, env, self);
};

md.renderer.rules.fence = (tokens, idx, _options, env) => {
  const token = tokens[idx];
  const codeBlocks = Array.isArray(env?.codeBlocks) ? env.codeBlocks : null;
  const codeBlockIndex = (env?.codeOffset ?? 0) + (codeBlocks?.length ?? -1);
  const language =
    fenceLanguage(token.info) || env?.plainLanguageLabel || 'text';

  // A fence's source map covers the opening marker, body lines and any
  // closing marker. Only a fence still open at the stream's end withholds
  // copying. The block parser accounts for lists and blockquotes here too.
  const unfinished =
    env?.streamEnd &&
    token.map[1] === env.streamEnd.lines &&
    (token.map[1] - token.map[0] !== lineCount(token.content) + 2 ||
      !env.streamEnd.lastLine.trimEnd().endsWith(token.markup));
  const copyable = Boolean(codeBlocks) && !unfinished;
  codeBlocks?.push({ text: token.content, copyable });
  return codeBlockHtml({
    content: token.content,
    language,
    codeBlockIndex,
    copyable,
  });
};

const defaultLinkOpenRender =
  md.renderer.rules['link_open'] ||
  ((tokens, idx, options, _env, self) =>
    self.renderToken(tokens, idx, options));

md.renderer.rules['link_open'] = (tokens, idx, options, env, self) => {
  tokens[idx].attrSet('target', '_blank');
  tokens[idx].attrSet('rel', 'noopener noreferrer');
  return defaultLinkOpenRender(tokens, idx, options, env, self);
};

// GitHub task list items ("- [ ] open", "- [x] done") start with a read-only
// check box. As in GFM, the marker opens the item's first paragraph and text
// follows it. A disabled checkbox carries the state for assistive technology;
// it stays visually hidden next to the box markdown.css paints in the app's
// Checkbox style.
const TASK_MARKER = /^\[([ xX])\][ \t]+/;
const TASK_CHECK =
  '<svg viewBox="0 0 12 12"><path d="M2.5 6.2 5 8.6l4.5-5.2"/></svg>';

md.core.ruler.push('task_lists', (state) => {
  const { tokens } = state;
  for (let index = 2; index < tokens.length; index += 1) {
    const item = tokens[index - 2];
    const first = tokens[index].children?.[0];
    if (
      tokens[index].type !== 'inline' ||
      tokens[index - 1].type !== 'paragraph_open' ||
      item.type !== 'list_item_open' ||
      first?.type !== 'text'
    )
      continue;
    const marker = TASK_MARKER.exec(first.content);
    if (!marker) continue;
    const done = marker[1] !== ' ';
    first.content = first.content.slice(marker[0].length);
    const box = new state.Token('html_inline', '', 0);
    box.content =
      `<input class="md-task__input" type="checkbox" disabled${done ? ' checked' : ''}>` +
      `<span class="md-task__box" aria-hidden="true">${done ? TASK_CHECK : ''}</span>`;
    tokens[index].children.unshift(box);
    item.attrJoin('class', 'md-task');
  }
});

// Only finished text belongs in the shared cache. A growing answer has a new
// source at every flush; retaining those prefixes keeps hundreds of obsolete
// documents alive. Mounted MarkdownContent instances own their current render.
// Bound both entry count and retained UTF-16 text bytes, including source keys,
// so a few very large finished messages cannot monopolize either cache.
const RENDER_CACHE_LIMIT = 300;
const RENDER_CACHE_BYTES = 4 * 1024 * 1024;
const renderCache = createTextCache();
const linkifiedTextCache = createTextCache();

function createTextCache() {
  const entries = new Map();
  let bytes = 0;
  return {
    get(key) {
      const entry = entries.get(key);
      if (!entry) return undefined;
      entries.delete(key);
      entries.set(key, entry);
      return entry.value;
    },
    set(key, value, textLength) {
      const size = 2 * (key.length + textLength);
      if (size > RENDER_CACHE_BYTES) return;
      bytes -= entries.get(key)?.size ?? 0;
      entries.delete(key);
      entries.set(key, { value, size });
      bytes += size;
      while (entries.size > RENDER_CACHE_LIMIT || bytes > RENDER_CACHE_BYTES) {
        const oldest = entries.keys().next().value;
        bytes -= entries.get(oldest).size;
        entries.delete(oldest);
      }
    },
  };
}

function cachedRenderDocument(src, plainLanguageLabel) {
  const cacheKey = `${plainLanguageLabel}\u0000${src}`;
  const cached = renderCache.get(cacheKey);
  if (cached !== undefined) return cached;

  const document = renderDocument(src, plainLanguageLabel);
  renderCache.set(
    cacheKey,
    document,
    document.html.length +
      document.codeBlocks.reduce(
        (length, block) => length + block.text.length,
        0,
      ),
  );
  return document;
}

function renderDocument(
  src,
  plainLanguageLabel,
  codeOffset = 0,
  streamEnd = null,
) {
  const codeBlocks = [];
  return {
    html: md.render(src, {
      codeBlocks,
      plainLanguageLabel,
      codeOffset,
      streamEnd,
    }),
    codeBlocks,
  };
}

function escapeHtml(value) {
  return value
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');
}

function fenceLanguage(info) {
  return typeof info === 'string' ? (info.trim().split(/\s+/)[0] ?? '') : '';
}

function codeBlockHtml({ content, language, codeBlockIndex, copyable }) {
  const copySlot = copyable
    ? `<span class="msg-code__copy-slot" data-markdown-code-index="${codeBlockIndex}"></span>`
    : '';

  return (
    '<div class="msg-code">' +
    '<div class="msg-code__header">' +
    `<span class="msg-code__language">${escapeHtml(language)}</span>` +
    copySlot +
    '</div>' +
    `<pre><code>${escapeHtml(content)}</code></pre>` +
    '</div>\n'
  );
}

function lineCount(text) {
  let count = text && !text.endsWith('\n') ? 1 : 0;
  for (let i = text.indexOf('\n'); i >= 0; i = text.indexOf('\n', i + 1))
    count++;
  return count;
}

export function renderMarkdownDocument(
  src,
  { plainLanguageLabel = 'text' } = {},
) {
  if (!src) return { html: '', codeBlocks: [] };
  return cachedRenderDocument(src, plainLanguageLabel);
}

export function renderMarkdown(src, options) {
  return renderMarkdownDocument(src, options).html;
}

// Locate headings in a text preview without rendering the file. Parse blocks
// once for source lines, fences and link definitions, then only the headings
// need inline parsing to discard Markdown formatting and link destinations.
export function markdownHeadingLine(source, heading, truncated) {
  const target = heading.toLowerCase().normalize();
  const env = {};
  const blocks = [];
  let text = source.replace(/\r\n?/g, '\n');
  // At the byte limit, a partial title could match a different section.
  if (truncated) text = text.slice(0, text.lastIndexOf('\n') + 1);
  md.block.parse(text, md, env, blocks);
  const used = new Map();
  for (let i = 0; i < blocks.length; i++) {
    if (blocks[i].type !== 'heading_open') continue;
    const [inline] = md.parseInline(blocks[i + 1].content, env);
    const base = md.renderer
      .renderInlineAsText(inline.children, md.options, env)
      .toLowerCase()
      .normalize()
      .replace(/[^\p{L}\p{M}\p{N}_\s-]/gu, '')
      .replace(/\s/g, '-');
    // Number repeated headings, including collisions with literal suffixes.
    let slug = base;
    while (used.has(slug)) {
      const next = used.get(base) + 1;
      used.set(base, next);
      slug = base + '-' + next;
    }
    if (slug === target) return blocks[i].map[0] + 1;
    used.set(slug, 0);
  }
  return null;
}

function plainTextCodeRanges(src) {
  const ranges = [];
  let openingMarker = null;

  for (const markerMatch of src.matchAll(/`+|~{3,}/g)) {
    const marker = markerMatch[0];
    if (!openingMarker) {
      openingMarker = {
        character: marker[0],
        length: marker.length,
        index: markerMatch.index,
      };
      continue;
    }

    if (
      marker[0] === openingMarker.character &&
      marker.length >= openingMarker.length
    ) {
      ranges.push({
        start: openingMarker.index,
        end: markerMatch.index + marker.length,
      });
      openingMarker = null;
    }
  }

  if (openingMarker) {
    ranges.push({ start: openingMarker.index, end: src.length });
  }
  return ranges;
}

export function linkifiedTextSegments(src) {
  if (!src) return [];

  const cached = linkifiedTextCache.get(src);
  if (cached !== undefined) return cached;

  const codeRanges = plainTextCodeRanges(src);
  const matches = (md.linkify.match(src) ?? []).filter(
    (match) =>
      md.validateLink(match.url) &&
      !codeRanges.some(
        (range) => match.index >= range.start && match.index < range.end,
      ),
  );
  const segments = [];
  let cursor = 0;

  for (const match of matches) {
    if (match.index > cursor) {
      segments.push({ text: src.slice(cursor, match.index), href: null });
    }
    segments.push({ text: match.raw, href: match.url });
    cursor = match.lastIndex;
  }

  if (cursor < src.length) {
    segments.push({ text: src.slice(cursor), href: null });
  }

  linkifiedTextCache.set(
    src,
    segments,
    segments.reduce(
      (length, segment) =>
        length + segment.text.length + (segment.href?.length ?? 0),
      0,
    ),
  );
  return segments;
}

export function renderReasoningMarkdownDocument(src, options) {
  return renderMarkdownDocument(reasoningMarkdownSource(src), options);
}

export function renderReasoningMarkdownStreamingDocument(src, options) {
  return renderMarkdownStreamingDocument(reasoningMarkdownSource(src), options);
}

// At the start of a top-level block the opening marker and its info line
// are enough to render an unfinished fence. Its body is literal text until
// a matching close, even across blank lines and shorter or different fences.
const OPEN_FENCE = /^( {0,3})(`{3,}|~{3,})([^\n]*)(?:\n|$)/;
const CLOSE_FENCE = /(?:^|\n) {0,3}(`{3,}|~{3,})[ \t]*(?=\n|$)/g;
const CODE_INDENT = [null, /(^|\n) /g, /(^|\n) {1,2}/g, /(^|\n) {1,3}/g];

function openFenceDocument(source, plainLanguageLabel) {
  const open = OPEN_FENCE.exec(source);
  if (!open || source.includes('\r') || source.includes('\0')) return null;
  const [, indent, marker, info] = open;
  if (marker[0] === '`' && info.includes('`')) return null;
  let content = source.slice(open[0].length);
  // The block parser leaves an unterminated line of only spaces or tabs
  // out of the code body until it receives more text or a newline.
  if (content.endsWith(' ') || content.endsWith('\t')) {
    const lastLine = content.lastIndexOf('\n') + 1;
    if (/^[ \t]+$/.test(content.slice(lastLine)))
      content = content.slice(0, lastLine);
  }
  if (content.includes(marker)) {
    for (const close of content.matchAll(CLOSE_FENCE)) {
      if (close[1][0] === marker[0] && close[1].length >= marker.length)
        return null;
    }
  }
  if (indent.length) {
    // A leading tab can straddle the dedent column. Let the parser expand it.
    if (content.includes('\t')) return null;
    content = content.replace(CODE_INDENT[indent.length], '$1');
  }
  return {
    html: codeBlockHtml({
      content,
      language: fenceLanguage(info) || plainLanguageLabel,
      copyable: false,
    }),
    codeBlocks: [{ text: content, copyable: false }],
  };
}

// Blank lines inside lists, blockquotes and fences belong to their container.
// Ask the block parser which boundaries really are top-level. Only freeze
// through a boundary once the next block's first line cannot change its kind.
function stableBlockEnd(source, env) {
  if (
    !source.includes(']:') &&
    !source.includes('\n\n') &&
    !/\n {0,3}(?:`{3}|~{3})/.test(source)
  )
    return 0;
  const starts = [0];
  for (let i = source.indexOf('\n'); i >= 0; i = source.indexOf('\n', i + 1))
    starts.push(i + 1);
  const tokens = [];
  md.block.parse(source, md, env, tokens);
  if (env.references) return 0;
  for (let i = tokens.length - 1; i >= 0; i--) {
    const token = tokens[i];
    if (token.level !== 0 || !token.map) continue;
    const line = token.map[0];
    const offset = starts[line];
    if (token.type === 'fence' && offset > 0 && line < starts.length - 1)
      return offset;
    if (
      offset >= 2 &&
      source.startsWith('\n\n', offset - 2) &&
      (line < starts.length - 1 || /\p{L}/u.test(source[offset]))
    )
      return offset;
  }
  return 0;
}

export function createMarkdownStreamRenderer() {
  let prefix = null;
  let prefixLength = 0;
  let confirmedSource = '';
  let referenceSource = null;
  let label;
  return (source, { plainLanguageLabel = 'text' } = {}) => {
    const extending =
      label === plainLanguageLabel && source.startsWith(confirmedSource);
    let tail = extending ? source.slice(prefixLength) : source;
    const fence = openFenceDocument(tail, plainLanguageLabel);
    // Only real definitions can change earlier links. The block parser
    // ignores literal "]:", e.g. Python type hints in a code fence.
    // Leave CR and NUL normalization to the full document parser.
    if (referenceSource && !source.startsWith(referenceSource))
      referenceSource = null;
    const whole =
      !fence &&
      (referenceSource ||
        source.includes('\r') ||
        (source.includes('\0') && source.includes(']:')));
    const env = {};
    const boundary = whole || fence ? 0 : stableBlockEnd(tail, env);
    if (env.references) referenceSource = source;
    if (!extending || whole || env.references) {
      prefix = null;
      prefixLength = 0;
      confirmedSource = '';
      tail = source;
    }
    label = plainLanguageLabel;
    const base = prefix;
    let addedHtml = '';
    if (boundary) {
      const stable = tail.slice(0, boundary);
      const added = renderDocument(stable, label, base?.codeBlocks.length ?? 0);
      addedHtml = added.html;
      prefixLength += boundary;
      // The next block confirms this boundary. A replacement snapshot can
      // keep the entire prefix yet join its last list or quote to a new tail.
      confirmedSource = source;
      prefix = {
        html: (base?.html ?? '') + addedHtml,
        codeBlocks: [...(base?.codeBlocks ?? []), ...added.codeBlocks],
      };
      tail = tail.slice(boundary);
    }
    const active =
      fence ??
      renderMarkdownStreamingDocument(tail, {
        plainLanguageLabel,
        codeOffset: prefix?.codeBlocks.length ?? 0,
      });
    if (!prefix) return active;
    return {
      html: prefix.html + active.html,
      codeBlocks: [...prefix.codeBlocks, ...active.codeBlocks],
      prefix,
      base,
      addedHtml,
      tailHtml: active.html,
    };
  };
}

export function renderMarkdownStreamingDocument(
  src,
  { plainLanguageLabel = 'text', codeOffset = 0 } = {},
) {
  if (!src) return { html: '', codeBlocks: [] };
  const normalized = src.includes('\r') ? src.replace(/\r\n?/g, '\n') : src;
  let end = normalized.endsWith('\n')
    ? normalized.length - 1
    : normalized.length;
  let lines = lineCount(normalized);
  let lastLine = normalized.slice(
    normalized.lastIndexOf('\n', end - 1) + 1,
    end,
  );
  if (end === normalized.length && /^[ \t]+$/.test(lastLine)) {
    // The block parser ignores this unfinished blank line. Test for a
    // closing marker on the final line it actually consumed.
    end -= lastLine.length + 1;
    lines--;
    lastLine = normalized.slice(normalized.lastIndexOf('\n', end - 1) + 1, end);
  }
  return renderDocument(normalized, plainLanguageLabel, codeOffset, {
    lines,
    lastLine,
  });
}
