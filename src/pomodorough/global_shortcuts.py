"""Register only the explicitly chosen shortcuts with the host desktop."""

from __future__ import annotations

import ctypes as c
import sys
from ctypes.util import find_library
from typing import Callable

from PySide6.QtCore import QAbstractNativeEventFilter, QSocketNotifier, QTimer
from PySide6.QtWidgets import QApplication

Shortcut = Callable[[], None]
Bindings = dict[int, Shortcut]


def _dispatch(callback: Shortcut) -> None:
    if not QApplication.activeModalWidget():
        QTimer.singleShot(0, callback)


def _native(library: c.CDLL, name: str, result: object, *args: object):
    function = getattr(library, name)
    function.restype = result
    function.argtypes = args
    return function


class WindowsShortcuts(QAbstractNativeEventFilter):
    """Register thread hotkeys. Windows delivers WM_HOTKEY on Qt's main loop."""

    def __init__(self, bindings: Bindings) -> None:
        super().__init__()
        self.callbacks: Bindings = {}
        self.user = c.windll.user32
        for number, callback in bindings.items():
            identifier = 0x4100 + number
            # MOD_CONTROL | MOD_SHIFT | MOD_NOREPEAT and VK_F1 through VK_F12.
            if not self.user.RegisterHotKey(None, identifier, 0x4006, 0x70 + number - 1):
                self.close()
                raise OSError("Shortcut unavailable")
            self.callbacks[identifier] = callback
        QApplication.instance().installNativeEventFilter(self)

    def nativeEventFilter(self, eventType, message):
        from ctypes.wintypes import MSG

        event = MSG.from_address(int(message))
        if event.message == 0x0312 and event.wParam in self.callbacks:
            _dispatch(self.callbacks[event.wParam])
            return True, 0
        return False, 0

    def close(self) -> None:
        QApplication.instance().removeNativeEventFilter(self)
        for identifier in self.callbacks:
            self.user.UnregisterHotKey(None, identifier)
        self.callbacks.clear()


class _HotKeyID(c.Structure):
    _fields_ = [("signature", c.c_uint32), ("identifier", c.c_uint32)]


class _EventType(c.Structure):
    _fields_ = [("event_class", c.c_uint32), ("kind", c.c_uint32)]


class MacShortcuts:
    """Carbon registers hotkeys without reading keyboard input or requesting accessibility access."""

    _keycodes = (122, 120, 99, 118, 96, 97, 98, 100, 101, 109, 103, 111)
    _signature = int.from_bytes(b"Pomo", "big")
    _handler_type = c.CFUNCTYPE(c.c_int32, c.c_void_p, c.c_void_p, c.c_void_p)

    def __init__(self, bindings: Bindings) -> None:
        self.callbacks = bindings
        self.registered: list[c.c_void_p] = []
        self.carbon = c.CDLL("/System/Library/Frameworks/Carbon.framework/Carbon")
        self.handler = c.c_void_p()
        self.callback = self._handler_type(self._pressed)
        event = _EventType(int.from_bytes(b"keyb", "big"), 5)
        target = _native(self.carbon, "GetApplicationEventTarget", c.c_void_p)()
        install = _native(self.carbon, "InstallEventHandler", c.c_int32, c.c_void_p,
                          self._handler_type, c.c_uint32, c.c_void_p, c.c_void_p, c.c_void_p)
        register = _native(self.carbon, "RegisterEventHotKey", c.c_int32, c.c_uint32,
                           c.c_uint32, _HotKeyID, c.c_void_p, c.c_uint32, c.c_void_p)
        if install(target, self.callback, 1, c.byref(event), None, c.byref(self.handler)):
            raise OSError("Shortcut handler unavailable")
        for number in bindings:
            handle = c.c_void_p()
            key = _HotKeyID(self._signature, number)
            # Qt's portable Ctrl+Shift maps to Command+Shift on macOS.
            if register(self._keycodes[number - 1], 0x0300, key, target, 0, c.byref(handle)):
                self.close()
                raise OSError("Shortcut unavailable")
            self.registered.append(handle)

    def _pressed(self, call: int, event: int, context: int) -> int:
        key = _HotKeyID()
        read = _native(self.carbon, "GetEventParameter", c.c_int32, c.c_void_p, c.c_uint32,
                       c.c_uint32, c.c_void_p, c.c_uint32, c.c_void_p, c.c_void_p)
        status = read(event, int.from_bytes(b"----", "big"), int.from_bytes(b"hkid", "big"),
                      None, c.sizeof(key), None, c.byref(key))
        if status or key.signature != self._signature or key.identifier not in self.callbacks:
            return -9874  # eventNotHandledErr
        _dispatch(self.callbacks[key.identifier])
        return 0

    def close(self) -> None:
        for handle in self.registered:
            self.carbon.UnregisterEventHotKey(handle)
        self.registered.clear()
        self.carbon.RemoveEventHandler(self.handler)


