// @vitest-environment jsdom
import { describe, expect, it, vi } from 'vitest';

import {
  flushAsync,
  flushSync,
  follows,
  openDisclosures,
  setupChatTimelineSuite,
  stubClipboard,
  timelineSession,
} from './ChatTimeline.support.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';
import {
  assistantRun,
  messageItem,
  outputItem,
  reasoningItem,
} from './timelineItems.support.js';
import { applyTimelineEvent } from '../../lib/chatTimeline.js';
import { t } from '../../lib/i18n.js';
import {
  HOVER_CARD_SHOW_DELAY_MS,
  TOOLTIP_SHOW_DELAY_MS,
} from '../../lib/tooltip.js';

function sessionWithMessages(messages) {
  const sessionState = timelineSession();
  sessionState.timelineItems = messages.map((message) => messageItem(message));
  return sessionState;
}

function sessionWithItems(items) {
  const sessionState = timelineSession();
  sessionState.timelineItems = items;
  return sessionState;
}

function userMessage(content, message = {}) {
  return {
    id: 'user-one',
    role: 'user',
    content,
    timestamp: '2026-05-10T12:00:00Z',
    ...message,
  };
}

function imageBlock(attachmentId, filename, extra = {}) {
  return {
    type: 'media',
    attachment_id: attachmentId,
    filename,
    media_type: 'image/png',
    ...extra,
  };
}

function sessionWithOutput(content, options) {
  const sessionState = timelineSession();
  sessionState.timelineItems = [
    assistantRun('run-output', [outputItem(content, options)]),
  ];
  return sessionState;
}

