import {
  attachmentUrl,
  isSignedFileUrl,
  isSpeechPlaybackUrl,
} from '../mediaUrls.js';
export { isSpeechPlaybackUrl } from '../mediaUrls.js';
import {
  rpc,
  RPC_ERROR_INVALID_CLIENT_REQUEST,
  RPC_ERROR_NETWORK,
  RPC_ERROR_HTTP,
  RPC_ERROR_RESPONSE,
  ApiClientError,
  buildHttpUrl,
  isNonEmptyString,
  requirePlainObject,
  requireNonEmptyString,
  readJsonHttpPayload,
} from './transport.js';
import {
  reportRefusedHttpResponse,
  reportRefusedResponse,
} from './accessLoss.js';
import { isPlainObject } from '../values.js';

export const openFilePreview = (source, options = {}) =>
  rpc('file.preview_open', { source }, options);

export const getFilePreviewRevision = (token, options = {}) =>
  rpc('file.preview_revision', { token }, options);

// Request one extra byte to detect truncation. Enforce the bound while
// reading too, in case an intermediary ignored the Range header.
const TEXT_PREVIEW_BYTES = 512 * 1024;
export async function readTextPreview(source, options = {}) {
  const url = typeof source === 'string' && source.replace(/#L[1-9]\d*$/, '');
  if (!isSignedFileUrl(url))
    throw new ApiClientError(
      RPC_ERROR_INVALID_CLIENT_REQUEST,
      'Invalid file URL',
    );
  const response = await (options.fetch ?? globalThis.fetch)(
    buildHttpUrl(url + '?download=true', options.baseUrl),
    {
      headers: { Range: 'bytes=0-' + TEXT_PREVIEW_BYTES },
      redirect: 'error',
      signal: options.signal,
    },
  );
  // A range beginning at 0 is unsatisfiable for an empty original.
  if (
    response.status === 416 &&
    /^(?:bytes )?\*\/0$/.test(response.headers.get('content-range'))
  ) {
    await response.body?.cancel().catch(() => {});
    return { text: '', truncated: false };
  }
  if (!response.ok || !response.body) {
    if (!response.ok) await reportRefusedHttpResponse(response);
    throw new ApiClientError(RPC_ERROR_HTTP, 'Text preview unavailable', {
      status: response.status,
    });
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder('utf-8', { fatal: true });
  let text = '';
  let remaining = TEXT_PREVIEW_BYTES;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) return { text: text + decoder.decode(), truncated: false };
      const bytes = value.subarray(0, remaining);
      if (bytes.includes(0))
        throw new ApiClientError(RPC_ERROR_RESPONSE, 'Binary file');
      text += decoder.decode(bytes, { stream: true });
      if (value.length > remaining) return { text, truncated: true };
      remaining -= bytes.length;
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

const ATTACHMENT_UPLOAD_ENDPOINT = '/api/upload';

const SPEECH_TRANSCRIBE_ENDPOINT = '/api/speech/transcribe';

export async function installSkillArchive(file, params = {}, options = {}) {
  const method = 'install_skill_archive';
  requirePlainObject(params, 'Skill installation must be an object', method);
  if (!(file instanceof Blob)) {
    throw new ApiClientError(
      RPC_ERROR_INVALID_CLIENT_REQUEST,
      'Choose a Skill archive',
      { method },
    );
  }
  const body = new FormData();
  body.append('file', file, file.name || 'upload.skill');
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value != null) query.set(key, String(value));
  }
  let response;
  try {
    response = await (options.fetch ?? globalThis.fetch)(
      buildHttpUrl(`/api/skills/install?${query}`, options.baseUrl),
      { method: 'POST', body, signal: options.signal },
    );
  } catch (cause) {
    throw new ApiClientError(
      RPC_ERROR_NETWORK,
      'Skill upload failed before a response arrived',
      { method, cause },
    );
  }
  const payload = await readJsonHttpPayload(response, method);
  if (!response.ok) {
    reportRefusedResponse(
      response.status,
      payload,
      response.headers?.get?.('retry-after'),
    );
    throw new ApiClientError(
      RPC_ERROR_HTTP,
      isNonEmptyString(payload?.detail)
        ? payload.detail
        : `Skill upload failed with HTTP ${response.status}`,
      { method, status: response.status },
    );
  }
  if (!isPlainObject(payload) || !isNonEmptyString(payload.operation)) {
    throw new ApiClientError(
      RPC_ERROR_RESPONSE,
      'Invalid Skill installation response',
      { method },
    );
  }
  return payload;
}

