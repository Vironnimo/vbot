// Fold one code point at a time to match Python's casefold comparisons.
// Uppercase expands ligatures and sharp S. Lowercasing first also handles
// capital sharp S. Default Unicode folding keeps dotless i distinct.
export function foldChar(char) {
  return char === 'ı' ? char : char.toLowerCase().toUpperCase().toLowerCase();
}

export function foldText(text) {
  return Array.from(text, foldChar).join('');
}