describe('ChatTimeline messages', () => {
  const timeline = setupChatTimelineSuite();

  it('wraps messages in a capped, centered measure column', () => {
    timeline.render(sessionWithMessages([userMessage('Hello')]));

    // `.messages` is the full-width scroll container; `.messages__content` is
    // the column capped and centered through `--chat-measure`.
    const scrollContainer = document.querySelector('.messages');
    const measureColumn = document.querySelector('.messages__content');
    expect(scrollContainer.contains(measureColumn)).toBe(true);
    expect(measureColumn.querySelector('.msg.user')).toBeTruthy();
  });

  it('renders user text as Markdown and autolinks safe URLs', () => {
    timeline.render(
      sessionWithMessages([
        userMessage('**bold** https://example.com/docs.\n<b>raw</b>'),
      ]),
    );

    const userBodyText = document.querySelector('.msg.user .msg-user-text');
    expect(userBodyText.querySelector('strong').textContent).toBe('bold');
    expect(userBodyText.querySelector('b')).toBeNull();
    expect(userBodyText.textContent).toContain('<b>raw</b>');
    const link = userBodyText.querySelector('a');
    expect(link.textContent).toBe('https://example.com/docs');
    expect(link.getAttribute('href')).toBe('https://example.com/docs');
    expect(link.getAttribute('target')).toBe('_blank');
    expect(link.getAttribute('rel')).toBe('noopener noreferrer');
  });

  it.each([false, true])(
    'identifies a message from another Session, including steered: %s',
    (steered) => {
      const peer = userMessage('Please wait before merging.', {
        id: 'peer-message',
        sender: {
          id: 'source-ref',
          display_name: 'Builder',
          role: 'member',
          kind: 'session',
        },
      });
      timeline.render(
        sessionWithItems([
          messageItem(userMessage('My request')),
          ...(steered
            ? [
                assistantRun('run-peer', [
                  outputItem('Working'),
                  {
                    id: 'steered-peer',
                    type: 'user_message',
                    content: peer.content,
                    message: peer,
                  },
                ]),
              ]
            : [messageItem(peer)]),
        ]),
      );

      const messages = document.querySelectorAll('.msg.user');
      expect(messages).toHaveLength(2);
      expect(messages[0].querySelector('.msg-author')).toBeNull();
      expect(messages[1].querySelector('.msg-author').textContent).toBe(
        t('chat.role.sessionSender', { name: 'Builder' }).toUpperCase(),
      );
      expect(
        messages[1].querySelector('.msg-user-text').textContent.trim(),
      ).toBe(peer.content);
      expect(messages[1].querySelector('.message-edit')).toBeNull();
      expect(messages[1].textContent).not.toContain('source-ref');
    },
  );

  it('clamps only a very long user text and expands it on request', () => {
    // jsdom has no layout: a 24 px line (the fallback) makes 2000 px of text
    // far longer than the collapsible bound, 300 px shorter.
    const heights = { long: 2000, short: 300 };
    const scrollHeight = vi
      .spyOn(HTMLElement.prototype, 'scrollHeight', 'get')
      .mockImplementation(function height() {
        return heights[this.textContent.startsWith('long') ? 'long' : 'short'];
      });
    try {
      timeline.render(
        sessionWithMessages([
          userMessage('short text', { id: 'user-short' }),
          userMessage('long text', { id: 'user-long' }),
        ]),
      );

      const [short, long] = document.querySelectorAll('.msg.user');
      expect(short.querySelector('.msg-clamp-toggle')).toBeNull();
      const bubble = long.querySelector('.msg-user-text');
      const toggle = long.querySelector('.msg-clamp-toggle');
      expect(bubble.classList.contains('msg-user-text--clamped')).toBe(true);
      expect(toggle.textContent.trim()).toBe(t('chat.showMore'));
      expect(toggle.getAttribute('aria-expanded')).toBe('false');

      toggle.click();
      flushSync();

      expect(bubble.classList.contains('msg-user-text--clamped')).toBe(false);
      expect(toggle.textContent.trim()).toBe(t('chat.showLess'));
      expect(toggle.getAttribute('aria-expanded')).toBe('true');
    } finally {
      scrollHeight.mockRestore();
    }
  });

  it('renders error History messages with the error label', () => {
    timeline.render(
      sessionWithMessages([
        {
          id: 'error-one',
          role: 'error',
          error_kind: 'rate_limit',
          content: 'Provider rate limit exceeded',
          timestamp: '2026-05-10T12:00:00Z',
        },
      ]),
    );

    const errorMessage = document.querySelector('.msg.error');
    expect(errorMessage.textContent).toContain(
      t('chat.role.error').toUpperCase(),
    );
    expect(errorMessage.textContent).toContain('Provider rate limit exceeded');
  });

  it('offers the right recovery action on Claude Code errors', () => {
    const onChooseModel = vi.fn();
    const onClaudeCodeLogin = vi.fn();
    timeline.render(
      sessionWithMessages(
        [
          'claude_agent_permission_denied',
          'claude_agent_model_unavailable',
          'claude_agent_login_required',
        ].map((kind) => ({
          id: kind,
          role: 'error',
          error_kind: kind,
          content: 'English server message',
          timestamp: '2026-05-10T12:00:00Z',
        })),
      ),
      { onChooseModel, onClaudeCodeLogin },
    );

    const [permission, model, login] = document.querySelectorAll('.msg.error');
    expect(permission.textContent).toContain(
      t('chat.claudeCodePermissionDenied'),
    );
    expect(permission.querySelectorAll('button')).toHaveLength(0);
    const choose = model.querySelector('button');
    const signIn = login.querySelector('button');
    expect(choose.textContent.trim()).toBe(t('chat.chooseAnotherModel'));
    expect(signIn.textContent.trim()).toBe(t('claudeCodeLogin.open'));
    choose.click();
    signIn.click();
    expect(onChooseModel).toHaveBeenCalledOnce();
    expect(onClaudeCodeLogin).toHaveBeenCalledOnce();
  });

  // Each separator is marked by whether it reads Today.
  it.each([
    ['single-day', ['2026-05-10T09:00:00', '2026-05-10T09:01:00'], []],
    [
      'multi-day',
      ['2026-05-10T15:00:00', '2026-05-10T15:01:00', '2026-05-11T08:00:00'],
      [false, true],
    ],
  ])('separates %s History by date', (_case, timestamps, todayFlags) => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-05-11T12:00:00'));
    timeline.render(
      sessionWithMessages(
        timestamps.map((timestamp, index) =>
          userMessage(`Message ${index}`, { id: `user-${index}`, timestamp }),
        ),
      ),
    );

    const labels = Array.from(
      document.querySelectorAll('.date-sep:not(.compaction-sep)'),
    ).map((separator) => separator.textContent.trim() === t('chat.today'));
    expect(labels).toEqual(todayFlags);
  });

  describe('attachments', () => {
    it('renders an image block as an inline link with its image reference', () => {
      timeline.render(
        sessionWithMessages([
          userMessage([
            imageBlock('image-attachment-id', 'diagram.png', {
              image_reference: 1,
            }),
          ]),
        ]),
      );

      const image = document.querySelector('.attachment-thumb');
      expect(image.getAttribute('src')).toBe(
        '/api/attachments/image-attachment-id?w=320',
      );
      expect(image.getAttribute('alt')).toBe('diagram.png');
      expect(document.querySelector('.attachment-name').textContent).toBe(
        t('chat.attachment.imageReference', { number: 1 }),
      );
      expect(
        document.querySelector('.inline-attachment').getAttribute('href'),
      ).toBe('/api/attachments/image-attachment-id');
    });

    it.each([
      [
        'a file block as a download link',
        [
          {
            type: 'file',
            attachment_id: 'file-attachment-id',
            filename: 'report.pdf',
            media_type: 'application/pdf',
          },
        ],
        { text: 'report.pdf', fileLink: '/api/attachments/file-attachment-id' },
      ],
      [
        'a voice message as a player with what it said',
        [
          {
            type: 'media',
            attachment_id: 'voice-attachment-id',
            filename: 'voice.ogg',
            media_type: 'audio/ogg',
            transcription: 'hallo welt',
          },
        ],
        { text: 'hallo welt', voice: '/api/attachments/voice-attachment-id' },
      ],
      [
        'a text block inline',
        [{ type: 'text', text: 'embedded text file content' }],
        { text: 'embedded text file content' },
      ],
      [
        'text and image blocks together',
        [
          { type: 'text', text: 'note before image' },
          imageBlock('mixed-image-id', 'mixed.png'),
        ],
        {
          text: 'note before image',
          image: '/api/attachments/mixed-image-id?w=320',
        },
      ],
      [
        'a plain string without blocks',
        'plain text message',
        { text: 'plain text message', plain: true },
      ],
    ])('renders %s', (_case, content, expected) => {
      timeline.render(sessionWithMessages([userMessage(content)]));

      const message = document.querySelector('.msg.user');
      expect(message.textContent).toContain(expected.text);
      expect(
        message.querySelector('.inline-file-link')?.getAttribute('href'),
      ).toBe(expected.fileLink);
      expect(
        message.querySelector('.attachment-thumb')?.getAttribute('src'),
      ).toBe(expected.image);
      expect(
        message.querySelector('.inline-voice-file a')?.getAttribute('href'),
      ).toBe(expected.voice);
      expect(message.querySelector('.msg-body-blocks') === null).toBe(
        Boolean(expected.plain),
      );
    });

    it('previews an image on pointer hover while a tap follows the link', () => {
      vi.useFakeTimers();
      timeline.render(
        sessionWithMessages([
          userMessage([imageBlock('preview-attachment-id', 'diagram.png')]),
        ]),
      );

      const link = document.querySelector('.inline-attachment');
      const preview = document.querySelector('.attachment-hover-preview');
      expect(preview.parentElement).toBe(document.body);
      expect(preview.getAttribute('aria-hidden')).toBe('true');
      expect(preview.querySelector('img')).toBeNull();

      const tap = new Event('pointerdown', { bubbles: true });
      Object.defineProperty(tap, 'pointerType', { value: 'touch' });
      link.dispatchEvent(tap);
      vi.advanceTimersByTime(HOVER_CARD_SHOW_DELAY_MS);
      expect(preview.dataset.floatingOpen).toBe('false');
      expect(preview.querySelector('img')).toBeNull();

      link.dispatchEvent(new Event('pointerenter'));
      vi.advanceTimersByTime(HOVER_CARD_SHOW_DELAY_MS);
      flushSync();
      expect(preview.dataset.floatingOpen).toBe('true');
      expect(preview.getAttribute('aria-hidden')).toBe('true');
      expect(preview.querySelector('img').getAttribute('src')).toBe(
        '/api/attachments/preview-attachment-id?w=640',
      );
      expect(link.hasAttribute('aria-describedby')).toBe(false);
    });

    it('opens the lightbox for a plain click on a thumbnail, not a modifier click', () => {
      timeline.render(
        sessionWithMessages([
          userMessage([imageBlock('attachment-lightbox', 'photo.png')]),
        ]),
      );
      const image = document.querySelector('.attachment-thumb');

      image.dispatchEvent(
        new MouseEvent('click', { bubbles: true, ctrlKey: true }),
      );
      flushSync();
      expect(document.querySelector('.image-lightbox')).toBeNull();

      image.click();
      flushSync();
      expect(
        document.querySelector('.image-lightbox__image').getAttribute('src'),
      ).toBe(image.closest('a').href);
    });
  });

  describe('Markdown and images', () => {
    it.each([
      [
        'completed output',
        () => sessionWithOutput('**bold**\n\n```\nconst value = 1;\n```'),
        {
          '.assistant-run .msg-markdown strong': 'bold',
          '.assistant-run .msg-markdown pre': 'const value = 1;',
        },
      ],
      [
        'streaming output with an open fence',
        () => {
          const sessionState = timelineSession();
          sessionState.timelineItems = [
            assistantRun('run-streaming', [
              outputItem(
                '**streaming** text\n\n## Title\n\n```js\nconst value = 1;',
                { streaming: true },
              ),
            ]),
          ];
          return sessionState;
        },
        {
          '.msg-markdown.streaming-text strong': 'streaming',
          '.msg-markdown.streaming-text h2': 'Title',
          '.msg-markdown.streaming-text pre code': 'const value = 1;',
        },
      ],
      [
        'an Assistant History message',
        () =>
          sessionWithMessages([
            {
              id: 'assistant-history-heading',
              role: 'assistant',
              content: '## Title',
              timestamp: '2026-05-10T12:00:00Z',
            },
          ]),
        { '.msg.assistant .msg-markdown h2': 'Title' },
      ],
    ])('renders Markdown in %s', (_case, createSession, expected) => {
      timeline.render(createSession());

      for (const [selector, text] of Object.entries(expected)) {
        expect(document.querySelector(selector).textContent).toContain(text);
      }
    });

    it('autolinks literal URLs in Assistant output', () => {
      timeline.render(sessionWithOutput('Open https://example.com/docs.'));

      const link = document.querySelector('.assistant-run .msg-markdown a');
      expect(link.textContent).toBe('https://example.com/docs');
      expect(link.getAttribute('href')).toBe('https://example.com/docs');
      expect(link.getAttribute('target')).toBe('_blank');
      expect(link.getAttribute('rel')).toBe('noopener noreferrer');
    });

    it('isolates lightbox focus and restores it on Escape', () => {
      timeline.render(
        sessionWithOutput('![diagram](https://example.com/diagram.png)'),
      );
      expect(
        document.querySelector('.assistant-run .msg-markdown img'),
      ).toBeNull();
      const load = document.querySelector(
        '.assistant-run [data-external-image]',
      );
      expect(load.textContent).toContain('example.com');
      load.click();
      expect(document.querySelector('.image-lightbox')).toBeNull();

      const trigger = document.createElement('button');
      document.body.appendChild(trigger);
      trigger.focus();
      load.click();
      flushSync();
      const enlarged = document.querySelector('.image-lightbox__image');
      expect(enlarged.getAttribute('src')).toBe(
        'https://example.com/diagram.png',
      );
      expect(enlarged.getAttribute('referrerpolicy')).toBe('no-referrer');

      const dialog = document.querySelector('.image-lightbox');
      const close = dialog.querySelector('.image-lightbox__close');
      expect(dialog.getAttribute('role')).toBe('dialog');
      expect(dialog.getAttribute('aria-modal')).toBe('true');
      expect(dialog.getAttribute('aria-label')).toBeTruthy();
      expect(document.activeElement).toBe(close);
      expect(trigger.inert).toBe(true);
      for (const shiftKey of [false, true]) {
        const tab = new KeyboardEvent('keydown', {
          key: 'Tab',
          shiftKey,
          cancelable: true,
        });
        document.dispatchEvent(tab);
        expect(tab.defaultPrevented).toBe(true);
        expect(document.activeElement).toBe(close);
      }
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
      flushSync();
      expect(document.querySelector('.image-lightbox')).toBeNull();
      expect(trigger.inert).toBe(false);
      expect(document.activeElement).toBe(trigger);
      trigger.remove();
    });

    it.each(['image', 'fallback link'])(
      'opens the original signed Markdown image from its %s',
      (triggerKind) => {
        timeline.render(
          sessionWithOutput(
            '![chart.png](/api/files/image.signature)\n\n[report.txt](/api/files/file.sig)',
            {
              file_links: [
                {
                  url: '/api/files/image.signature',
                  filename: 'chart.png',
                  kind: 'image',
                },
                {
                  url: '/api/files/file.sig',
                  filename: 'report.txt',
                  kind: 'text',
                },
              ],
            },
          ),
        );

        const image = document.querySelector(
          '.assistant-run .msg-markdown img',
        );
        const link = document.querySelector(
          '.assistant-run .msg-markdown a[href="/api/files/file.sig"]',
        );
        expect(image.getAttribute('src')).toBe(
          '/api/files/image.signature?w=640',
        );
        expect(link.textContent).toBe('report.txt');
        expect(link.getAttribute('href')).toBe('/api/files/file.sig');
        expect(document.querySelector('[data-image-fallback]')).toBeNull();

        let trigger = image;
        if (triggerKind === 'fallback link') {
          image.dispatchEvent(new Event('error'));
          flushSync();
          const fallback = document
            .querySelector('[data-image-fallback]')
            .closest('a');
          expect(image.hidden).toBe(true);
          expect(fallback.getAttribute('href')).toBe(
            '/api/files/image.signature',
          );
          expect(fallback.textContent).toContain(image.alt);
          fallback.focus();
          trigger = fallback;
        }
        expect(document.querySelector('.image-lightbox')).toBeNull();
        trigger.click();
        flushSync();
        expect(
          document.querySelector('.image-lightbox__image').getAttribute('src'),
        ).toBe('/api/files/image.signature');
        if (triggerKind === 'fallback link') {
          document.querySelector('.image-lightbox__close').click();
          flushSync();
          expect(document.activeElement).toBe(trigger);
        }
      },
    );

    it.each([
      ['an image larger than the viewport', [4000, 3000], [800, 600], true],
      ['an image that fits the viewport', [200, 150], [1200, 900], false],
    ])(
      'toggles lightbox zoom only for %s',
      (_case, [naturalWidth, naturalHeight], [width, height], zoomable) => {
        timeline.render(
          sessionWithOutput('![diagram](https://example.com/diagram.png)'),
        );
        document.querySelector('.assistant-run [data-external-image]').click();
        document.querySelector('.assistant-run .msg-markdown img').click();
        flushSync();
        const overlay = document.querySelector('.image-lightbox');
        const lightboxImage = overlay.querySelector('.image-lightbox__image');
        Object.defineProperty(lightboxImage, 'naturalWidth', {
          value: naturalWidth,
          configurable: true,
        });
        Object.defineProperty(lightboxImage, 'naturalHeight', {
          value: naturalHeight,
          configurable: true,
        });
        Object.defineProperties(lightboxImage, {
          clientWidth: { value: Math.min(width, naturalWidth) },
          clientHeight: { value: Math.min(height, naturalHeight) },
        });
        window.dispatchEvent(new Event('resize'));
        flushSync();
        expect(lightboxImage.classList.contains('zoomable')).toBe(zoomable);

        lightboxImage.click();
        flushSync();
        expect(overlay.classList.contains('image-lightbox--zoomed')).toBe(
          zoomable,
        );
        expect(lightboxImage.classList.contains('zoomed')).toBe(zoomable);

        lightboxImage.click();
        flushSync();
        expect(overlay.classList.contains('image-lightbox--zoomed')).toBe(
          false,
        );
        // Clicking the image never closes the lightbox.
        expect(document.querySelector('.image-lightbox')).toBeTruthy();
      },
    );
  });

  describe('Thinking', () => {
    it('shows standalone reasoning once as Thinking, even without an answer', () => {
      timeline.render(
        sessionWithMessages([
          {
            id: 'assistant-history-reasoning-only',
            role: 'assistant',
            content: null,
            reasoning: '## Inspecting the input',
            timestamp: '2026-05-10T12:00:00Z',
          },
        ]),
      );

      const assistant = document.querySelector('.msg.assistant');
      expect(assistant.querySelector('.reasoning-block').open).toBe(false);
      expect(assistant.querySelector('.reasoning-duration')).toBeNull();
      expect(
        assistant.querySelector('.msg-body-text, .msg-markdown, .message-copy'),
      ).toBeNull();
      openDisclosures('.reasoning-block');
      expect(assistant.querySelector('.reasoning-body h2').textContent).toBe(
        'Inspecting the input',
      );
    });

    it('keeps reasoning and output events from the same Message separate', () => {
      // Markers in separate sections are literal text, not one HTML comment.
      const sections = ['<!-- Opening marker', 'Closing marker -->'];
      const message = {
        role: 'assistant',
        reasoning: sections.join('\n\n'),
        reasoning_summary: sections,
        content: 'I will check the logs.',
        phase: 'commentary',
      };
      timeline.render(
        sessionWithItems(
          ['reasoning', 'assistant_output'].map((type) => ({
            id: type,
            type: 'event',
            event: { type, payload: { message } },
          })),
        ),
      );

      openDisclosures('.reasoning-block');
      expect(
        Array.from(
          document.querySelectorAll('.reasoning-markdown p'),
          (paragraph) => paragraph.textContent,
        ),
      ).toEqual(sections);
      expect(document.querySelector('.msg-body-text').textContent.trim()).toBe(
        message.content,
      );
    });

    it('renders reasoning as Markdown and strips HTML comment separators', () => {
      timeline.render(
        sessionWithItems([
          assistantRun(
            'reasoning-markdown',
            [
              reasoningItem(
                '**Analyzing the input**\n\n<!-- -->\n\n**Deciding next step**',
              ),
              outputItem('Done.'),
            ],
            { source: 'history', status: 'completed' },
          ),
        ]),
      );

      expect(document.querySelector('.reasoning-body')).toBeNull();
      openDisclosures('.reasoning-block');
      const reasoningBody = document.querySelector(
        '.reasoning-block .reasoning-body',
      );
      expect(reasoningBody.querySelector('strong')).toBeTruthy();
      expect(reasoningBody.textContent).not.toContain('**');
      // The Provider's `<!-- -->` separator is removed, not escaped into view.
      expect(reasoningBody.textContent).not.toContain('<!--');
      expect(reasoningBody.innerHTML).not.toContain('&lt;!--');
    });

    it('shows streamed summary sections in one Thinking block through reconnect', async () => {
      const sessionState = timelineSession('summary-stream');
      const writeText = stubClipboard();
      const sections = [
        // An unfinished fence belongs to its section only.
        '**Inspecting evidence**\n\n~~~js\ninspect()',
        '## Comparing options\n\nWeigh the two approaches.',
      ];
      const text = sections.join('\n\n');
      const headings = () =>
        Array.from(
          document.querySelectorAll(
            '.reasoning-markdown strong, .reasoning-markdown h2',
          ),
          (heading) => heading.textContent,
        );
      applyTimelineEvent(sessionState, 'timeline_snapshot', {
        run_id: 'summary-run',
        sequence: 5,
        items: [
          assistantRun('summary-run', [
            reasoningItem(text, {
              reasoningSummary: sections,
              streaming: true,
              durationEstimateMs: 1200,
            }),
          ]),
        ],
      });
      timeline.render(sessionState);
      expect(
        document.querySelector('.reasoning-header').getAttribute('aria-label'),
      ).toBe(t('chat.reasoning.active'));
      expect(
        document.querySelector('.reasoning-header').textContent,
      ).not.toContain('Comparing options');
      expect(
        document.querySelector('.reasoning-header .reasoning-duration')
          .textContent,
      ).toBe('1.2s');
      openDisclosures('.reasoning-block');
      expect(headings()).toEqual(['Inspecting evidence', 'Comparing options']);

      applyTimelineEvent(sessionState, 'timeline_snapshot', {
        run_id: 'summary-run',
        sequence: 7,
        items: [
          assistantRun('summary-run', [
            reasoningItem(text, {
              reasoningSummary: sections,
              durationMs: 3200,
            }),
            outputItem('I will check the relevant Tool next.'),
          ]),
        ],
      });
      // Remount as a reconnect would, using the stable Run projection.
      await timeline.unmount();
      timeline.render(sessionState);
      expect(document.querySelectorAll('.reasoning-block')).toHaveLength(1);
      expect(
        document.querySelector('.reasoning-header').getAttribute('aria-label'),
      ).toBe(t('chat.reasoning.done'));
      expect(
        document.querySelector('.reasoning-header .reasoning-duration')
          .textContent,
      ).toBe('3.2s');
      openDisclosures('.reasoning-block');
      expect(headings()).toEqual(['Inspecting evidence', 'Comparing options']);
      document.querySelector('.reasoning-copy').click();
      await flushAsync();
      expect(writeText).toHaveBeenCalledWith(text);
      expect(
        document.querySelector('.assistant-run .msg-markdown').textContent,
      ).toContain('I will check');
    });

    it('omits Thinking for blank text and Provider separators alone', () => {
      timeline.render(
        sessionWithItems([
          messageItem({ id: 'empty', role: 'assistant', reasoning: '  \n' }),
          assistantRun('separators', [
            reasoningItem('\n<!-- -->\n'),
            outputItem('Done.'),
          ]),
        ]),
      );
      expect(document.querySelector('.reasoning-block')).toBeNull();
      expect(
        document.querySelector('.assistant-run .msg-markdown').textContent,
      ).toContain('Done.');
    });

    it('keeps additional raw reasoning visible for compatible Provider mixtures', () => {
      timeline.render(
        sessionWithItems([
          assistantRun(
            'mixed',
            [
              reasoningItem(
                '**Summary**\n\nReadable summary. Additional raw reasoning.',
                { reasoningSummary: ['**Summary**', 'Readable summary.'] },
              ),
              outputItem('Answer'),
            ],
            { source: 'history', status: 'completed' },
          ),
        ]),
      );

      expect(document.querySelectorAll('.reasoning-block')).toHaveLength(1);
      openDisclosures('.reasoning-block');
      expect(
        document.querySelector('.reasoning-markdown').textContent.trim(),
      ).toMatch(/^Summary\s*Readable summary\. Additional raw reasoning\.$/);
    });
  });

  describe('Compaction', () => {
    const compactedLabel = () =>
      t('chat.compactedWithTokens', { before: '250k', after: '30k' });

    it('renders a live Compaction divider between its surrounding Run output', () => {
      const summaryText =
        '\n# Exact compaction summary\n\n<tag> stays text & *stars* stay literal\n';
      const sessionState = timelineSession();
      sessionState.timelineItems = [
        assistantRun('run-compaction', [
          outputItem('Before checkpoint', { id: 'before' }),
          {
            id: 'checkpoint-live',
            type: 'compaction_separator',
            status: 'completed',
            contextTokensBefore: 250_000,
            contextTokensAfter: 30_000,
            message: {
              id: 'checkpoint-live',
              role: 'compaction_checkpoint',
              content: summaryText,
              timestamp: '2026-07-29T17:55:25Z',
            },
          },
          outputItem('After checkpoint', { id: 'after' }),
        ]),
      ];
      timeline.render(sessionState);

      const divider = document.querySelector('.run-compaction-sep');
      const outputs = Array.from(document.querySelectorAll('.msg-markdown'));
      const before = outputs.find((output) =>
        output.textContent.includes('Before checkpoint'),
      );
      const after = outputs.find((output) =>
        output.textContent.includes('After checkpoint'),
      );
      expect(divider.textContent.trim()).toBe(compactedLabel());
      expect(divider.classList.contains('compaction-sep--running')).toBe(false);
      const disclosure = document.querySelector(
        '.compaction-disclosure--in-run',
      );
      expect(disclosure.open).toBe(false);
      expect(disclosure.querySelector('summary')).toBe(divider);
      expect(
        disclosure.querySelector('.compaction-detail__text').textContent,
      ).toBe(summaryText);
      divider.click();
      flushSync();
      expect(disclosure.open).toBe(true);
      expect(follows(before, divider)).toBe(true);
      expect(follows(divider, after)).toBe(true);
    });

    it.each([false, true])(
      'renders Compaction progress or failure (failed=%s)',
      (failed) => {
        const sessionState = timelineSession();
        sessionState.timelineItems = [
          assistantRun('run-compaction', [
            {
              id: 'checkpoint-progress',
              type: 'compaction_separator',
              status: failed ? 'failed' : 'running',
              contextTokensBefore: 250_000,
            },
          ]),
        ];
        timeline.render(sessionState);

        const divider = document.querySelector('.compaction-sep');
        expect(divider.getAttribute('role')).toBe(failed ? 'alert' : 'status');
        expect(divider.textContent.trim()).toBeTruthy();
        expect(divider.classList.contains('compaction-sep--running')).toBe(
          !failed,
        );
        expect(divider.getAttribute('aria-busy')).toBe(failed ? null : 'true');
        expect(document.querySelector('.compaction-disclosure')).toBeNull();
        expect(document.querySelector('.assistant-run')).toBeNull();
      },
    );

    it('keeps persisted Compaction token counts after History reload', () => {
      const summaryText =
        'Remember this exactly:\n\n- first fact\n- <literal tag>\n\nTrailing line.';
      const sessionState = timelineSession();
      sessionState.timelineItems = [
        {
          id: 'checkpoint-history',
          type: 'compaction_separator',
          status: 'completed',
          contextTokensBefore: 250_000,
          contextTokensAfter: 30_000,
          message: {
            id: 'checkpoint-history',
            role: 'compaction_checkpoint',
            content: summaryText,
            timestamp: '2026-07-29T17:55:25Z',
          },
        },
      ];
      timeline.render(sessionState);

      const divider = document.querySelector('.compaction-sep');
      expect(divider.textContent.trim()).toBe(compactedLabel());
      expect(divider.tagName).toBe('SUMMARY');
      const disclosure = document.querySelector('.compaction-disclosure');
      expect(disclosure.open).toBe(false);
      divider.click();
      flushSync();
      expect(disclosure.open).toBe(true);
      expect(
        disclosure.querySelector('.compaction-detail__text').textContent,
      ).toBe(summaryText);
    });
  });

  describe('transient cards', () => {
    // Naive-local timestamps keep the chronological comparison
    // timezone-independent.
    it.each([
      ['after the item it followed', { anchorId: 'user-early' }, 'between'],
      [
        'at the end when its anchor item is gone',
        { anchorId: 'item-that-no-longer-exists' },
        'end',
      ],
      // A History reload replaces live Run ids with History ids, so the exact
      // anchor disappears; the creation time keeps the card in place.
      [
        'at its chronological position when its anchor is gone',
        {
          anchorId: 'run-live-that-vanished',
          createdAt: Date.parse('2026-05-10T09:05:00'),
        },
        'between',
      ],
    ])('places a transient card %s', (_case, card, position) => {
      timeline.render(
        sessionWithMessages([
          userMessage('Earlier question', {
            id: 'user-early',
            timestamp: '2026-05-10T09:00:00',
          }),
          userMessage('Later question', {
            id: 'user-late',
            timestamp: '2026-05-10T09:10:00',
          }),
        ]),
        {
          transientCards: [{ id: 'transient', text: 'Status output', ...card }],
        },
      );

      const cardElement = document.querySelector('.transient-card');
      const late = document.querySelector(
        '[data-timeline-item-id="user-late"]',
      );
      expect(cardElement.textContent).toContain('Status output');
      expect(
        follows(
          document.querySelector('[data-timeline-item-id="user-early"]'),
          cardElement,
        ),
      ).toBe(true);
      expect(follows(cardElement, late)).toBe(position === 'between');
    });
  });

  describe('copy and edit actions', () => {
    it.each([
      [
        'verbatim instead of rendered text',
        '**literal markdown**',
        '**literal markdown**',
      ],
      // Copied mentions use the composer's mention form, so pasting resends
      // them; binary attachments are left out.
      [
        'with file mentions and without binary attachments',
        [
          { type: 'text', text: 'Inspect this file' },
          {
            type: 'file',
            attachment_id: 'attachment-1',
            filename: 'archive.zip',
            media_type: 'application/zip',
          },
          { type: 'file_mention', path: 'src/main.js', status: 'inlined' },
          {
            type: 'file_mention',
            path: 'notes/meeting notes.md',
            status: 'inlined',
          },
        ],
        'Inspect this file\n\n@src/main.js\n\n@"notes/meeting notes.md"',
      ],
    ])('copies a User message %s', async (_case, content, copied) => {
      const writeText = stubClipboard();
      timeline.render(sessionWithMessages([userMessage(content)]));

      document.querySelector('.msg.user .message-copy').click();
      await flushAsync();

      expect(writeText).toHaveBeenCalledWith(copied);
    });

    it.each(['full', 'conversation'])(
      'keeps signed file URLs out of copied answers in %s view',
      async (presentation) => {
        const writeText = stubClipboard();
        timeline.render(
          sessionWithOutput(
            'See [chart](/api/files/chart.sig) and Map (file unavailable).',
            {
              finalAnswer: true,
              copy_content: 'See chart and Map (file unavailable).',
              file_markup:
                'See [chart](/api/files/chart.sig) and [Map](#vbot:image-unavailable).',
              file_links: [
                {
                  url: '/api/files/chart.sig',
                  filename: 'chart.png',
                  kind: 'image',
                },
              ],
            },
          ),
          { presentation },
        );
        const link = document.querySelector('[data-delivered-file]');
        expect(link.textContent).toBe('chart');
        expect(
          document.querySelector('.file-unavailable').textContent.trim(),
        ).toBe('Map');
        document.querySelector('.msg.assistant .message-copy').click();
        await flushAsync();
        expect(writeText).toHaveBeenCalledWith(
          'See chart and Map (file unavailable).',
        );

        const range = document.createRange();
        range.selectNodeContents(link);
        const selection = window.getSelection();
        selection.removeAllRanges();
        selection.addRange(range);
        const copy = new Event('copy', { cancelable: true, bubbles: true });
        const setData = vi.fn();
        Object.defineProperty(copy, 'clipboardData', { value: { setData } });
        link.dispatchEvent(copy);
        selection.removeAllRanges();
        expect(copy.defaultPrevented).toBe(true);
        expect(setData.mock.calls).toEqual([['text/plain', 'chart']]);
      },
    );

    it('copies transient command output independently', async () => {
      const writeText = stubClipboard();
      timeline.render(timelineSession(), {
        transientCards: [
          {
            id: 'command-output-1',
            anchorId: null,
            text: 'model: openai/gpt-5\nstatus: ready',
          },
        ],
      });

      document.querySelector('.transient-card__copy').click();
      await flushAsync();

      expect(writeText).toHaveBeenCalledWith(
        'model: openai/gpt-5\nstatus: ready',
      );
    });

    it.each([false, true])(
      'edits only server-approved User messages, including steered: %s',
      async (steered) => {
        const onEditMessage = vi.fn().mockResolvedValue(true);
        const editable = userMessage('Original request', {
          id: 'user-edit',
          editable: true,
        });
        const props = reactiveProps({
          sessionState: sessionWithItems([
            messageItem(
              userMessage('Channel-originated request', { id: 'user-channel' }),
            ),
            ...(steered
              ? [
                  assistantRun('run-edit', [
                    outputItem('Working'),
                    {
                      id: 'steered-edit',
                      type: 'user_message',
                      content: editable.content,
                      message: editable,
                    },
                  ]),
                ]
              : [messageItem(editable)]),
          ]),
          onEditMessage,
          messageEditingDisabledReason: '',
        });
        timeline.mount(props);

        const editButtons = document.querySelectorAll('.message-edit');
        expect(editButtons).toHaveLength(1);
        editButtons[0].click();
        await flushAsync();

        const editor = document.querySelector('.message-edit-form textarea');
        expect(editor.value).toBe('Original request');
        editor.value = 'Edited request';
        editor.dispatchEvent(new Event('input', { bubbles: true }));
        // A Run can start elsewhere after the editor has opened.
        props.messageEditingDisabledReason = t('chat.editUnavailableRunning');
        flushSync();
        expect(
          document.querySelector('.message-edit-actions .btn-primary').disabled,
        ).toBe(true);
        editor.dispatchEvent(
          new KeyboardEvent('keydown', {
            key: 'Enter',
            ctrlKey: true,
            bubbles: true,
          }),
        );
        expect(onEditMessage).not.toHaveBeenCalled();
        props.messageEditingDisabledReason = '';
        flushSync();
        document.querySelector('.message-edit-actions .btn-primary').click();
        await flushAsync();

        expect(onEditMessage).toHaveBeenCalledWith(
          'user-edit',
          'Edited request',
        );
      },
    );

    it.each([false, true])(
      'explains why editable User messages cannot be edited, including steered: %s',
      async (steered) => {
        vi.useFakeTimers();
        const editable = userMessage('Original request', {
          id: 'user-edit',
          editable: true,
        });
        timeline.render(
          sessionWithItems([
            ...(steered
              ? [
                  messageItem(userMessage('First request')),
                  assistantRun('run-edit', [
                    outputItem('Working'),
                    {
                      id: 'steered-edit',
                      type: 'user_message',
                      content: editable.content,
                      message: editable,
                    },
                  ]),
                ]
              : [messageItem(editable)]),
          ]),
          { messageEditingDisabledReason: t('chat.editUnavailableRunning') },
        );

        const edit = document.querySelector('.message-edit');
        expect(edit.disabled).toBe(true);
        edit.parentElement.dispatchEvent(new Event('pointerenter'));
        await vi.advanceTimersByTimeAsync(TOOLTIP_SHOW_DELAY_MS);
        expect(document.getElementById('app-tooltip').textContent).toBe(
          t('chat.editUnavailableRunning'),
        );
      },
    );
  });
});