export async function uploadAttachment(file, options = {}) {
  if (options.transfer) {
    const { transfer, ...rest } = options;
    return transfer.run(
      (ticket) => uploadAttachment(file, { ...rest, ticket }),
      rest,
    );
  }
  if (!file || typeof file !== 'object') {
    throw new ApiClientError(
      RPC_ERROR_INVALID_CLIENT_REQUEST,
      'Attachment file must be provided',
      {
        method: 'upload_attachment',
      },
    );
  }

  const fetchFunction = options.fetch ?? globalThis.fetch;
  if (typeof fetchFunction !== 'function') {
    throw new ApiClientError(RPC_ERROR_NETWORK, 'fetch is not available', {
      method: 'upload_attachment',
    });
  }

  const formData = new FormData();
  const filename = isNonEmptyString(file.name) ? file.name : 'upload.bin';
  formData.append('file', file, filename);

  let response;
  try {
    response = await fetchFunction(
      buildHttpUrl(
        options.uploadPath ?? ATTACHMENT_UPLOAD_ENDPOINT,
        options.baseUrl,
      ),
      {
        method: 'POST',
        body: formData,
        signal: options.signal,
        headers: options.ticket
          ? { 'X-Vbot-Media-Transfer': options.ticket }
          : undefined,
      },
    );
  } catch (error) {
    throw new ApiClientError(
      RPC_ERROR_NETWORK,
      'Attachment upload failed before a response arrived',
      {
        method: 'upload_attachment',
        cause: error,
      },
    );
  }

  let payload;
  try {
    payload = await response.json();
  } catch (error) {
    throw new ApiClientError(
      RPC_ERROR_RESPONSE,
      'Attachment upload response body must be valid JSON',
      {
        method: 'upload_attachment',
        status: response.status,
        cause: error,
      },
    );
  }

  if (!response.ok) {
    reportRefusedResponse(
      response.status,
      payload,
      response.headers?.get?.('retry-after'),
    );
    throw new ApiClientError(
      RPC_ERROR_HTTP,
      isNonEmptyString(payload?.detail)
        ? payload.detail
        : `Attachment upload failed with HTTP ${response.status}`,
      {
        method: 'upload_attachment',
        status: response.status,
        details: isPlainObject(payload) ? payload : null,
      },
    );
  }

  if (
    !isPlainObject(payload) ||
    !isNonEmptyString(payload.attachment_id) ||
    !isNonEmptyString(payload.filename) ||
    !isNonEmptyString(payload.media_type) ||
    typeof payload.size_bytes !== 'number'
  ) {
    throw new ApiClientError(
      RPC_ERROR_RESPONSE,
      'Attachment upload response has an invalid shape',
      {
        method: 'upload_attachment',
        status: response.status,
        details: payload,
      },
    );
  }

  return {
    attachment_id: payload.attachment_id,
    filename: payload.filename,
    media_type: payload.media_type,
    size_bytes: payload.size_bytes,
  };
}

