#!/usr/bin/env python3
"""
Desktop bridge for the Screen Share AI Agent (Chloe).

Run this on YOUR computer, then paste the printed token into the generator
page's "Desktop bridge" box and press Connect. From that page ("power it
from here") Chloe can then:
  - POST /screenshot  take a PNG of your whole desktop -> Chloe sees it
  - POST /click       click at x,y (relative 0-1000 or absolute pixels)
  - POST /move        move the mouse
  - POST /type        type text (keyboard)
  - POST /key         press a key (Enter, Escape, ctrl+c, ...)
  - POST /scroll      scroll the wheel
  - GET  /status      -> {platform, screen:{width,height}}

Security: binds 127.0.0.1 ONLY by default and requires the Bearer token on
every action endpoint. CORS is only granted to perchance.org pages (and
localhost). Never expose this port to the network; keep the token private.

No third-party packages: Windows uses built-in PowerShell/.NET, macOS uses
osascript (+ optional cliclick), Linux uses xdotool if installed.
"""
import argparse
import base64
import hashlib
import html as _html
import hmac
import json
import os
import platform
import re
import secrets
import shutil
import struct
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

VERSION = "1.3.4"
LAST_SIZE = {"w": None, "h": None}  # filled by size queries / screenshots


class BridgeError(Exception):
    pass


def log(*a):
    print("[bridge]", *a, flush=True)


def run(cmd, env_extra=None, timeout=40):
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    except FileNotFoundError:
        raise BridgeError("required tool not found: %s" % cmd[0])
    except subprocess.TimeoutExpired:
        raise BridgeError("command timed out: %s" % cmd[0])
    if p.returncode != 0:
        err = (p.stderr or p.stdout or "").strip()
        raise BridgeError("%s failed: %s" % (cmd[0], err[:400] or ("exit %d" % p.returncode)))
    return (p.stdout or "").strip()


def png_size(path):
    try:
        with open(path, "rb") as f:
            head = f.read(24)
        if len(head) >= 24 and head[:8] == b"\x89PNG\r\n\x1a\n":
            w, h = struct.unpack(">II", head[16:24])
            return int(w), int(h)
    except Exception:
        pass
    return None, None


# ---------------------------------------------------------------- platform ---
IS_WIN = platform.system() == "Windows"
IS_MAC = platform.system() == "Darwin"
IS_LIN = platform.system() == "Linux"


def ps(script, env_extra=None, timeout=40):
    if not IS_WIN:
        raise BridgeError("PowerShell path used on a non-Windows system")
    return run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
               env_extra=env_extra, timeout=timeout)


PS_ADD_MOUSE = (
    "Add-Type -TypeDefinition '"
    "using System; using System.Runtime.InteropServices; "
    "public class BridgeMouse { "
    "[DllImport(\"user32.dll\")] public static extern bool SetCursorPos(int x,int y); "
    "[DllImport(\"user32.dll\")] public static extern void mouse_event(uint flags,uint dx,uint dy,uint data,UIntPtr info); "
    "}'"
)


def win_mouse(x, y, action, direction="down", amount=0):
    try:
        return win_mouse_fast(x, y, action, direction, amount)
    except Exception:
        pass
    script = (
        PS_ADD_MOUSE + "; "
        "$x=[int]$env:BRIDGE_X; $y=[int]$env:BRIDGE_Y; "
        "[BridgeMouse]::SetCursorPos($x,$y) | Out-Null; "
        "if ($env:BRIDGE_ACTION -eq 'click') { "
        "[BridgeMouse]::mouse_event(0x0002,0,0,0,[UIntPtr]::Zero); "
        "Start-Sleep -Milliseconds 60; "
        "[BridgeMouse]::mouse_event(0x0004,0,0,0,[UIntPtr]::Zero) }; "
        "if ($env:BRIDGE_ACTION -eq 'scroll') { "
        "$d=[int]$env:BRIDGE_AMOUNT; if ($env:BRIDGE_DIR -eq 'up') { $d=-$d }; "
        "$u=[BitConverter]::ToUInt32([BitConverter]::GetBytes([int]$d),0); "
        "[BridgeMouse]::mouse_event(0x0800,0,0,$u,[UIntPtr]::Zero) }"
    )
    ps(script, {"BRIDGE_X": str(int(x)), "BRIDGE_Y": str(int(y)),
                "BRIDGE_ACTION": action, "BRIDGE_DIR": direction,
                "BRIDGE_AMOUNT": str(int(amount))})


def win_sendkeys(sendkeys_text):
    ps("$ws=New-Object -ComObject WScript.Shell; $ws.SendKeys($env:BRIDGE_SENDKEYS)",
       {"BRIDGE_SENDKEYS": sendkeys_text})


# --- Native Windows fast paths (ctypes user32) -------------------------------
# PowerShell-spawning per action costs ~0.3-1.5s each (Add-Type compiles C# for
# mouse). These native calls are ~instant; any failure falls back to ps() paths.

import ctypes as _ctypes

_USER32 = None


def _user32():
    global _USER32
    if _USER32 is None:
        _USER32 = _ctypes.windll.user32
    return _USER32


def win_mouse_fast(x, y, action, direction="down", amount=0):
    u = _user32()
    u.SetCursorPos(int(x), int(y))
    if action == "click":
        u.mouse_event(0x0002, 0, 0, 0, 0)
        time.sleep(0.06)
        u.mouse_event(0x0004, 0, 0, 0, 0)
    elif action == "scroll":
        d = int(amount)
        if direction == "up":
            d = -d
        u.mouse_event(0x0800, 0, 0, _ctypes.c_uint(d).value, 0)
    return True


class _KEYBDINPUT(_ctypes.Structure):
    _fields_ = [("wVk", _ctypes.c_ushort), ("wScan", _ctypes.c_ushort),
                ("dwFlags", _ctypes.c_ulong), ("time", _ctypes.c_ulong),
                ("dwExtraInfo", _ctypes.c_void_p)]


class _MOUSEINPUT(_ctypes.Structure):
    _fields_ = [("dx", _ctypes.c_long), ("dy", _ctypes.c_long),
                ("mouseData", _ctypes.c_ulong), ("dwFlags", _ctypes.c_ulong),
                ("time", _ctypes.c_ulong), ("dwExtraInfo", _ctypes.c_void_p)]


class _INPUTUNION(_ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]


class _INPUT(_ctypes.Structure):
    _fields_ = [("type", _ctypes.c_ulong), ("u", _INPUTUNION)]


def _send_inputs(inputs):
    arr = (_INPUT * len(inputs))(*inputs)
    sent = _user32().SendInput(len(inputs), arr, _ctypes.sizeof(_INPUT))
    if sent != len(inputs):
        raise BridgeError("SendInput sent %d of %d" % (sent, len(inputs)))


def win_type_fast(text):
    u = []
    for ch in text:
        code = 13 if ch == "\n" else ord(ch)
        for flags in (0x0004, 0x0004 | 0x0002):
            inp = _INPUT()
            inp.type = 1
            inp.u.ki.wVk = 0
            inp.u.ki.wScan = code
            inp.u.ki.dwFlags = flags
            u.append(inp)
    if u:
        _send_inputs(u)
    return True


_VK_NAMES = {
    "enter": 0x0D, "return": 0x0D, "escape": 0x1B, "esc": 0x1B, "tab": 0x09,
    "backspace": 0x08, "space": 0x20, "delete": 0x2E, "del": 0x2E,
    "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "insert": 0x2D, "capslock": 0x14, "printscreen": 0x2C,
}
_VK_NAMES.update(("f%d" % i, 0x6F + i) for i in range(1, 13))
_VK_MODS = {"ctrl": 0x11, "control": 0x11, "alt": 0x12, "shift": 0x10, "win": 0x5B, "meta": 0x5B}


def win_key_fast(name):
    """Returns True if handled natively, False to fall back to SendKeys."""
    parts = [p.strip().lower() for p in str(name).split("+") if p.strip()]
    if not parts:
        return False
    mods, key = [], None
    for p in parts:
        if p in _VK_MODS:
            mods.append(_VK_MODS[p])
        elif key is None:
            key = p
        else:
            return False
    if key is None:
        return False
    if len(key) == 1 and key.isalnum():
        vk = ord(key.upper())
    elif key in _VK_NAMES:
        vk = _VK_NAMES[key]
    else:
        return False
    seq = []
    for m in mods:
        seq.append((m, 0))
    seq.append((vk, 0))
    seq.append((vk, 0x0002))
    for m in reversed(mods):
        seq.append((m, 0x0002))
    inputs = []
    for v, flags in seq:
        inp = _INPUT()
        inp.type = 1
        inp.u.ki.wVk = v
        inp.u.ki.wScan = 0
        inp.u.ki.dwFlags = flags
        inputs.append(inp)
    _send_inputs(inputs)
    return True




SENDKEYS_ESCAPE = set("+^%~()[]{}")


def to_sendkeys(text):
    out = []
    for ch in text:
        if ch == "\n":
            out.append("{ENTER}")
        elif ch == "\t":
            out.append("{TAB}")
        elif ch in SENDKEYS_ESCAPE:
            out.append("{" + ch + "}")
        else:
            out.append(ch)
    return "".join(out)


KEY_WIN = {
    "enter": "{ENTER}", "return": "{ENTER}", "escape": "{ESC}", "esc": "{ESC}",
    "tab": "{TAB}", "space": " ", "backspace": "{BACKSPACE}", "delete": "{DELETE}",
    "home": "{HOME}", "end": "{END}", "pageup": "{PGUP}", "pagedown": "{PGDN}",
    "arrowup": "{UP}", "arrowdown": "{DOWN}", "arrowleft": "{LEFT}", "arrowright": "{RIGHT}",
    "up": "{UP}", "down": "{DOWN}", "left": "{LEFT}", "right": "{RIGHT}",
}


def key_to_sendkeys(name):
    raw = str(name or "").strip().lower()
    if "+" in raw:
        parts = [p.strip() for p in raw.split("+") if p.strip()]
        if len(parts) >= 2:
            prefix = ""
            for p in parts[:-1]:
                if p in ("ctrl", "control"):
                    prefix += "^"
                elif p == "alt":
                    prefix += "%"
                elif p == "shift":
                    prefix += "+"
                else:
                    raise BridgeError("unsupported modifier: %s" % p)
            last = parts[-1]
            return prefix + KEY_WIN.get(last, last)
    if raw in KEY_WIN:
        return KEY_WIN[raw]
    if len(raw) >= 1 and len(raw) <= 2:
        return to_sendkeys(raw)
    raise BridgeError("unknown key '%s' (try Enter, Escape, Tab, ctrl+c, ArrowDown...)" % name)


KEY_MAC_CODE = {
    "return": 36, "enter": 36, "escape": 53, "esc": 53, "tab": 48, "space": 49,
    "backspace": 51, "delete": 51, "home": 115, "end": 119, "pageup": 116,
    "pagedown": 121, "arrowleft": 123, "arrowright": 124, "arrowdown": 125,
    "arrowup": 126, "left": 123, "right": 124, "down": 125, "up": 126,
}

KEY_LIN = {
    "enter": "Return", "return": "Return", "escape": "Escape", "esc": "Escape",
    "tab": "Tab", "space": "space", "backspace": "BackSpace", "delete": "Delete",
    "home": "Home", "end": "End", "pageup": "Prior", "pagedown": "Next",
    "arrowup": "Up", "arrowdown": "Down", "arrowleft": "Left", "arrowright": "Right",
    "up": "Up", "down": "Down", "left": "Left", "right": "Right",
}


def osascript(script):
    return run(["osascript", "-e", script], timeout=30)


def mac_click(x, y):
    osascript('tell application "System Events" to click at {%d, %d}' % (int(x), int(y)))


def mac_move(x, y):
    cc = shutil.which("cliclick")
    if not cc:
        raise BridgeError("mouse move on macOS needs 'cliclick' (brew install cliclick); click still works via System Events")
    run([cc, "m:%d,%d" % (int(x), int(y))])


def esc_applescript(s):
    return s.replace("\\", "\\\\").replace('"', '\\"')


