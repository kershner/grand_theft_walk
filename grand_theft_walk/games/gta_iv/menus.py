"""Explicit input for a confirmed GTA IV startup menu."""

import ctypes as c
import logging
import time
from ctypes import wintypes as w

from grand_theft_walk.core.controls import Input


# Difference hashes of the stock Complete Edition picker and base title.
# Keep the threshold conservative so prompts and episode titles receive no input.
PICKER = int("110101100101101100000111100011000110010010001001000110110101001111001001100010000011100111000011", 2)
BASE_TITLE = int("001011100111001001000110010110001000000111000010001011010111010111000010000111001010001111101000", 2)
PICKER_EDGES = int("011100011101000100010011010111101101111111011101010010111111111110111101111010111001110010111001", 2)
BASE_TITLE_EDGES = int("011100001000011000001100111110011001101111110110101110111110111110101010101101000000101100001101", 2)


class KeyboardInput(c.Structure):
    _fields_ = [("virtual_key", w.WORD), ("scan_code", w.WORD), ("flags", w.DWORD),
                ("timestamp", w.DWORD), ("extra", c.c_size_t)]


def confirm(memory):
    """Send Enter only while GTA IV is focused. The caller verifies the menu."""
    return tap_scan(memory, 0x1C)


def tap_scan(memory, scan_code, duration=.2, *, extended=False):
    if not memory.foreground():
        return False
    send = c.WinDLL("user32", use_last_error=True).SendInput
    send.argtypes = (w.UINT, c.POINTER(Input), c.c_int)
    send.restype = w.UINT

    def send_key(flags):
        event = Input(type=1)
        key = KeyboardInput(0, scan_code, flags, 0, 0)
        c.memmove(c.addressof(event.data), c.addressof(key), c.sizeof(key))
        if send(1, c.byref(event), c.sizeof(event)) != 1:
            raise c.WinError(c.get_last_error())

    flags = 9 if extended else 8
    send_key(flags)
    try:
        time.sleep(duration)
    finally:
        send_key(flags | 2)
    return True


