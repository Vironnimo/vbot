// Providers embed literal HTML comments in reasoning text as section separators
// (OpenAI's Responses summaries emit `\n\n<!-- -->` between parts). With
// `html: false` markdown-it would escape those into visible `<!-- -->` noise, so
// strip them before rendering. A partial `<!--` mid-stream simply stays until
// its `-->` arrives and the pair is removed.
const HTML_COMMENT_PATTERN = /<!--[\s\S]*?-->/g;
// Responses reasoning summaries can arrive as adjacent bold Markdown blocks.
// Keep both emphasis pairs while making their semantic boundary visible.
const ADJACENT_BOLD_REASONING_BLOCKS_PATTERN = /(?<!\*)\*{4}(?!\*)/g;

export function reasoningMarkdownSource(src) {
  if (typeof src !== 'string') return '';
  return src
    .replace(HTML_COMMENT_PATTERN, '')
    .replace(ADJACENT_BOLD_REASONING_BLOCKS_PATTERN, '**\n**');
}

// Section boundaries stop an unfinished fence or comment from consuming
// the next section. Some Providers include additional text only in source.
export function reasoningSections(source, sections) {
  return Array.isArray(sections) &&
    sections.length > 1 &&
    sections.join('\n\n') === source
    ? sections
    : [source];
}

// Visibility is checked before grouping even for collapsed blocks. Skip the
// full Markdown cleanup when the first visible character is already text.
export function hasReasoningText(source, sections) {
  if (typeof source !== 'string') return false;
  const text = source.trimStart();
  if (!text.startsWith('<!--')) return text.length > 0;
  return reasoningSections(source, sections).some((part) =>
    /\S/.test(reasoningMarkdownSource(part)),
  );
}
