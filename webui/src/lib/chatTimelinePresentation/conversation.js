const conversationRowsByRun = new WeakMap();

function isConversationInput(message) {
  return (
    message?.role === 'user' &&
    message.input_origin !== 'extension' &&
    message.sender?.kind !== 'session' &&
    !message.automation
  );
}

// A compact conversation shows real messages, including Steer delivered in
// the middle of a Run. The reducer knows when an answer is final: inferring
// that from the last piece of text can briefly show Tool commentary or leave
// it on screen after a silent, interrupted or failed turn.
export function conversationTimelineRows(items) {
  return items.flatMap((item) => {
    if (item.type === 'external_history')
      return item.message.external_history.kind === 'message' &&
        ['user', 'assistant'].includes(item.message.external_history.role)
        ? [item]
        : [];
    if (item.type === 'message') {
      const message = item.message;
      if (isConversationInput(message) || message.role === 'error')
        return [item];
      if (
        message.role === 'assistant' &&
        message.content &&
        !message.tool_calls?.length &&
        !message.interrupted &&
        message.phase !== 'commentary'
      )
        return [
          {
            ...item,
            message: { ...message, reasoning: null, reasoning_summary: null },
          },
        ];
      return [];
    }
    if (item.type !== 'assistant_run') return [];
    const cached = conversationRowsByRun.get(item);
    if (cached) return cached;
    const rows = [];
    // A recovery continues an interrupted text at its exact last character.
    // Show that prefix only once its continuation proves to be an answer.
    const answerPrefix = [];
    for (const child of item.items) {
      if (child.type === 'user_message' || child.type === 'tool_call')
        answerPrefix.length = 0;
      if (child.type === 'user_message' && isConversationInput(child.message)) {
        rows.push({
          id: child.id,
          type: 'message',
          runId: item.runId,
          message: child.message,
        });
      } else if (child.type === 'assistant_output') {
        if (child.interrupted && child.messages?.[0]?.phase !== 'commentary') {
          answerPrefix.push(child);
          continue;
        }
        if (!child.finalAnswer) {
          if (!child.streaming) answerPrefix.length = 0;
          continue;
        }
        const parts = [...answerPrefix, child];
        rows.push({
          id: child.id,
          type: 'message',
          runId: item.runId,
          message: {
            id: child.messageId ?? child.id,
            timestamp: child.timestamp,
            role: 'assistant',
            content: parts.map((part) => part.content).join(''),
            file_markup: parts.some((part) => part.file_markup)
              ? parts.map((part) => part.file_markup ?? part.content).join('')
              : undefined,
            copy_content: parts
              .map((part) => part.copy_content ?? part.content)
              .join(''),
            file_links: parts.flatMap((part) => part.file_links ?? []),
            run_id: item.runId,
          },
        });
        answerPrefix.length = 0;
      } else if (child.type === 'history_gap') {
        // Earlier pages can still hold user messages or answers.
        rows.push(child);
      }
    }
    if (['running', 'cancelled', 'interrupted', 'failed'].includes(item.status))
      rows.push({
        id: item.id,
        type: 'run_status',
        status: item.status,
        timestamp: item.endTimestamp ?? item.timestamp,
      });
    const visible = item.inherited
      ? rows.map((row) => ({ ...row, inherited: true }))
      : rows;
    conversationRowsByRun.set(item, visible);
    return visible;
  });
}
