// @vitest-environment jsdom
import { describe, expect, it, vi } from 'vitest';

import { t } from '../../lib/i18n.js';
import { notifyServerReady } from '../../lib/connectionState.js';
import { setApplicationTimeZone } from '../../lib/dateTimePrefs.svelte.js';
import {
  flushComposerMemory,
  getPendingAttachments,
  renameComposerAgent,
  setPendingAttachments,
} from '../../lib/composerMemory.js';
import {
  reportWidgetState,
  resetWidgetStates,
} from '../../lib/widgetStates.svelte.js';
import {
  FLOATING_HOVER_CLOSE_DELAY_MS,
  HOVER_CARD_SHOW_DELAY_MS,
  TOOLTIP_SHOW_DELAY_MS,
} from '../../lib/tooltip.js';
import {
  buttonLabelled,
  composerInput,
  deferred,
  flushSync,
  getDraft,
  getHistory,
  pressKey,
  pushHistory,
  selectFilesFromPicker,
  setDraft,
  settle,
  setupChatComposerSuite,
  submitComposer,
  typeInComposer,
  uploadAttachment,
  uploaded,
} from './ChatComposer.support.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';

const { mount, unmount } = await import('svelte');
const { default: ContributionContextHost } =
  await import('./ContributionContextHost.support.svelte');
const { default: ChatComposer } = await import('../ChatComposer.svelte');

const attachments = () => document.body.querySelectorAll('.attachment-item');