def mac_type(text):
    lines = str(text).split("\n")
    parts = []
    for i, line in enumerate(lines):
        if i:
            parts.append("key code 36")
        if line:
            parts.append('keystroke "%s"' % esc_applescript(line))
    if not parts:
        return
    osascript('tell application "System Events" to ' + ", ".join(parts))


def mac_key(name):
    raw = str(name or "").strip().lower()
    if "+" in raw:
        parts = [p.strip() for p in raw.split("+") if "+" in name and p.strip()]
        mods = []
        for p in parts[:-1]:
            if p in ("ctrl", "control"):
                mods.append("control down")
            elif p == "alt":
                mods.append("option down")
            elif p == "shift":
                mods.append("shift down")
            elif p == "command" or p == "cmd":
                mods.append("command down")
            else:
                raise BridgeError("unsupported modifier: %s" % p)
        last = parts[-1]
        if last in KEY_MAC_CODE:
            osascript('tell application "System Events" to key code %d using {%s}'
                      % (KEY_MAC_CODE[last], ", ".join(mods)))
            return
        if len(last) == 1:
            osascript('tell application "System Events" to keystroke "%s" using {%s}'
                      % (esc_applescript(last), ", ".join(mods)))
            return
        raise BridgeError("unknown key combo: %s" % name)
    if raw in KEY_MAC_CODE:
        osascript('tell application "System Events" to key code %d' % KEY_MAC_CODE[raw])
        return
    if len(raw) == 1:
        osascript('tell application "System Events" to keystroke "%s"' % esc_applescript(raw))
        return
    raise BridgeError("unknown key '%s'" % name)


def require_xdotool():
    if not shutil.which("xdotool"):
        raise BridgeError("Linux desktop control needs xdotool (sudo apt install xdotool)")


def lin_key(name):
    raw = str(name or "").strip().lower()
    if "+" in raw:
        parts = []
        for p in raw.split("+"):
            p = p.strip()
            if p in ("ctrl", "control"):
                parts.append("ctrl")
            elif p == "alt":
                parts.append("alt")
            elif p == "shift":
                parts.append("shift")
            elif p in KEY_LIN:
                parts.append(KEY_LIN[p])
            else:
                parts.append(p)
        run(["xdotool", "key", "+".join(parts)])
        return
    if raw in KEY_LIN:
        run(["xdotool", "key", KEY_LIN[raw]])
        return
    if len(raw) == 1:
        run(["xdotool", "key", raw])
        return
    raise BridgeError("unknown key '%s'" % name)


# ------------------------------------------------------------------ actions --
def screen_size():
    w, h = LAST_SIZE["w"], LAST_SIZE["h"]
    if w and h:
        return w, h
    try:
        if IS_WIN:
            out = ps("Add-Type -AssemblyName System.Windows.Forms; "
                     "$s=[System.Windows.Forms.Screen]::PrimaryScreen.Bounds; "
                     "Write-Output ($s.Width.ToString() + 'x' + $s.Height.ToString())")
        elif IS_MAC:
            out = osascript('tell application "System Events" to get size of first desktop')
            out = out.replace(",", "x").replace(" ", "")
        elif IS_LIN:
            require_xdotool()
            out = run(["xdotool", "getdisplaygeometry"]).replace(" ", "x")
        else:
            return None, None
        m = re.match(r"(\d+)x(\d+)", out or "")
        if m:
            LAST_SIZE["w"], LAST_SIZE["h"] = int(m.group(1)), int(m.group(2))
            return LAST_SIZE["w"], LAST_SIZE["h"]
    except Exception as e:
        log("screen_size failed:", e)
    return None, None


def to_abs(x, y, relative):
    x = float(x)
    y = float(y)
    if relative:
        w, h = screen_size()
        if not w:
            raise BridgeError("cannot map relative coordinates: screen size unknown")
        return int(x / 1000.0 * w), int(y / 1000.0 * h)
    return int(x), int(y)


def do_screenshot(body=None):
    body = body or {}
    try:
        max_w = int(body.get("maxWidth") or 0)
    except Exception:
        max_w = 0
    max_w = max(0, min(2560, max_w))
    try:
        quality = int(body.get("quality") or 72)
    except Exception:
        quality = 72
    quality = max(40, min(95, quality))
    want_jpeg = bool(body.get("jpeg")) and (IS_WIN or IS_MAC)
    mime = "image/jpeg" if want_jpeg else "image/png"
    suffix = ".jpg" if want_jpeg else ".png"
    fd, path = tempfile.mkstemp(suffix=suffix, prefix="bridge-shot-")
    os.close(fd)
    out = ""
    try:
        if IS_WIN:
            if want_jpeg:
                script = (
                    "Add-Type -AssemblyName System.Windows.Forms; "
                    "Add-Type -AssemblyName System.Drawing; "
                    "$s=[System.Windows.Forms.Screen]::PrimaryScreen.Bounds; "
                    "$src=New-Object System.Drawing.Bitmap($s.Width,$s.Height); "
                    "$g=[System.Drawing.Graphics]::FromImage($src); "
                    "$g.CopyFromScreen($s.Location,[System.Drawing.Point]::Empty,$s.Size); $g.Dispose(); "
                    "$mw=[int]$env:BRIDGE_MAXW; $sc=1.0; if($mw -gt 0 -and $s.Width -gt $mw){ $sc=$mw/$s.Width }; "
                    "$nw=[int]($s.Width*$sc); $nh=[int]($s.Height*$sc); "
                    "$dst=New-Object System.Drawing.Bitmap($nw,$nh); "
                    "$g2=[System.Drawing.Graphics]::FromImage($dst); "
                    "$g2.InterpolationMode=[System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic; "
                    "$g2.DrawImage($src,0,0,$nw,$nh); $g2.Dispose(); $src.Dispose(); "
                    "$dst.Save($env:BRIDGE_PNG,[System.Drawing.Imaging.ImageFormat]::Jpeg); $dst.Dispose(); "
                    "Write-Output ($nw.ToString() + 'x' + $nh.ToString())"
                )
                try:
                    out = ps(script, {"BRIDGE_PNG": path, "BRIDGE_MAXW": str(max_w)}, timeout=60)
                except Exception:
                    mime, want_jpeg = "image/png", False
                    script = (
                        "Add-Type -AssemblyName System.Windows.Forms; "
                        "Add-Type -AssemblyName System.Drawing; "
                        "$s=[System.Windows.Forms.Screen]::PrimaryScreen.Bounds; "
                        "$b=New-Object System.Drawing.Bitmap($s.Width,$s.Height); "
                        "$g=[System.Drawing.Graphics]::FromImage($b); "
                        "$g.CopyFromScreen($s.Location,[System.Drawing.Point]::Empty,$s.Size); "
                        "$b.Save($env:BRIDGE_PNG,[System.Drawing.Imaging.ImageFormat]::Png); "
                        "$g.Dispose(); $b.Dispose(); "
                        "Write-Output ($s.Width.ToString() + 'x' + $s.Height.ToString())"
                    )
                    out = ps(script, {"BRIDGE_PNG": path}, timeout=60)
            else:
                script = (
                    "Add-Type -AssemblyName System.Windows.Forms; "
                    "Add-Type -AssemblyName System.Drawing; "
                    "$s=[System.Windows.Forms.Screen]::PrimaryScreen.Bounds; "
                    "$b=New-Object System.Drawing.Bitmap($s.Width,$s.Height); "
                    "$g=[System.Drawing.Graphics]::FromImage($b); "
                    "$g.CopyFromScreen($s.Location,[System.Drawing.Point]::Empty,$s.Size); "
                    "$b.Save($env:BRIDGE_PNG,[System.Drawing.Imaging.ImageFormat]::Png); "
                    "$g.Dispose(); $b.Dispose(); "
                    "Write-Output ($s.Width.ToString() + 'x' + $s.Height.ToString())"
                )
                out = ps(script, {"BRIDGE_PNG": path}, timeout=60)
        elif IS_MAC:
            run(["screencapture", "-x", path], timeout=60)
            if want_jpeg and max_w:
                try:
                    run(["sips", "-Z", str(max_w), path], timeout=60)
                except Exception:
                    pass
        elif IS_LIN:
            done = False
            for cmd in (["gnome-screenshot", "-f", path],
                        ["scrot", path],
                        ["maim", path],
                        ["import", "-window", "root", path]):
                if shutil.which(cmd[0]):
                    run(cmd, timeout=60)
                    done = True
                    break
            if not done:
                raise BridgeError("no screenshot tool found (install gnome-screenshot, scrot, maim or imagemagick)")
        else:
            raise BridgeError("unsupported platform: %s" % platform.system())
        if not os.path.exists(path) or os.path.getsize(path) == 0:
            raise BridgeError("screenshot produced no file")
        w = h = None
        if want_jpeg:
            m = re.search(r"(\d+)x(\d+)", out or "")
            if m:
                w, h = int(m.group(1)), int(m.group(2))
        else:
            w, h = png_size(path)
        if not (w and h):
            w, h = screen_size()
        if w and h:
            LAST_SIZE["w"], LAST_SIZE["h"] = w, h
        with open(path, "rb") as f:
            data = f.read()
        return {"ok": True, "width": w, "height": h, "platform": platform.system(),
                "mime": mime,
                "image": "data:" + mime + ";base64," + base64.b64encode(data).decode("ascii")}
    finally:
        try:
            os.unlink(path)
        except Exception:
            pass
def warm_desktop():
    try:
        do_screenshot({"jpeg": True, "maxWidth": 1280, "quality": 72})
    except Exception:
        pass


def do_click(x, y, relative):
    ax, ay = to_abs(x, y, relative)
    if IS_WIN:
        win_mouse(ax, ay, "click")
    elif IS_MAC:
        mac_click(ax, ay)
    elif IS_LIN:
        require_xdotool()
        run(["xdotool", "mousemove", str(ax), str(ay), "click", "1"])
    else:
        raise BridgeError("unsupported platform")
    return {"ok": True, "x": ax, "y": ay}


def do_move(x, y, relative):
    ax, ay = to_abs(x, y, relative)
    if IS_WIN:
        win_mouse(ax, ay, "move")
    elif IS_MAC:
        mac_move(ax, ay)
    elif IS_LIN:
        require_xdotool()
        run(["xdotool", "mousemove", str(ax), str(ay)])
    else:
        raise BridgeError("unsupported platform")
    return {"ok": True, "x": ax, "y": ay}


def do_type(text):
    text = "" if text is None else str(text)
    if IS_WIN:
        try:
            win_type_fast(text)
        except Exception:
            win_sendkeys(to_sendkeys(text))
    elif IS_MAC:
        mac_type(text)
    elif IS_LIN:
        require_xdotool()
        run(["xdotool", "type", "--delay", "12", "--", text], timeout=120)
    else:
        raise BridgeError("unsupported platform")
    return {"ok": True, "length": len(text)}


def do_key(name):
    if IS_WIN:
        handled = False
        try:
            handled = win_key_fast(name)
        except Exception:
            handled = False
        if not handled:
            win_sendkeys(key_to_sendkeys(name))
    elif IS_MAC:
        mac_key(name)
    elif IS_LIN:
        require_xdotool()
        lin_key(name)
    else:
        raise BridgeError("unsupported platform")
    return {"ok": True, "key": name}