class _ScreenIterator(c.Structure):
    _fields_ = [("screen", c.POINTER(c.c_uint32)), ("remaining", c.c_int), ("index", c.c_int)]


class X11Shortcuts:
    """A dedicated XCB connection owns the passive key grabs and their lifetime."""

    def __init__(self, bindings: Bindings) -> None:
        self.callbacks: Bindings = {}
        self.xcb = c.CDLL(find_library("xcb") or "libxcb.so.1")
        self.free = _native(c.CDLL(None), "free", None, c.c_void_p)
        screen = c.c_int()
        connect = _native(self.xcb, "xcb_connect", c.c_void_p, c.c_char_p, c.c_void_p)
        self.connection = c.c_void_p(connect(None, c.byref(screen)))
        self.notifier: QSocketNotifier | None = None
        try:
            if not self.connection or self.xcb.xcb_connection_has_error(self.connection):
                raise OSError("X11 unavailable")
            self._register(screen.value, bindings)
            fd = self.xcb.xcb_get_file_descriptor(self.connection)
            self.notifier = QSocketNotifier(fd, QSocketNotifier.Type.Read)
            self.notifier.activated.connect(self._events)
        except (OSError, AttributeError):
            self.close()
            raise

    def _register(self, screen: int, bindings: Bindings) -> None:
        setup = _native(self.xcb, "xcb_get_setup", c.c_void_p, c.c_void_p)(self.connection)
        roots = _native(self.xcb, "xcb_setup_roots_iterator", _ScreenIterator, c.c_void_p)(setup)
        for _ in range(screen):
            self.xcb.xcb_screen_next(c.byref(roots))
        if not roots.remaining:
            raise OSError("X11 screen unavailable")
        check = _native(self.xcb, "xcb_request_check", c.c_void_p, c.c_void_p, c.c_uint32)
        keycodes = self._function_keys()
        for number, callback in bindings.items():
            keycode = keycodes.get(number)
            if not keycode:
                raise OSError("Shortcut key unavailable")
            for locks in (0, 2, 16, 18):  # Caps Lock and Num Lock
                cookie = self.xcb.xcb_grab_key_checked(
                    self.connection, 0, roots.screen[0], 5 | locks, keycode, 1, 1
                )
                error = check(self.connection, cookie)
                if error:
                    self.free(error)
                    raise OSError("Shortcut unavailable")
            self.callbacks[keycode] = callback

    def _function_keys(self) -> dict[int, int]:
        # The X11 protocol places min_keycode and max_keycode at bytes 34 and 35.
        setup = _native(self.xcb, "xcb_get_setup", c.POINTER(c.c_ubyte), c.c_void_p)(self.connection)
        first, last = setup[34], setup[35]
        cookie = self.xcb.xcb_get_keyboard_mapping(self.connection, first, last - first + 1)
        read = _native(self.xcb, "xcb_get_keyboard_mapping_reply", c.c_void_p,
                       c.c_void_p, c.c_uint32, c.c_void_p)
        reply = read(self.connection, cookie, None)
        if not reply:
            raise OSError("X11 keyboard mapping unavailable")
        try:
            stride = c.c_ubyte.from_address(reply + 1).value
            symbols = _native(self.xcb, "xcb_get_keyboard_mapping_keysyms", c.POINTER(c.c_uint32),
                              c.c_void_p)(reply)
            if not stride:
                raise OSError("No X11 keysyms")
            return {symbols[(key - first) * stride] - 0xffbd: key for key in range(first, last + 1)}
        finally:
            self.free(reply)

    def _events(self) -> None:
        poll = _native(self.xcb, "xcb_poll_for_event", c.c_void_p, c.c_void_p)
        while event := poll(self.connection):
            kind, code = c.string_at(event, 2)
            self.free(event)
            if kind == 2 and code in self.callbacks:
                _dispatch(self.callbacks[code])
        if self.xcb.xcb_connection_has_error(self.connection):
            self.close()

    def close(self) -> None:
        if self.notifier:
            self.notifier.setEnabled(False)
            self.notifier.deleteLater()
            self.notifier = None
        if self.connection:
            self.xcb.xcb_disconnect(self.connection)
            self.connection = None


def shortcut_backend():
    platform = QApplication.platformName()
    if platform == "windows" and sys.platform == "win32":
        return WindowsShortcuts
    if platform == "cocoa" and sys.platform == "darwin":
        return MacShortcuts
    if platform == "xcb" and sys.platform.startswith("linux"):
        return X11Shortcuts
    return None
