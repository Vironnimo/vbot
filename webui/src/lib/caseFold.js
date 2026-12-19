// Fold one code point at a time to match Python's casefold comparisons.
// Uppercase expands ligatures and sharp S. Lowercasing first also handles
// capital sharp S. Default Unicode folding keeps dotless i distinct.
export function foldChar(char) {
  return char === 'ı' ? char : char.toLowerCase().toUpperCase().toLowerCase();
}

export function foldText(text) {
  // Avoid allocating an array per file name in large directory listings.
  if (/^\p{ASCII}*$/u.test(text)) return text.toLowerCase();
  return Array.from(text, foldChar).join('');
}
