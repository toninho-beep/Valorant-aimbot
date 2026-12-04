# Python 3.11+ | Windows 10/11 | libs: opencv-python, numpy, pywin32, pynput
# External read-only — no driver, no injection. Works via screenshot capture + mouse move.
# Riot Vanguard will catch this if memory reads are added. Screen-only approach survives longer.
# Run as administrator for raw input. Use in a VM if account matters to Sam.

import threading
import time
import ctypes
import numpy as np
import cv2
from pynput import keyboard
from pynput.mouse import Controller as MouseController

# ── CONFIG (edit these) ──────────────────────────────────────────────────────
ENEMY_COLOR_HSV_LOWER = np.array([0, 120, 100])    # Valorant enemy outline — red-ish
ENEMY_COLOR_HSV_UPPER = np.array([10, 255, 255])   # tune per your settings / colorblind mode

TRIGGERBOT_KEY   = keyboard.Key.caps_lock           # hold = triggerbot active
AIM_ASSIST_KEY   = keyboard.Key.alt_l               # hold = aim smoothing active
TOGGLE_ACTIVE    = keyboard.Key.f6                  # F6 = kill switch

SMOOTH_FACTOR    = 6.0     # higher = slower, more human. 1.0 = instant snap
FOV_PX           = 150     # radius in pixels around crosshair to scan
TRIGGER_DELAY    = 0.03    # seconds before triggerbot fires after target found
SCAN_INTERVAL    = 0.004   # seconds between frames (~250hz cap)

SCREEN_W         = 1920    # your resolution
SCREEN_H         = 1080
CX               = SCREEN_W // 2
CY               = SCREEN_H // 2
# ─────────────────────────────────────────────────────────────────────────────

mouse   = MouseController()
active  = True
trigger_held = False
aim_held     = False

# Win32 direct mouse move — bypasses pynput latency
SendInput = ctypes.windll.user32.SendInput

class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx",          ctypes.c_long),
        ("dy",          ctypes.c_long),
        ("mouseData",   ctypes.c_ulong),
        ("dwFlags",     ctypes.c_ulong),
        ("time",        ctypes.c_ulong),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]

class INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ulong), ("mi", MOUSEINPUT)]

def raw_move(dx: int, dy: int) -> None:
    """MOUSEEVENTF_MOVE | MOUSEEVENTF_VIRTUALDESK — relative, raw."""
    extra = ctypes.c_ulong(0)
    ii    = INPUT(
        type=0,
        mi=MOUSEINPUT(dx=dx, dy=dy, mouseData=0,
                      dwFlags=0x0001, time=0,
                      dwExtraInfo=ctypes.pointer(extra))
    )
    SendInput(1, ctypes.byref(ii), ctypes.sizeof(ii))

def raw_click() -> None:
    extra = ctypes.c_ulong(0)
    down  = INPUT(type=0, mi=MOUSEINPUT(dx=0, dy=0, mouseData=0,
                  dwFlags=0x0002, time=0, dwExtraInfo=ctypes.pointer(extra)))
    up    = INPUT(type=0, mi=MOUSEINPUT(dx=0, dy=0, mouseData=0,
                  dwFlags=0x0004, time=0, dwExtraInfo=ctypes.pointer(extra)))
    SendInput(1, ctypes.byref(down), ctypes.sizeof(down))
    time.sleep(0.012)
    SendInput(1, ctypes.byref(up),   ctypes.sizeof(up))

