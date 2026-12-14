import { SvelteMap } from 'svelte/reactivity';
import {
  cancelExtensionPageToolCall,
  resolveExtensionPageSession,
  prepareExtensionPageSession,
  startChatRun,
} from './api.js';
import { bindSessionDraft, newLaunch } from './appChats.svelte.js';
import {
  createChatSubmissions,
  uncertainAcknowledgment,
} from './chatState/submissions.js';
import { ApiClientError, RPC_ERROR_NETWORK } from './apiErrors.js';
import { t } from './i18n.js';
import { compileSessionReferences } from './sessionReferences.js';
import { sessionPresentations } from './extensionChatContext.js';

function validBounds(value) {
  const coordinate = (n) => Number.isSafeInteger(n) && Math.abs(n) <= 1_000_000;
  return (
    value &&
    [value.x, value.y, value.width, value.height].every(coordinate) &&
    value.width > 0 &&
    value.height > 0 &&
    Array.isArray(value.clip) &&
    value.clip.length === 4 &&
    value.clip.every((n) => coordinate(n) && n >= 0)
  );
}

function validId(id, limit = 256) {
  return typeof id === 'string' && id.trim().length > 0 && id.length <= limit;
}

// A page can identify a draft, never choose the host's request identity or
// read composer memory. Keep the same request through a frame/browser reload.
const PENDING = 'vbot.extension-session-drafts';
function pendingDraft(scope) {
  let records = [];
  try {
    records = JSON.parse(sessionStorage.getItem(PENDING) || '[]').filter(
      (entry) => typeof entry?.scope === 'string' && validId(entry.id, 128),
    );
  } catch {
    // Storage is optional. The active launch still retains its identity.
  }
  const launch = newLaunch(
    null,
    records.find((entry) => entry.scope === scope)?.id,
  );
  try {
    sessionStorage.setItem(
      PENDING,
      JSON.stringify([
        ...records.filter((entry) => entry.scope !== scope).slice(-31),
        { scope, id: launch.id },
      ]),
    );
  } catch {
    // A full store leaves retries available in this view.
  }
  return launch;
}

function forgetDraft(id) {
  try {
    const records = JSON.parse(sessionStorage.getItem(PENDING) || '[]');
    sessionStorage.setItem(
      PENDING,
      JSON.stringify(records.filter((item) => item?.id !== id)),
    );
  } catch {
    // No persistent identity when storage is unavailable.
  }
}