def current_menu(memory, *, picker_focus=False):
    if not memory.foreground():
        return None
    user32 = c.windll.user32
    user32.GetForegroundWindow.restype = w.HWND
    user32.GetClientRect.argtypes = (w.HWND, c.POINTER(w.RECT))
    user32.ClientToScreen.argtypes = (w.HWND, c.POINTER(w.POINT))
    user32.GetDC.argtypes = (w.HWND,)
    user32.GetDC.restype = w.HDC
    user32.ReleaseDC.argtypes = (w.HWND, w.HDC)
    gdi = c.windll.gdi32
    gdi.CreateCompatibleDC.argtypes = (w.HDC,)
    gdi.CreateCompatibleDC.restype = w.HDC
    gdi.CreateCompatibleBitmap.argtypes = (w.HDC, c.c_int, c.c_int)
    gdi.CreateCompatibleBitmap.restype = w.HBITMAP
    gdi.SelectObject.argtypes = (w.HDC, w.HGDIOBJ)
    gdi.SelectObject.restype = w.HGDIOBJ
    gdi.BitBlt.argtypes = (w.HDC, c.c_int, c.c_int, c.c_int, c.c_int, w.HDC, c.c_int, c.c_int, w.DWORD)
    gdi.DeleteDC.argtypes = (w.HDC,)
    gdi.DeleteObject.argtypes = (w.HGDIOBJ,)
    pixel = gdi.GetPixel
    pixel.argtypes = (w.HDC, c.c_int, c.c_int)
    pixel.restype = w.DWORD
    window = user32.GetForegroundWindow()
    rect, origin = w.RECT(), w.POINT()
    if not user32.GetClientRect(window, c.byref(rect)) or not user32.ClientToScreen(window, c.byref(origin)):
        return None
    if rect.right < 640 or abs(rect.right * 9 - rect.bottom * 16) > rect.right:
        return None
    dc = user32.GetDC(None)
    if not dc:
        return None
    frame = gdi.CreateCompatibleDC(dc)
    bitmap = gdi.CreateCompatibleBitmap(dc, rect.right, rect.bottom)
    selected = None
    try:
        if not frame or not bitmap:
            return None
        selected = gdi.SelectObject(frame, bitmap)
        if not selected or not gdi.BitBlt(frame, 0, 0, rect.right, rect.bottom, dc, origin.x, origin.y, 0x00CC0020):
            return None
        fingerprint = 0
        for row in range(1, 9):
            previous = None
            y = round(row * rect.bottom / 9)
            for column in range(1, 14):
                color = pixel(frame, round(column * rect.right / 14), y)
                if color == 0xffffffff:
                    return None
                lightness = 3 * (color & 255) + 6 * ((color >> 8) & 255) + ((color >> 16) & 255)
                if previous is not None:
                    fingerprint = (fingerprint << 1) | (lightness > previous)
                previous = lightness
        matches = []
        for name, reference, edges in (("picker", PICKER, PICKER_EDGES), ("base_title", BASE_TITLE, BASE_TITLE_EDGES)):
            difference = fingerprint ^ reference
            if difference.bit_count() <= 10 or (difference & edges).bit_count() <= 5:
                matches.append(name)
        menu = matches[0] if len(matches) == 1 else None
        if menu == "picker" and picker_focus:
            selected_buttons = []
            for name, x, y in (("base", .285, .831), ("episodes", .715, .831), ("quit", .5, .959)):
                gold = 0
                for row in range(-4, 5):
                    for column in range(-9, 10):
                        color = pixel(frame, round((x + column * .006) * rect.right),
                                      round((y + row * .007) * rect.bottom))
                        red, green, blue = color & 255, (color >> 8) & 255, (color >> 16) & 255
                        gold += red > 185 and 100 < green < 225 and blue < 75 and red - green > 25
                if gold >= 8:
                    selected_buttons.append(name)
            menu = selected_buttons[0] if len(selected_buttons) == 1 else None
    finally:
        if selected:
            gdi.SelectObject(frame, selected)
        if bitmap:
            gdi.DeleteObject(bitmap)
        if frame:
            gdi.DeleteDC(frame)
        user32.ReleaseDC(None, dc)
    if window != user32.GetForegroundWindow() or not memory.foreground():
        return None
    return menu


def select_base_campaign(memory):
    """Navigate to the left Play button and verify its highlight before Enter."""
    selected = current_menu(memory, picker_focus=True)
    if selected == "quit":
        tap_scan(memory, 0x48, .12, extended=True)
    elif selected == "episodes":
        tap_scan(memory, 0x4B, .12, extended=True)
    elif selected == "base":
        return confirm(memory)
    return False


def advance_startup(memory, game, timeout=100):
    deadline = time.monotonic() + timeout
    attempts = {}
    focus_retry = True
    user32 = c.windll.user32
    user32.FindWindowW.argtypes = (w.LPCWSTR, w.LPCWSTR)
    user32.FindWindowW.restype = w.HWND
    user32.GetWindowThreadProcessId.argtypes = (w.HWND, c.POINTER(w.DWORD))
    user32.SetForegroundWindow.argtypes = (w.HWND,)
    while memory.alive() and time.monotonic() < deadline:
        if game.snapshot().get("ready"):
            return
        if focus_retry and not memory.foreground():
            window = user32.FindWindowW(None, "GTAIV")
            pid = w.DWORD()
            if window and user32.GetWindowThreadProcessId(window, c.byref(pid)) and pid.value == memory.pid:
                focus_retry = False
                user32.SetForegroundWindow(window)
        menu = current_menu(memory)
        if menu:
            count, last = attempts.get(menu, (0, float("-inf")))
            now = time.monotonic()
            action = select_base_campaign if menu == "picker" else confirm
            if count < 3 and now - last >= 2 and action(memory):
                attempts[menu] = (count + 1, now)
                logging.getLogger(__name__).debug("Confirmed GTA IV startup screen: %s", menu)
        time.sleep(.5)
    raise RuntimeError("The base GTA IV startup screens did not complete.")
