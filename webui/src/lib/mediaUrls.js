// Pure media-address vocabulary shared by presentation and the API adapter.
export const attachmentUrl = (id) => `/api/attachments/${id}`;

export function isSignedFileUrl(url) {
  return (
    typeof url === 'string' &&
    /^\/api\/files\/[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/.test(url)
  );
}

// A line or URL-quoted heading locates text within one signed original.
// Never include it in the file request or relax validation of the base URL.
export function textPreviewBaseUrl(source) {
  return typeof source === 'string'
    ? source.replace(/#(?:[\w.~-]|%[\da-f]{2})+$/i, '')
    : source;
}

export function fileLocationSuffix({ line, heading }) {
  if (line) return '#L' + line;
  return heading ? '#' + heading : '';
}

export function imagePreviewUrl(
  url,
  width = 320,
  { allowOriginalFallback = true } = {},
) {
  if (isSignedFileUrl(url)) return `${url}?w=${width}`;
  if (!/^\/api\/attachments\/[a-z0-9][a-z0-9_-]{0,127}$/i.test(url)) {
    return url;
  }
  const fallback = allowOriginalFallback ? '' : '&fallback=false';
  return `${url}?w=${width}${fallback}`;
}

export function isSpeechPlaybackUrl(url) {
  return (
    typeof url === 'string' &&
    /^\/api\/speech\/playback\/[a-zA-Z0-9_-]+$/.test(url)
  );
}