def do_scroll(direction, amount, x=None, y=None, relative=False):
    direction = str(direction or "down").strip().lower()
    if direction not in ("up", "down"):
        raise BridgeError("scroll direction must be up or down")
    try:
        amount = int(float(amount))
    except Exception:
        amount = 600
    amount = max(1, min(amount, 10000))
    if IS_WIN:
        mx, my = (0, 0)
        if x is not None and y is not None:
            mx, my = to_abs(x, y, relative)
        win_mouse(mx, my, "scroll", direction, amount)
    elif IS_MAC:
        cc = shutil.which("cliclick")
        if not cc:
            raise BridgeError("scroll on macOS needs cliclick (brew install cliclick)")
        units = max(1, amount // 100)
        arg = ("wu:" if direction == "up" else "wd:") + str(units)
        run([cc, arg])
    elif IS_LIN:
        require_xdotool()
        if x is not None and y is not None:
            ax, ay = to_abs(x, y, relative)
            run(["xdotool", "mousemove", str(ax), str(ay)])
        button = "4" if direction == "up" else "5"
        reps = max(1, min(50, amount // 120))
        run(["xdotool", "click", "--repeat", str(reps), button])
    else:
        raise BridgeError("unsupported platform")
    return {"ok": True, "direction": direction, "amount": amount}


def do_status():
    w, h = screen_size()
    return {"ok": True, "service": "desktop-bridge", "version": VERSION,
            "platform": platform.system(),
            "screen": ({"width": w, "height": h} if w and h else None),
            "time": time.strftime("%Y-%m-%dT%H:%M:%S%z")}


def do_open(body):
    body = body or {}
    url = str(body.get("url") or "").strip()
    app = str(body.get("app") or "").strip()
    target = str(body.get("path") or "").strip()
    if app and not url and not target:
        if IS_WIN or IS_LIN:
            subprocess.Popen([app], close_fds=True)
        elif IS_MAC:
            run(["open", "-a", app])
        else:
            raise BridgeError("unsupported platform")
        return {"ok": True, "opened": app}
    target = url or target
    if not target:
        raise BridgeError("open needs url, app or path")
    is_url = "://" in target or target.startswith("mailto:")
    if not is_url and not os.path.exists(target):
        raise BridgeError("file not found: %s" % target)
    try:
        if IS_WIN:
            os.startfile(target)
        elif IS_MAC:
            run(["open", target])
        elif IS_LIN:
            run(["xdg-open", target])
        else:
            raise BridgeError("unsupported platform")
    except FileNotFoundError:
        raise BridgeError("file not found: %s" % target)
    except Exception as e:
        raise BridgeError("could not open %s: %s" % (target, e))
    return {"ok": True, "opened": target}


def do_wait(body):
    body = body or {}
    try:
        ms = int(body.get("ms") or 1000)
    except Exception:
        ms = 1000
    ms = max(0, min(30000, ms))
    if ms:
        time.sleep(ms / 1000.0)
    return {"ok": True, "waited": ms}

def dispatch_call(path, body):
    """Shared action dispatch for the HTTP server and the MQTT relay."""
    body = body or {}
    if path == "/screenshot":
        return do_screenshot(body)
    if path == "/status":
        return do_status()
    if path == "/click":
        return do_click(body.get("x"), body.get("y"), bool(body.get("relative")))
    if path == "/move":
        return do_move(body.get("x"), body.get("y"), bool(body.get("relative")))
    if path == "/type":
        return do_type(body.get("text", ""))
    if path == "/key":
        return do_key(body.get("key", "Enter"))
    if path == "/scroll":
        return do_scroll(body.get("direction", "down"), body.get("amount", 600),
                         body.get("x"), body.get("y"), bool(body.get("relative")))
    if path == "/open":
        return do_open(body)
    if path == "/wait":
        return do_wait(body)
    raise BridgeError("not found: %s" % path)


# ------------------------------------------------------------- MQTT relay ---
# Outbound-only relay (the pc_bridge.py pattern): this process connects OUT
# via TLS to a public broker and the browser connects OUT via WSS to the
# same broker, so Chrome's https->loopback block never applies. Topics:
# screenagent/v1/<CODE>/up (page->pc) and /down (pc->page), JSON messages:
#   page->pc  {"t":"hello","token":...}
#             {"t":"call","id":...,"path":"/click","body":{...},"token":...}
#   pc->page  {"t":"ready",...} | {"t":"result","id":...,"ok":bool,"data"/"error"}
#             {"t":"shot","id":...,"seq":N,"d":b64chunk} (screenshot pieces,
#             followed by a result whose data.chunks = piece count)
# WARNING: the default brokers are PUBLIC — they see plaintext payloads
# (screenshots, typed text). Treat CODE+token like passwords, use a fresh
# code per run, and prefer your own authenticated broker for anything real.
BROKERS = {
    "emqx": ("broker.emqx.io", 8883),
    "mosquitto": ("test.mosquitto.org", 8883),
    "hive": ("broker.hivemq.com", 8883),
}


def _mqtt_len(n):
    out = bytearray()
    while True:
        b = n % 128
        n //= 128
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _mqtt_str(s):
    b = s.encode("utf-8")
    return struct.pack(">H", len(b)) + b


class RelayMqtt:
    """Minimal MQTT 3.1.1 client, QoS 0, anonymous, TLS. Enough for pub/sub."""

    def __init__(self, host, port, client_id, on_message):
        self.on_message = on_message
        raw = socket.create_connection((host, port), timeout=15)
        ctx = ssl.create_default_context()
        self.s = ctx.wrap_socket(raw, server_hostname=host)
        self.s.settimeout(None)  # blocking reads; close() unblocks the reader
        self.lock = threading.Lock()
        self._pid = 1
        self._stop = threading.Event()
        payload = _mqtt_str(client_id)
        vh = _mqtt_str("MQTT") + b"\x04\x02\x00\x3c"
        pkt = b"\x10" + _mqtt_len(len(vh) + len(payload)) + vh + payload
        self._send_raw(pkt)
        typ, body = self._recv_packet()
        if typ != 0x20 or len(body) < 2 or body[1] != 0:
            raise BridgeError("MQTT connect refused (type=%s body=%s)" % (typ, body.hex()))
        threading.Thread(target=self._reader, daemon=True).start()
        threading.Thread(target=self._pinger, daemon=True).start()

    def _send_raw(self, data):
        with self.lock:
            self.s.sendall(data)

    def _recv_exact(self, n):
        buf = bytearray()
        while len(buf) < n:
            chunk = self.s.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("mqtt connection closed")
            buf += chunk
        return bytes(buf)

    def _recv_packet(self):
        hdr = self._recv_exact(1)[0]
        mult = 1
        length = 0
        while True:
            b = self._recv_exact(1)[0]
            length += (b & 0x7F) * mult
            mult *= 128
            if not b & 0x80:
                break
        body = self._recv_exact(length) if length else b""
        return hdr & 0xF0, body

    def subscribe(self, topic):
        self._pid += 1
        payload = struct.pack(">H", self._pid) + _mqtt_str(topic) + b"\x00"
        self._send_raw(b"\x82" + _mqtt_len(len(payload)) + payload)

    def publish(self, topic, data):
        if isinstance(data, str):
            data = data.encode("utf-8")
        payload = _mqtt_str(topic) + data
        self._send_raw(b"\x30" + _mqtt_len(len(payload)) + payload)

    def _reader(self):
        try:
            while not self._stop.is_set():
                typ, body = self._recv_packet()
                if typ == 0x30:
                    tlen = struct.unpack(">H", body[:2])[0]
                    topic = body[2:2 + tlen].decode("utf-8", "replace")
                    try:
                        self.on_message(topic, body[2 + tlen:])
                    except Exception:
                        # One bad message must never kill the reader thread.
                        log("relay handler error:\n" + traceback.format_exc())
        except Exception as e:
            if not self._stop.is_set():
                log("mqtt reader stopped: %s" % e)

    def _pinger(self):
        while not self._stop.wait(25):
            try:
                self._send_raw(b"\xc0\x00")
            except Exception:
                break

    def close(self):
        self._stop.set()
        try:
            self._send_raw(b"\xe0\x00")
        except Exception:
            pass
        try:
            self.s.close()
        except Exception:
            pass


def run_mqtt_relay(args):
    global RELAY_DISPLAY
    alphabet = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
    code = "".join(c for c in str(args.code or "").upper() if c.isalnum())
    if not code:
        code = "".join(secrets.choice(alphabet) for _ in range(12))
    if len(code) < 8:
        raise BridgeError("relay code too short (need at least 8 characters)")
    display = "%s-%s-%s" % (code[0:4], code[4:8], code[8:12]) if len(code) == 12 else code
    RELAY_DISPLAY = display
    host, port = BROKERS[args.broker]
    base = "screenagent/v1/%s" % code
    up_topic, down_topic = base + "/up", base + "/down"
    holder = {}

    def send(obj):
        holder["mq"].publish(down_topic, json.dumps(obj))

    def handle(_topic, payload):
        try:
            msg = json.loads(payload.decode("utf-8"))
        except Exception:
            return
        t = msg.get("t")
        if t == "hello":
            if msg.get("token") != TOKEN:
                log("relay <- hello (BAD token)")
                send({"t": "err", "msg": "bad token"})
                return
            log("relay <- hello (token ok) -> ready")
            try:
                st = do_status()
                scr, plat = st.get("screen"), st.get("platform")
            except Exception:
                scr, plat = None, platform.system()
            send({"t": "ready", "service": "desktop-bridge", "version": VERSION,
                  "platform": plat, "screen": scr})
            return
        if t != "call":
            return
        cid, path, body = msg.get("id"), msg.get("path", "/status"), msg.get("body") or {}
        log("relay <- call %s (token %s)" % (path, "ok" if msg.get("token") == TOKEN else "BAD"))

        def work():
            if msg.get("token") != TOKEN:
                send({"t": "result", "id": cid, "ok": False, "error": "bad token"})
                return
            try:
                result = dispatch_call(path, body)
            except BridgeError as e:
                send({"t": "result", "id": cid, "ok": False, "error": str(e)})
                return
            except Exception as e:
                log("relay call %s unexpected error %r" % (path, e))
                send({"t": "result", "id": cid, "ok": False, "error": "unexpected: %s" % e})
                return
            if isinstance(result, dict) and result.get("image"):
                b64 = result["image"].split(",", 1)[-1]
                chunks = [b64[i:i + 60000] for i in range(0, len(b64), 60000)] or [""]
                meta = {k: v for k, v in result.items() if k != "image"}
                _img0 = result.get("image") or ""
                meta["mime"] = _img0.split(";", 1)[0].replace("data:", "") if _img0.startswith("data:") else "image/png"
                meta["chunks"] = len(chunks)
                for seq, ch in enumerate(chunks):
                    send({"t": "shot", "id": cid, "seq": seq, "d": ch})
                send({"t": "result", "id": cid, "ok": True, "data": meta})
            else:
                send({"t": "result", "id": cid, "ok": True, "data": result})
            log("relay call %s ok" % path)

        threading.Thread(target=work, daemon=True).start()

    mq = RelayMqtt(host, port, "screenagent-pc-" + secrets.token_hex(4), handle)
    holder["mq"] = mq
    mq.subscribe(up_topic)
    print("=" * 64, flush=True)
    print(" MQTT relay on (broker %s:%d; session code from --code)." % (host, port), flush=True)
    print(" Codes are managed in the page (Create code / Join code, step 3).", flush=True)
    print(" PUBLIC relay — broker sees plaintext; stop this bridge when finished.", flush=True)
    print("=" * 64, flush=True)
    try:
        while not mq._stop.is_set():
            mq._stop.wait(1)
    except KeyboardInterrupt:
        pass
    finally:
        mq.close()


# ------------------------------------------------------- Cloud Host Agent ---
# Local side of the Cloud Host Agent: the generator's server plugin (cloud
# side) generates an initialization key; this process authenticates with
# the SAME key (never printed here). Topics are derived from the key hash:
#   sca/v1/<CODE>/task   local -> page (llm-prompt, exec-result)
#   sca/v1/<CODE>/reply  page -> local (llm-chunk, llm-result, exec, exec-shot)
# Every message is HMAC-SHA256 signed over t|id|ts|nonce|data with a
# timestamp (+-600s) and nonce replay cache. Signing authenticates the
# sender; it does NOT encrypt — the default broker is public and sees
# plaintext prompts/replies, so keep the key private, use short-lived
# prompts, and stop this when finished.
CLOUD_KEY = ""
RELAY_DISPLAY = ""
CLOUD_CODE = ""
CLOUD_MQ = None
CLOUD_TASK_TOPIC = ""
CLOUD_REPLY_TOPIC = ""
CLOUD_PENDING = {}
CLOUD_PENDING_LOCK = threading.Lock()
CLOUD_SEEN = {}
FRAME_STORE = {}
UI_QUEUE = []
RESULT_INBOX = []
ASK_JOBS = {}


def cloud_derive_code(key):
    return hashlib.sha256(("screenagent-cloud-v1:" + key).encode("utf-8")).hexdigest()[:32]


def derive_token(code_norm):
    # Token derived from the page-created session CODE (identical
    # derivation in the generator page). The PC bridge therefore never
    # generates or prints its own CODE/TOKEN: Create/Join in the page
    # is the only place session codes come from.
    raw = hashlib.sha256(("screenagent-session-token-v1:" + code_norm).encode("utf-8")).digest()
    return base64.urlsafe_b64encode(raw).decode("ascii")[:32]


def derive_cloud_key(code_norm):
    # Cloud pairing key derived from the session CODE alone (identical
    # derivation in the generator page). Host derives it on Create/Join,
    # this client derives it from the pasted code: one code pairs both
    # the chat channel and the desktop relay. No cloud-key.txt needed.
    return hashlib.sha256(("screenagent-session-cloud-v1:" + code_norm).encode("utf-8")).hexdigest()


def norm_code(s):
    return "".join(c for c in str(s or "").upper() if c.isalnum())


PAIRED_CODE = ""
CLOUD_DERIVED = False
PAIR_BROKER = "emqx"
PAIR_LOCK = threading.Lock()
_RELAY_PAIRED_FOR = [""]


def _relay_quiet(fake_args):
    try:
        run_mqtt_relay(fake_args)
    except Exception as e:
        log("paired desktop relay failed: %s" % e)


def pair_with_code(code_norm, broker=None):
    """Pair this running bridge with a host-created session CODE: derive
    token + cloud key, then start the cloud listener (and desktop relay)
    for that code if not already running. Called from the /send page."""
    global TOKEN, CLOUD_KEY, CLOUD_CODE, CLOUD_TASK_TOPIC, CLOUD_REPLY_TOPIC, CLOUD_MQ, CLOUD_DERIVED, PAIRED_CODE
    if len(code_norm) < 8:
        raise BridgeError("code too short — paste the full code from Chloe's page (XXXX-XXXX-XXXX)")
    if len(code_norm) > 32:
        raise BridgeError("code too long — paste exactly the code from Chloe's page")
    with PAIR_LOCK:
        if PAIRED_CODE == code_norm and CLOUD_MQ:
            return {"ok": True, "already": True}
        _prev_code = PAIRED_CODE
        PAIRED_CODE = code_norm
        CLOUD_DERIVED = True
        TOKEN = derive_token(code_norm)
        CLOUD_KEY = derive_cloud_key(code_norm)
        CLOUD_CODE = cloud_derive_code(CLOUD_KEY)
        base = "sca/v1/%s" % CLOUD_CODE
        CLOUD_TASK_TOPIC, CLOUD_REPLY_TOPIC = base + "/task", base + "/reply"
        try:
            _save_pair(code_norm, broker or PAIR_BROKER)
        except Exception:
            pass
        if CLOUD_MQ and _prev_code and _prev_code != code_norm:
            try:
                CLOUD_MQ.close()
            except Exception:
                pass
            CLOUD_MQ = None
        if not CLOUD_MQ:
            host, port = BROKERS[broker or PAIR_BROKER]
            mq = RelayMqtt(host, port, "screenagent-cloud-pc-" + secrets.token_hex(4), cloud_handle)
            CLOUD_MQ = mq
            mq.subscribe(CLOUD_REPLY_TOPIC)
            log("cloud paired with session code — listening for Chloe's replies")
        if _RELAY_PAIRED_FOR[0] != code_norm:
            _RELAY_PAIRED_FOR[0] = code_norm
            fake = type("A", (), {"code": code_norm, "broker": broker or PAIR_BROKER})()
            threading.Thread(target=lambda: _relay_quiet(fake), daemon=True).start()
        try:
            threading.Thread(target=warm_desktop, daemon=True).start()
        except Exception:
            pass
        return {"ok": True, "already": False}


CREATED_CODE = ""


def create_new_code():
    """Create a fresh session code on this client (same format/alphabet
    as the host page), pair this bridge with it immediately, and remember
    it so the /send page can show it for pasting into the host's Join box."""
    global CREATED_CODE
    alphabet = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
    code_norm = "".join(secrets.choice(alphabet) for _ in range(12))
    disp = "%s-%s-%s" % (code_norm[0:4], code_norm[4:8], code_norm[8:12])
    pair_with_code(code_norm)
    CREATED_CODE = disp
    return disp


def print_setup_code():
    # Deliberately silent in bridge.py: session codes are created and
    # joined in the generator page only (Create code / Join code).
    pass


def cloud_make(t, data, extra=None, msg_id=None):
    ts = int(time.time())
    nonce = secrets.token_hex(16)
    msg_id = msg_id or ("c" + secrets.token_hex(8))
    sig = hmac.new(CLOUD_KEY.encode("utf-8"), ("%s|%s|%s|%s|%s" % (t, msg_id, ts, nonce, data)).encode("utf-8"), hashlib.sha256).hexdigest()
    msg = {"t": t, "id": msg_id, "ts": ts, "nonce": nonce, "data": data, "sig": sig}
    if extra:
        msg.update(extra)
    return msg


def cloud_verify(msg):
    try:
        if not CLOUD_KEY or not isinstance(msg, dict):
            return False
        if not msg.get("t") or not msg.get("id") or not msg.get("sig") or not msg.get("nonce"):
            return False
        now = int(time.time())
        if abs(now - int(msg.get("ts") or 0)) > 600:
            return False
        exp = hmac.new(CLOUD_KEY.encode("utf-8"), ("%s|%s|%s|%s|%s" % (msg.get("t"), msg.get("id"), msg.get("ts"), msg.get("nonce"), msg.get("data") or "")).encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(exp, str(msg.get("sig"))):
            return False
        nonce = str(msg.get("nonce"))
        if nonce in CLOUD_SEEN:
            return False
        CLOUD_SEEN[nonce] = now
        for old in [n for n, t in CLOUD_SEEN.items() if now - t > 600]:
            CLOUD_SEEN.pop(old, None)
        return True
    except Exception:
        return False


def cloud_publish(topic, msg):
    if not CLOUD_MQ:
        raise BridgeError("cloud agent is not connected (start bridge.py with --cloud)")
    CLOUD_MQ.publish(topic, json.dumps(msg))


def cloud_ask(instruction, start_with="", stop_sequences=None, mode="ticket", timeout=300, frame_id=""):
    """Ask the Perchance backend (via the page/cloud side) and wait."""
    if not CLOUD_MQ:
        raise BridgeError("cloud agent is not connected (start bridge.py with --cloud)")
    msg_id = "c" + secrets.token_hex(8)
    entry = {"event": threading.Event(), "result": None, "chunks": []}
    with CLOUD_PENDING_LOCK:
        CLOUD_PENDING[msg_id] = entry
    try:
        msg = cloud_make("llm-prompt", instruction, {
            "instruction": instruction, "startWith": start_with or "",
            "stopSequences": stop_sequences or [], "mode": mode or "ticket", "frameId": frame_id or "",
        }, msg_id)
        cloud_publish(CLOUD_TASK_TOPIC, msg)
        log("cloud -> prompt %s (%s, %d chars)" % (msg_id, mode or "ticket", len(instruction)))
        if not entry["event"].wait(timeout):
            raise BridgeError("cloud reply timed out after %ds (is the generator page open with the Cloud Host Agent connected?)" % timeout)
        res = entry["result"] or {}
        text = res.get("text")
        if (text is None or text == "") and entry["chunks"]:
            text = "".join(entry["chunks"])
        return {"ok": bool(res.get("ok")), "text": text if text is not None else "",
                "stopReason": res.get("stopReason"), "error": res.get("error")}
    finally:
        with CLOUD_PENDING_LOCK:
            CLOUD_PENDING.pop(msg_id, None)


def publish_frame(fid):
    """Publish a client-captured screen frame (chunked b64) to the host
    page, followed by frame-done; the following llm-prompt references it."""
    entry = FRAME_STORE.pop(fid, None)
    if not entry:
        raise BridgeError("frame not found or already sent")
    chunks = entry.get("chunks") or {}
    for seq in sorted(chunks):
        cloud_publish(CLOUD_TASK_TOPIC, cloud_make("frame-chunk", chunks[seq], {"fid": fid, "seq": seq}))
    cloud_publish(CLOUD_TASK_TOPIC, cloud_make("frame-done", "", {"fid": fid, "count": len(chunks)}))
    return len(chunks)


def drain_ui():
    global UI_QUEUE
    out = UI_QUEUE
    UI_QUEUE = []
    return out


def drain_results():
    global RESULT_INBOX
    out = RESULT_INBOX
    RESULT_INBOX = []
    return out


def cloud_handle(topic, payload):
    try:
        msg = json.loads(payload.decode("utf-8"))
    except Exception:
        return
    if not cloud_verify(msg):
        log("cloud <- rejected unsigned/stale/replayed message on %s" % topic)
        return
    t = msg.get("t")
    mid = msg.get("id")
    if topic == CLOUD_REPLY_TOPIC and t == "llm-chunk":
        with CLOUD_PENDING_LOCK:
            entry = CLOUD_PENDING.get(mid)
        if entry is not None:
            entry["chunks"].append(str(msg.get("text") if msg.get("text") is not None else msg.get("data") or ""))
        return
    if topic == CLOUD_REPLY_TOPIC and t == "llm-result":
        with CLOUD_PENDING_LOCK:
            entry = CLOUD_PENDING.get(mid)
        log("cloud <- result %s ok=%s" % (mid, msg.get("ok")))
        if entry is not None:
            entry["result"] = msg
            entry["event"].set()
        else:
            _txt = msg.get("text") if msg.get("text") is not None else (msg.get("data") or "")
            if not any(_r.get("id") == mid for _r in RESULT_INBOX):
                RESULT_INBOX.append({"id": mid, "ok": bool(msg.get("ok")),
                                     "text": str(_txt or ""), "error": str(msg.get("error") or ""),
                                     "ts": int(time.time())})
                del RESULT_INBOX[:-20]
        try:
            cloud_publish(CLOUD_TASK_TOPIC, cloud_make("llm-ack", str(mid or "")))
        except Exception:
            pass
        return
    if topic == CLOUD_REPLY_TOPIC and t == "exec":
        path = str(msg.get("path") or "")
        body = {}
        try:
            body = json.loads(msg.get("bodyJson") or "{}")
        except Exception:
            body = {}

        def work():
            try:
                result = dispatch_call(path, body)
                log("cloud <- exec %s ok" % path)
                if isinstance(result, dict) and result.get("image"):
                    b64 = result["image"].split(",", 1)[-1]
                    chunks = [b64[i:i + 60000] for i in range(0, len(b64), 60000)] or [""]
                    for seq, ch in enumerate(chunks):
                        cloud_publish(CLOUD_TASK_TOPIC, cloud_make("exec-shot", ch, {"seq": seq}, mid))
                    meta = {k: v for k, v in result.items() if k != "image"}
                    _img0 = result.get("image") or ""
                    meta["mime"] = _img0.split(";", 1)[0].replace("data:", "") if _img0.startswith("data:") else "image/png"
                    meta["chunks"] = len(chunks)
                    data_text = json.dumps(meta)
                    cloud_publish(CLOUD_TASK_TOPIC, cloud_make("exec-result", data_text, {"ok": True, "result": {"data": meta}}, mid))
                else:
                    data_text = json.dumps(result)
                    cloud_publish(CLOUD_TASK_TOPIC, cloud_make("exec-result", data_text, {"ok": True, "result": {"data": result}}, mid))
            except Exception as e:
                log("cloud <- exec %s error %s" % (path, e))
                cloud_publish(CLOUD_TASK_TOPIC, cloud_make("exec-result", str(e), {"ok": False, "error": str(e)}, mid))

        threading.Thread(target=work, daemon=True).start()
        return
    if topic == CLOUD_REPLY_TOPIC and t == "ui":
        ui = msg.get("ui") or {}
        try:
            UI_QUEUE.append(ui)
        except Exception:
            pass
        if len(UI_QUEUE) > 5:
            del UI_QUEUE[:-5]
        log("cloud <- ui push for client page: %s" % (ui.get("type") or "?"))
        return
    log("cloud <- ignored %s on %s" % (t, topic))


def load_cloud_key(args):
    key = (args.cloud_key or "").strip()
    source = "--cloud-key"
    if not key:
        key = (os.environ.get("SCREENAGENT_CLOUD_KEY") or "").strip()
        source = "SCREENAGENT_CLOUD_KEY env"
    if not key:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cloud-key.txt")
        try:
            with open(path, "r", encoding="utf-8") as f:
                parts = f.read().strip().split()
            key = parts[0] if parts else ""
            source = "cloud-key.txt"
        except Exception:
            key = ""
    if len(key) < 20:
        raise BridgeError("no usable cloud init key: get the initialization key from the generator's "
                          "Cloud Host Agent panel (editor, Get init key), then supply it via --cloud-key, "
                          "the SCREENAGENT_CLOUD_KEY environment variable, or a cloud-key.txt file beside bridge.py")
    return key, source


def run_cloud_relay(args):
    global CLOUD_KEY, CLOUD_CODE, CLOUD_MQ, CLOUD_TASK_TOPIC, CLOUD_REPLY_TOPIC
    if CLOUD_KEY:
        source = "session code (derived)" if CLOUD_DERIVED else "preset key"
    else:
        CLOUD_KEY, source = load_cloud_key(args)
    CLOUD_CODE = cloud_derive_code(CLOUD_KEY)
    host, port = BROKERS[args.broker]
    base = "sca/v1/%s" % CLOUD_CODE
    CLOUD_TASK_TOPIC, CLOUD_REPLY_TOPIC = base + "/task", base + "/reply"
    mq = RelayMqtt(host, port, "screenagent-cloud-pc-" + secrets.token_hex(4), cloud_handle)
    CLOUD_MQ = mq
    mq.subscribe(CLOUD_REPLY_TOPIC)
    print("=" * 64, flush=True)
    print(" CLOUD HOST AGENT (local side) ON: broker %s:%d" % (host, port), flush=True)
    print(" Init key loaded from %s (never printed)." % (source,), flush=True)
    print(" In the page, Create code (host) — this client pairs with that one code; type at http://127.0.0.1:8765/send or POST /cloud/ask here.", flush=True)
    print(" PUBLIC broker sees plaintext prompts/replies (signed, not encrypted).", flush=True)
    print_setup_code()
    print("=" * 64, flush=True)
    try:
        cur = mq
        while True:
            if cur is None:
                time.sleep(1)
                cur = globals().get("CLOUD_MQ")
                continue
            cur._stop.wait(1)
            if globals().get("CLOUD_MQ") is not cur:
                cur = globals().get("CLOUD_MQ")
                continue
            if cur._stop.is_set():
                break
    except KeyboardInterrupt:
        pass
    finally:
        CLOUD_MQ = None
        mq.close()


# --------------------------------------------------------------------- http --
TOKEN = ""

# --- saved pairing (auto sign-in across restarts) ---
def _state_path():
    _env = os.environ.get("SCREENAGENT_STATE", "").strip()
    if _env:
        return _env
    if getattr(sys, "frozen", False):
        _base = os.path.dirname(sys.executable)
    else:
        _base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(_base, "screen-share-state.json")


def _save_pair(code_norm, broker=""):
    try:
        _p = _state_path()
        _tmp = _p + ".tmp"
        with open(_tmp, "w", encoding="utf-8") as _f:
            json.dump({"code": code_norm, "broker": broker or "", "savedAt": int(time.time())}, _f)
        os.replace(_tmp, _p)
    except Exception:
        pass


def _load_pair():
    try:
        with open(_state_path(), "r", encoding="utf-8-sig") as _f:
            _d = json.load(_f)
        _c = "".join(_ch for _ch in str(_d.get("code") or "").upper() if _ch.isalnum())
        if len(_c) >= 8:
            return {"code": _c, "broker": str(_d.get("broker") or "")}
    except Exception:
        pass
    return None


def _clear_pair():
    try:
        os.unlink(_state_path())
    except Exception:
        pass

GENERATOR_NAME = ""

# Console page (served at /console): embeds the generator in an iframe and
# relays bridge calls from it via postMessage. This is the workaround for
# Chrome Local Network Access rules that block https pages (perchance.org)
# from fetching http://127.0.0.1 directly: THIS page is served by the bridge
# itself (loopback origin), so its fetches to the bridge are same-origin
# private->private and always allowed; the embedded Chloe asks this page to
# make the calls (postMessage), with her token never leaving this origin.
CONSOLE_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Desktop Bridge Console</title>
<style>body{margin:0;font-family:system-ui,sans-serif;background:#0b0f14;color:#e6eaf0;display:flex;flex-direction:column;height:100vh}
.bar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;padding:10px;background:#101720;border-bottom:1px solid #24503f}
.bar input{background:#1c2431;color:#e6eaf0;border:1px solid #2b3648;border-radius:8px;padding:8px 10px;font-size:13px}
.bar button{background:#1c2431;color:#e6eaf0;border:1px solid #2b3648;border-radius:8px;padding:8px 12px;cursor:pointer}
.bar button:hover{background:#243044} h1{font-size:15px;margin:0 6px 0 0}
#log{font-size:12px;color:#9fb4c8;padding:6px 10px;max-height:120px;overflow:auto}
#frame{flex:1;width:100%;border:0;background:#fff} #shot{max-width:240px;border:1px solid #2b3648;border-radius:8px}</style></head>
<body>
<div class="bar"><h1>Desktop Bridge Console</h1>
<input id="tok" type="password" placeholder="Bridge token" size="26">
<input id="gen" type="text" placeholder="Generator name (perchance.org/NAME)" size="30">
<button id="loadBtn" type="button">Load Chloe</button>
<button id="shotBtn" type="button">Test: desktop screenshot</button>
<button id="aiBtn" type="button">Test AI backend</button>
<img id="shot" hidden alt="Desktop screenshot test">
</div>
<div id="log"></div>
<iframe id="frame" title="Chloe (embedded generator)"></iframe>
<script>
var tok=document.getElementById('tok'), gen=document.getElementById('gen'), logEl=document.getElementById('log'), frame=document.getElementById('frame');
function log(m){ var d=document.createElement('div'); d.textContent=new Date().toLocaleTimeString()+'  '+m; logEl.prepend(d); }
try{ tok.value=localStorage.getItem('bridgeToken')||''; }catch(e){}
gen.value=new URLSearchParams(location.search).get('gen')||localStorage.getItem('bridgeGen')||'__GEN__';
tok.addEventListener('change',function(){ try{ localStorage.setItem('bridgeToken',tok.value); }catch(e){} });
function embed(){ var n=gen.value.trim(); if(!n){ log('Enter the generator name first (the NAME in perchance.org/NAME).'); return; } try{ localStorage.setItem('bridgeGen',n); localStorage.setItem('bridgeToken',tok.value); }catch(e){} frame.src='https://null.perchance.org/'+encodeURIComponent(n); log('Loading Chloe ('+n+') in the frame below...'); }
document.getElementById('loadBtn').addEventListener('click',embed);
document.getElementById('aiBtn').addEventListener('click',function(){ try{ frame.contentWindow.postMessage({type:'screenAgent:ai-test'},'*'); log('Asking embedded Chloe to test the AI backend...'); }catch(e){ log('No Chloe frame yet - click Load Chloe first.'); } });
window.addEventListener('message',function(ev){
  var o=String(ev.origin||'');
  if(o.indexOf('.perchance.org')<0&&o!=='https://perchance.org') return;
  var d=ev.data||{};
  if(d.type==='screenAgent:bridge-hello'){ try{ ev.source.postMessage({type:'screenAgent:bridge-hello-ack'},o); }catch(e){} log('Chloe is embedded - bridge relay ready. Ask her to screenshot/click your desktop. Testing AI backend...'); try{ ev.source.postMessage({type:'screenAgent:ai-test'},o); }catch(e){} return; }
  if(d.type==='screenAgent:ai-result'){ log(d.ok?('AI backend OK -> '+d.text):('AI backend FAILED -> '+d.error)); return; }
  if(d.type!=='screenAgent:bridge-request') return;
  var id=d.id, path=String(d.path||'/status').replace(/^\//,'');
  function reply(ok,data,error){ try{ ev.source.postMessage({type:'screenAgent:bridge-result',id:id,ok:ok,data:data||null,error:error||null},o); }catch(e){} }
  fetch('/'+path,{method:d.body?'POST':'GET',headers:{'Content-Type':'application/json','Authorization':'Bearer '+tok.value.trim()},body:d.body?JSON.stringify(d.body):undefined})
    .then(function(r){ return r.json().catch(function(){return null;}).then(function(data){ log(path+' -> HTTP '+r.status); reply(r.ok&&!!data&&data.ok!==false,data,(data&&(data.error||data.detail))||('HTTP '+r.status)); }); })
    .catch(function(e){ log(path+' -> FAILED '+e.message); reply(false,null,String(e.message||e)); });
});
document.getElementById('shotBtn').addEventListener('click',function(){
  fetch('/screenshot',{method:'POST',headers:{'Content-Type':'application/json','Authorization':'Bearer '+tok.value.trim()},body:'{}'})
    .then(function(r){ return r.json(); })
    .then(function(data){ if(data&&data.image){ var im=document.getElementById('shot'); im.src=data.image; im.hidden=false; log('Screenshot OK: '+data.width+'x'+data.height); } else log('Screenshot failed: '+((data&&data.error)||'no image')); })
    .catch(function(e){ log('Screenshot failed: '+e.message); });
});
if(gen.value) embed();
</script>
</body></html>
"""

# Type-and-send page (served at /send): the simplest client surface — open it
# on this PC, type anything, press Send. The bridge itself posts the text to
# the cloud side (signed with the init key), Chloe's page shows it big under
# "From your PC — client messages" and answers, and the reply comes back to
# this page. No token/code typing here: the bridge process already holds them.
SEND_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Chloe — your PC client</title>
<style>body{margin:0;font-family:system-ui,sans-serif;background:#0b0f14;color:#e6eaf0;padding:20px}
.box{max-width:760px;margin:0 auto}h1{font-size:22px;margin:0 0 6px}
p{color:#9fb4c8;line-height:1.55}.warn{background:#2a1618;border:1px solid #7f1d1d;border-radius:10px;padding:10px 12px;color:#fecaca}
textarea{width:100%;box-sizing:border-box;background:#101720;color:#e6eaf0;border:1px solid #2b3648;border-radius:12px;padding:14px;font-size:16px;line-height:1.5}
button{background:#0f766e;color:#fff;border:0;border-radius:12px;padding:13px 26px;font-size:16px;font-weight:700;cursor:pointer;margin-top:12px}
button:hover{background:#12897f}.pairbox{background:#101720;border:1px solid #24503f;border-radius:12px;padding:12px 14px;margin:14px 0}.pairbox input{width:100%;box-sizing:border-box;background:#0b0f14;color:#e6eaf0;border:1px solid #2b3648;border-radius:10px;padding:12px 14px;font-size:17px;letter-spacing:.08em;margin-top:8px}.pairbox label{color:#c3cede}.ok{background:#0d1f1a;border:1px solid #24503f;border-radius:10px;padding:10px 12px;color:#a7f3d0}.created{background:#101720;border:1.5px solid #0f766e;border-radius:12px;padding:14px;text-align:center;font-size:15px;margin:14px 0;line-height:1.6}.created b{font-size:26px;letter-spacing:.1em;font-family:ui-monospace,monospace;color:#5eead4}#chatlog{display:flex;flex-direction:column;gap:8px;margin:14px 0;max-height:46vh;overflow:auto}
.msg{max-width:92%;border-radius:12px;padding:10px 12px;font-size:15px;line-height:1.5;white-space:pre-wrap;overflow-wrap:anywhere}
.msg.user{align-self:flex-end;background:#0f766e;color:#fff}
.msg.agent{align-self:flex-start;background:#1a222f;border:1px solid #28334a}
.msg.sys{align-self:center;background:#101720;color:#7d8ca3;font-size:12.5px}
.msg .who{font-size:10.5px;font-weight:800;letter-spacing:.06em;text-transform:uppercase;opacity:.75;margin-bottom:3px}
.toolbar{display:flex;gap:8px;flex-wrap:wrap;margin:10px 0;align-items:center}
.tbtn{background:#1c2431;color:#e6eaf0;border:1px solid #2b3648;border-radius:10px;padding:9px 14px;font-size:14px;font-weight:600;cursor:pointer}
.tbtn.on{background:#0f766e;border-color:#0f766e;color:#fff}
#vid{width:100%;max-height:300px;background:#000;border-radius:12px;border:1px solid #28334a}
#sdui .card{background:#101720;border:1.5px solid #0f766e;border-radius:12px;padding:12px 14px;margin:12px 0}
#sdui button{margin:6px 6px 0 0}
#sdui input{width:100%;box-sizing:border-box;background:#0b0f14;color:#e6eaf0;border:1px solid #2b3648;border-radius:9px;padding:10px 12px;font-size:15px;margin-top:6px}
#sdui p{margin:4px 0}
small{color:#7d8ca3;display:block;margin-top:12px;line-height:1.5}</style></head>
<body><div class="box">
<h1>Chloe — your PC client</h1>
<p>Connected to Chloe's page, this PC gets the full powers: chat, voice talk, screen sharing, agentic desktop tasks, and UI prompts Chloe sends to this page. First create or paste your code (step 1), then type and press Send.</p>
__CLOUD_NOTE__
__PAIR_NOTE__
__CREATED_NOTE__
<form method="post" action="/create-code" class="pairbox">
<label><b>1) No code yet? Create one here</b> — this PC pairs instantly, then paste the new code into Chloe's page (Join code there) so that page listens:</label>
<button type="submit">Create new code</button>
</form>
<form method="post" action="/pair" class="pairbox">
<label for="code"><b>Or: have a code / license from Chloe's page?</b> Paste it here, then press Connect:</label>
<input name="code" id="code" type="text" placeholder="XXXX-XXXX-XXXX" autocomplete="off" required>
<button type="submit">Connect with this code</button>
</form>
<p><b>2) Then type anything below and press Send:</b></p>
<div id="sdui"></div>
<div class="toolbar">
<button class="tbtn" id="shareBtn" type="button">Share screen</button>
<button class="tbtn" id="talkBtn" type="button">Talk</button>
<label class="tbtn" style="display:inline-flex;gap:6px;align-items:center"><input type="checkbox" id="speakChk" checked> Speak replies</label>
<label class="tbtn" style="display:inline-flex;gap:6px;align-items:center"><input type="checkbox" id="attachChk" checked> Attach shared screen to each message</label>
</div>
<video id="vid" autoplay muted playsinline hidden></video>
<div id="chatlog"></div>
<form method="post" action="/send" id="chatForm">
<textarea name="text" id="msgBox" rows="4" placeholder="Write anything here... e.g. hello Chloe, what can you do? Explain recursion simply. Write a haiku about rain." autofocus required></textarea>
<button type="submit" id="sendBtn">Send to Chloe</button><span id="statusLine" style="color:#7d8ca3;font-size:13px;margin-left:10px"></span>
</form>
<small>Privacy note: what you type here travels from this PC over a public MQTT broker (signed with your init key, but not encrypted) to the Chloe page, then to Perchance's AI text service. Do not type passwords, banking details or private messages. Keep the bridge window open while you use this page. Your license is saved in <b>screen-share-state.json</b> beside bridge.py so restarts keep you signed in - delete it to sign out on this PC.</small>
<script>
var logEl=document.getElementById('chatlog'),form=document.getElementById('chatForm'),box=document.getElementById('msgBox'),statusEl=document.getElementById('statusLine'),vid=document.getElementById('vid'),shareBtn=document.getElementById('shareBtn'),talkBtn=document.getElementById('talkBtn'),speakChk=document.getElementById('speakChk'),attachChk=document.getElementById('attachChk');
var BRIDGE_TOKEN='__BRIDGE_TOKEN__';var stream=null,rec=null,talkOn=false,history=[];
try{history=JSON.parse(localStorage.getItem('clientChatLog')||'[]');}catch(e){} if(!Array.isArray(history))history=[];
function addMsg(who,text,cls,save){var d=document.createElement('div');d.className='msg '+(cls||'agent');var h=document.createElement('div');h.className='who';h.textContent=who;var b=document.createElement('div');b.textContent=text;d.appendChild(h);d.appendChild(b);logEl.appendChild(d);logEl.scrollTop=logEl.scrollHeight;if(save!==false){history.push({who:who,text:text,cls:cls||'agent'});if(history.length>60)history=history.slice(-60);try{localStorage.setItem('clientChatLog',JSON.stringify(history));}catch(e){}}return b;}
history.forEach(function(m){addMsg(m.who,m.text,m.cls,false);});
function stripTokens(t){var acts=[];var clean=String(t||'').replace(/\[\[action:([^\]:]+)(?::([^\]]*))?\]\]/g,function(m,n,a){acts.push({name:n.trim(),arg:(a||'').trim()});return '';}).trim();return{clean:clean,acts:acts};}
function cleanReply(t){return String(t||'').replace(/[*`#_>]/g,'').trim();}
var voiceSpeaking=false;function speak(t){try{var u=new SpeechSynthesisUtterance(t);window.speechSynthesis.cancel();voiceSpeaking=true;if(window.__voicePause)window.__voicePause();var _done=function(){voiceSpeaking=false;if(window.__voiceResume)window.__voiceResume();};u.onend=_done;u.onerror=_done;window.speechSynthesis.speak(u);}catch(e){voiceSpeaking=false;}}
async function captureFrame(){if(!stream||!vid.videoWidth)return null;var scale=Math.min(1,960/vid.videoWidth),c=document.createElement('canvas');c.width=Math.round(vid.videoWidth*scale);c.height=Math.round(vid.videoHeight*scale);c.getContext('2d').drawImage(vid,0,0,c.width,c.height);var b64=c.toDataURL('image/jpeg',0.75).split(',')[1];var fid='f'+Date.now().toString(36)+Math.floor(Math.random()*1e6).toString(36);var j=0;for(var i=0;i<b64.length;i+=30000,j++){await fetch('/frame',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({fid:fid,seq:j,data:b64.slice(i,i+30000),done:false})});}await fetch('/frame',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({fid:fid,seq:j,data:'',done:true})});return fid;}
async function sendChat(text){addMsg('You',text,'user');statusEl.textContent='Chloe is thinking…';var frameId='';if(stream&&attachChk.checked){try{frameId=(await captureFrame())||'';}catch(e){}}var body={instruction:text,mode:'agent',timeout:600};if(frameId)body.frameId=frameId;var jobId=null;for(var att=0;att<40&&!jobId;att++){try{var jr=await(await fetch('/ask-async',{method:'POST',headers:{'Content-Type':'application/json','Authorization':'Bearer '+BRIDGE_TOKEN},body:JSON.stringify(body)})).json();if(jr&&jr.id)jobId=jr.id;}catch(e){}if(!jobId){statusEl.textContent='Server not reachable — retrying…';await new Promise(function(r){setTimeout(r,3000);});}}if(!jobId){statusEl.textContent='';addMsg('Chloe','Could not send after retries — is the client server (EXE) running? Your message was NOT sent; press Send to try again.','agent');return;}statusEl.textContent='Chloe is thinking…';while(true){var st=null;try{st=await(await fetch('/ask-status?id='+encodeURIComponent(jobId),{headers:{'Authorization':'Bearer '+BRIDGE_TOKEN}})).json();}catch(e){statusEl.textContent='Connection lost — still waiting for Chloe…';await new Promise(function(r){setTimeout(r,3000);});continue;}if(st&&st.done){statusEl.textContent='';if(st.ok){var p=stripTokens(st.text||'(empty reply)');addMsg('Chloe',p.clean||'(empty reply)','agent');if(p.acts.length)addMsg('Chloe is doing',p.acts.map(function(a){return a.name+(a.arg?': '+a.arg:'');}).join('\n'),'sys');if(speakChk.checked)speak(cleanReply(p.clean));}else{addMsg('Chloe','Could not send: '+(st.error||'no reply — is the controller page open and is this license active?'),'agent');}break;}await new Promise(function(r){setTimeout(r,1500);});}}
form.addEventListener('submit',function(ev){ev.preventDefault();var t=box.value.trim();if(!t)return;box.value='';sendChat(t);});
shareBtn.addEventListener('click',async function(){if(stream){stream.getTracks().forEach(function(t){t.stop();});stream=null;vid.hidden=true;shareBtn.textContent='Share screen';shareBtn.classList.remove('on');return;}try{stream=await navigator.mediaDevices.getDisplayMedia({video:true,audio:false});vid.srcObject=stream;vid.hidden=false;shareBtn.textContent='Stop sharing';shareBtn.classList.add('on');addMsg('System','Screen sharing on — a fresh frame attaches to each message.','sys',false);stream.getVideoTracks()[0].addEventListener('ended',function(){stream=null;vid.hidden=true;shareBtn.textContent='Share screen';shareBtn.classList.remove('on');});}catch(e){addMsg('System','Screen share failed: '+e.message,'sys',false);}});
box.addEventListener('keydown',function(ev){if(ev.key==='Enter'&&!ev.shiftKey){ev.preventDefault();form.requestSubmit?form.requestSubmit():form.dispatchEvent(new Event('submit'));}});
talkBtn.addEventListener('click',function(){var SR=window.SpeechRecognition||window.webkitSpeechRecognition;if(!SR){addMsg('System','Voice talk needs Chrome or Edge speech recognition - type instead.','sys',false);return;}if(voiceOn){voiceStop();return;}voiceOn=true;talkBtn.dataset.talkLabel=talkBtn.textContent;talkBtn.textContent='Listening... tap to stop';talkBtn.classList.add('on');voiceStart();});
var voiceOn=false,voiceRec=null,voiceTimer=null,voicePending='',voiceInterim='';
function voiceShow(){var s=(voicePending+' '+voiceInterim).trim();if(s)box.value=s;}
function voiceSendSoon(){if(voiceTimer)clearTimeout(voiceTimer);voiceTimer=setTimeout(function(){var t=voicePending.trim();voicePending='';voiceInterim='';if(t){box.value='';sendChat(t);}},1100);}
function voiceStart(){if(!voiceOn||voiceSpeaking)return;var SR=window.SpeechRecognition||window.webkitSpeechRecognition;if(!SR)return;try{if(!voiceRec){voiceRec=new SR();voiceRec.lang='en-US';voiceRec.continuous=true;voiceRec.interimResults=true;voiceRec.onresult=function(ev){var interim='',fin='';for(var i=ev.resultIndex;i<ev.results.length;i++){var r=ev.results[i];if(r.isFinal)fin+=r[0].transcript;else interim+=r[0].transcript;}if(fin){voicePending=(voicePending+' '+fin).trim();voiceSendSoon();}voiceInterim=interim;voiceShow();};voiceRec.onend=function(){if(voiceOn&&!voiceSpeaking)setTimeout(voiceStart,350);};voiceRec.onerror=function(ev){if(ev&&(ev.error==='not-allowed'||ev.error==='audio-capture')){voiceStop();addMsg('System','Microphone stopped: '+(ev.error||'error'),'sys',false);}};}voiceRec.start();}catch(e){}}
function voiceStop(){voiceOn=false;if(voiceTimer){clearTimeout(voiceTimer);voiceTimer=null;}var t=voicePending.trim();voicePending='';voiceInterim='';try{if(voiceRec)voiceRec.stop();}catch(e){}talkBtn.textContent=talkBtn.dataset.talkLabel||'Talk';talkBtn.classList.remove('on');if(t){box.value='';sendChat(t);}}
window.__voicePause=function(){try{if(voiceRec)voiceRec.stop();}catch(e){}};
window.__voiceResume=function(){if(voiceOn)setTimeout(voiceStart,250);};
function renderUI(ui){var hostEl=document.getElementById('sdui');hostEl.innerHTML='';if(!ui||!ui.type)return;var card=document.createElement('div');card.className='card';var ttl=document.createElement('div');ttl.style.cssText='font-weight:700;margin-bottom:6px';ttl.textContent=ui.title||'Chloe asks';card.appendChild(ttl);function submit(value){fetch('/ui-result',{method:'POST',headers:{'Content-Type':'application/json','Authorization':'Bearer '+BRIDGE_TOKEN},body:JSON.stringify({id:ui.id||'',title:ui.title||'Client UI',value:String(value),ask:true})}).then(function(){addMsg('You (UI answer)',String(value),'user');hostEl.innerHTML='';}).catch(function(){});}if(ui.type==='text'){var p=document.createElement('p');p.textContent=ui.text||'';card.appendChild(p);}else if(ui.type==='choices'||ui.type==='confirm'){(ui.options||[]).forEach(function(opt){var b=document.createElement('button');b.type='button';b.textContent=opt;b.onclick=function(){submit(opt);};card.appendChild(b);});}else if(ui.type==='form'){var inputs=[];(ui.fields||[]).forEach(function(f){var lab=document.createElement('label');lab.textContent=(f&&f.label)||String(f||'');var inp=document.createElement('input');inp.type='text';inp.placeholder=(f&&f.placeholder)||'';lab.appendChild(inp);card.appendChild(lab);inputs.push({label:(f&&f.label)||String(f||''),inp:inp});});var sb=document.createElement('button');sb.type='button';sb.textContent='Submit';sb.onclick=function(){submit(inputs.map(function(x){return x.label+': '+x.inp.value;}).join('\n'));};card.appendChild(sb);}else{var p2=document.createElement('p');p2.textContent=ui.text||ui.title||'';card.appendChild(p2);}hostEl.appendChild(card);}
async function poll(){try{var st=await(await fetch('/client-state')).json();if(st&&st.ui)st.ui.forEach(renderUI);if(st&&st.results)st.results.forEach(function(r){if(r&&r.text){var p=stripTokens(r.text);addMsg('Chloe',p.clean||r.text,'agent');if(speakChk.checked)speak(cleanReply(p.clean||r.text));}});if(statusEl&&!statusEl.textContent)statusEl.textContent=st.paired?'Paired with Chloe page':'Not paired yet';}catch(e){}}
setInterval(poll,2500);poll();
</script>
</div></body></html>
"""


def _esc(s):
    return _html.escape(str(s or ""), quote=True)


def send_result_page(sent, reply, error):
    if error:
        mid = "<h2 style='color:#fca5a5'>Could not send</h2><p>" + _esc(error) + "</p>"
    else:
        mid = "<h2 style='color:#5eead4'>Chloe replied</h2><div class='reply'>" + _esc(reply) + "</div>"
    return ("<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>Sent to Chloe</title><style>body{margin:0;font-family:system-ui,sans-serif;background:#0b0f14;color:#e6eaf0;padding:20px}"
            ".box{max-width:760px;margin:0 auto}h1{font-size:20px}"
            ".sent{white-space:pre-wrap;background:#101720;border:1px solid #28334a;border-radius:10px;padding:12px 14px;margin:12px 0}"
            ".reply{white-space:pre-wrap;background:#0d1f1a;border:1px solid #24503f;border-radius:10px;padding:12px 14px;font-size:16px;line-height:1.55}"
            "a.btn{display:inline-block;margin-top:14px;background:#0f766e;color:#fff;text-decoration:none;font-weight:700;border-radius:10px;padding:10px 18px}</style></head><body><div class='box'>"
            "<h1>You sent to Chloe</h1><div class='sent'>" + _esc(sent) + "</div>" + mid +
            "<p><a class='btn' href='/send'>Write another message</a></p></div></body></html>")


def origin_allowed(origin):
    if not origin:
        return True  # local tools / curl without an Origin header
    if origin in ("https://perchance.org", "http://perchance.org", "null"):
        return True
    if origin.endswith(".perchance.org"):
        return True
    return origin.startswith("http://127.0.0.1") or origin.startswith("http://localhost")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        log("%s - %s" % (self.address_string(), fmt % args))

    def _cors(self):
        origin = self.headers.get("Origin", "")
        if origin_allowed(origin) and origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, X-Bridge-Token")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            # Chrome Private Network Access: an https public page (perchance.org)
            # may only talk to loopback/private servers if the preflight (and
            # responses) explicitly allow it — without this the fetch simply
            # fails with "Failed to fetch" even though the bridge is up.
            self.send_header("Access-Control-Allow-Private-Network", "true")
            self.send_header("Vary", "Origin")

    def _send(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, code, html_text):
        body = html_text.encode("utf-8")
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_raw(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return b""
        return self.rfile.read(n)

    def _authed(self):
        hdr = self.headers.get("Authorization", "")
        tok = ""
        if hdr.lower().startswith("bearer "):
            tok = hdr[7:].strip()
        if not tok:
            tok = self.headers.get("X-Bridge-Token", "").strip()
        return bool(tok) and hmac.compare_digest(tok, TOKEN)

    def _read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        raw = self.rfile.read(n)
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def _origin_blocked(self):
        origin = self.headers.get("Origin", "")
        return bool(origin) and not origin_allowed(origin)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/console":
            body = CONSOLE_HTML.replace("__GEN__", GENERATOR_NAME or "").encode("utf-8")
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/send":
            if self._origin_blocked():
                return self._send(403, {"ok": False, "error": "origin not allowed"})
            note = "" if (CLOUD_KEY and CLOUD_MQ) else "<p class='warn'>Not paired yet. Paste the code from Chloe's page in the box below and press Connect (or restart this client with <b>--code YOUR-CODE</b>). Sending will fail until paired.</p>"
            pair_note = "<p class='ok'>Connected to Chloe's page — type below and press Send.</p>" if (CLOUD_KEY and CLOUD_MQ) else ""
            created_note = ("<div class='created'>Your code / license:<br><b>" + _esc(CREATED_CODE) + "</b><br>Paste this into Chloe's page (Quick Start step 3 → Join code) so that page listens for this PC. This PC is already paired and ready to chat below.</div>") if CREATED_CODE else ""
            body = SEND_HTML.replace("__CLOUD_NOTE__", note).replace("__PAIR_NOTE__", pair_note).replace("__CREATED_NOTE__", created_note).replace("__BRIDGE_TOKEN__", _esc(TOKEN or "")).encode("utf-8")
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/client-state":
            if self._origin_blocked():
                return self._send(403, {"ok": False, "error": "origin not allowed"})
            return self._send(200, {"ok": True, "paired": bool(CLOUD_KEY and CLOUD_MQ), "derived": bool(CLOUD_DERIVED), "createdCode": CREATED_CODE or None, "version": VERSION, "ui": drain_ui(), "results": drain_results()})
        if path == "/ask-status":
            if self._origin_blocked():
                return self._send(403, {"ok": False, "error": "origin not allowed"})
            if not self._authed():
                return self._send(401, {"ok": False, "error": "missing or bad bridge token"})
            _qs = parse_qs(urlparse(self.path).query)
            _jid = (_qs.get("id") or [""])[0]
            _job = ASK_JOBS.get(_jid)
            if not _job:
                return self._send(404, {"ok": False, "error": "unknown job"})
            return self._send(200, dict(_job))
        if path == "/status":
            if self._origin_blocked():
                return self._send(403, {"ok": False, "error": "origin not allowed"})
            if not self._authed():
                return self._send(401, {"ok": False, "error": "missing or bad bridge token"})
            try:
                return self._send(200, do_status())
            except BridgeError as e:
                return self._send(500, {"ok": False, "error": str(e)})
        if path == "/cloud/status":
            if self._origin_blocked():
                return self._send(403, {"ok": False, "error": "origin not allowed"})
            if not self._authed():
                return self._send(401, {"ok": False, "error": "missing or bad bridge token"})
            if not CLOUD_KEY or not CLOUD_MQ:
                return self._send(503, {"ok": False, "cloud": False, "error": "cloud agent not enabled — restart bridge.py with --cloud (and the init key) and keep the generator page connected"})
            return self._send(200, {"ok": True, "cloud": True, "version": VERSION, "code": CLOUD_CODE,
                                    "topics": {"task": CLOUD_TASK_TOPIC, "reply": CLOUD_REPLY_TOPIC},
                                    "pending": len(CLOUD_PENDING)})
        if path in ("/", "/health"):
            return self._send(200, {"ok": True, "service": "desktop-bridge", "version": VERSION, "cloud": bool(CLOUD_KEY and CLOUD_MQ),
                                    "note": "Token required for all action endpoints. POST /screenshot /click /move /type /key /scroll /cloud/ask (alias /ai: {prompt|task}) ➜ Perchance backend AI via the page, GET /status /cloud/status, GET /send type-and-send page"})
        return self._send(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        path = urlparse(self.path).path
        if self._origin_blocked():
            return self._send(403, {"ok": False, "error": "origin not allowed (bridge only serves perchance.org and localhost pages)"})
        if path == "/send":
            raw = self._read_raw()
            ctype = (self.headers.get("Content-Type") or "").lower()
            instruction = ""
            if "application/json" in ctype:
                try:
                    _b = json.loads(raw.decode("utf-8") or "{}")
                    instruction = _b.get("instruction") or _b.get("prompt") or _b.get("task") or _b.get("text") or _b.get("message") or ""
                except Exception:
                    instruction = ""
            else:
                try:
                    _qs = parse_qs(raw.decode("utf-8", "replace"))
                except Exception:
                    _qs = {}
                for _k in ("text", "message", "instruction", "prompt"):
                    if _qs.get(_k):
                        instruction = _qs[_k][0]
                        break
            if not isinstance(instruction, str) or not instruction.strip():
                return self._send_html(400, send_result_page("", "", "Type something first, then press Send."))
            if len(instruction) > 24000:
                return self._send_html(400, send_result_page(instruction[:500], "", "Too long (max 24000 characters)."))
            try:
                res = cloud_ask(instruction, "", [], "direct" if CLOUD_DERIVED else "ticket", 300)
                log("POST /send -> ok=%s" % res.get("ok"))
                if res.get("ok"):
                    return self._send_html(200, send_result_page(instruction, res.get("text") or "", ""))
                return self._send_html(502, send_result_page(instruction, "", res.get("error") or "the reply came back empty"))
            except BridgeError as e:
                log("POST /send -> error %s" % e)
                return self._send_html(503, send_result_page(instruction, "", str(e)))
            except Exception as e:
                log("POST /send -> unexpected error %r" % (e,))
                return self._send_html(500, send_result_page(instruction, "", "unexpected: %s" % e))
        if path == "/create-code":
            try:
                disp = create_new_code()
                log("POST /create-code -> created and paired")
                return self._send_html(200, send_result_page("Your new code / license: " + disp, "This PC is paired and ready. Now paste this same code into Chloe's page (Quick Start step 3 -> Join code) so that page becomes the listening host. Then come back here, type anything below and press Send.", ""))
            except BridgeError as e:
                log("POST /create-code -> error %s" % e)
                return self._send_html(503, send_result_page("Could not create a code.", "", str(e)))
            except Exception as e:
                log("POST /create-code -> unexpected error %r" % (e,))
                return self._send_html(500, send_result_page("Could not create a code.", "", "unexpected: %s" % e))
        if path == "/pair":
            raw = self._read_raw()
            ctype = (self.headers.get("Content-Type") or "").lower()
            code_raw = ""
            if "application/json" in ctype:
                try:
                    _b = json.loads(raw.decode("utf-8") or "{}")
                    code_raw = _b.get("code") or ""
                except Exception:
                    code_raw = ""
            else:
                try:
                    _qs = parse_qs(raw.decode("utf-8", "replace"))
                    code_raw = (_qs.get("code") or [""])[0]
                except Exception:
                    code_raw = ""
            try:
                _r = pair_with_code(norm_code(code_raw))
                log("POST /pair -> ok (already=%s)" % _r.get("already"))
                return self._send_html(200, send_result_page("Connected with the code from Chloe's page.", "Connected — this PC is now paired with Chloe's page. Now type anything below and press Send.", ""))
            except BridgeError as e:
                log("POST /pair -> error %s" % e)
                return self._send_html(400, send_result_page("That code did not work.", "", str(e)))
            except Exception as e:
                log("POST /pair -> unexpected error %r" % (e,))
                return self._send_html(500, send_result_page("That code did not work.", "", "unexpected: %s" % e))
        if path == "/frame":
            try:
                _b = json.loads(self._read_raw().decode("utf-8") or "{}")
            except Exception as e:
                return self._send(400, {"ok": False, "error": "bad JSON: %s" % e})
            fid = str(_b.get("fid") or "")[:80]
            if not fid:
                return self._send(400, {"ok": False, "error": "missing fid"})
            entry = FRAME_STORE.setdefault(fid, {"chunks": {}})
            try:
                seq = int(_b.get("seq") or 0)
            except Exception:
                seq = 0
            data = _b.get("data") or ""
            if not isinstance(data, str) or len(data) > 60000:
                return self._send(400, {"ok": False, "error": "bad chunk"})
            if len(entry["chunks"]) < 40:
                entry["chunks"][seq] = data
            if _b.get("done"):
                entry["done"] = True
            return self._send(200, {"ok": True, "fid": fid, "chunks": len(entry["chunks"])})
        if path == "/ui-result":
            try:
                _b = json.loads(self._read_raw().decode("utf-8") or "{}")
            except Exception as e:
                return self._send(400, {"ok": False, "error": "bad JSON: %s" % e})
            if not CLOUD_MQ:
                return self._send(503, {"ok": False, "error": "not paired yet — paste/create a code first"})
            _val = str(_b.get("value") or "")[:4000]
            _title = str(_b.get("title") or "Client UI")[:120]
            _id = str(_b.get("id") or "")[:80] or ("ui" + secrets.token_hex(6))
            cloud_publish(CLOUD_TASK_TOPIC, cloud_make("ui-result", _val, {"value": _val, "title": _title, "ask": bool(_b.get("ask", True))}, _id))
            log("POST /ui-result -> published (%s)" % _title)
            return self._send(200, {"ok": True})
        if not self._authed():
            return self._send(401, {"ok": False, "error": "missing or bad bridge token"})
        try:
            body = self._read_json()
        except Exception as e:
            return self._send(400, {"ok": False, "error": "bad JSON: %s" % e})
        if path == "/ask-async":
            instruction = body.get("instruction") or body.get("prompt") or body.get("task")
            if not isinstance(instruction, str) or not instruction.strip():
                return self._send(400, {"ok": False, "error": "missing instruction"})
            if len(instruction) > 24000:
                return self._send(400, {"ok": False, "error": "instruction too long (max 24000 chars)"})
            mode = body.get("mode") if body.get("mode") in ("ticket", "direct", "agent") else "ticket"
            try:
                timeout = int(body.get("timeout") or 300)
            except Exception:
                timeout = 300
            timeout = max(5, min(600, timeout))
            frame_id = body.get("frameId") or ""
            if not isinstance(frame_id, str):
                frame_id = ""
            job_id = "job" + secrets.token_hex(6)
            ASK_JOBS[job_id] = {"done": False, "ok": False, "text": "", "error": ""}
            def _run():
                try:
                    if frame_id:
                        publish_frame(frame_id[:80])
                    res = cloud_ask(instruction, "", [], mode, timeout, frame_id)
                    ASK_JOBS[job_id] = {"done": True, "ok": bool(res.get("ok")), "text": res.get("text") or "", "error": res.get("error") or ""}
                except Exception as e:
                    ASK_JOBS[job_id] = {"done": True, "ok": False, "text": "", "error": str(e)}
                log("ask-async %s done" % job_id)
            threading.Thread(target=_run, daemon=True).start()
            return self._send(200, {"ok": True, "id": job_id})
        if path in ("/cloud/ask", "/ai"):
            instruction = body.get("instruction") or body.get("prompt") or body.get("task")
            if not isinstance(instruction, str) or not instruction.strip():
                return self._send(400, {"ok": False, "error": "missing instruction"})
            if len(instruction) > 24000:
                return self._send(400, {"ok": False, "error": "instruction too long (max 24000 chars)"})
            start_with = body.get("startWith") or ""
            if not isinstance(start_with, str) or len(start_with) > 500:
                return self._send(400, {"ok": False, "error": "bad startWith"})
            stops = body.get("stopSequences") or []
            if not isinstance(stops, list) or len(stops) > 20 or any(not isinstance(s, str) or len(s) > 100 for s in stops):
                return self._send(400, {"ok": False, "error": "bad stopSequences"})
            mode = body.get("mode") if body.get("mode") in ("ticket", "direct", "agent") else "ticket"
            try:
                timeout = int(body.get("timeout") or 300)
            except Exception:
                timeout = 300
            timeout = max(5, min(600, timeout))
            frame_id = body.get("frameId") or ""
            if not isinstance(frame_id, str):
                frame_id = ""
            try:
                if frame_id:
                    publish_frame(frame_id[:80])
                res = cloud_ask(instruction, start_with, stops, mode, timeout, frame_id)
                log("POST /cloud/ask -> ok=%s" % res.get("ok"))
                return self._send(200 if res.get("ok") else 502, res)
            except BridgeError as e:
                log("POST /cloud/ask -> error %s" % e)
                return self._send(503, {"ok": False, "error": str(e)})
            except Exception as e:
                log("POST /cloud/ask -> unexpected error %r" % (e,))
                return self._send(500, {"ok": False, "error": "unexpected: %s" % e})
        if path not in ("/screenshot", "/click", "/move", "/type", "/key", "/scroll", "/status"):
            return self._send(404, {"ok": False, "error": "not found"})
        try:
            result = dispatch_call(path, body)
            log("POST %s -> ok %s" % (path, str({k: v for k, v in result.items() if k != "image"})[:160]))
            return self._send(200, result)
        except BridgeError as e:
            log("POST %s -> error %s" % (path, e))
            return self._send(500, {"ok": False, "error": str(e)})
        except Exception as e:
            log("POST %s -> unexpected error %r" % (path, e))
            return self._send(500, {"ok": False, "error": "unexpected: %s" % e})


def main():
    global TOKEN, GENERATOR_NAME, PAIR_BROKER, PAIRED_CODE, CLOUD_DERIVED, CLOUD_KEY
    ap = argparse.ArgumentParser(description="Desktop bridge for the Screen Share AI Agent")
    ap.add_argument("--host", default="127.0.0.1", help="bind address (default 127.0.0.1, localhost only)")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--token", default=None, help="bridge token (default: derived from --code, else random; never printed)")
    ap.add_argument("--generator", default="82ilmqb0gk", help="generator name embedded by the /console page (perchance.org/NAME)")
    ap.add_argument("--mqtt", action="store_true", help="also serve actions over a public MQTT relay (page connects via WSS with the session code)")
    ap.add_argument("--broker", default="emqx", choices=sorted(BROKERS), help="MQTT relay broker (default emqx; page currently speaks to emqx)")
    ap.add_argument("--code", default=None, help="fixed relay CODE (default: random per run)")
    ap.add_argument("--cloud", action="store_true", help="enable the Cloud Host Agent local side: signed prompt/reply + exec streaming with the generator page (init key from --cloud-key, SCREENAGENT_CLOUD_KEY env, or cloud-key.txt beside bridge.py)")
    ap.add_argument("--cloud-key", default=None, help="Cloud Host initialization key (prefer the env var or cloud-key.txt file; CLI args can leak via shell history/process lists)")
    args = ap.parse_args()
    _code_norm = norm_code(args.code)
    if not _code_norm:
        _saved = _load_pair()
        if _saved:
            _code_norm = _saved["code"]
            args.code = _code_norm
            print(" Restored saved license from screen-share-state.json (auto sign-in).", flush=True)
    TOKEN = args.token or (derive_token(_code_norm) if _code_norm else secrets.token_urlsafe(24))
    GENERATOR_NAME = args.generator or ""
    PAIR_BROKER = args.broker or "emqx"
    _explicit_key = ""
    _explicit_src = ""
    try:
        _explicit_key, _explicit_src = load_cloud_key(args)
    except BridgeError:
        _explicit_key = ""
    if _code_norm and not _explicit_key:
        # One-code pairing: --code alone pairs chat + relay (key derived).
        PAIRED_CODE = _code_norm
        CLOUD_DERIVED = True
        CLOUD_KEY = derive_cloud_key(_code_norm)
        print(" Paired with session code: cloud key derived from it (value never printed).", flush=True)
    elif _explicit_key:
        CLOUD_KEY = _explicit_key
        print(" Cloud init key loaded from %s (value never printed)." % _explicit_src, flush=True)
    cloud_enabled = bool(args.cloud or CLOUD_DERIVED or _explicit_key)
    relay_enabled = bool(args.mqtt or _code_norm)
    if args.cloud and not cloud_enabled:
        ap.error("no usable cloud init key and no --code to derive one from: use --code <CODE from Chloe's page>, or --cloud-key / SCREENAGENT_CLOUD_KEY / cloud-key.txt")

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print("=" * 64, flush=True)
    print(" Desktop bridge v%s running on %s (%s)" % (VERSION, platform.system(), platform.machine()), flush=True)
    print(" UI: open http://%s:%d/send — create a code / license there or paste the host's code, then type and Send." % (args.host, args.port), flush=True)
    print(" URL:   http://%s:%d" % (args.host, args.port), flush=True)
    print(" If Connect fails in Chrome, open http://%s:%d/console instead -" % (args.host, args.port), flush=True)
    print(" it embeds Chloe and relays bridge calls (Local Network Access fix).", flush=True)
    print(" Type-and-send page: http://%s:%d/send — type anything, press Send, Chloe answers there." % (args.host, args.port), flush=True)
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print(" WARNING: bound to a non-localhost address — anyone who can reach", flush=True)
        print(" this port AND knows the token can control this desktop. Don't.", flush=True)
    if IS_MAC:
        print(" macOS note: System Events automation needs Accessibility permission", flush=True)
        print(" for your terminal/Python (System Settings > Privacy & Security).", flush=True)
    if IS_LIN and not shutil.which("xdotool"):
        print(" Linux note: install xdotool for mouse/keyboard control.", flush=True)
    print(" Press Ctrl+C to stop.", flush=True)
    print("=" * 64, flush=True)
    def _mqtt_thread():
        try:
            run_mqtt_relay(args)
        except Exception as e:
            print("MQTT relay failed: %s" % e, flush=True)

    if relay_enabled and cloud_enabled:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        threading.Thread(target=_mqtt_thread, daemon=True).start()
        try:
            run_cloud_relay(args)
        except BridgeError as e:
            print("Cloud relay failed: %s" % e, flush=True)
            print("(Desktop MQTT relay + HTTP bridge still running on %d; press Ctrl+C to stop.)" % args.port, flush=True)
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                pass
            server.shutdown()
        except KeyboardInterrupt:
            print("\nBridge stopped.", flush=True)
            server.shutdown()
        return
    if cloud_enabled:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            run_cloud_relay(args)
        except BridgeError as e:
            print("Cloud relay failed: %s" % e, flush=True)
            print("(HTTP bridge still running on %d; press Ctrl+C to stop.)" % args.port, flush=True)
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                pass
            server.shutdown()
        except KeyboardInterrupt:
            print("\nBridge stopped.", flush=True)
            server.shutdown()
        return
    if relay_enabled:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            run_mqtt_relay(args)
        except BridgeError as e:
            print("MQTT relay failed: %s" % e, flush=True)
            print("(HTTP bridge still running on %d; press Ctrl+C to stop.)" % args.port, flush=True)
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                pass
            server.shutdown()
        except KeyboardInterrupt:
            print("\nBridge stopped.", flush=True)
            server.shutdown()
        return
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nBridge stopped.", flush=True)
        server.shutdown()


if __name__ == "__main__":
    main()
