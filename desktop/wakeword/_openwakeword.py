"""openWakeWord inference over the TensorFlow Lite C library that pyopen-wakeword ships.

:class:`FeatureStream` turns 16 kHz PCM16 into openWakeWord embeddings
(melspectrogram, then embedding model) and :class:`PhraseHead` scores one wake
phrase from them. Every head sees the same five staggered alignments of the
reference streaming window. pyopen-wakeword supplies the native library and
the built-in models.

vBot creates the interpreters itself because pyopen-wakeword creates them with
default options: TensorFlow Lite's reference kernels and its own worker thread
pools, whose idle workers cost more CPU between the 80 ms chunks than the
inference. Here every interpreter runs on the calling thread, with the XNNPACK
delegate when the library provides it, else with the built-in kernels.
"""

from __future__ import annotations

import ctypes
import functools
import logging
import os
import sys
from collections import deque
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger("vbot.desktop.wakeword.openwakeword")

_CHUNK_SAMPLES = 1280  # the stride between mel windows: 80 ms at 16 kHz
# A narrow peak may fall between two 80 ms strides. Score every 16 ms.
_OFFSETS = tuple(range(0, _CHUNK_SAMPLES, _CHUNK_SAMPLES // 5))
_MEL_WINDOW_SAMPLES = 1760
_MEL_BANDS = 32
_EMBEDDING_WINDOW_MELS = 76  # 775 ms
_EMBEDDING_STEP_MELS = 8
_MEL_BATCHES = 1 + (_EMBEDDING_WINDOW_MELS - 1) // _EMBEDDING_STEP_MELS
_EMBEDDING_FEATURES = 96
_MAX_EMBEDDINGS = 10 * 8

_FLOAT32_BYTES = 4
_TFLITE_FLOAT32 = 1
_OK = 0


class _XnnPackOptions(ctypes.Structure):
    """``TfLiteXNNPackDelegateOptions`` with room for every release's fields.

    Only ``num_threads`` (the first field in every release) is written; the
    rest keeps the library's defaults, whatever their layout.
    """

    _fields_ = [
        ("num_threads", ctypes.c_int32),
        ("flags", ctypes.c_uint32),
        ("_reserved", ctypes.c_uint64 * 62),
    ]


class _TfLite:
    """The TensorFlow Lite C API functions this module calls."""

    def __init__(self, path: Path) -> None:
        mode = 0 if sys.platform == "win32" else ctypes.RTLD_GLOBAL
        lib = ctypes.CDLL(os.fspath(path), mode=mode)
        pointer, int32 = ctypes.c_void_p, ctypes.c_int32
        _declare(lib.TfLiteModelCreate, [ctypes.c_char_p, ctypes.c_size_t], pointer)
        _declare(lib.TfLiteModelDelete, [pointer], None)
        _declare(lib.TfLiteInterpreterOptionsCreate, [], pointer)
        _declare(lib.TfLiteInterpreterOptionsDelete, [pointer], None)
        _declare(lib.TfLiteInterpreterOptionsSetNumThreads, [pointer, int32], None)
        _declare(lib.TfLiteInterpreterOptionsAddDelegate, [pointer, pointer], None)
        _declare(lib.TfLiteInterpreterCreate, [pointer, pointer], pointer)
        _declare(lib.TfLiteInterpreterDelete, [pointer], None)
        _declare(
            lib.TfLiteInterpreterResizeInputTensor,
            [pointer, int32, ctypes.POINTER(int32), int32],
            ctypes.c_int,
        )
        _declare(lib.TfLiteInterpreterAllocateTensors, [pointer], ctypes.c_int)
        _declare(lib.TfLiteInterpreterInvoke, [pointer], ctypes.c_int)
        _declare(lib.TfLiteInterpreterGetInputTensor, [pointer, int32], pointer)
        _declare(lib.TfLiteInterpreterGetOutputTensor, [pointer, int32], pointer)
        _declare(lib.TfLiteTensorNumDims, [pointer], int32)
        _declare(lib.TfLiteTensorDim, [pointer, int32], int32)
        _declare(lib.TfLiteTensorType, [pointer], ctypes.c_int)
        _declare(lib.TfLiteTensorByteSize, [pointer], ctypes.c_size_t)
        _declare(lib.TfLiteTensorCopyFromBuffer, [pointer, pointer, ctypes.c_size_t], ctypes.c_int)
        _declare(lib.TfLiteTensorCopyToBuffer, [pointer, pointer, ctypes.c_size_t], ctypes.c_int)
        self.lib = lib
        self.xnnpack = all(
            hasattr(lib, name)
            for name in (
                "TfLiteXNNPackDelegateOptionsDefault",
                "TfLiteXNNPackDelegateCreate",
                "TfLiteXNNPackDelegateDelete",
            )
        )
        if self.xnnpack:
            _declare(lib.TfLiteXNNPackDelegateOptionsDefault, [], _XnnPackOptions)
            _declare(lib.TfLiteXNNPackDelegateCreate, [ctypes.POINTER(_XnnPackOptions)], pointer)
            _declare(lib.TfLiteXNNPackDelegateDelete, [pointer], None)

    def create_xnnpack_delegate(self) -> int | None:
        """A single-threaded XNNPACK delegate, or ``None`` when the library has none."""
        if not self.xnnpack:
            return None
        options = self.lib.TfLiteXNNPackDelegateOptionsDefault()
        options.num_threads = 1
        delegate: int | None = self.lib.TfLiteXNNPackDelegateCreate(ctypes.byref(options))
        return delegate or None


def _declare(function: Any, argtypes: list[Any], restype: Any) -> None:
    function.argtypes = argtypes
    function.restype = restype


def _package_directory() -> Path:
    import pyopen_wakeword  # type: ignore[import-untyped]

    return Path(pyopen_wakeword.__file__).resolve().parent


@functools.cache
def _tflite() -> _TfLite:
    library = next(iter(sorted((_package_directory() / "lib").glob("*tensorflowlite_c.*"))), None)
    if library is None:
        raise RuntimeError("pyopen-wakeword ships no TensorFlow Lite library for this platform")
    return _TfLite(library)


def builtin_model_path(name: str) -> Path:
    """Path of one of pyopen-wakeword's built-in phrase models."""
    from pyopen_wakeword import Model

    return _package_directory() / "models" / f"{Model(name).value}.tflite"


class _Interpreter:
    """One model on one interpreter, invoked on the calling thread."""

    _xnnpack_fallback_logged = False

    def __init__(self, tflite: _TfLite, model_path: Path, input_shape: tuple[int, ...] | None):
        self._tflite = tflite
        self._interpreter: int | None = None
        self._delegate: int | None = None
        self._model: int | None = None
        # The model keeps pointing into this buffer for its whole lifetime.
        self._model_data = Path(model_path).read_bytes()
        lib = tflite.lib
        self._model = lib.TfLiteModelCreate(self._model_data, len(self._model_data))
        if not self._model:
            raise RuntimeError(f"TensorFlow Lite cannot read {Path(model_path).name}")
        try:
            self._create(input_shape)
            self.input = lib.TfLiteInterpreterGetInputTensor(self._interpreter, 0)
            self.output = lib.TfLiteInterpreterGetOutputTensor(self._interpreter, 0)
            if not self.input or not self.output:
                raise RuntimeError(f"{Path(model_path).name} has no input or output tensor")
            self.input_type = int(lib.TfLiteTensorType(self.input))
            self.output_type = int(lib.TfLiteTensorType(self.output))
            self.input_bytes = int(lib.TfLiteTensorByteSize(self.input))
            self.output_bytes = int(lib.TfLiteTensorByteSize(self.output))
        except BaseException:
            self.close()
            raise

    def input_shape(self) -> tuple[int, ...]:
        lib = self._tflite.lib
        return tuple(
            int(lib.TfLiteTensorDim(self.input, index))
            for index in range(int(lib.TfLiteTensorNumDims(self.input)))
        )

    def run(self, values: np.ndarray) -> np.ndarray:
        """Invoke the model on one contiguous float32 input; return the flat float32 output."""
        lib = self._tflite.lib
        values = np.ascontiguousarray(values, dtype=np.float32)
        if values.nbytes != self.input_bytes:
            raise RuntimeError("wakeword model input has an unexpected size")
        output = np.empty(self.output_bytes // _FLOAT32_BYTES, dtype=np.float32)
        if (
            lib.TfLiteTensorCopyFromBuffer(self.input, values.ctypes.data, values.nbytes) != _OK
            or lib.TfLiteInterpreterInvoke(self._interpreter) != _OK
            or lib.TfLiteTensorCopyToBuffer(self.output, output.ctypes.data, output.nbytes) != _OK
        ):
            raise RuntimeError("TensorFlow Lite could not run a wakeword model")
        return output

    def close(self) -> None:
        lib = self._tflite.lib
        interpreter, self._interpreter = self._interpreter, None
        delegate, self._delegate = self._delegate, None
        model, self._model = self._model, None
        # The interpreter uses both the delegate and the model, so it goes first.
        if interpreter:
            lib.TfLiteInterpreterDelete(interpreter)
        if delegate:
            lib.TfLiteXNNPackDelegateDelete(delegate)
        if model:
            lib.TfLiteModelDelete(model)

    def _create(self, input_shape: tuple[int, ...] | None) -> None:
        delegate = self._tflite.create_xnnpack_delegate()
        if delegate is not None:
            self._interpreter = self._try_create(input_shape, delegate)
            if self._interpreter:
                self._delegate = delegate
                return
            self._tflite.lib.TfLiteXNNPackDelegateDelete(delegate)
        if not _Interpreter._xnnpack_fallback_logged:
            _Interpreter._xnnpack_fallback_logged = True
            reason = "unavailable" if delegate is None else "rejected by the model"
            logger.info("Wakeword models run without XNNPACK (%s)", reason)
        self._interpreter = self._try_create(input_shape, None)
        if not self._interpreter:
            raise RuntimeError("TensorFlow Lite cannot prepare the wakeword model")

    def _try_create(self, input_shape: tuple[int, ...] | None, delegate: int | None) -> int | None:
        lib = self._tflite.lib
        options = lib.TfLiteInterpreterOptionsCreate()
        if not options:
            return None
        try:
            lib.TfLiteInterpreterOptionsSetNumThreads(options, 1)
            if delegate is not None:
                lib.TfLiteInterpreterOptionsAddDelegate(options, delegate)
            interpreter: int | None = lib.TfLiteInterpreterCreate(self._model, options)
        finally:
            lib.TfLiteInterpreterOptionsDelete(options)
        if not interpreter:
            return None
        if input_shape is not None:
            dims = (ctypes.c_int32 * len(input_shape))(*input_shape)
            if (
                lib.TfLiteInterpreterResizeInputTensor(interpreter, 0, dims, len(input_shape))
                != _OK
            ):
                lib.TfLiteInterpreterDelete(interpreter)
                return None
        if lib.TfLiteInterpreterAllocateTensors(interpreter) != _OK:
            lib.TfLiteInterpreterDelete(interpreter)
            return None
        return interpreter


class _FeatureHistory:
    """One alignment of the shared features, long enough for the longest active phrase."""

    def __init__(self, window_size: int) -> None:
        self.mels: deque[np.ndarray] = deque(maxlen=_MEL_BATCHES)
        self.embeddings: deque[np.ndarray] = deque(maxlen=window_size)


class FeatureStream:
    """Extract aligned feature windows once per chunk for all active heads."""

    def __init__(self, window_size: int) -> None:
        self._window_size = window_size
        self._silent_mels: np.ndarray | None = None
        self._silent_embedding: np.ndarray | None = None
        # The first embedding needs ten mel batches. Each further one needs
        # one more batch. Two preceding chunks cover the mel overlap and delay.
        self._capacity = window_size + _MEL_BATCHES - 1 + 2
        tflite = _tflite()
        models = _package_directory() / "models"
        self._mel = _Interpreter(tflite, models / "melspectrogram.tflite", (1, _MEL_WINDOW_SAMPLES))
        try:
            self._embedding = _Interpreter(
                tflite,
                models / "embedding_model.tflite",
                (1, _EMBEDDING_WINDOW_MELS, _MEL_BANDS, 1),
            )
        except BaseException:
            self._mel.close()
            raise
        self.reset()

    def reset(self) -> None:
        """Forget every alignment, keeping only the interpreters."""
        silence = bytes(_CHUNK_SAMPLES * 2)
        self._audio = deque([silence] * self._capacity, maxlen=self._capacity)
        self._histories = [_FeatureHistory(self._window_size) for _ in _OFFSETS]

    def process(self, chunk: bytes, *, active: bool) -> list[np.ndarray]:
        """Buffer 80 ms of PCM16. Compute features only for detection or re-arming."""
        if len(chunk) != _CHUNK_SAMPLES * 2:
            self.reset()
            return []
        self._audio.append(chunk)
        if not active:
            return []
        # The shared queue retains only unprocessed audio plus two chunks of
        # overlap. After a long pause it holds one complete window, so an
        # earlier partial history cannot affect the new embeddings.
        samples = np.frombuffer(b"".join(self._audio), dtype=np.int16).astype(np.float32)
        windows = []
        for delay, history in zip(_OFFSETS, self._histories, strict=True):
            if len(self._audio) == self._capacity:
                history.mels.clear()
                history.embeddings.clear()
            for stride in range(1, len(self._audio) - 1):
                start = stride * _CHUNK_SAMPLES - delay
                self._advance(history, samples[start : start + _MEL_WINDOW_SAMPLES])
            windows.append(np.stack(history.embeddings))
        previous = self._audio[-2]
        self._audio.clear()
        self._audio.extend((previous, chunk))
        return windows

    def _advance(self, history: _FeatureHistory, audio: np.ndarray) -> None:
        # Startup padding and a muted microphone can supply many identical
        # strides. Reuse only exact digital silence, never quiet speech.
        silent = not audio.any()
        if silent and self._silent_mels is not None:
            mels = self._silent_mels
        else:
            mels = (self._mel.run(audio) / 10 + 2).reshape(-1, _MEL_BANDS)
            if silent:
                self._silent_mels = mels
        history.mels.append(mels)
        if len(history.mels) < _MEL_BATCHES:
            return

        all_silent = all(batch is self._silent_mels for batch in history.mels)
        if all_silent and self._silent_embedding is not None:
            embedding = self._silent_embedding
        else:
            frames = np.concatenate(tuple(history.mels))[:_EMBEDDING_WINDOW_MELS]
            embedding = self._embedding.run(frames)
            if all_silent:
                self._silent_embedding = embedding
        history.embeddings.append(embedding)

    def close(self) -> None:
        self._mel.close()
        self._embedding.close()


class PhraseHead:
    """One wake phrase's classifier over the most recent embeddings."""

    def __init__(self, model_path: Path) -> None:
        self._head = _Interpreter(_tflite(), model_path, None)
        try:
            shape = self._head.input_shape()
            if (
                len(shape) != 3
                or shape[0] != 1
                or shape[2] != _EMBEDDING_FEATURES
                or not 1 <= shape[1] <= _MAX_EMBEDDINGS
                or self._head.input_type != _TFLITE_FLOAT32
                or self._head.output_type != _TFLITE_FLOAT32
                or self._head.input_bytes != shape[1] * _EMBEDDING_FEATURES * _FLOAT32_BYTES
                or self._head.output_bytes != _FLOAT32_BYTES
            ):
                raise RuntimeError("not an openWakeWord phrase model")
        except BaseException:
            self._head.close()
            raise
        self.window_size = shape[1]

    def scores(self, windows: list[np.ndarray]) -> list[float]:
        """Use the newest embeddings each alignment provides for this model."""
        return [float(self._head.run(window[-self.window_size :])[0]) for window in windows]

    def close(self) -> None:
        self._head.close()
