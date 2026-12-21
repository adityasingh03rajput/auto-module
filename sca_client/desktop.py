"""Desktop actions: screenshot / click / move / type / key / scroll / status.

Windows uses built-in PowerShell/.NET, macOS uses osascript (+ optional
cliclick), Linux uses xdotool if installed. Shared by the HTTP server and
the MQTT relay via dispatch_call().
"""

import base64
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
import time

from . import state
from .state import BridgeError, VERSION
from .util import log, png_size, run

LAST_SIZE = state.LAST_SIZE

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
                    # Some antivirus tools block the JPEG script above; fall back to PNG capture.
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
    """Best-effort warm-up: run one throwaway JPEG screenshot so the first real
    screenshot after login is not slowed by cold .NET/PowerShell/AV caches."""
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
    if IS_WIN:
        os.startfile(target)
    elif IS_MAC:
        run(["open", target])
    elif IS_LIN:
        run(["xdg-open", target])
    else:
        raise BridgeError("unsupported platform")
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


UIA_PS = r"""
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$dpi = @'
using System.Runtime.InteropServices;
public class UiaDpi {
  [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
  [DllImport("user32.dll")] public static extern System.IntPtr GetForegroundWindow();
}
'@
Add-Type -TypeDefinition $dpi
[UiaDpi]::SetProcessDPIAware() | Out-Null
$A = [System.Windows.Automation.AutomationElement]
$TS = [System.Windows.Automation.TreeScope]
$cond = [System.Windows.Automation.Condition]::TrueCondition
$lim = [int]$env:BRIDGE_UIA_LIMIT
$kinds = @('Button','Edit','Hyperlink','ListItem','MenuItem','TabItem','CheckBox','RadioButton','ComboBox','TreeItem','SplitButton','Document','Slider','Spinner')
$skip = @('Minimize','Maximize','Restore','Close','System')
$out = New-Object System.Collections.ArrayList
$w = $null
try { $w = $A::FromHandle([UiaDpi]::GetForegroundWindow()) } catch { $w = $null }
if($w -eq $null){ $tops = $A::RootElement.FindAll($TS::Children, $cond); if($tops.Count -gt 0){ $w = $tops[0] } }
$total = 0
if($w -ne $null){
  $c = $w.Current
  $wr = $c.BoundingRectangle
  $wt = [string]$c.ControlType.ProgrammaticName.Replace('ControlType.','')
  $wn = [string]$c.Name
  [void]$out.Add(@{k='window';t=$wt;n=$wn.Substring(0,[Math]::Min(80,$wn.Length));x=[int]$wr.X;y=[int]$wr.Y;w=[int]$wr.Width;h=[int]$wr.Height;v=''})
  $kids = $w.FindAll($TS::Descendants, $cond)
  foreach($e in $kids){
    if($total -ge $lim){ break }
    try {
      $ec = $e.Current
      $ct = [string]$ec.ControlType.ProgrammaticName.Replace('ControlType.','')
      if($kinds -notcontains $ct){ continue }
      $r = $ec.BoundingRectangle
      if($ec.IsOffscreen -or $r.Width -lt 4 -or $r.Height -lt 4){ continue }
      $nm = [string]$ec.Name
      if($skip -contains $nm){ continue }
      $val = ''
      if($ct -eq 'Edit'){
        try { $vp = $e.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern); if($vp){ $val = [string]$vp.Current.Value } } catch {}
      }
      if(-not $nm -and -not $val -and $ct -ne 'Document'){ continue }
      if($nm.Length -gt 80){ $nm = $nm.Substring(0,80) }
      if($val.Length -gt 60){ $val = $val.Substring(0,60) }
      [void]$out.Add(@{k='el';t=$ct;n=$nm;x=[int]$r.X;y=[int]$r.Y;w=[int]$r.Width;h=[int]$r.Height;v=$val})
      $total++
    } catch {}
  }
}
$json = ConvertTo-Json -InputObject @($out) -Compress -Depth 3
[IO.File]::WriteAllText($env:BRIDGE_UIA_OUT, $json, (New-Object System.Text.UTF8Encoding($false)))
"""


def _uia_summary(items, limit):
    """Turn raw UIA rows into a short text list for the AI + element records."""
    windows, els = [], []
    for it in items:
        if not isinstance(it, dict):
            continue
        if it.get("k") == "window":
            windows.append(str(it.get("n") or ""))
            continue
        x, y, w, h = int(it.get("x") or 0), int(it.get("y") or 0), int(it.get("w") or 0), int(it.get("h") or 0)
        els.append({"type": str(it.get("t") or ""), "name": str(it.get("n") or ""),
                    "value": str(it.get("v") or ""), "x": x, "y": y, "w": w, "h": h,
                    "cx": x + w // 2, "cy": y + h // 2})
    title = next((w for w in windows if w and w != "Program Manager"), windows[0] if windows else "")
    lines = []
    if title:
        lines.append("Window: " + title)
    for el in els[:limit]:
        s = "[%s] %s" % (el["type"], el["name"] or "(unnamed)")
        if el["value"]:
            s += " value='%s'" % el["value"]
        s += " @ %d,%d (%dx%d)" % (el["cx"], el["cy"], el["w"], el["h"])
        lines.append(s)
    return title, els, "\n".join(lines)


def do_uia(body=None):
    """Read names, values and pixel centres of visible Windows controls via
    UI Automation (no screenshot, no AI). Returns text plus the element list."""
    body = body or {}
    if not IS_WIN:
        raise BridgeError("UI Automation text is only available on Windows")
    try:
        limit = int(body.get("limit") or 70)
    except Exception:
        limit = 70
    limit = max(10, min(120, limit))
    fd, path = tempfile.mkstemp(suffix=".json", prefix="bridge-uia-")
    os.close(fd)
    try:
        ps(UIA_PS, {"BRIDGE_UIA_OUT": path, "BRIDGE_UIA_LIMIT": str(limit)}, timeout=25)
        with open(path, "r", encoding="utf-8-sig") as f:
            raw = f.read().strip()
        items = json.loads(raw) if raw else []
        if isinstance(items, dict):
            items = [items]
        title, els, text = _uia_summary(items, limit)
        return {"ok": True, "window": title, "count": len(els), "elements": els, "text": text}
    except BridgeError:
        raise
    except Exception as e:
        raise BridgeError("UI Automation read failed: %s" % e)
    finally:
        try:
            os.unlink(path)
        except Exception:
            pass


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
    if path == "/uia":
        return do_uia(body)
    raise BridgeError("not found: %s" % path)
