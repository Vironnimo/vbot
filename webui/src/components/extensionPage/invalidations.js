import { noteExtensionPageInvalidation } from '$lib/clientMetrics.js';
import { frameEnvelope, isPlainObject } from './messages.js';

export function createPageInvalidations({ getContext, post, refreshEmbeds }) {
  function validChange(change) {
    return (
      isPlainObject(change) &&
      typeof change.resource === 'string' &&
      change.resource.length > 0 &&
      Array.isArray(change.ids) &&
      change.ids.every((id) => typeof id === 'string' && id.length > 0) &&
      Number.isInteger(change.revision) &&
      change.revision >= 0
    );
  }

  // An invalidation without `owner` refreshes whichever page is open. One
  // with `owner` reaches only that Extension's page, carrying the records it
  // changed as `change`; an unusable change degrades to a full refresh.
  //
  // While the browser tab is hidden, the frame's invalidations wait: the page
  // would only refresh what nobody sees. Showing the tab delivers them as one:
  // the records they all named when they name one resource, else a full
  // refresh. A reload drops what waited, as the new frame reads everything.
  function forwardInvalidation(next) {
    const context = getContext();
    if (!context?.ready) return;
    if (next.serviceResource) {
      if (
        next.serviceResource.epoch !== context.descriptor.epoch ||
        !next.serviceResource.services.some((name) =>
          context.services.includes(name),
        )
      )
        return;
    } else if (next.owner != null && next.owner !== context.descriptor.owner)
      return;
    const invalidation = {
      publicResource: next.owner == null,
      revision: next.revision ?? null,
      change: validChange(next.change)
        ? {
            resource: next.change.resource,
            ids: next.change.ids,
            revision: next.change.revision,
          }
        : null,
    };
    if (document.hidden) {
      context.heldInvalidation = mergeInvalidations(
        context.heldInvalidation,
        invalidation,
      );
      return;
    }
    postInvalidation(context, invalidation);
  }

  function postInvalidation(context, { revision, change, publicResource }) {
    if (!change || !publicResource || change.resource === 'sessions')
      refreshEmbeds();
    noteExtensionPageInvalidation('change');
    const message = {
      type: 'vbot.extension.invalidate',
      ...frameEnvelope(context),
      revision,
    };
    post(
      context,
      change
        ? {
            ...message,
            change,
            ...(publicResource ? { reason: 'public_resource_changed' } : {}),
          }
        : message,
      change ? message : null,
    );
  }

  // Beyond this many records a held change becomes a full refresh.
  const MAX_HELD_CHANGE_IDS = 1000;

  function mergeInvalidations(held, next) {
    if (!held) return next;
    const sameResource =
      held.change &&
      next.change &&
      held.change.resource === next.change.resource &&
      held.publicResource === next.publicResource;
    const ids = sameResource
      ? [...new Set([...held.change.ids, ...next.change.ids])]
      : [];
    return {
      revision: next.revision,
      publicResource: sameResource && next.publicResource,
      change:
        sameResource && ids.length <= MAX_HELD_CHANGE_IDS
          ? {
              resource: next.change.resource,
              ids,
              revision: Math.max(held.change.revision, next.change.revision),
            }
          : null,
    };
  }

  function onVisibilityChange() {
    const context = getContext();
    if (document.hidden || !context?.heldInvalidation) return;
    const held = context.heldInvalidation;
    context.heldInvalidation = null;
    postInvalidation(context, held);
  }

  return { forwardInvalidation, onVisibilityChange };
}
