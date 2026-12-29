import { tick } from 'svelte';
import {
  getDraft,
  getDraftFiles,
  getHistory,
  sameDraftFiles,
  setDraft,
  subscribeDraft,
} from '$lib/composerMemory.js';
import {
  matchesMentionPath,
  mentionOccurrences,
  retainedFileSelections,
} from '$lib/fileMentions.js';
import { isImeComposing } from '$lib/keyboard.js';

// The textarea's working copy belongs to this mounted composer. The
// live draft follows composerMemory while recalled edits stay local.
export function createComposerInput(context) {
  const { picker, media, captures } = context;
  let content = $state('');
  let selectedFiles = $state.raw([]);
  // Input-history navigation. `historyCursor` is -1 while editing the live draft
  // (the "bottom" slot) and 0..n-1 when a sent message is recalled (newest
  // first). `navWorkingCopies` keeps a per-slot working copy for the duration of
  // one navigation session, so editing a recalled message and arrowing away then
  // back restores the edit instead of discarding it (readline-style).
  let historyCursor = -1;
  let navWorkingCopies = {};
  let lastDraftKey = null;
  let inputElement = $state(null);

  let inputOrigin = $state('');

  function restoreDraft(key) {
    content = getDraft(key);
    selectedFiles = getDraftFiles(key);
  }

  function resetInputHistory() {
    const recalled = historyCursor !== -1;
    historyCursor = -1;
    if (recalled) applyNavSlot();
    else resetInputHeight();
    navWorkingCopies = {};
  }

  // A send preview temporarily blanks the live slot without changing its
  // saved draft. A refusal can arrive while a history entry is being edited.
  function refreshDraft(key, refused) {
    if (context.draftKey !== key || lastDraftKey !== key) return;
    const text = getDraft(key);
    const files = getDraftFiles(key);
    const origin = refused?.content === text ? refused.inputOrigin : '';
    if (historyCursor !== -1) {
      if (!navWorkingCopies[-1]?.content)
        navWorkingCopies[-1] = { content: text, inputOrigin: origin, files };
      return;
    }
    if (refused && content) return;
    if (content === text && sameDraftFiles(selectedFiles, files)) return;
    content = text;
    selectedFiles = files;
    inputOrigin = origin;
    tick().then(resizeInput);
  }

  // Each edit already saved the outgoing draft. Swap in the new draft
  // and reset history navigation when this area changes Sessions.
  $effect(() => {
    const key = context.draftKey;
    if (key === lastDraftKey) {
      return;
    }
    media.leaveDraft(lastDraftKey);
    lastDraftKey = key;
    media.hydratePendingAttachments(key);
    media.restoreMedia(key);
    historyCursor = -1;
    navWorkingCopies = {};
    inputOrigin = '';
    picker.resetForDraft();

    restoreDraft(key);
    tick().then(resizeInput);
  });

  $effect(() =>
    subscribeDraft(context.draftKey, (value, previous, files) => {
      if (value) context.noteDraftEdit(context.draftKey);
      // A recalled entry (or an unpersisted Secret) belongs to the input
      // editing it. Its live-draft slot still follows the shared draft.
      const live = navWorkingCopies[-1];
      if (live && (!live.content || live.content === previous))
        navWorkingCopies[-1] = { content: value, inputOrigin: '', files };
      if (historyCursor !== -1 || (content && content !== previous)) return;
      if (content === value && sameDraftFiles(selectedFiles, files)) return;
      content = value;
      selectedFiles = files;
      inputOrigin = '';
      picker.triggerContext = null;
      picker.activeSkillIndex = 0;
      tick().then(resizeInput);
    }),
  );

  // ChatView and Quick Chat issue independent requests. Each waits for the
  // textarea to become enabled and can be retired before the next DOM tick.
  function followFocusRequests(current) {
    let handled = 0;
    $effect(() => {
      const request = current();
      if (!request || request === handled || context.disabled) return;
      tick().then(() => {
        if (current() === request && !context.disabled && inputElement) {
          inputElement.focus({ preventScroll: true });
          handled = request;
        }
      });
    });
  }
  followFocusRequests(() => context.focusRequest);
  if (captures) followFocusRequests(() => captures.focusRequest);

  const insertTranscript = async (transcript) => {
    const text = typeof transcript === 'string' ? transcript.trim() : '';
    if (!text) {
      return;
    }
    content = content.trim() ? `${content.trimEnd()}\n${text}` : text;
    inputOrigin = 'speech_transcription';
    noteContentEdited();
    picker.triggerContext = null;
    picker.activeSkillIndex = 0;
    await tick();
    inputElement?.focus();
    resizeInput();
  };

  const focusInputFromWrap = (event) => {
    if (event.target === inputElement) {
      return;
    }

    if (event.target?.closest?.('button, input, a')) {
      return;
    }

    event.preventDefault();
    inputElement?.focus();
  };

  const focusInputFromWrapAction = (node) => {
    node.addEventListener('mousedown', focusInputFromWrap);

    return {
      destroy() {
        node.removeEventListener('mousedown', focusInputFromWrap);
      },
    };
  };

  let inputWidth = $state(0);
  $effect(() => {
    // Resizing the observed textarea inside its width notification also
    // changes its height. Let the browser finish that notification first.
    if (inputWidth > 0 && inputElement?.value) {
      const frame = requestAnimationFrame(resizeInput);
      return () => cancelAnimationFrame(frame);
    }
  });

  const resizeInput = () => {
    if (!inputElement?.value) {
      resetInputHeight();
      return;
    }
    // Measuring the natural height briefly shrinks the textarea. Reserve
    // its space so this intermediate layout cannot clamp the chat scroll.
    const field = inputElement.parentElement;
    field.style.minHeight = `${field.getBoundingClientRect().height}px`;
    // An auto-sized flex child would stretch back to the reserved height.
    inputElement.style.height = '0px';
    inputElement.style.height = `${inputElement.scrollHeight}px`;
    field.style.minHeight = '';
  };

  const resetInputHeight = () => {
    if (!inputElement) {
      return;
    }

    inputElement.style.height = '';
    inputElement.scrollTop = 0;
  };

  function stashSlot() {
    navWorkingCopies[historyCursor] = {
      content,
      inputOrigin,
      files: selectedFiles,
    };
  }

  // Record the current text into the active navigation slot. While editing the
  // live draft (cursor -1) that also persists it; edits to a recalled history
  // entry stay a transient working copy that never overwrites the draft.
  const noteContentEdited = (picked = null) => {
    selectedFiles = retainedFileSelections(content, selectedFiles, picked);

    stashSlot();
    if (historyCursor === -1) {
      context.noteDraftEdit(context.draftKey);
      setDraft(context.draftKey, content, selectedFiles);
    }
  };

  // The protocol sends one file per path. Remove the marker at every
  // matching site, preserving literal examples and the surrounding text.
  function keepFileAsText(path) {
    for (const { start, token } of mentionOccurrences(content).reverse()) {
      if (matchesMentionPath(token, path))
        content = content.slice(0, start) + content.slice(start + 1);
    }
    noteContentEdited();
    picker.triggerContext = null;
    tick().then(resizeInput);
    inputElement?.focus();
  }

  function appendShare(text) {
    if (historyCursor !== -1) {
      historyCursor = -1;
      restoreDraft(context.draftKey);
    }
    if (text) content = content ? content + '\n' + text : text;
    inputOrigin = '';
    noteContentEdited();
    picker.triggerContext = null;
  }

  // History starts beyond the text's ends, never within a logical line that
  // may wrap onto several visible lines. A selection belongs to native editing.
  const caretAt = (position) =>
    inputElement?.selectionStart === position &&
    inputElement?.selectionEnd === position;

  const applyNavSlot = (history) => {
    const slot = navWorkingCopies[historyCursor];
    content =
      slot?.content ??
      (historyCursor === -1
        ? getDraft(context.draftKey)
        : (history[historyCursor] ?? ''));
    inputOrigin = slot?.inputOrigin ?? '';
    selectedFiles =
      slot?.files ??
      (historyCursor === -1 ? getDraftFiles(context.draftKey) : []);
    picker.triggerContext = null;
    picker.activeSkillIndex = 0;
    // Don't auto-open the skill popup from recalled text that begins with `/`.
    picker._triggerClosed = true;
    // Navigation is a read. An empty preview slot must never delete the
    // saved draft while admission is still pending.
    tick().then(() => {
      if (!inputElement) {
        return;
      }
      const caret = content.length;
      inputElement.setSelectionRange(caret, caret);

      resizeInput();
    });
  };

  // At the oldest entry, keep the caret still and consume the arrow.
  function recallMessage(direction) {
    const history = getHistory(context.historyKey);
    if (direction > 0 && !history.length) return false;
    stashSlot();
    if (direction > 0 && historyCursor >= history.length - 1) return true;
    historyCursor += direction;
    applyNavSlot(history);
    return true;
  }
  // The skill/command, file, and model popups share one keyboard contract;
  // these pick the popup that is currently open.

  const handleKeydown = (event) => {
    // An active IME composition owns Enter, arrows and Escape (candidate
    // navigation/confirmation); none of them may submit, recall or close.
    if (isImeComposing(event)) {
      return;
    }
    const autocompleteOpen =
      picker.showSkillAutocomplete ||
      picker.showFileAutocomplete ||
      picker.showModelAutocomplete;
    if (autocompleteOpen) {
      if (event.key === 'ArrowDown') {
        event.preventDefault();
        picker._suppressSelectionUpdate = true;
        picker.moveActiveIndex(
          Math.min(picker.activeSkillIndex + 1, picker.activeMatchCount() - 1),
        );
        return;
      }

      if (event.key === 'ArrowUp') {
        event.preventDefault();
        picker._suppressSelectionUpdate = true;
        picker.moveActiveIndex(Math.max(picker.activeSkillIndex - 1, 0));
        return;
      }

      if (event.key === 'Tab') {
        if (picker.activeAutocompleteElement()?.selectActive()) {
          event.preventDefault();
        }
        return;
      }

      if (event.key === 'Escape') {
        event.preventDefault();
        picker._triggerClosed = true;
        picker.triggerContext = null;
        picker.activeSkillIndex = 0;
        return;
      }
    }

    // Input history only when a popup isn't already using the arrow keys.
    // Plain Up at the start recalls older messages; plain Down at the end
    // returns toward the live draft. Modified arrows retain native navigation.
    if (
      !autocompleteOpen &&
      !event.defaultPrevented &&
      !event.shiftKey &&
      !event.ctrlKey &&
      !event.altKey &&
      !event.metaKey
    ) {
      if (event.key === 'ArrowUp' && caretAt(0) && recallMessage(1)) {
        event.preventDefault();
        return;
      }
      if (
        event.key === 'ArrowDown' &&
        historyCursor !== -1 &&
        caretAt(content.length) &&
        recallMessage(-1)
      ) {
        event.preventDefault();
        return;
      }
    }

    if (event.key !== 'Enter' || event.shiftKey) {
      return;
    }

    if (autocompleteOpen) {
      if (picker.activeAutocompleteElement()?.selectActive()) {
        event.preventDefault();
        return;
      }
      // A picker still loading its catalog has no row to choose yet; Enter
      // waits for it instead of sending the partial @/model token as text.
      if (picker.activeAutocompleteLoading()) {
        event.preventDefault();
        return;
      }
    }

    event.preventDefault();
    context.submit();
  };

  const handleInput = () => {
    picker._triggerClosed = false;
    if (!content.trim()) {
      inputOrigin = '';
    }
    noteContentEdited();
    resizeInput();
    picker.updateTriggerContext();
  };

  const handleSelection = () => {
    if (picker._suppressSelectionUpdate) {
      picker._suppressSelectionUpdate = false;
      return;
    }

    picker.updateTriggerContext();
  };

  return {
    get content() {
      return content;
    },
    set content(value) {
      content = value;
    },
    get selectedFiles() {
      return selectedFiles;
    },
    get inputOrigin() {
      return inputOrigin;
    },
    set inputOrigin(value) {
      inputOrigin = value;
    },
    get recalled() {
      return historyCursor !== -1;
    },
    replaceSubmittedText(value) {
      content = value;
      selectedFiles = [];
    },
    get element() {
      return inputElement;
    },
    set element(value) {
      inputElement = value;
    },
    get width() {
      return inputWidth;
    },
    set width(value) {
      inputWidth = value;
    },
    appendShare,
    resetInputHistory,
    refreshDraft,
    noteContentEdited,
    keepFileAsText,
    insertTranscript,
    resizeInput,
    focusInputFromWrapAction,
    handleInput,
    handleSelection,
    handleKeydown,
  };
}