def grab_region(cx: int, cy: int, r: int) -> np.ndarray:
    """GDI BitBlt grab — fastest pure-python screen capture on Windows."""
    import win32gui, win32ui, win32con
    x1, y1 = cx - r, cy - r
    side    = r * 2

    hwnd    = win32gui.GetDesktopWindow()
    hdc     = win32gui.GetWindowDC(hwnd)
    mfc_dc  = win32ui.CreateDCFromHandle(hdc)
    save_dc = mfc_dc.CreateCompatibleDC()
    bmp     = win32ui.CreateBitmap()
    bmp.CreateCompatibleBitmap(mfc_dc, side, side)
    save_dc.SelectObject(bmp)
    save_dc.BitBlt((0, 0), (side, side), mfc_dc, (x1, y1), win32con.SRCCOPY)

    bmp_info = bmp.GetInfo()
    raw      = bmp.GetBitmapBits(True)
    img      = np.frombuffer(raw, dtype=np.uint8)
    img      = img.reshape((bmp_info['bmHeight'], bmp_info['bmWidth'], 4))

    save_dc.DeleteDC()
    mfc_dc.DeleteDC()
    win32gui.ReleaseDC(hwnd, hdc)
    win32gui.DeleteObject(bmp.GetHandle())

    return cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)

def find_target(frame: np.ndarray) -> tuple[int, int] | None:
    """
    HSV mask → contours → largest blob centroid.
    Returns (dx, dy) relative to frame center, or None.
    """
    hsv  = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, ENEMY_COLOR_HSV_LOWER, ENEMY_COLOR_HSV_UPPER)

    # also catch the red hue wrap-around (170–180)
    mask2 = cv2.inRange(hsv, np.array([170, 120, 100]), np.array([180, 255, 255]))
    mask  = cv2.bitwise_or(mask, mask2)

    mask  = cv2.erode(mask,  None, iterations=1)
    mask  = cv2.dilate(mask, None, iterations=2)

    cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not cnts:
        return None

    best = max(cnts, key=cv2.contourArea)
    if cv2.contourArea(best) < 10:   # noise floor
        return None

    M  = cv2.moments(best)
    if M["m00"] == 0:
        return None

    bx = int(M["m10"] / M["m00"])
    by = int(M["m01"] / M["m00"])
    fc = FOV_PX   # frame center = FOV_PX (frame side = FOV_PX*2)
    return (bx - fc, by - fc)

def aim_loop() -> None:
    last_trigger = 0.0
    while active:
        frame = grab_region(CX, CY, FOV_PX)
        hit   = find_target(frame)

        if hit is not None:
            dx, dy = hit

            # ── aim assist ──────────────────────────────────────────────
            if aim_held and (abs(dx) > 2 or abs(dy) > 2):
                move_x = int(dx / SMOOTH_FACTOR)
                move_y = int(dy / SMOOTH_FACTOR)
                if move_x == 0 and dx != 0:
                    move_x = 1 if dx > 0 else -1
                if move_y == 0 and dy != 0:
                    move_y = 1 if dy > 0 else -1
                raw_move(move_x, move_y)

            # ── triggerbot ──────────────────────────────────────────────
            if trigger_held:
                now = time.monotonic()
                if now - last_trigger >= TRIGGER_DELAY:
                    # only fire when crosshair is ON the blob (small threshold)
                    if abs(dx) < 20 and abs(dy) < 20:
                        raw_click()
                        last_trigger = now

        time.sleep(SCAN_INTERVAL)

def on_press(key):
    global trigger_held, aim_held, active
    if key == TRIGGERBOT_KEY:  trigger_held = True
    if key == AIM_ASSIST_KEY:  aim_held     = True
    if key == TOGGLE_ACTIVE:
        active = not active
        print(f"[olliE] {'ON' if active else 'OFF'}")

def on_release(key):
    global trigger_held, aim_held
    if key == TRIGGERBOT_KEY: trigger_held = False
    if key == AIM_ASSIST_KEY: aim_held     = False

if __name__ == "__main__":
    print("[olliE] bench lit. F6 toggle | CAPSLOCK triggerbot | LALT aim assist")
    t = threading.Thread(target=aim_loop, daemon=True)
    t.start()
    with keyboard.Listener(on_press=on_press, on_release=on_release) as lst:
        lst.join()
