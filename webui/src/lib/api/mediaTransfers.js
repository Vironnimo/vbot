import {
  ApiClientError,
  RPC_ERROR_HTTP,
  RPC_ERROR_NETWORK,
  RPC_ERROR_RESPONSE,
} from '../apiErrors.js';
import { isPlainObject } from '../values.js';
import { reportRefusedResponse, retryAfterSeconds } from './accessLoss.js';
import {
  buildHttpUrl,
  isNonEmptyString,
  readJsonHttpPayload,
} from './transport.js';

// The HTTP status decides whether a proxy refused the transfer, even if
// its response has no JSON body. A success must still supply the result.
export async function readTransferPayload(
  response,
  method,
  code = RPC_ERROR_HTTP,
) {
  if (response.ok) return readJsonHttpPayload(response, method);
  const retryAfter = response.headers?.get?.('retry-after');
  const receivedAt = Date.now();
  const wait = retryAfterSeconds(retryAfter, receivedAt);
  const payload = await response.json().catch(() => null);
  reportRefusedResponse(response.status, payload, retryAfter);
  const failure = new ApiClientError(
    response.headers?.get?.('x-vbot-media-settled')
      ? 'media_transfer_settled'
      : code,
    isNonEmptyString(payload?.detail)
      ? payload.detail
      : `Media transfer failed with HTTP ${response.status}`,
    {
      method,
      status: response.status,
      details: isPlainObject(payload) ? payload : null,
    },
  );
  if (wait > 0) failure.retryAt = receivedAt + wait * 1000;
  throw failure;
}

export function interruptedTransfer(error) {
  if (error?.code === 'media_transfer_settled') return false;
  if (
    ['auth_required', 'access_denied', 'rate_limited'].includes(
      error?.details?.error?.code,
    )
  )
    return false;
  return (
    error?.code === RPC_ERROR_NETWORK ||
    error?.code === RPC_ERROR_RESPONSE ||
    [408, 502, 503, 504].includes(error?.status)
  );
}

// The browser reserves one server-owned ticket per draft file or recording.
// Only a still-empty ticket may accept a body. A lost response is read back;
// an expired ticket can never silently become a second paid transcription.
export function createMediaTransfer(kind) {
  let ticket = '';
  let closed = false;
  let active = null;
  let completed = null;
  let refusal = null;
  let options = {};
  const url = () =>
    buildHttpUrl(`/api/media/transfers/${kind}`, options.baseUrl);
  const send = (...args) => (options.fetch ?? globalThis.fetch)(...args);
  function release() {
    if (ticket) {
      void send(url(), {
        method: 'DELETE',
        headers: { 'X-Vbot-Media-Transfer': ticket },
      }).catch(() => {});
      ticket = '';
    }
  }
  async function request(method) {
    let response;
    try {
      response = await send(url(), {
        method,
        cache: 'no-store',
        signal: options.signal,
        headers: ticket ? { 'X-Vbot-Media-Transfer': ticket } : {},
      });
    } catch (cause) {
      throw new ApiClientError(
        RPC_ERROR_NETWORK,
        'Media transfer connection lost',
        { cause },
      );
    }
    if (response.status === 204) return null;
    const payload = await readTransferPayload(
      response,
      kind,
      'media_transfer_failed',
    );
    // Only a 204 lookup authorizes submitting the body again.
    if (payload == null)
      throw new ApiClientError(
        RPC_ERROR_RESPONSE,
        'Missing media transfer result',
      );
    return payload;
  }
  return {
    cancel() {
      closed = true;
      completed = null;
      release();
    },
    async run(submit, nextOptions) {
      if (closed) throw new DOMException('Cancelled', 'AbortError');
      if (completed) return completed;
      // Leaving a draft aborts the response body. Its headers still bind
      // this ticket, even if the original composer has already gone away.
      if (refusal) {
        if (!interruptedTransfer(refusal) || refusal.retryAt > Date.now())
          throw refusal;
        refusal = null;
      }
      if (active) {
        try {
          return await active;
        } catch {
          return this.run(submit, nextOptions);
        }
      }
      active = attempt(submit, nextOptions);
      try {
        return await active;
      } catch (error) {
        if (error?.status) refusal = error;
        throw error;
      } finally {
        active = null;
      }
    },
  };
  async function attempt(submit, nextOptions) {
    options = nextOptions;
    if (closed) throw new DOMException('Cancelled', 'AbortError');
    options.signal?.throwIfAborted();
    let result;
    if (ticket) result = await request('GET');
    else {
      const reservation = await request('POST');
      if (typeof reservation?.ticket !== 'string' || !reservation.ticket)
        throw new ApiClientError(
          RPC_ERROR_RESPONSE,
          'Invalid media transfer reservation',
        );
      ticket = reservation.ticket;
    }
    if (closed || options.signal?.aborted) {
      if (closed) release();
      throw new DOMException('Cancelled', 'AbortError');
    }
    if (result == null) {
      try {
        result = await submit(ticket);
      } catch (error) {
        if (
          error?.status !== 409 ||
          error.details?.detail?.code !== 'media_already_submitted'
        )
          throw error;
        result = await request('GET');
      }
    }
    if (
      kind === 'transcription'
        ? typeof result?.text !== 'string'
        : !result?.attachment_id ||
          typeof result.filename !== 'string' ||
          typeof result.media_type !== 'string' ||
          !Number.isFinite(result.size_bytes)
    ) {
      throw new ApiClientError(
        RPC_ERROR_RESPONSE,
        'Invalid media transfer result',
      );
    }
    if (closed) throw new DOMException('Cancelled', 'AbortError');
    completed = result;
    release();
    return result;
  }
}
