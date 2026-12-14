import {
  createTerminalGroup,
  deleteTerminalGroup,
  forgetTerminal,
  killTerminal,
  listTerminals,
  moveTerminal,
  prepareSpeechTranscription,
  renameTerminalGroup,
  setTerminalGroupOrder,
  startTerminal,
  subscribeTerminalEvents,
  transcribeSpeech,
} from '../api.js';
import { createAudioRecorder } from '../audioRecorder.js';
import { createTerminalConnection } from './connection.js';
import {
  TERMINAL_STREAM_IDLE,
  TERMINAL_STREAM_CONNECTED,
  TERMINAL_STREAM_SNAPSHOT,
  defaultTerminalGroupId,
  visibleTerminals,
  terminalIsFinished,
  reconcileTerminalList,
  reconcileTerminalSelection,
  mergeTerminalSummary,
  errorMessage,
} from './state.js';
import {
  closingIds,
  closeFailureListeners,
  noteTerminalRemoved,
  notifyCloseFailed,
  removalRevision,
} from './closeTracking.js';
import { createTerminalSpeech } from './speech.js';
import { createTerminalManagement } from './management.js';

export function createTerminalsController({
  state,
  onSnapshot = () => {},
  onOutput = () => {},
  onGeometry = () => {},
  onClear = () => {},
  onInputInterrupted = () => {},
  onTranscript = () => {},
  onSpeechError = () => {},
  createRecorder = createAudioRecorder,
  transcribe = transcribeSpeech,
  prepareTranscription = prepareSpeechTranscription,
  api = {
    createTerminalGroup,
    deleteTerminalGroup,
    forgetTerminal,
    killTerminal,
    listTerminals,
    moveTerminal,
    renameTerminalGroup,
    setTerminalGroupOrder,
    startTerminal,
    subscribeTerminalEvents,
  },
  setTimeoutFn = globalThis.setTimeout,
  clearTimeoutFn = globalThis.clearTimeout,
}) {
  let destroyed = false;
  let serverUnavailable = false;
  let listRequestId = 0;
  // One live connection per visible Terminal Session.
  const connections = new Map();
  const { cancelSpeech, toggleSpeech } = createTerminalSpeech({
    state,
    onTranscript,
    onSpeechError,
    createRecorder,
    transcribe,
    prepareTranscription,
    isDestroyed: () => destroyed,
    isUnavailable: () => serverUnavailable,
    streamView,
    selectTerminal,
  });
  const {
    createGroup,
    renameGroup,
    deleteGroup,
    reorderGroup,
    moveTerminal: moveTerminalToView,
    startManualTerminal,
  } = createTerminalManagement({
    state,
    api,
    isDestroyed: () => destroyed,
    isUnavailable: () => serverUnavailable,
    loadTerminals,
    reconcileStreams,
    selectGroup,
  });

  function streamView(terminalId) {
    return (
      state.streams[terminalId] ?? {
        status: TERMINAL_STREAM_IDLE,
        error: '',
        errorCode: '',
      }
    );
  }

  function setStreamView(terminalId, patch) {
    if (patch.status && patch.status !== TERMINAL_STREAM_CONNECTED) {
      cancelSpeech(terminalId);
    }
    state.streams[terminalId] = { ...streamView(terminalId), ...patch };
  }

  function removeStreamView(terminalId) {
    if (!(terminalId in state.streams)) {
      return;
    }
    const next = { ...state.streams };
    delete next[terminalId];
    state.streams = next;
  }

  async function start() {
    closeFailureListeners.add(handleCloseFailed);
    await loadTerminals();
  }

  // A close that failed after this controller was destroyed (the user left
  // the tab while the stop was in flight) is surfaced to the remounted
  // controller so the still-running session reappears instead of staying
  // hidden behind the closing filter.
  function handleCloseFailed(terminalId, message) {
    if (destroyed) {
      return;
    }
    state.actionError = message;
    void loadTerminals({ silent: true });
  }

  async function loadTerminals({ silent = false } = {}) {
    const requestId = ++listRequestId;
    if (!silent) {
      state.loading = true;
    }
    state.listError = '';
    try {
      let result;
      let revision;
      do {
        revision = removalRevision;
        result = await api.listTerminals();
        if (destroyed || requestId !== listRequestId) return;
      } while (revision !== removalRevision);
      reconcileTerminalList(state, filterClosingTerminals(result));
      reconcileStreams();
    } catch (error) {
      if (!destroyed && requestId === listRequestId && !serverUnavailable) {
        state.listError = errorMessage(error);
      }
    } finally {
      if (requestId === listRequestId) {
        state.loading = false;
      }
    }
  }

  function selectTerminal(terminalId) {
    if (
      terminalId === state.selectedTerminalId ||
      !state.terminals.some((item) => item.terminal_id === terminalId)
    ) {
      return;
    }
    state.selectedTerminalId = terminalId;
    state.actionError = '';
  }

  // Another view leaves the history; the shown one keeps it (closeHistory
  // leaves it).
  function selectGroup(groupId) {
    if (groupId === state.selectedGroupId) {
      return;
    }
    if (!state.groups.some((group) => group.group_id === groupId)) {
      return;
    }
    // Finished terminals stay only while their view is shown.
    state.lingeringIds = [];
    state.historyTerminalId = '';
    state.selectedGroupId = groupId;
    state.actionError = '';
    reconcileTerminalSelection(state);
    reconcileStreams();
  }

  // Show one finished terminal alone, read-only; closeHistory returns to the
  // shown view.
  function openHistory(terminalId) {
    const terminal = state.terminals.find(
      (item) => item.terminal_id === terminalId,
    );
    if (!terminal || !terminalIsFinished(terminal)) {
      return;
    }
    state.historyTerminalId = terminalId;
    state.selectedTerminalId = terminalId;
    state.actionError = '';
    reconcileStreams();
  }

  function closeHistory() {
    if (!state.historyTerminalId) {
      return;
    }
    state.historyTerminalId = '';
    state.selectedTerminalId = visibleTerminals(state)[0]?.terminal_id ?? '';
    reconcileStreams();
  }

  function reconcileStreams() {
    const listedIds = new Set(
      visibleTerminals(state).map((terminal) => terminal.terminal_id),
    );
    for (const connection of [...connections.values()]) {
      if (!listedIds.has(connection.terminalId)) {
        closeStream(connection);
      }
    }
    if (serverUnavailable) {
      return;
    }
    for (const terminal of visibleTerminals(state)) {
      cancelInputIfUnavailable(terminal);
      if (!connections.has(terminal.terminal_id)) {
        connectStream(terminal.terminal_id);
      }
    }
  }

  // A Computer can go offline independently of the browser's socket.
  // Stop input even if the catalog learns about it before the live stream.
  function cancelInputIfUnavailable(terminal) {
    if (terminalIsFinished(terminal) || terminal?.computer_online === false) {
      const id = terminal.terminal_id;
      cancelSpeech(id);
      connections.get(id)?.discardRequests();
    }
  }

  function applyStreamSummary(summary) {
    const terminal = mergeTerminalSummary(state, summary);
    cancelInputIfUnavailable(terminal);
    return terminal;
  }

  function connectStream(terminalId) {
    if (destroyed || serverUnavailable) {
      return;
    }
    const connection = createTerminalConnection({
      terminalId,
      subscribe: api.subscribeTerminalEvents,
      canConnect: () => !destroyed && !serverUnavailable,
      setTimeoutFn,
      clearTimeoutFn,
      onStatus: (status, error = null, errorCode = '') =>
        setStreamView(terminalId, {
          status,
          error: error ? errorMessage(error) : '',
          errorCode,
        }),
      onReady: (ansi, summary) => {
        const terminal = applyStreamSummary(summary);
        const finished = terminalIsFinished(terminal);
        setStreamView(terminalId, {
          status: finished
            ? TERMINAL_STREAM_SNAPSHOT
            : TERMINAL_STREAM_CONNECTED,
          error: '',
          errorCode: '',
        });
        onSnapshot(terminalId, ansi, terminal);
        if (finished) {
          markStreamFinished(connection);
          void loadTerminals({ silent: true });
        }
      },
      onOutput: (data) => onOutput(terminalId, data),
      onSnapshot: (ansi, summary) =>
        onSnapshot(terminalId, ansi, applyStreamSummary(summary)),
      onState: (summary) => {
        const terminal = applyStreamSummary(summary);
        if (terminalIsFinished(terminal)) {
          markStreamFinished(connection);
          void loadTerminals({ silent: true });
        } else if (terminal) {
          onGeometry(terminalId, terminal);
        }
      },
      onInputFailed: (message) => reportError(terminalId, message),
      // Keep the warning on its tile across reconnects and focus changes.
      onInputWarning: (inputWarning) =>
        setStreamView(terminalId, { inputWarning }),
      onResized: (summary) => {
        // The reply carries the authoritative summary of the resized PTY.
        const index = state.terminals.findIndex(
          (item) => item.terminal_id === terminalId,
        );
        if (index >= 0 && summary) {
          state.terminals[index] = {
            ...state.terminals[index],
            columns: summary.columns,
            rows: summary.rows,
          };
        }
        if (state.selectedTerminalId === terminalId) {
          state.actionError = '';
        }
      },
      onResizeFailed: (message) => reportError(terminalId, message),
      onResizeSettled: () => {
        const item = state.terminals.find(
          (terminal) => terminal.terminal_id === terminalId,
        );
        if (item && !destroyed) {
          onGeometry(terminalId, item);
        }
      },
    });
    connections.set(terminalId, connection);
    connection.connect();
  }

  function reportError(terminalId, message) {
    if (!destroyed && state.selectedTerminalId === terminalId) {
      state.actionError = message;
    }
  }

  function markStreamFinished(connection) {
    cancelSpeech(connection.terminalId);
    connection.finish();
    setStreamView(connection.terminalId, {
      status: TERMINAL_STREAM_SNAPSHOT,
    });
    if (state.selectedTerminalId === connection.terminalId) {
      state.actionError = '';
    }
  }

  function queueInput(
    data,
    { immediate = false, terminalId = state.selectedTerminalId } = {},
  ) {
    const item = state.terminals.find(
      (terminal) => terminal.terminal_id === terminalId,
    );
    if (
      !item ||
      terminalIsFinished(item) ||
      serverUnavailable ||
      item.computer_online === false
    ) {
      return;
    }
    const connection = connections.get(terminalId);
    if (!connection) return;
    if (streamView(terminalId).inputWarning && data) {
      setStreamView(terminalId, { inputWarning: '' });
    }
    connection.queueInput(data, { immediate });
  }

  function resize(
    columns,
    rows,
    terminalId = state.selectedTerminalId,
    immediate = false,
  ) {
    const item = state.terminals.find(
      (terminal) => terminal.terminal_id === terminalId,
    );
    if (
      !item ||
      terminalIsFinished(item) ||
      serverUnavailable ||
      item.computer_online === false
    ) {
      return;
    }
    connections
      .get(terminalId)
      ?.resize(columns, rows, { current: item, immediate });
  }

  // True while this viewer's own resize has not reached the PTY yet.
  function resizeSettling(terminalId) {
    return connections.get(terminalId)?.resizeSettling() ?? false;
  }

  // Strip closing Terminal Sessions out of a fresh server list and adjust
  // their groups so the sidebar does not show a phantom member while the
  // background stop and catalog removal are still settling.
  function filterClosingTerminals(result) {
    if (closingIds.size === 0) {
      return result;
    }
    const terminals = (result?.terminals ?? []).filter(
      (terminal) => !closingIds.has(terminal?.terminal_id),
    );
    const groups = (result?.groups ?? []).flatMap((group) => {
      const removed = (result?.terminals ?? []).filter(
        (terminal) =>
          closingIds.has(terminal?.terminal_id) &&
          terminal?.group_id === group.group_id,
      ).length;
      if (removed === 0) {
        return [group];
      }
      const nextCount = Math.max(0, Number(group.terminal_count) - removed);
      if (nextCount === 0 && group.kind !== 'user') {
        return [];
      }
      const removedLive = (result?.terminals ?? []).filter(
        (terminal) =>
          closingIds.has(terminal?.terminal_id) &&
          terminal?.group_id === group.group_id &&
          !terminalIsFinished(terminal),
      ).length;
      return [
        {
          ...group,
          terminal_count: nextCount,
          live_count: Math.max(0, Number(group.live_count) - removedLive),
        },
      ];
    });
    return { ...result, terminals, groups };
  }

  // Remove one Terminal Session from the local projection: close its stream,
  // drop it from the list, keep the sidebar group count in sync, and move
  // the selection to a surviving terminal. Used by the optimistic close
  // path, where the tile must disappear before the server-side stop
  // completes.
  function removeTerminalFromState(terminalId) {
    const item = state.terminals.find(
      (terminal) => terminal.terminal_id === terminalId,
    );
    if (!item) {
      return null;
    }
    const connection = connections.get(terminalId);
    if (connection) {
      closeStream(connection);
    }
    state.terminals = state.terminals.filter(
      (terminal) => terminal.terminal_id !== terminalId,
    );
    const groupIndex = state.groups.findIndex(
      (group) => group.group_id === item.group_id,
    );
    if (groupIndex >= 0) {
      const group = state.groups[groupIndex];
      const nextCount = Math.max(0, Number(group.terminal_count) - 1);
      const liveCount = Math.max(
        0,
        Number(group.live_count) - (terminalIsFinished(item) ? 0 : 1),
      );
      if (nextCount === 0 && group.kind !== 'user') {
        state.groups = state.groups.filter(
          (candidate) => candidate.group_id !== group.group_id,
        );
        if (state.selectedGroupId === group.group_id) {
          state.selectedGroupId = defaultTerminalGroupId(state);
        }
      } else {
        state.groups[groupIndex] = {
          ...group,
          terminal_count: nextCount,
          live_count: liveCount,
        };
      }
    }
    state.lingeringIds = state.lingeringIds.filter((id) => id !== terminalId);
    if (state.historyTerminalId === terminalId) {
      state.historyTerminalId = '';
    }
    if (state.selectedTerminalId === terminalId) {
      state.selectedTerminalId = visibleTerminals(state)[0]?.terminal_id ?? '';
    }
    return item;
  }

  // Close one Terminal Session with a single click. The tile is removed from
  // the canvas immediately (optimistic); the server-side stop and catalog
  // removal continue in the background, so the UI never waits for the
  // process tree to die. A failed stop restores the session from the server
  // list and surfaces the error.
  async function closeTerminal(terminalId) {
    const item = state.terminals.find(
      (terminal) => terminal.terminal_id === terminalId,
    );
    if (!item || state.closing === terminalId) {
      return false;
    }
    state.closing = terminalId;
    state.actionError = '';
    closingIds.add(terminalId);
    removeTerminalFromState(terminalId);
    // Leaving history or an emptied view exposes new tiles immediately.
    reconcileStreams();
    try {
      if (!terminalIsFinished(item)) {
        await api.killTerminal(terminalId);
      }
      await api.forgetTerminal(terminalId);
      noteTerminalRemoved();
      return true;
    } catch (error) {
      closingIds.delete(terminalId);
      if (destroyed) {
        notifyCloseFailed(terminalId, errorMessage(error));
      } else {
        state.actionError = errorMessage(error);
        await loadTerminals({ silent: true });
      }
      return false;
    } finally {
      closingIds.delete(terminalId);
      if (state.closing === terminalId) {
        state.closing = '';
      }
    }
  }

  function setServerUnavailable(unavailable) {
    const next = unavailable === true;
    if (next === serverUnavailable) {
      return;
    }
    serverUnavailable = next;
    if (next) {
      closeAllStreams();
      return;
    }
    void loadTerminals({ silent: true });
  }

  function closeStream(connection) {
    cancelSpeech(connection.terminalId);
    connections.delete(connection.terminalId);
    removeStreamView(connection.terminalId);
    // A tile being removed cannot show its own warning. Leaving a view
    // can interrupt a paste while its PTY continues running elsewhere.
    const warning = connection.close();
    if (warning && !closingIds.has(connection.terminalId)) {
      onInputInterrupted(connection.terminalId, warning);
    }
    onClear(connection.terminalId);
  }

  function closeAllStreams() {
    for (const connection of [...connections.values()]) {
      closeStream(connection);
    }
  }

  function destroy() {
    destroyed = true;
    cancelSpeech();
    closeFailureListeners.delete(handleCloseFailed);
    closeAllStreams();
  }

  return {
    cancelSpeech,
    toggleSpeech,
    closeHistory,
    closeTerminal,
    createGroup,
    deleteGroup,
    destroy,
    loadTerminals,
    moveTerminal: moveTerminalToView,
    openHistory,
    queueInput,
    renameGroup,
    reorderGroup,
    resize,
    resizeSettling,
    selectGroup,
    selectTerminal,
    setServerUnavailable,
    startManualTerminal,
    start,
  };
}