// `base` is the caller's view of the bindings it writes: the server refuses the
// write with `settings_conflict` when a binding it would change differs.
export function updateTaskModelSettings(modelTasks, { base, ...options } = {}) {
  requirePlainObject(
    modelTasks,
    'Task model settings must be an object',
    'task_model.update',
  );
  const params = { model_tasks: modelTasks };
  if (base !== undefined) {
    requirePlainObject(
      base,
      'Task model base must be an object',
      'task_model.update',
    );
    params.base = { model_tasks: base };
  }
  return rpc('task_model.update', params, options);
}

/**
 * Ask the server to start loading its local speech-to-text model before a
 * recording is uploaded. Resolves to `{ state }` without waiting for the load.
 */
export function prepareSpeechTranscription(options = {}) {
  return rpc('speech.prepare_transcription', {}, options);
}

export function getLocalSpeechMemory(options = {}) {
  return rpc('speech.local_memory_status', {}, options);
}

export function unloadLocalSpeech(target, options = {}) {
  requireNonEmptyString(
    target,
    'Target must not be empty',
    'speech.local_unload',
  );
  return rpc('speech.local_unload', { target }, options);
}

/**
 * Installation state of the engine behind one local target (`local/...`) of
 * any task: `{ state, phase, error, progress?, restart_available }`.
 */
export function getLocalSetupStatus(target, options = {}) {
  requireNonEmptyString(
    target,
    'Target must not be empty',
    'task_model.local_setup_status',
  );
  return rpc('task_model.local_setup_status', { target }, options);
}

/**
 * Start, or join, the installation of one local target's engine. Resolves at
 * once with the same shape as `getLocalSetupStatus`; poll that for progress.
 */
export function installLocalSetup(target, options = {}) {
  requireNonEmptyString(
    target,
    'Target must not be empty',
    'task_model.local_setup_install',
  );
  return rpc('task_model.local_setup_install', { target }, options);
}

/**
 * Stop the running installation of one local target's engine and wait until
 * it has stopped; finished downloads are kept. Resolves with the same shape as
 * `getLocalSetupStatus`.
 */
export function cancelLocalSetup(target, options = {}) {
  requireNonEmptyString(
    target,
    'Target must not be empty',
    'task_model.local_setup_cancel',
  );
  return rpc('task_model.local_setup_cancel', { target }, options);
}

export function restartAfterLocalSpeechSetup(options = {}) {
  return rpc(
    'speech.local_setup_restart',
    options.target ? { target: options.target } : {},
    options,
  );
}

export async function previewSpeech(text, options = {}) {
  requireNonEmptyString(text, 'Text must not be empty', 'speech.synthesize');
  const response = await (options.fetch ?? globalThis.fetch)(
    buildHttpUrl('/api/speech/synthesize', options.baseUrl),
    {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Accept: 'application/x-ndjson',
      },
      body: JSON.stringify({ text }),
      signal: options.signal,
    },
  );
  if (!response.ok) {
    const payload = await response.json();
    reportRefusedResponse(
      response.status,
      payload,
      response.headers?.get?.('retry-after'),
    );
    throw new ApiClientError(RPC_ERROR_HTTP, payload.detail, {
      method: 'speech.synthesize',
      status: response.status,
    });
  }
  const result = await readSpeechProgress(
    response,
    options.onProgress,
    'speech.synthesize',
    options.onPlayback,
  );
  if (
    !isPlainObject(result) ||
    !/^\/api\/speech\/artifacts\/[^/?#]+$/.test(result.url ?? '')
  ) {
    throw new ApiClientError(
      RPC_ERROR_RESPONSE,
      'Invalid speech preview response',
      {
        method: 'speech.synthesize',
      },
    );
  }
  return result;
}

export function listTaskModelTargets(taskType, options = {}) {
  requireNonEmptyString(
    taskType,
    'Task type must be a non-empty string',
    'task_model.list_targets',
  );
  return rpc('task_model.list_targets', { task_type: taskType }, options);
}