export function createExtensionSessionEmbeds(onReference, onResolved) {
  const slots = new SvelteMap();

  async function mount(context, params) {
    const {
      slot,
      group_id,
      participant_id,
      target,
      draft_key,
      generation_id,
      interaction = false,
    } = params;
    const presentation = params.presentation ?? 'conversation';
    const draft = target !== undefined || draft_key !== undefined;
    if (
      !validId(slot) ||
      typeof interaction !== 'boolean' ||
      (draft
        ? !interaction ||
          !validId(target, 1024) ||
          !validId(draft_key) ||
          [group_id, participant_id, generation_id].some(
            (id) => id !== undefined,
          )
        : !validId(group_id) ||
          !validId(participant_id) ||
          (generation_id !== undefined && !validId(generation_id))) ||
      !sessionPresentations.includes(presentation) ||
      slots.has(slot) ||
      slots.size >= 16
    )
      throw new Error(t('extensions.page.requestInvalid'));
    const registration = {
      id: context.descriptor.page,
      epoch: context.descriptor.epoch,
    };
    const { owner } = context.descriptor;
    const token = Symbol();
    const current = () => {
      const view = slots.get(slot);
      return view?.token === token ? view : null;
    };
    const openReference = (href) => {
      const view = current();
      if (view?.visible && view.address) onReference(context, slot, href);
    };
    function install(
      address,
      group,
      participant,
      generationId,
      openReplacement,
    ) {
      const view = current();
      if (!view) return;
      if (
        !validId(address?.agent_id) ||
        !validId(address?.session_id) ||
        (generationId && address.generation_id !== generationId) ||
        (interaction &&
          (!validId(address.generation_id) ||
            address.group_id !== group ||
            address.participant_id !== participant))
      )
        throw new Error(t('chat.sessionUnavailable'));
      if (openReplacement) {
        if (view.visible) openReplacement(address);
        return;
      }
      slots.set(slot, {
        ...view,
        address,
        draft: null,
        error: '',
        replaced: false,
        writable: interaction && address.writable === true,
        monitor: {
          cancelToolCall: ({ runId, toolCallId }) =>
            cancelExtensionPageToolCall(
              owner,
              registration,
              group,
              runId,
              toolCallId,
            ),
        },
      });
    }
    let version = 0;
    async function refresh({ initial = false, openReplacement } = {}) {
      const request = ++version;
      const previous = current()?.address;
      const group = previous?.group_id ?? group_id;
      const participant = previous?.participant_id ?? participant_id;
      // Only a deliberate Open in Chat may look up the current participant
      // without the original pin. Never rebind the embed or its draft.
      const generationId = openReplacement
        ? undefined
        : (previous?.generation_id ?? generation_id);
      if (!group || !participant) return;
      try {
        const address = await resolveExtensionPageSession(
          owner,
          registration,
          group,
          participant,
          ...(interaction || generationId
            ? [{ interaction, generationId }]
            : []),
        );
        if (request === version)
          install(address, group, participant, generationId, openReplacement);
      } catch (error) {
        const view = current();
        if (!view || request !== version) return;
        if (initial) {
          slots.delete(slot);
          throw error;
        }
        const replaced = error.code === 'session_replaced';
        slots.set(slot, {
          ...view,
          writable: false,
          replaced: replaced || Boolean(openReplacement),
          error: replaced
            ? t('chat.sessionReplaced')
            : error.message || t('chat.sessionUnavailable'),
        });
      }
    }

    const view = {
      token,
      presentation,
      address: null,
      bounds: null,
      openReference,
      references: null,
      refresh: interaction ? refresh : null,
    };
    if (!draft) {
      slots.set(slot, view);
      return refresh({ initial: true });
    }

    const launch = pendingDraft(
      JSON.stringify([owner, registration.id, target, draft_key]),
    );
    const submit = createChatSubmissions((request) => {
      // A detached view must not retry a mutation. Preserve the receipt if
      // its first attempt may already have reached the server.
      if (!current())
        throw new ApiClientError(
          RPC_ERROR_NETWORK,
          t('chat.sessionUnavailable'),
        );
      return startChatRun(request);
    });
    const binding = bindSessionDraft({
      launch,
      submit,
      async createSession(id) {
        for (let attempt = 0; ; attempt++) {
          if (!current()) throw new Error(t('chat.sessionUnavailable'));
          try {
            const address = await prepareExtensionPageSession(
              owner,
              registration,
              target,
              draft_key,
              id,
            );
            if (
              !current() ||
              !validId(address?.agent_id) ||
              !validId(address?.session_id) ||
              !validId(address?.group_id) ||
              !validId(address?.participant_id) ||
              !validId(address?.generation_id) ||
              address.writable !== true
            )
              throw new Error(t('chat.sessionUnavailable'));
            return address;
          } catch (error) {
            if (attempt || !uncertainAcknowledgment(error)) throw error;
          }
        }
      },
      onAdmitted(address) {
        forgetDraft(launch.id);
        if (!current()) return;
        install(
          address,
          address.group_id,
          address.participant_id,
          address.generation_id,
        );
        // Return only the owner's opaque identifiers, never the canonical
        // Chat address, inputs, files or admission response.
        const ids = Object.fromEntries(
          Object.entries(address).filter(
            ([key, value]) =>
              key.endsWith('_id') &&
              typeof value === 'string' &&
              !['project_id', 'agent_id', 'session_id'].includes(key),
          ),
        );
        onResolved(context, slot, ids);
      },
    });
    slots.set(slot, {
      ...view,
      draft: { ...binding, launch, key: '~embed:' + launch.id },
    });
  }

  function refresh() {
    for (const view of slots.values()) {
      if (view.address && !view.replaced) void view.refresh?.();
    }
  }

  function position(slot, bounds) {
    const current = slots.get(slot);
    if (current) {
      const visible = validBounds(bounds);
      slots.set(slot, {
        ...current,
        visible,
        bounds: visible ? bounds : current.bounds,
      });
    }
  }

  function setReferences(slot, rules) {
    const current = slots.get(slot);
    if (current)
      slots.set(slot, {
        ...current,
        references: compileSessionReferences(rules, current.openReference),
      });
  }

  return { slots, mount, position, setReferences, refresh };
}
