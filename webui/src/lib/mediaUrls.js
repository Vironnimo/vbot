// Pure media-address vocabulary shared by presentation and the API adapter.
export const attachmentUrl = (id) => `/api/attachments/${id}`;

export function isSignedFileUrl(url) {
  return (
    typeof url === 'string' &&
    /^\/api\/files\/[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/.test(url)
  );
}

export function imagePreviewUrl(url, width = 320) {
  return isSignedFileUrl(url) ||
    /^\/api\/attachments\/[a-z0-9][a-z0-9_-]{0,127}$/i.test(url)
    ? `${url}?w=${width}`
    : url;
}

export function isSpeechPlaybackUrl(url) {
  return (
    typeof url === 'string' &&
    /^\/api\/speech\/playback\/[a-zA-Z0-9_-]+$/.test(url)
  );
}