export function getTaskModelOptions(taskType, target, options = {}) {
  if (!isNonEmptyString(taskType) || !isNonEmptyString(target)) {
    throw new ApiClientError(
      RPC_ERROR_INVALID_CLIENT_REQUEST,
      'Task type and target must be non-empty strings',
      {
        method: 'task_model.options',
      },
    );
  }
  return rpc('task_model.options', { task_type: taskType, target }, options);
}

export async function transcribeSpeech(audioBlob, options = {}) {
  if (options.transfer) {
    const { transfer, ...rest } = options;
    return transfer.run(
      (ticket) => transcribeSpeech(audioBlob, { ...rest, ticket }),
      rest,
    );
  }
  if (!audioBlob || typeof audioBlob !== 'object') {
    throw new ApiClientError(
      RPC_ERROR_INVALID_CLIENT_REQUEST,
      'Audio blob must be provided',
      {
        method: 'speech.transcribe',
      },
    );
  }

  const fetchFunction = options.fetch ?? globalThis.fetch;
  if (typeof fetchFunction !== 'function') {
    throw new ApiClientError(RPC_ERROR_NETWORK, 'fetch is not available', {
      method: 'speech.transcribe',
    });
  }

  const formData = new FormData();
  const filename = isNonEmptyString(options.filename)
    ? options.filename
    : filenameForAudioBlob(audioBlob);
  formData.append('file', audioBlob, filename);

  let response;
  try {
    response = await fetchFunction(
      buildHttpUrl(
        options.transcribePath ?? SPEECH_TRANSCRIBE_ENDPOINT,
        options.baseUrl,
      ),
      {
        method: 'POST',
        body: formData,
        signal: options.signal,
        headers: {
          ...(options.onProgress ? { Accept: 'application/x-ndjson' } : {}),
          ...(options.ticket
            ? { 'X-Vbot-Media-Transfer': options.ticket }
            : {}),
        },
      },
    );
  } catch (error) {
    throw new ApiClientError(
      RPC_ERROR_NETWORK,
      'Speech transcription failed before a response arrived',
      {
        method: 'speech.transcribe',
        cause: error,
      },
    );
  }

  const payload =
    response.ok &&
    response.headers.get('content-type')?.includes('application/x-ndjson')
      ? await readSpeechProgress(response, options.onProgress)
      : await readJsonHttpPayload(response, 'speech.transcribe');
  if (!response.ok) {
    reportRefusedResponse(
      response.status,
      payload,
      response.headers?.get?.('retry-after'),
    );
    throw new ApiClientError(
      RPC_ERROR_HTTP,
      isNonEmptyString(payload?.detail)
        ? payload.detail
        : `Speech transcription failed with HTTP ${response.status}`,
      {
        method: 'speech.transcribe',
        status: response.status,
        details: isPlainObject(payload) ? payload : null,
      },
    );
  }
  if (!isPlainObject(payload) || typeof payload.text !== 'string') {
    throw new ApiClientError(
      RPC_ERROR_RESPONSE,
      'Speech transcription response has an invalid shape',
      {
        method: 'speech.transcribe',
        status: response.status,
        details: payload,
      },
    );
  }
  return payload;
}