describe('ChatComposer', () => {
  const composer = setupChatComposerSuite();

  it('composes built-ins and keeps Extension draft actions local to each Chat area', async () => {
    setDraft('agent::first', 'first');
    setDraft('agent::second', 'second');
    let savedSettings = { appearance: { ui_layout: {} } };
    let registry;
    const onSendMessage = vi.fn();
    const instance = mount(ContributionContextHost, {
      target: document.body,
      props: {
        component: ChatComposer,
        instances: [
          { draftKey: 'agent::first', onSendMessage },
          { draftKey: 'agent::second', onSendMessage },
        ],
        source: {
          settings: savedSettings,
          readSettings: async () => savedSettings,
          writeSettings: async (params) =>
            (savedSettings = { appearance: params.appearance }),
          entries: [
            {
              id: 'extension:example:insert',
              extension: 'example',
              epoch: 'epoch',
              surface: 'chat.composer.actions',
              kind: 'action',
              title: 'Insert test content',
              text: 'Insert test content',
              action: {
                command: 'composer.replace',
                params: { text: 'changed' },
              },
            },
            {
              id: 'extension:example:frame',
              extension: 'example',
              epoch: 'epoch',
              surface: 'chat.composer.actions',
              kind: 'view',
              title: 'Draft panel',
              page: {
                extension: 'example',
                page: 'inline',
                epoch: 'epoch',
                entry_url: '/test-frame',
                title: 'Draft panel',
              },
            },
          ],
        },
        onRegistry: (value) => {
          registry = value;
        },
      },
    });
    try {
      flushSync();
      expect(
        await registry.save('chat.composer.actions', {
          hidden: ['core:composer.attachment'],
        }),
      ).toBe(true);
      flushSync();
      expect(
        document.querySelectorAll(
          `[aria-label="${t('chat.attachment.addFile')}"]`,
        ),
      ).toHaveLength(0);
      const inputs = document.querySelectorAll('textarea.msg-input');
      const actions = document.querySelectorAll(
        '[aria-label="Insert test content"]',
      );
      expect(inputs).toHaveLength(2);
      actions[0].click();
      await settle();
      expect([...inputs].map((input) => input.value)).toEqual([
        'changed',
        'second',
      ]);
      expect(getDraft('agent::first')).toBe('changed');
      expect(getDraft('agent::second')).toBe('second');
      // A page may prepare the local draft, but cannot submit it as human
      // input or run Slash Commands through the native Send callback.
      await vi.dynamicImportSettled();
      flushSync();
      const frame = document.querySelector('iframe');
      const child = frame.contentWindow;
      const sent = vi.spyOn(child, 'postMessage');
      frame.dispatchEvent(new Event('load'));
      const init = sent.mock.calls
        .map(([data]) => data)
        .findLast((data) => data.type === 'vbot.extension.init');
      expect(init.ui.commands).not.toContain('chat.submit');
      const message = (data) =>
        window.dispatchEvent(
          new MessageEvent('message', { source: child, origin: 'null', data }),
        );
      message({ ...init, type: 'vbot.extension.ready' });
      message({
        ...init,
        type: 'vbot.extension.call',
        id: 'submit',
        method: 'ui.command',
        params: { name: 'chat.submit', params: {} },
      });
      await settle(3);
      expect(
        sent.mock.calls
          .map(([data]) => data)
          .find((data) => data.id === 'submit'),
      ).toMatchObject({ type: 'vbot.extension.error' });
      expect(onSendMessage).not.toHaveBeenCalled();
      sent.mockRestore();
      expect(await registry.reset('chat.composer.actions')).toBe(true);
      flushSync();
      expect(
        document.querySelectorAll(
          `[aria-label="${t('chat.attachment.addFile')}"]`,
        ),
      ).toHaveLength(2);
    } finally {
      await unmount(instance);
    }
  });

  describe('context usage card', () => {
    function mountContextRing(props = {}) {
      composer.mount({
        contextUsage: { tokens: 4000, estimated: true },
        contextWindow: 10000,
        usage: { input_tokens: 3900, output_tokens: 100 },
        compactionState: 'idle',
        onForceCompaction: vi.fn(),
        ...props,
      });
      return {
        anchor: document.querySelector('.context-ring'),
        trigger: document.querySelector('.context-ring-trigger'),
        card: document.querySelector('.context-card'),
      };
    }

    it('shows used context, share, and the usage breakdown', () => {
      const { trigger, card } = mountContextRing();
      trigger.dispatchEvent(new Event('pointerdown', { bubbles: true }));

      expect(card.dataset.floatingOpen).toBe('true');
      expect(card.querySelector('.context-card__title').textContent).toBe(
        t('chat.contextCardTitle'),
      );
      expect(card.querySelector('.context-card__usage').textContent).toBe(
        '4,000 / 10,000',
      );
      expect(card.querySelector('.context-card__percent').textContent).toBe(
        '40%',
      );
      expect(card.querySelector('.context-card__meter-fill').style.width).toBe(
        '40%',
      );
      expect(card.querySelector('thead').textContent).toContain(
        t('chat.contextCard.iteration'),
      );
      expect(card.querySelector('.context-card__level')).toBeNull();
    });

    it('keeps the card open across pointer travel and invokes Compaction', async () => {
      vi.useFakeTimers();
      try {
        const onForceCompaction = vi.fn();
        const { anchor, card } = mountContextRing({ onForceCompaction });
        expect(card.parentElement).toBe(document.body);

        anchor.dispatchEvent(new Event('pointerenter'));
        await vi.advanceTimersByTimeAsync(HOVER_CARD_SHOW_DELAY_MS);
        expect(card.dataset.floatingOpen).toBe('true');
        anchor.dispatchEvent(new Event('pointerleave'));
        card.dispatchEvent(new Event('pointerenter'));
        await vi.advanceTimersByTimeAsync(500);
        expect(card.dataset.floatingOpen).toBe('true');

        const action = card.querySelector('.context-card__action');
        expect(action.textContent.trim()).toBe(t('chat.compactNow'));
        action.click();
        expect(onForceCompaction).toHaveBeenCalledTimes(1);
        window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
        expect(card.dataset.floatingOpen).not.toBe('true');
      } finally {
        vi.useRealTimers();
      }
    });

    it('reaches the action from the ring by keyboard and returns on Escape', () => {
      const { trigger, card } = mountContextRing();
      expect(trigger.tagName).toBe('BUTTON');
      expect(trigger.getAttribute('aria-label')).toBe(
        t('chat.contextRingLabel'),
      );

      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab' }));
      trigger.focus();
      expect(card.dataset.floatingOpen).toBe('true');
      expect(trigger.getAttribute('aria-describedby')).toBe(card.id);

      trigger.dispatchEvent(
        new KeyboardEvent('keydown', {
          key: 'Tab',
          bubbles: true,
          cancelable: true,
        }),
      );
      expect(document.activeElement).toBe(
        card.querySelector('.context-card__action'),
      );

      window.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Escape', cancelable: true }),
      );
      expect(card.dataset.floatingOpen).toBe('false');
      expect(document.activeElement).toBe(trigger);
    });

    const defaultPolicy = {
      enabled: true,
      trigger: { type: 'context_ratio', threshold: 0.8 },
      strategy: { type: 'summary_tail', tail_tokens: 15000 },
    };

    // The thresholds themselves belong to `contextLimitWarning`; the ring and
    // card show its level and note for the displayed Session's Policy.
    it.each([
      ['the default Policy', defaultPolicy, 6900, 'normal', null],
      ['the default Policy', defaultPolicy, 7000, 'high', 'nearLimit'],
      [
        'the default Policy',
        defaultPolicy,
        8000,
        'high',
        'compactionThresholdReached',
      ],
      ['the default Policy', defaultPolicy, 9000, 'critical', 'atLimit'],
      [
        'an earlier threshold',
        {
          ...defaultPolicy,
          trigger: { type: 'context_ratio', threshold: 0.5 },
        },
        4000,
        'high',
        'nearLimit',
      ],
      [
        'disabled automatic Compaction',
        { ...defaultPolicy, enabled: false },
        7000,
        'high',
        'nearContextLimit',
      ],
      ['an unknown Policy', null, 7000, 'high', 'nearContextLimit'],
    ])(
      'relates the context level to %s (%#)',
      (_label, compactionPolicy, tokens, level, noteKey) => {
        const { anchor, card } = mountContextRing({
          contextUsage: { tokens, estimated: false },
          compactionPolicy,
        });

        expect(anchor.classList.contains(`context-ring--${level}`)).toBe(true);
        expect(card.classList.contains(`context-card--${level}`)).toBe(true);
        expect(
          card.querySelector('.context-card__level')?.textContent.trim() ??
            null,
        ).toBe(noteKey ? t(`chat.contextCard.${noteKey}`) : null);
      },
    );

    it.each([
      ['pending', false, 'chat.compactionPending'],
      ['running', false, 'chat.compactionRunning'],
      ['unavailable', false, 'chat.compactNow'],
      ['idle', true, 'chat.compactionPending'],
    ])(
      'disables Compaction while %s (submitting: %s)',
      (compactionState, compactionSubmitting, labelKey) => {
        const onForceCompaction = vi.fn();
        const { card } = mountContextRing({
          compactionState,
          compactionSubmitting,
          onForceCompaction,
        });
        const button = card.querySelector('.context-card__action');
        expect(button.textContent.trim()).toBe(t(labelKey));
        expect(button.disabled).toBe(true);
        button.click();
        expect(onForceCompaction).not.toHaveBeenCalled();
      },
    );

    it('renders the card without an action when none is wired', () => {
      const { card } = mountContextRing({ onForceCompaction: null });
      expect(card.querySelector('.context-card__action')).toBeNull();
    });
  });

  describe('drafts and history', () => {
    const sessionProps = { draftKey: 'agent::one', historyKey: 'agent' };

    it('keeps a per-Session draft and moves it to the history when sent', async () => {
      setDraft('agent::one', 'half a thought');
      const onSendMessage = vi.fn().mockResolvedValue(true);
      composer.mount({ ...sessionProps, onSendMessage });
      expect(composerInput().value).toBe('half a thought');

      typeInComposer('hello there');
      expect(getDraft('agent::one')).toBe('hello there');

      submitComposer();
      await settle();
      expect(onSendMessage).toHaveBeenCalledWith('hello there');
      expect(composerInput().value).toBe('');
      expect(getDraft('agent::one')).toBe('');
      expect(getHistory('agent')).toEqual(['hello there']);
    });

    it.each(['my draft', 'sent earlier'])(
      'returns to the live draft %j after sending recalled text',
      async (draft) => {
        pushHistory('agent', 'sent earlier');
        const onSendMessage = vi.fn().mockResolvedValue(true);
        composer.mount({ ...sessionProps, onSendMessage });
        typeInComposer(draft, 0);
        pressKey('ArrowUp');
        submitComposer();
        await settle();
        expect(onSendMessage).toHaveBeenCalledWith('sent earlier');
        expect(composerInput().value).toBe(draft);
        expect(getDraft('agent::one')).toBe(draft);
      },
    );

    it.each([
      ['another composer', 'new text', false],
      ['another composer during recall', 'new text', true],
      ['a refused send during recall', '', true],
      ['a repeated input', 'outgoing', false, true],
      ['another composer retyping the same message', 'outgoing', true],
    ])(
      'restores the live draft from %s while previewing a send',
      async (_case, next, recall, typeLocally = false) => {
        const send = Promise.withResolvers();
        pushHistory('agent', 'previous');
        composer.mount({
          ...sessionProps,
          onPreviewMessage: () => ({ finish() {} }),
          onSendMessage: () => send.promise,
        });
        typeInComposer('outgoing');
        submitComposer();
        expect(composerInput().value).toBe('');
        if (recall) {
          pressKey('ArrowUp');
          pressKey('ArrowDown');
          expect(getDraft(sessionProps.draftKey)).toBe('outgoing');
          pressKey('ArrowUp');
        }
        if (next) {
          if (typeLocally) typeInComposer(next);
          else {
            setDraft(sessionProps.draftKey, next.slice(0, 1));
            setDraft(sessionProps.draftKey, next);
          }
          send.resolve(true);
        } else send.reject(new Error('refused'));
        await settle(2);
        if (recall) {
          expect(composerInput().value).toBe('previous');
          pressKey('ArrowDown');
        }
        expect(composerInput().value).toBe(next || 'outgoing');
        expect(getDraft(sessionProps.draftKey)).toBe(next || 'outgoing');
      },
    );

    it('sends /secret with a value without keeping it and opens the Secret form for a bare /secret', async () => {
      const onSendMessage = vi.fn().mockResolvedValue(true);
      const onOpenSecretForm = vi.fn();
      composer.mount({ ...sessionProps, onSendMessage, onOpenSecretForm });

      typeInComposer('/secret API_KEY -- s3cr3t-value');
      expect(getDraft('agent::one')).toBe('');
      submitComposer();
      await settle();
      expect(onSendMessage).toHaveBeenCalledWith(
        '/secret API_KEY -- s3cr3t-value',
      );
      expect(getHistory('agent')).toEqual([]);

      await settle(3);
      typeInComposer('/secret');
      submitComposer();
      await settle();
      expect(onOpenSecretForm).toHaveBeenCalledOnce();
      expect(onSendMessage).toHaveBeenCalledOnce();
      expect(composerInput().value).toBe('');
      expect(getDraft('agent::one')).toBe('');
    });

    it.each([
      ['an in-progress', 'my draft'],
      ['an empty', ''],
    ])(
      'recalls sent messages with the arrow keys and returns to %s draft',
      (_case, draft) => {
        pushHistory('agent', 'first');
        pushHistory('agent', 'second');
        composer.mount(sessionProps);
        typeInComposer(draft);

        const recalled = [
          'ArrowUp',
          'ArrowUp',
          'ArrowUp',
          'ArrowDown',
          'ArrowDown',
        ].map((key) => {
          const input = composerInput();
          const boundary = key === 'ArrowUp' ? 0 : input.value.length;
          input.setSelectionRange(boundary, boundary);
          expect(pressKey(key, { keyup: false }).defaultPrevented).toBe(true);
          return composerInput().value;
        });
        // Up holds at the oldest entry; Down past the newest restores the draft.
        expect(recalled).toEqual(['second', 'first', 'first', 'second', draft]);
      },
    );

    it.each([
      ['inside the first line', 'line one\nline two', 4],
      ['below an explicit line break', 'line one\nline two', 12],
      [
        'inside a wrapped paragraph',
        'A paragraph that wraps. '.repeat(20).trimEnd(),
        400,
      ],
    ])(
      'keeps native cursor movement %s in drafts and recalled messages',
      (_case, text, caret) => {
        pushHistory('agent', text);
        composer.mount(sessionProps);
        typeInComposer(text, caret);

        expect(pressKey('ArrowUp', { keyup: false }).defaultPrevented).toBe(
          false,
        );
        expect(composerInput().value).toBe(text);
        composerInput().setSelectionRange(0, 0);
        expect(pressKey('ArrowUp', { keyup: false }).defaultPrevented).toBe(
          true,
        );
        composerInput().setSelectionRange(caret, caret);
        expect(pressKey('ArrowDown', { keyup: false }).defaultPrevented).toBe(
          false,
        );
        expect(composerInput().value).toBe(text);
        expect(getDraft('agent::one')).toBe(text);
      },
    );

    it.each([
      ['a selection', null],
      ['Shift', { shiftKey: true }],
      ['Ctrl', { ctrlKey: true }],
      ['Alt', { altKey: true }],
      ['Meta', { metaKey: true }],
      ['IME composition', { isComposing: true }],
      ['legacy IME composition', { keyCode: 229 }],
    ])(
      'leaves history-boundary arrows with %s to the editor',
      (_case, flags) => {
        pushHistory('agent', 'sent message');
        composer.mount(sessionProps);
        typeInComposer('draft', 0);

        for (const key of ['ArrowUp', 'ArrowDown']) {
          if (key === 'ArrowDown') {
            composerInput().setSelectionRange(0, 0);
            pressKey('ArrowUp', { keyup: false });
          }
          const input = composerInput();
          const value = input.value;
          const boundary = key === 'ArrowUp' ? 0 : value.length;
          input.setSelectionRange(
            flags ? boundary : 0,
            flags ? boundary : value.length,
          );
          expect(
            pressKey(key, { keyup: false, ...flags }).defaultPrevented,
          ).toBe(false);
          expect(input.value).toBe(value);
          expect(getDraft('agent::one')).toBe('draft');
        }
      },
    );
  });

  describe('sending', () => {
    it('offers no stop control while nothing runs', () => {
      composer.mount({ isRunning: false, onCancelRun: vi.fn() });
      expect(buttonLabelled('chat.cancelRun')).toBeNull();
      expect(buttonLabelled('chat.stopAll')).toBeNull();
      expect(buttonLabelled('chat.stopOptions')).toBeNull();
    });

    it('offers Stop all alone while only background work runs, also with a disabled composer', () => {
      const onStopAll = vi.fn();
      composer.mount({
        isRunning: false,
        backgroundWorkRunning: true,
        disabled: true,
        onStopAll,
      });

      expect(buttonLabelled('chat.cancelRun')).toBeNull();
      const stopAllButton = buttonLabelled('chat.stopAll');
      expect(stopAllButton.disabled).toBe(false);
      stopAllButton.click();
      expect(onStopAll).toHaveBeenCalledOnce();
    });

    it.each([
      ['a Run is active', { isRunning: true }],
      ['the composer itself is disabled', { isRunning: true, disabled: true }],
    ])('offers the stop control while %s', (_case, props) => {
      const onCancelRun = vi.fn();
      composer.mount({ ...props, onCancelRun });

      const stopButton = buttonLabelled('chat.cancelRun');
      expect(stopButton.disabled).toBe(false);
      stopButton.click();
      expect(onCancelRun).toHaveBeenCalledTimes(1);
    });

    it('disables the stop control while a cancel is in flight', () => {
      composer.mount({ isRunning: true, cancelling: true });
      expect(buttonLabelled('chat.cancelRun')).toBeNull();
      expect(buttonLabelled('cancel.cancelling').disabled).toBe(true);
    });

    it('says why Send is unavailable until there is something to send', async () => {
      vi.useFakeTimers();
      composer.mount();
      const hoverSend = async () => {
        // A disabled button's tooltip lives on its wrapping anchor.
        const button = buttonLabelled('chat.sendMessage');
        const anchor = button.parentElement.matches('.tooltip-anchor')
          ? button.parentElement
          : button;
        anchor.dispatchEvent(new Event('pointerenter'));
        await vi.advanceTimersByTimeAsync(TOOLTIP_SHOW_DELAY_MS);
        const text = document.getElementById('app-tooltip').textContent;
        anchor.dispatchEvent(new Event('pointerleave'));
        await vi.advanceTimersByTimeAsync(FLOATING_HOVER_CLOSE_DELAY_MS);
        return text;
      };

      expect(buttonLabelled('chat.sendMessage').disabled).toBe(true);
      expect(await hoverSend()).toBe(t('chat.sendUnavailableEmpty'));

      typeInComposer('Hello');
      expect(buttonLabelled('chat.sendMessage').disabled).toBe(false);
      expect(await hoverSend()).toBe(
        t('chat.sendMessage') + t('chat.sendMessageHint'),
      );
    });

    it('focuses the message field when the composer padding is pressed', () => {
      composer.mount();
      const event = new MouseEvent('mousedown', {
        bubbles: true,
        cancelable: true,
      });
      document.body.querySelector('.input-wrap').dispatchEvent(event);

      expect(event.defaultPrevented).toBe(true);
      expect(document.activeElement).toBe(composerInput());
    });

    it('resets the field height after clearing or sending a tall draft', async () => {
      const onSendMessage = vi.fn().mockResolvedValue(true);
      composer.mount({ onSendMessage });
      const input = composerInput();
      const field = input.parentElement;
      let height = 22;
      vi.spyOn(field, 'getBoundingClientRect').mockImplementation(() => ({
        height,
      }));
      Object.defineProperty(input, 'scrollHeight', {
        configurable: true,
        get() {
          // The chat must never gain the space temporarily vacated by a
          // tall draft during the browser's intermediate layout.
          if (height > 22) {
            expect(field.style.minHeight).toBe('144px');
            return input.style.height === 'auto' ? height : 22;
          }
          return 144;
        },
      });

      typeInComposer('line one\nline two\nline three');
      expect(input.style.height).toBe('144px');
      height = 144;
      typeInComposer('line');
      expect(input.style.height).toBe('22px');
      expect(field.style.minHeight).toBe('');
      typeInComposer('');
      height = 22;
      expect(input.style.height).toBe('');

      typeInComposer('line one\nline two\nline three');
      submitComposer();
      await settle();
      expect(onSendMessage).toHaveBeenCalledWith(
        'line one\nline two\nline three',
      );
      expect(input.value).toBe('');
      expect(input.style.height).toBe('');
    });

    it.each([
      ['isComposing', { isComposing: true }],
      ['keyCode 229', { keyCode: 229 }],
    ])(
      'leaves an IME-confirming Enter to the composition (%s)',
      async (_label, compositionFlags) => {
        const onSendMessage = vi.fn().mockResolvedValue(true);
        composer.mount({ draftKey: 'a::s1', historyKey: 'a', onSendMessage });
        typeInComposer('にほんご');

        const confirming = pressKey('Enter', {
          keyup: false,
          ...compositionFlags,
        });
        await settle();
        expect(confirming.defaultPrevented).toBe(false);
        expect(onSendMessage).not.toHaveBeenCalled();
        expect(composerInput().value).toBe('にほんご');

        pressKey('Enter', { keyup: false });
        await settle();
        expect(onSendMessage).toHaveBeenCalledWith('にほんご');
      },
    );

    it.each([
      ['an image', 'photo.png', 'image/png', 'media'],
      ['audio', 'voice.ogg', 'audio/ogg', 'media'],
      ['a text file', 'note.txt', 'text/plain', 'file'],
      ['an archive', 'files.zip', 'application/octet-stream', 'file'],
    ])(
      'sends %s upload as a %s block',
      async (_case, filename, mediaType, blockType) => {
        const onSendMessage = vi.fn().mockResolvedValue(true);
        uploadAttachment.mockResolvedValue(
          uploaded('attachment-1', filename, mediaType),
        );
        composer.mount({ onSendMessage });
        expect(document.querySelector('.attachment-file-input').accept).toBe(
          '',
        );

        await selectFilesFromPicker(
          new File(['data'], filename, { type: mediaType }),
        );
        submitComposer();

        expect(onSendMessage).toHaveBeenCalledWith([
          {
            type: blockType,
            attachment_id: 'attachment-1',
            filename,
            media_type: mediaType,
          },
        ]);
      },
    );

    it('appends Android shares to the active draft without sending or replacing it', async () => {
      const userAgent = vi
        .spyOn(navigator, 'userAgent', 'get')
        .mockReturnValue('WebView vBotAndroid/1');
      try {
        const draftKey = 'agent::one';
        const onSendMessage = vi.fn();
        const props = reactiveProps({
          draftKey,
          onSendMessage,
          receiveAndroidShares: false,
        });
        composer.mount(props);
        typeInComposer('draft');
        const file = new File(['data'], 'sample.txt', { type: 'text/plain' });
        uploadAttachment.mockResolvedValue(
          uploaded('attachment-1', file.name, file.type),
        );
        const share = () =>
          window.dispatchEvent(
            new CustomEvent('vbot-android-share', {
              detail: { text: 'shared', files: [file] },
            }),
          );
        share();
        expect(window.vbotAndroidReady).toBeUndefined();
        expect(uploadAttachment).not.toHaveBeenCalled();
        props.receiveAndroidShares = true;
        flushSync();
        expect(window.vbotAndroidReady).toBe(true);
        share();
        await settle();
        expect(getDraft(draftKey)).toBe('draft\nshared');
        expect(composerInput().value).toBe('draft\nshared');
        expect(uploadAttachment.mock.calls[0][0]).toBe(file);
        expect(attachments()).toHaveLength(1);
        expect(onSendMessage).not.toHaveBeenCalled();
        props.disabled = true;
        flushSync();
        expect(window.vbotAndroidReady).toBeUndefined();
      } finally {
        userAgent.mockRestore();
      }
    });

    it('leaves dragged text to the input and accepts dropped files', async () => {
      composer.mount();
      const drag = (type, types, files = []) => {
        const event = new Event(type, { bubbles: true, cancelable: true });
        event.dataTransfer = { types, files };
        composerInput().dispatchEvent(event);
        flushSync();
        return event.defaultPrevented;
      };
      expect(drag('dragover', ['text/plain'])).toBe(false);
      expect(document.querySelector('.drag-over')).toBeNull();
      expect(drag('drop', ['text/plain'])).toBe(false);
      expect(uploadAttachment).not.toHaveBeenCalled();

      const file = new File(['note'], 'note.txt', { type: 'text/plain' });
      uploadAttachment.mockResolvedValue(
        uploaded('attachment-1', file.name, file.type),
      );
      expect(drag('dragover', ['Files'])).toBe(true);
      expect(document.querySelector('.drag-over')).toBeTruthy();
      expect(drag('drop', ['Files'], [file])).toBe(true);
      await settle();
      expect(uploadAttachment.mock.calls[0][0]).toBe(file);
      expect(document.querySelector('.drag-over')).toBeNull();
    });

    it('keeps pasted files and names a screenshot by the time in the application zone', async () => {
      vi.useFakeTimers({ toFake: ['Date'] });
      // 20:00:05 on New Year's Eve in New York is 2027 in UTC.
      vi.setSystemTime(new Date('2027-01-01T01:00:05Z'));
      setApplicationTimeZone('America/New_York');
      try {
        const archive = new File(['zip'], 'bundle.zip', {
          type: 'application/zip',
        });
        uploadAttachment
          .mockResolvedValueOnce(
            uploaded('attachment-1', 'pasted.png', 'image/png'),
          )
          .mockResolvedValueOnce(
            uploaded('attachment-2', archive.name, 'application/octet-stream'),
          );
        composer.mount();
        const paste = new Event('paste', { bubbles: true, cancelable: true });
        paste.clipboardData = {
          items: [
            {
              kind: 'file',
              type: 'image/png',
              getAsFile: () => new File(['png'], '', { type: 'image/png' }),
            },
            { kind: 'file', type: archive.type, getAsFile: () => archive },
          ],
        };
        composerInput().dispatchEvent(paste);
        await settle();

        expect(uploadAttachment.mock.calls[0][0].name).toBe(
          'screenshot-2026-12-31-20-00-05.png',
        );
        expect(uploadAttachment.mock.calls[1][0]).toBe(archive);
      } finally {
        setApplicationTimeZone('UTC');
        vi.useRealTimers();
      }
    });

    it('retries only an interrupted file with its existing transfer when the server returns', async () => {
      const failed = new File(['a'], 'a.txt', { type: 'text/plain' });
      const successful = new File(['b'], 'b.txt', { type: 'text/plain' });
      uploadAttachment
        .mockRejectedValueOnce(
          Object.assign(new Error('offline'), { code: 'network_error' }),
        )
        .mockResolvedValueOnce(uploaded('second', 'b.txt', 'text/plain'))
        .mockResolvedValueOnce(uploaded('first', 'a.txt', 'text/plain'));
      const onSendMessage = vi.fn().mockResolvedValue(true);
      composer.mount({ draftKey: 'a::s', onSendMessage });
      await selectFilesFromPicker(failed, successful);
      expect(attachments()).toHaveLength(2);
      const retry = attachments()[0].querySelector('.attachment-meta button');
      retry.focus();
      expect(
        document.getElementById(retry.getAttribute('aria-describedby'))
          ?.textContent,
      ).toBe('offline');
      submitComposer();
      expect(onSendMessage).not.toHaveBeenCalled();
      await composer.unmount();
      composer.mount({ draftKey: 'a::other' });
      expect(attachments()).toHaveLength(0);
      await composer.unmount();
      composer.mount({ draftKey: 'a::s', onSendMessage });
      notifyServerReady();
      await settle();
      expect(uploadAttachment.mock.calls.map(([file]) => file)).toEqual([
        failed,
        successful,
        failed,
      ]);
      expect(uploadAttachment.mock.calls[0][1].transfer).toBe(
        uploadAttachment.mock.calls[2][1].transfer,
      );
      submitComposer();
      expect(
        onSendMessage.mock.calls[0][0].map((file) => file.attachment_id),
      ).toEqual(['first', 'second']);
    });

    it('offers changed widget states as chips and sends the ones not removed', async () => {
      resetWidgetStates();
      reportWidgetState('agent::one', 'w1', {
        title: 'Typography',
        state: { size: 1 },
        initial: true,
      });
      reportWidgetState('agent::one', 'w1', { state: { size: 2 } });
      reportWidgetState('agent::one', 'w2', {
        title: 'Colors',
        state: { hue: 'red' },
      });
      reportWidgetState('agent::two', 'w3', { state: { other: true } });
      const onSendMessage = vi.fn().mockResolvedValue(true);
      composer.mount({
        draftKey: 'agent::one',
        historyKey: 'agent',
        onSendMessage,
      });
      const chips = () =>
        Array.from(
          document.body.querySelectorAll('.composer-widget-state'),
          (chip) => chip.textContent.replace(/\s+/g, ' ').trim(),
        );

      expect(chips()).toEqual(['Typography size 2', 'Colors hue red']);
      Array.from(document.body.querySelectorAll('button'))
        .find(
          (button) =>
            button.getAttribute('aria-label') ===
            t('chat.widgetState.removeNamed', { name: 'Colors' }),
        )
        .click();
      flushSync();
      expect(chips()).toEqual(['Typography size 2']);

      typeInComposer('apply');
      submitComposer();
      await settle();

      expect(onSendMessage).toHaveBeenCalledWith('apply', {
        widgetStates: [{ widget_id: 'w1', state: { size: 2 } }],
      });
      resetWidgetStates();
    });

    it('keeps the draft and attachments for an inline retry when send admission fails', async () => {
      const onSendMessage = vi
        .fn()
        .mockRejectedValueOnce(new Error('Offline'))
        .mockResolvedValue(true);
      uploadAttachment.mockResolvedValue(
        uploaded('attachment-file-1', 'paper.pdf', 'application/pdf'),
      );
      composer.mount({
        draftKey: 'agent::one',
        historyKey: 'agent',
        onSendMessage,
      });

      typeInComposer('keep this');
      await selectFilesFromPicker(
        new File(['pdf-content'], 'paper.pdf', { type: 'application/pdf' }),
      );
      submitComposer();
      await settle();

      expect(onSendMessage).toHaveBeenCalledWith([
        { type: 'text', text: 'keep this' },
        {
          type: 'file',
          attachment_id: 'attachment-file-1',
          filename: 'paper.pdf',
          media_type: 'application/pdf',
        },
      ]);
      expect(composerInput().value).toBe('keep this');
      expect(getDraft('agent::one')).toBe('keep this');
      expect(attachments()).toHaveLength(1);
      expect(getHistory('agent')).toEqual([]);
      await vi.waitFor(() =>
        expect(document.querySelector('[role="alert"]')?.textContent).toContain(
          'Offline',
        ),
      );
      typeInComposer('a different draft');
      flushSync();
      expect(document.querySelector('[role="alert"]')).toBeNull();
      typeInComposer('keep this');
      flushSync();
      const notice = document.querySelector('[role="alert"]');
      expect(notice.textContent).toContain('Offline');
      expect(notice.textContent).toContain(t('chat.draftRetained'));
      notice.querySelector('button').click();
      await vi.waitFor(() => expect(composerInput().value).toBe(''));
      expect(onSendMessage.mock.calls[1]).toEqual(onSendMessage.mock.calls[0]);
      expect(composerInput().value).toBe('');
      expect(attachments()).toHaveLength(0);
    });

    it.each([
      ['finished', false, false],
      ['still running', true, false],
      ['still running after unmount', true, true],
      ['refused after unmount', true, true, true],
    ])(
      'continues what a draft gained during its first send in the created Session (upload %s)',
      async (_upload, uploadOutlastsSend, unmountBeforeAdmission, refused) => {
        const send = deferred();
        const upload = deferred();
        const onSendMessage = vi.fn(() => send.promise);
        const later = uploaded(
          'attachment-file-2',
          'later.pdf',
          'application/pdf',
        );
        uploadAttachment.mockImplementation(() =>
          uploadOutlastsSend ? upload.promise : Promise.resolve(later),
        );
        const draft = { draftKey: 'agent::~draft-0', historyKey: 'agent' };
        composer.mount({ ...draft, onSendMessage });

        typeInComposer('first message');
        submitComposer();
        await settle();
        typeInComposer('follow-up');
        await selectFilesFromPicker(
          new File(['pdf-content'], 'later.pdf', { type: 'application/pdf' }),
        );
        if (unmountBeforeAdmission) await composer.unmount();
        if (refused) {
          upload.resolve(Promise.reject(new Error('refused')));
          await settle(2);
        }
        send.resolve({ draftKey: 'agent::created' });
        await settle();
        if (unmountBeforeAdmission) {
          composer.mount({ ...draft, onSendMessage });
          expect(attachments()).toHaveLength(0);
          await composer.unmount();
          composer.mount({ draftKey: 'agent::created', onSendMessage });
          expect(attachments()).toHaveLength(1);
          submitComposer();
          expect(onSendMessage).toHaveBeenCalledTimes(1);
        }
        if (!refused) upload.resolve(later);
        await settle();

        expect(onSendMessage).toHaveBeenCalledWith('first message');
        expect(getHistory('agent')).toEqual(['first message']);
        expect(getDraft('agent::~draft-0')).toBe('');
        expect(getDraft('agent::created')).toBe('follow-up');

        await composer.unmount();
        composer.mount({ ...draft, onSendMessage });
        expect(composerInput().value).toBe('');
        expect(attachments()).toHaveLength(0);

        await composer.unmount();
        composer.mount({ draftKey: 'agent::created', historyKey: 'agent' });
        expect(composerInput().value).toBe('follow-up');
        expect(attachments()).toHaveLength(1);
      },
    );

    it('keeps an admitted draft and its attachments consumed through Agent rename', async () => {
      const send = deferred();
      const onSendMessage = vi.fn(() => send.promise);
      const props = reactiveProps({
        draftKey: 'alpha::session',
        historyKey: 'alpha',
        onSendMessage,
      });
      uploadAttachment.mockResolvedValue(
        uploaded('uploaded', 'brief.pdf', 'application/pdf'),
      );
      composer.mount(props);
      typeInComposer('send this once');
      await selectFilesFromPicker(
        new File(['pdf'], 'brief.pdf', { type: 'application/pdf' }),
      );
      submitComposer();
      await settle();

      renameComposerAgent('alpha', 'gamma');
      props.draftKey = 'gamma::session';
      props.historyKey = 'gamma';
      flushSync();
      send.resolve(true);
      await settle(2);

      expect(composerInput().value).toBe('');
      expect(getPendingAttachments('gamma::session')).toEqual([]);
      expect(getHistory('alpha')).toEqual([]);
      expect(getHistory('gamma')).toEqual(['send this once']);
    });

    it.each(['before', 'after'])(
      'waits for uploads and submits in selection order when adding a file %s remount',
      async (when) => {
        const upload = deferred();
        const second = deferred();
        const notes = new File(['notes'], 'notes.txt', { type: 'text/plain' });
        const finishNotes = () =>
          second.resolve(uploaded('second', 'notes.txt', 'text/plain'));
        const onSendMessage = vi.fn().mockResolvedValue(true);
        uploadAttachment
          .mockReturnValueOnce(upload.promise)
          .mockReturnValueOnce(second.promise);
        const props = { draftKey: 'alpha::session', onSendMessage };
        composer.mount(props);
        typeInComposer('Send with the file');
        await selectFilesFromPicker(
          new File(['pdf'], 'brief.pdf', { type: 'application/pdf' }),
          ...(when === 'before' ? [notes] : []),
        );
        if (when === 'before') {
          finishNotes();
          await settle();
        }
        await composer.unmount();
        composer.mount(props);
        if (when === 'after') await selectFilesFromPicker(notes);
        expect(
          [...attachments()].map(
            (item) => item.querySelector('.attachment-name').textContent,
          ),
        ).toEqual(['brief.pdf', 'notes.txt']);

        submitComposer();
        await settle();
        expect(onSendMessage).not.toHaveBeenCalled();

        upload.resolve(uploaded('uploaded', 'brief.pdf', 'application/pdf'));
        if (when === 'after') finishNotes();
        await settle(2);
        submitComposer();
        await settle();
        expect(uploadAttachment).toHaveBeenCalledTimes(2);
        expect(onSendMessage).toHaveBeenCalledWith([
          { type: 'text', text: 'Send with the file' },
          {
            type: 'file',
            attachment_id: 'uploaded',
            filename: 'brief.pdf',
            media_type: 'application/pdf',
          },
          {
            type: 'file',
            attachment_id: 'second',
            filename: 'notes.txt',
            media_type: 'text/plain',
          },
        ]);
      },
    );

    it('settles an upload on the renamed draft after its composer unmounted', async () => {
      const upload = deferred();
      uploadAttachment.mockReturnValue(upload.promise);
      composer.mount({ draftKey: 'alpha::session' });
      await selectFilesFromPicker(
        new File(['pdf'], 'brief.pdf', { type: 'application/pdf' }),
      );
      await composer.unmount();
      renameComposerAgent('alpha', 'gamma');
      composer.mount({ draftKey: 'gamma::session' });
      upload.resolve(
        uploaded('renamed-upload', 'brief.pdf', 'application/pdf'),
      );
      await settle(2);

      expect(getPendingAttachments('alpha::session')).toEqual([]);
      expect(getPendingAttachments('gamma::session')).toMatchObject([
        { attachment_id: 'renamed-upload' },
      ]);
      expect(attachments()).toHaveLength(1);
    });

    it.each([false, true])(
      'keeps uploading attachments through an Agent rename (hidden: %s)',
      async (hidden) => {
        const upload = deferred();
        const file = uploaded('renamed-upload', 'brief.pdf', 'application/pdf');
        uploadAttachment.mockReturnValue(upload.promise);
        const onSendMessage = vi.fn().mockResolvedValue(true);
        const props = reactiveProps({
          draftKey: 'alpha::session',
          historyKey: 'alpha',
          onSendMessage,
        });
        composer.mount(props);
        await selectFilesFromPicker(
          new File(['pdf'], 'brief.pdf', { type: 'application/pdf' }),
        );
        if (hidden) {
          props.draftKey = 'other::session';
          flushSync();
        }

        renameComposerAgent('alpha', 'gamma');
        if (!hidden) {
          props.draftKey = 'gamma::session';
          props.historyKey = 'gamma';
        }
        flushSync();
        upload.resolve(file);
        await settle();
        props.draftKey = 'gamma::session';
        props.historyKey = 'gamma';
        flushSync();

        expect(attachments()).toHaveLength(1);
        expect(getPendingAttachments('alpha::session')).toEqual([]);
        expect(getPendingAttachments('gamma::session')).toMatchObject([
          { attachment_id: file.attachment_id },
        ]);
        submitComposer();
        await settle();
        expect(onSendMessage).toHaveBeenCalledWith([
          {
            type: 'file',
            attachment_id: file.attachment_id,
            filename: file.filename,
            media_type: file.media_type,
          },
        ]);
      },
    );

    it('keeps completed attachments with their original Session across composer mounts', async () => {
      uploadAttachment.mockResolvedValue(
        uploaded('attachment-file-1', 'diagram.png', 'image/png'),
      );
      const first = {
        draftKey: 'agent-one::session-one',
        historyKey: 'agent-one',
      };
      composer.mount(first);
      await selectFilesFromPicker(
        new File(['image-content'], 'diagram.png', { type: 'image/png' }),
      );
      expect(attachments()).toHaveLength(1);

      await composer.unmount();
      composer.mount({
        draftKey: 'agent-two::session-two',
        historyKey: 'agent-two',
      });
      expect(attachments()).toHaveLength(0);

      await composer.unmount();
      const onSendMessage = vi.fn().mockResolvedValue(true);
      composer.mount({ ...first, onSendMessage });
      expect(attachments()).toHaveLength(1);
      expect(
        document.querySelector('.attachment-thumb').getAttribute('src'),
      ).toBe('/api/attachments/attachment-file-1?w=320');
      expect(document.querySelector('.attachment-hover-image')).toBeNull();
      document.querySelector('.attachment-thumb-trigger').focus();
      flushSync();
      expect(
        document.querySelector('.attachment-hover-image').getAttribute('src'),
      ).toBe('/api/attachments/attachment-file-1?w=640');
      submitComposer();
      await settle();

      expect(onSendMessage).toHaveBeenCalledWith([
        {
          type: 'media',
          attachment_id: 'attachment-file-1',
          filename: 'diagram.png',
          media_type: 'image/png',
        },
      ]);
    });

    it.each([false, true])(
      'drops remotely removed attachments while retaining the scoped upload (hidden: %s)',
      async (hidden) => {
        const firstKey = 'agent::first';
        const oldFile = uploaded('old-file', 'old.pdf', 'application/pdf');
        const newFile = uploaded('new-file', 'new.pdf', 'application/pdf');
        setPendingAttachments(firstKey, [oldFile]);
        flushComposerMemory();
        const upload = deferred();
        uploadAttachment.mockReturnValue(upload.promise);
        const onSendMessage = vi.fn().mockResolvedValue(true);
        const props = reactiveProps({ draftKey: firstKey, onSendMessage });
        composer.mount(props);
        await selectFilesFromPicker(
          new File(['new'], 'new.pdf', { type: 'application/pdf' }),
        );
        if (hidden) {
          props.draftKey = 'agent::second';
          await settle();
          expect(attachments()).toHaveLength(0);
        }

        const storageKey = 'vbot.composer.attachments.v1';
        localStorage.setItem(storageKey, '{}');
        window.dispatchEvent(
          new StorageEvent('storage', {
            key: storageKey,
            newValue: '{}',
            storageArea: localStorage,
          }),
        );
        await settle();
        if (!hidden) {
          expect(
            [...attachments()].map(
              (item) => item.querySelector('.attachment-name').textContent,
            ),
          ).toEqual(['new.pdf']);
          expect(buttonLabelled('chat.sendMessage').disabled).toBe(true);
        }
        upload.resolve(newFile);
        await settle();
        props.draftKey = firstKey;
        await settle();
        expect(
          [...attachments()].map(
            (item) => item.querySelector('.attachment-name').textContent,
          ),
        ).toEqual(['new.pdf']);
        flushComposerMemory();
        expect(JSON.parse(localStorage.getItem(storageKey))[firstKey]).toEqual(
          getPendingAttachments(firstKey),
        );
        expect(
          getPendingAttachments(firstKey).map((item) => item.attachment_id),
        ).toEqual(['new-file']);
        submitComposer();
        await settle();
        expect(onSendMessage).toHaveBeenCalledWith([
          {
            type: 'file',
            attachment_id: 'new-file',
            filename: 'new.pdf',
            media_type: 'application/pdf',
          },
        ]);
        expect(attachments()).toHaveLength(0);
        expect(getPendingAttachments(firstKey)).toEqual([]);
      },
    );

    it.each(['storage', 'same document'])(
      'adopts %s additions in an empty scope and only clears the admitted attachment',
      async (source) => {
        const draftKey = 'agent::first';
        const first = uploaded('first', 'first.pdf', 'application/pdf');
        const second = uploaded('second', 'second.pdf', 'application/pdf');
        const send = deferred();
        composer.mount({ draftKey, onSendMessage: () => send.promise });
        const adopt = (files) => {
          if (source === 'same document')
            setPendingAttachments(draftKey, files);
          else {
            const key = 'vbot.composer.attachments.v1';
            const newValue = JSON.stringify({ [draftKey]: files });
            localStorage.setItem(key, newValue);
            window.dispatchEvent(
              new StorageEvent('storage', {
                key,
                newValue,
                storageArea: localStorage,
              }),
            );
          }
        };
        adopt([first]);
        await settle();
        expect(attachments()).toHaveLength(1);
        submitComposer();
        adopt([first, second]);
        await settle();
        expect(attachments()).toHaveLength(2);
        send.resolve(true);
        await settle();
        expect(
          [...attachments()].map(
            (item) => item.querySelector('.attachment-name').textContent,
          ),
        ).toEqual(['second.pdf']);
        expect(
          getPendingAttachments(draftKey).map((item) => item.attachment_id),
        ).toEqual(['second']);
      },
    );
  });
});
