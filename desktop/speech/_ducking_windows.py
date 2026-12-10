"""Windows Core Audio sessions: the per-app volumes audio ducking lowers.

Every app that plays sound owns an audio session on a playback endpoint, with
its own volume beside the endpoint's master volume (the Volume Mixer's app
sliders). This backend lists the sessions of other apps on every active
playback endpoint and sets their volumes, through raw COM vtable calls like the
echo reference's endpoint discovery (``_echo_windows.py``), so no COM package
is needed.

Every method runs on the one thread that called :meth:`open` (the ducking
worker), which joins the multithreaded apartment.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Iterator, Mapping
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from desktop.speech.ducking import AppSession

if TYPE_CHECKING:
    import psutil  # type: ignore[import-untyped]

_CLSID_ENUMERATOR = "{BCDE0395-E52F-467C-8E3D-C4579291692E}"
_IID_ENUMERATOR = "{A95664D2-9614-4F35-A746-DE8DB63617E6}"
_IID_SESSION_MANAGER2 = "{77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F}"
_IID_SESSION_CONTROL2 = "{BFB7FF88-7239-4FC9-8FA2-07C950BE9C6D}"
_IID_SIMPLE_VOLUME = "{87CE5498-68D6-44E5-9215-6DA47EF883D8}"
_RENDER = 0  # eRender
_DEVICE_STATE_ACTIVE = 0x1
_CLSCTX_ALL = 0x17
_SESSION_EXPIRED = 2  # AudioSessionStateExpired
_RPC_E_CHANGED_MODE = 0x80010106

# Vtable slots (IUnknown takes 0-2).
_QUERY_INTERFACE = 0
_RELEASE = 2
_ENUM_AUDIO_ENDPOINTS = 3  # IMMDeviceEnumerator
_COLLECTION_COUNT = 3  # IMMDeviceCollection
_COLLECTION_ITEM = 4
_ACTIVATE = 3  # IMMDevice
_GET_SESSION_ENUMERATOR = 5  # IAudioSessionManager2
_ENUMERATOR_COUNT = 3  # IAudioSessionEnumerator
_ENUMERATOR_SESSION = 4
_SESSION_STATE = 3  # IAudioSessionControl
_SESSION_IDENTIFIER = 12  # IAudioSessionControl2
_SESSION_INSTANCE = 13
_SESSION_PROCESS = 14
_SET_VOLUME = 3  # ISimpleAudioVolume
_GET_VOLUME = 4


class CoreAudioSessions:
    """Other apps' audio sessions on the active playback endpoints."""

    # Set in __init__, which raises before on other platforms.
    _ctypes: Any
    _enumerator: Any
    _uninitialize: bool
    _own_process: int
    _desktop_process: Callable[[psutil.Process, int], bool]
    _query: Any
    _release: Any
    _enum_endpoints: Any
    _count: Any
    _int_count: Any
    _item: Any
    _int_item: Any
    _activate: Any
    _get_enumerator: Any
    _state: Any
    _string: Any
    _process: Any
    _set_volume: Any
    _get_volume: Any

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise OSError("Core Audio sessions exist only on Windows")
        import ctypes

        self._ctypes = ctypes
        self._ole32: Any = None
        self._enumerator = ctypes.c_void_p()
        self._uninitialize = False
        self._own_process = os.getpid()
        # psutil's process identity includes creation time, so a reused PID has
        # to be classified again. Stable sessions skip the parent queries.
        self._desktop_process = lru_cache(maxsize=128)(_desktop_process)
        hresult = ctypes.c_long
        pointer = ctypes.c_void_p
        out = ctypes.POINTER(ctypes.c_void_p)
        self._query = ctypes.WINFUNCTYPE(hresult, pointer, pointer, out)
        self._release = ctypes.WINFUNCTYPE(ctypes.c_ulong, pointer)
        self._enum_endpoints = ctypes.WINFUNCTYPE(
            hresult, pointer, ctypes.c_int, ctypes.c_uint, out
        )
        self._count = ctypes.WINFUNCTYPE(hresult, pointer, ctypes.POINTER(ctypes.c_uint))
        self._int_count = ctypes.WINFUNCTYPE(hresult, pointer, ctypes.POINTER(ctypes.c_int))
        self._item = ctypes.WINFUNCTYPE(hresult, pointer, ctypes.c_uint, out)
        self._int_item = ctypes.WINFUNCTYPE(hresult, pointer, ctypes.c_int, out)
        self._activate = ctypes.WINFUNCTYPE(hresult, pointer, pointer, ctypes.c_uint, pointer, out)
        self._get_enumerator = ctypes.WINFUNCTYPE(hresult, pointer, out)
        self._state = ctypes.WINFUNCTYPE(hresult, pointer, ctypes.POINTER(ctypes.c_int))
        self._string = ctypes.WINFUNCTYPE(hresult, pointer, out)
        self._process = ctypes.WINFUNCTYPE(hresult, pointer, ctypes.POINTER(ctypes.c_ulong))
        self._set_volume = ctypes.WINFUNCTYPE(hresult, pointer, ctypes.c_float, pointer)
        self._get_volume = ctypes.WINFUNCTYPE(hresult, pointer, ctypes.POINTER(ctypes.c_float))

    def open(self) -> None:
        """Join the multithreaded apartment and create the endpoint enumerator."""
        ctypes = self._ctypes
        ole32 = ctypes.WinDLL("ole32")  # type: ignore[attr-defined]  # Windows only
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        self._ole32 = ole32
        result = ole32.CoInitializeEx(None, 0)  # COINIT_MULTITHREADED
        if result < 0 and result & 0xFFFFFFFF != _RPC_E_CHANGED_MODE:
            raise OSError(f"CoInitializeEx failed (0x{result & 0xFFFFFFFF:08X})")
        self._uninitialize = result >= 0
        try:
            clsid = self._guid(_CLSID_ENUMERATOR)
            iid = self._guid(_IID_ENUMERATOR)
            result = ole32.CoCreateInstance(
                ctypes.byref(clsid),
                None,
                _CLSCTX_ALL,
                ctypes.byref(iid),
                ctypes.byref(self._enumerator),
            )
            if result < 0 or not self._enumerator.value:
                raise OSError(f"device enumerator unavailable (0x{result & 0xFFFFFFFF:08X})")
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        """Release the enumerator and leave the apartment (idempotent)."""
        enumerator, self._enumerator = self._enumerator, self._ctypes.c_void_p()
        if enumerator.value:
            self._call(enumerator, _RELEASE, self._release)
        if self._uninitialize:
            self._uninitialize = False
            self._ole32.CoUninitialize()

    def sessions(self) -> list[AppSession]:
        """Return other apps' live sessions with their current volumes."""
        found: list[AppSession] = []
        for control, volume in self._each_session():
            identifier = self._text(control, _SESSION_IDENTIFIER)
            instance = self._text(control, _SESSION_INSTANCE)
            level = self._ctypes.c_float()
            if self._call(volume, _GET_VOLUME, self._get_volume, self._ctypes.byref(level)) < 0:
                continue
            if instance:
                found.append(
                    AppSession(
                        instance=instance, identifier=identifier or "", volume=float(level.value)
                    )
                )
        return found

    def set_volumes(self, volumes: Mapping[str, float]) -> set[str]:
        """Set the requested volumes and return the instances Core Audio accepted."""
        applied: set[str] = set()
        if not volumes:
            return applied
        for control, volume in self._each_session():
            instance = self._text(control, _SESSION_INSTANCE)
            if not instance:
                continue
            target = volumes.get(instance)
            if target is not None:
                level = min(1.0, max(0.0, target))
                result = self._call(
                    volume, _SET_VOLUME, self._set_volume, self._ctypes.c_float(level), None
                )
                if result >= 0:
                    applied.add(instance)
        return applied

    # -- COM helpers -------------------------------------------------------------

    def _each_session(self) -> Iterator[tuple[Any, Any]]:
        """Yield ``(IAudioSessionControl2, ISimpleAudioVolume)`` of other apps' sessions.

        Both interfaces are released once the consumer moves on.
        """
        ctypes = self._ctypes
        if not self._enumerator.value:
            raise OSError("audio sessions are not open")
        collection = ctypes.c_void_p()
        result = self._call(
            self._enumerator,
            _ENUM_AUDIO_ENDPOINTS,
            self._enum_endpoints,
            _RENDER,
            _DEVICE_STATE_ACTIVE,
            ctypes.byref(collection),
        )
        if result < 0 or not collection.value:
            raise OSError(f"playback endpoints unavailable (0x{result & 0xFFFFFFFF:08X})")
        try:
            count = ctypes.c_uint()
            if self._call(collection, _COLLECTION_COUNT, self._count, ctypes.byref(count)) < 0:
                return
            for index in range(count.value):
                device = ctypes.c_void_p()
                result = self._call(
                    collection, _COLLECTION_ITEM, self._item, index, ctypes.byref(device)
                )
                if result < 0 or not device.value:
                    continue
                try:
                    yield from self._device_sessions(device)
                finally:
                    self._call(device, _RELEASE, self._release)
        finally:
            self._call(collection, _RELEASE, self._release)

    def _device_sessions(self, device: Any) -> Iterator[tuple[Any, Any]]:
        ctypes = self._ctypes
        manager = ctypes.c_void_p()
        iid = self._guid(_IID_SESSION_MANAGER2)
        result = self._call(
            device,
            _ACTIVATE,
            self._activate,
            ctypes.byref(iid),
            _CLSCTX_ALL,
            None,
            ctypes.byref(manager),
        )
        if result < 0 or not manager.value:
            return
        try:
            sessions = ctypes.c_void_p()
            result = self._call(
                manager, _GET_SESSION_ENUMERATOR, self._get_enumerator, ctypes.byref(sessions)
            )
            if result < 0 or not sessions.value:
                return
            try:
                count = ctypes.c_int()
                result = self._call(
                    sessions, _ENUMERATOR_COUNT, self._int_count, ctypes.byref(count)
                )
                if result < 0:
                    return
                for index in range(count.value):
                    control = ctypes.c_void_p()
                    result = self._call(
                        sessions, _ENUMERATOR_SESSION, self._int_item, index, ctypes.byref(control)
                    )
                    if result < 0 or not control.value:
                        continue
                    try:
                        yield from self._other_process_session(control)
                    finally:
                        self._call(control, _RELEASE, self._release)
            finally:
                self._call(sessions, _RELEASE, self._release)
        finally:
            self._call(manager, _RELEASE, self._release)

    def _other_process_session(self, control: Any) -> Iterator[tuple[Any, Any]]:
        ctypes = self._ctypes
        state = ctypes.c_int()
        if (
            self._call(control, _SESSION_STATE, self._state, ctypes.byref(state)) < 0
            or state.value == _SESSION_EXPIRED
        ):
            return
        control2 = self._interface(control, _IID_SESSION_CONTROL2)
        if control2 is None:
            return
        try:
            process = ctypes.c_ulong()
            # A multi-process session reports the PID that created it.
            if self._call(control2, _SESSION_PROCESS, self._process, ctypes.byref(process)) < 0:
                return
            if self._is_desktop_audio(process.value):
                return
            volume = self._interface(control, _IID_SIMPLE_VOLUME)
            if volume is None:
                return
            try:
                yield control2, volume
            finally:
                self._call(volume, _RELEASE, self._release)
        finally:
            self._call(control2, _RELEASE, self._release)

    def _is_desktop_audio(self, pid: int) -> bool:
        if pid == self._own_process:
            return True  # Native cues play in the Desktop process.
        if pid == 0:
            return False
        import psutil

        try:
            return self._desktop_process(psutil.Process(pid), self._own_process)
        except psutil.Error:
            # Leave process ownership unclassified if it exited or cannot be inspected.
            return False

    def _interface(self, instance: Any, iid_text: str) -> Any:
        ctypes = self._ctypes
        iid = self._guid(iid_text)
        result_pointer = ctypes.c_void_p()
        result = self._call(
            instance, _QUERY_INTERFACE, self._query, ctypes.byref(iid), ctypes.byref(result_pointer)
        )
        if result < 0 or not result_pointer.value:
            return None
        return result_pointer

    def _text(self, instance: Any, slot: int) -> str | None:
        ctypes = self._ctypes
        text = ctypes.c_void_p()
        if self._call(instance, slot, self._string, ctypes.byref(text)) < 0 or not text.value:
            return None
        try:
            return str(ctypes.wstring_at(text.value))
        finally:
            self._ole32.CoTaskMemFree(text)

    def _call(self, instance: Any, slot: int, prototype: Any, *args: Any) -> int:
        ctypes = self._ctypes
        table = ctypes.cast(instance, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
        return int(prototype(table[slot])(instance, *args))

    def _guid(self, text: str) -> Any:
        guid = (self._ctypes.c_ubyte * 16)()
        result = self._ole32.CLSIDFromString(text, self._ctypes.byref(guid))
        if result < 0:
            raise OSError(f"invalid GUID {text}")
        return guid


def _desktop_process(process: psutil.Process, own_pid: int) -> bool:
    """Recognize installed Desktops and WebView2 processes belonging to a Desktop."""
    while process.pid != own_pid:
        name = process.name().casefold()
        if name == "vbot.desktop.exe":
            return True
        if name != "msedgewebview2.exe" or (parent := process.parent()) is None:
            return False
        process = parent
    return True


def default_sessions() -> CoreAudioSessions | None:
    """The Core Audio session backend on Windows; ``None`` elsewhere."""
    return CoreAudioSessions() if sys.platform == "win32" else None