async function readSpeechProgress(
  response,
  onProgress,
  method = 'speech.transcribe',
  onPlayback,
) {
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let pending = '';
  try {
    while (true) {
      let timer;
      const chunk = await Promise.race([
        reader.read(),
        new Promise((_, reject) => {
          timer = setTimeout(
            () =>
              reject(
                new ApiClientError(
                  RPC_ERROR_NETWORK,
                  'The speech server stopped responding. Please try again.',
                  { method },
                ),
              ),
            30_000,
          );
        }),
      ]).finally(() => clearTimeout(timer));
      pending += decoder.decode(chunk.value, { stream: !chunk.done });
      let boundary;
      while ((boundary = pending.indexOf('\n')) !== -1) {
        const line = pending.slice(0, boundary);
        pending = pending.slice(boundary + 1);
        if (!line.trim()) continue;
        const event = JSON.parse(line);
        if (event.type === 'progress') onProgress?.(event);
        else if (event.type === 'playback' && isSpeechPlaybackUrl(event.url))
          onPlayback?.({ url: event.url });
        else if (event.type === 'result') return event.result;
        else if (event.type === 'error') {
          throw new ApiClientError(RPC_ERROR_HTTP, event.detail, {
            method,
            status: event.status,
          });
        }
      }
      if (chunk.done)
        throw new ApiClientError(
          RPC_ERROR_RESPONSE,
          'Speech ended before a result arrived. Please try again.',
          { method },
        );
    }
  } catch (error) {
    if (error instanceof ApiClientError) throw error;
    throw new ApiClientError(RPC_ERROR_NETWORK, 'Speech response interrupted', {
      method,
      cause: error,
    });
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

// Incremental PCM transport. Each frame is two uint32le values (sample rate,
// byte length), followed by mono PCM16le. A zero rate seals the stream: empty
// payload means success; a payload is a stable error code. EOF alone fails.
export async function* readSpeechPlayback(url, options = {}) {
  if (!isSpeechPlaybackUrl(url))
    throw new ApiClientError(
      RPC_ERROR_INVALID_CLIENT_REQUEST,
      'Invalid speech playback URL',
    );
  const response = await (options.fetch ?? globalThis.fetch)(
    buildHttpUrl(url, options.baseUrl),
    { signal: options.signal },
  );
  if (!response.ok || !response.body) {
    if (!response.ok) await reportRefusedHttpResponse(response);
    throw new ApiClientError(RPC_ERROR_HTTP, 'Speech playback is unavailable', {
      status: response.status,
    });
  }
  const reader = response.body.getReader();
  let chunk = new Uint8Array();
  let offset = 0;
  async function readBytes(length) {
    const bytes = new Uint8Array(length);
    let filled = 0;
    while (filled < length) {
      if (offset === chunk.length) {
        const next = await reader.read();
        if (next.done)
          throw new ApiClientError(
            RPC_ERROR_RESPONSE,
            'Speech playback ended unexpectedly',
          );
        chunk = next.value;
        offset = 0;
      }
      const count = Math.min(length - filled, chunk.length - offset);
      bytes.set(chunk.subarray(offset, offset + count), filled);
      filled += count;
      offset += count;
    }
    return bytes;
  }
  try {
    while (true) {
      const header = new DataView((await readBytes(8)).buffer);
      const sampleRate = header.getUint32(0, true);
      const length = header.getUint32(4, true);
      if (
        length > 32768 ||
        (sampleRate && (sampleRate < 8000 || sampleRate > 192000 || length % 2))
      )
        throw new ApiClientError(
          RPC_ERROR_RESPONSE,
          'Invalid speech playback frame',
        );
      const bytes = await readBytes(length);
      if (!sampleRate) {
        if (length)
          throw new ApiClientError(
            RPC_ERROR_RESPONSE,
            'Speech playback stopped',
            { details: { code: new TextDecoder().decode(bytes) } },
          );
        return;
      }
      if (length) yield { sampleRate, bytes };
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

export function getAttachmentUrl(attachmentId) {
  requireNonEmptyString(
    attachmentId,
    'Attachment id must be a non-empty string',
  );
  return attachmentUrl(attachmentId);
}

function filenameForAudioBlob(audioBlob) {
  if (isNonEmptyString(audioBlob.name)) {
    return audioBlob.name;
  }
  const type = isNonEmptyString(audioBlob.type) ? audioBlob.type : '';
  if (type.includes('webm')) {
    return 'recording.webm';
  }
  if (type.includes('ogg')) {
    return 'recording.ogg';
  }
  if (type.includes('mpeg') || type.includes('mp3')) {
    return 'recording.mp3';
  }
  if (type.includes('wav')) {
    return 'recording.wav';
  }
  return 'recording.webm';
}
