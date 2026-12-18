// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  buttonLabelled,
  composerInput,
  deferred,
  getDraft,
  pressKey,
  settle,
  setupChatComposerSuite,
  submitComposer,
  typeInComposer,
  uploadAttachment,
  uploaded,
} from './ChatComposer.support.js';
import { createQuickChatCaptures } from '../../lib/quickChatCaptures.svelte.js';
import { t } from '../../lib/i18n.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';

describe('Quick Chat composer', () => {
  const composer = setupChatComposerSuite();
  const draftKey = 'agent::quick';
  afterEach(() => {
    delete window.pywebview;
  });

  function open(props = {}) {
    const api = {
      quickChatApprove: vi.fn().mockResolvedValue(null),
      quickChatImage: vi.fn().mockResolvedValue(btoa('image')),
      quickChatSent: vi.fn().mockResolvedValue(true),
    };
    window.pywebview = { api };
    const captures = createQuickChatCaptures();
    const onSendMessage = vi.fn().mockResolvedValue(true);
    const options = reactiveProps({ draftKey, onSendMessage, ...props });
    composer.mount(options, {
      context: new Map([['quickChatCaptures', captures]]),
    });
    captures.update(['one']);
    captures.focus();
    return { api, captures, onSendMessage, options };
  }

  it('honors focus from either ChatView or a capture even with equal request numbers', async () => {
    const { captures, options } = open({ focusRequest: 0 });
    await settle(2);
    const input = composerInput();
    input.blur();
    options.focusRequest = 1;
    await settle(2);
    expect(document.activeElement).toBe(input);
    input.blur();
    options.focusRequest = 0;
    await settle(2);
    expect(document.activeElement).not.toBe(input);
    captures.focus();
    await settle(2);
    expect(document.activeElement).toBe(input);
  });

  it('only uploads on Send and consumes just the admitted snapshot across retries', async () => {
    const { api, captures, onSendMessage } = open();
    const admission = deferred();
    onSendMessage
      .mockRejectedValueOnce(new Error('offline'))
      .mockReturnValueOnce(admission.promise);
    uploadAttachment.mockResolvedValue(
      uploaded('first', 'screenshot.png', 'image/png'),
    );
    await settle(2);
    expect(document.activeElement).toBe(composerInput());
    expect(buttonLabelled('chat.sendMessage').disabled).toBe(false);
    expect(api.quickChatImage).not.toHaveBeenCalled();
    expect(api.quickChatApprove).not.toHaveBeenCalled();
    expect(uploadAttachment).not.toHaveBeenCalled();

    pressKey('Enter');
    await vi.waitFor(() =>
      expect(document.querySelector('[role="alert"]')).toBeTruthy(),
    );
    expect(uploadAttachment.mock.calls[0][0]).toMatchObject({
      type: 'image/png',
      size: 5,
    });
    expect(onSendMessage).toHaveBeenCalledWith([
      expect.objectContaining({ type: 'media', attachment_id: 'first' }),
    ]);
    expect(api.quickChatSent).not.toHaveBeenCalled();

    submitComposer();
    await vi.waitFor(() => expect(onSendMessage).toHaveBeenCalledTimes(2));
    captures.update(['one', 'two']);
    admission.resolve(true);
    await vi.waitFor(() => expect(api.quickChatSent).toHaveBeenCalledOnce());
    expect(onSendMessage).toHaveBeenCalledTimes(2);
    expect(api.quickChatImage.mock.calls).toEqual([['one']]);
    expect(api.quickChatApprove.mock.calls).toEqual([[['one']]]);
    expect(uploadAttachment).toHaveBeenCalledTimes(1);
    expect(api.quickChatSent.mock.calls).toEqual([[['one']]]);

    api.quickChatSent.mockRejectedValueOnce(new Error('popup closed'));
    uploadAttachment.mockResolvedValue(
      uploaded('second', 'screenshot.png', 'image/png'),
    );
    typeInComposer('next');
    submitComposer();
    await vi.waitFor(() => expect(captures.acknowledgementFailed).toBe(true));
    expect(onSendMessage).toHaveBeenLastCalledWith([
      { type: 'text', text: 'next' },
      expect.objectContaining({ type: 'media', attachment_id: 'second' }),
    ]);
    expect(buttonLabelled('chat.sendMessage').disabled).toBe(true);
    expect(getDraft(draftKey)).toBe('');
  });

  it('requests approval on Send but reads the images only after file lookup', async () => {
    const listing = deferred();
    const onListFilesForSubmit = vi.fn(() => listing.promise);
    const { api, onSendMessage } = open({ onListFilesForSubmit });
    uploadAttachment.mockResolvedValue(
      uploaded('first', 'screenshot.png', 'image/png'),
    );
    typeInComposer('explain @folder/file.txt please');
    submitComposer();
    await vi.waitFor(() => expect(onListFilesForSubmit).toHaveBeenCalledOnce());
    expect(api.quickChatApprove).toHaveBeenCalledBefore(onListFilesForSubmit);
    expect(api.quickChatImage).not.toHaveBeenCalled();
    listing.resolve({ files: ['folder/file.txt'] });
    await vi.waitFor(() => expect(onSendMessage).toHaveBeenCalledOnce());
    expect(api.quickChatImage).toHaveBeenCalledWith('one');
  });

  it('keeps the typed draft when a pending screenshot is removed during its native read', async () => {
    const { api, captures, onSendMessage } = open();
    const read = deferred();
    api.quickChatImage.mockReturnValueOnce(read.promise);
    typeInComposer('explain this');
    submitComposer();
    await vi.waitFor(() =>
      expect(api.quickChatImage).toHaveBeenCalledWith('one'),
    );
    captures.update([]);
    read.resolve(btoa('image'));
    await vi.waitFor(() =>
      expect(buttonLabelled('chat.sendMessage').disabled).toBe(false),
    );
    expect(uploadAttachment).not.toHaveBeenCalled();
    expect(onSendMessage).not.toHaveBeenCalled();
    expect(getDraft(draftKey)).toBe('explain this');
    submitComposer();
    expect(onSendMessage).toHaveBeenCalledWith('explain this');
    expect(api.quickChatSent).not.toHaveBeenCalled();
  });

  it('stops at a declined native share without opening more dialogs or sending text alone', async () => {
    const { api, captures, onSendMessage } = open();
    captures.update(['one', 'two']);
    api.quickChatApprove.mockRejectedValueOnce(new Error('declined'));
    typeInComposer('my question');
    submitComposer();
    await vi.waitFor(() =>
      expect(document.querySelector('[role="alert"]')?.textContent).toContain(
        t('quickChat.sharingDeclined'),
      ),
    );
    expect(api.quickChatApprove.mock.calls).toEqual([[['one', 'two']]]);
    expect(api.quickChatImage).not.toHaveBeenCalled();
    expect(uploadAttachment).not.toHaveBeenCalled();
    expect(onSendMessage).not.toHaveBeenCalled();
    expect(getDraft(draftKey)).toBe('my question');
  });
});
