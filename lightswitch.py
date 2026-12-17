"""LightSwitch - one-click control of every RGB light in the PC (GPU, RAM, motherboard).
Talks to OpenRGB through its SDK server. Built 2026-12-17 for the user's PC.
"""
import ctypes
import ctypes.wintypes as wt
import datetime as dt
import json
import math
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

from PySide6.QtCore import (QAbstractNativeEventFilter, QEasingCurve, QObject, QPointF, QPropertyAnimation, QRectF,
                            QSize, Qt, QThread, QTime, QTimer, Signal, Slot, Property)
from PySide6.QtGui import (QAction, QBrush, QColor, QConicalGradient, QFont, QIcon, QLinearGradient, QPainter,
                           QPainterPath, QPen, QPixmap, QRadialGradient)
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (QApplication, QButtonGroup, QCheckBox, QColorDialog, QComboBox, QFileDialog, QFrame,
                               QGraphicsDropShadowEffect, QGridLayout, QHBoxLayout, QLabel, QMenu, QMessageBox,
                               QPushButton, QScrollArea, QSizePolicy, QSlider, QSpinBox, QStackedWidget,
                               QSystemTrayIcon, QTimeEdit, QVBoxLayout, QWidget)

APP = "LightSwitch"
VERSION = "1.0"
DATA = Path(os.environ.get("APPDATA", Path.home())) / APP
DATA.mkdir(parents=True, exist_ok=True)
SETTINGS = DATA / "settings.json"
LOGF = DATA / "lightswitch.log"
PORT = 6742
TASK = "LightSwitch"
DEFAULT_ORGB = r"D:\Tools\OpenRGB\OpenRGB Windows 64-bit\OpenRGB.exe"
CREATE_NO_WINDOW = 0x08000000

DEFAULTS = {
    "on": False, "effect": "rainbow", "color": "#7C4DFF", "brightness": 100, "devices": {},
    "boot": "remember",            # remember | on | off
    "startup": True, "start_in_tray": True, "close_to_tray": True,
    "hotkey": True,                # Ctrl+Alt+L toggles
    "night": False, "night_from": "23:00", "night_to": "07:00",
    "idle": False, "idle_min": 15,
    "openrgb": DEFAULT_ORGB,
}
EFFECTS = [  # key, label, mode names to try in order
    ("rainbow", "Rainbow", ["Rainbow", "Rainbow Wave", "Spectrum Cycle", "Color Cycle"]),
    ("cycle", "Color cycle", ["Spectrum Cycle", "Color Cycle", "Color Shift", "Rainbow"]),
    ("breathing", "Breathing", ["Breathing", "Breath", "Pulse"]),
    ("static", "Solid color", ["Static", "Direct", "Custom"]),
]
SWATCHES = ["#FF3B6B", "#FF8A00", "#FFD60A", "#2EE59D", "#00C2FF", "#3D7BFF", "#7C4DFF", "#E040FB", "#FFFFFF"]
ACCENT_A, ACCENT_B, ACCENT_C = QColor("#7C4DFF"), QColor("#00C2FF"), QColor("#FF3B6B")


def log(msg):
    try:
        with LOGF.open("a", encoding="utf-8") as f:
            f.write(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")
    except Exception:
        pass


def load_settings():
    s = dict(DEFAULTS)
    try:
        s.update(json.loads(SETTINGS.read_text(encoding="utf-8")))
    except Exception:
        pass
    return s


def save_settings(s):
    SETTINGS.write_text(json.dumps(s, indent=1), encoding="utf-8")


def exe_path():
    return sys.executable if getattr(sys, "frozen", False) else f'{sys.executable}" "{os.path.abspath(__file__)}'


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def run_quiet(args):
    return subprocess.run(args, capture_output=True, text=True, creationflags=CREATE_NO_WINDOW)


def set_startup(enabled):
    """Logon task with highest rights: starts without a UAC prompt and can reach the RAM lights."""
    if enabled:
        tr = f'"{exe_path()}" --startup'
        r = run_quiet(["schtasks", "/create", "/tn", TASK, "/sc", "onlogon", "/rl", "HIGHEST", "/delay", "0000:15",
                       "/tr", tr, "/f"])
    else:
        r = run_quiet(["schtasks", "/delete", "/tn", TASK, "/f"])
    log(f"startup {enabled}: rc={r.returncode} {r.stdout.strip()} {r.stderr.strip()}")
    return r.returncode == 0 or not enabled


def ensure_open_shortcut():
    """Admin without a UAC prompt every time: an on-demand task with highest rights + a desktop shortcut that runs it."""
    if not (is_admin() and getattr(sys, "frozen", False)):
        return
    run_quiet(["schtasks", "/create", "/tn", TASK + " Open", "/sc", "once", "/st", "00:00",
               "/rl", "HIGHEST", "/tr", f'"{exe_path()}"', "/f"])
    ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Desktop')+'\\LightSwitch.lnk');"
          "$s.TargetPath='C:\\Windows\\System32\\schtasks.exe';"
          "$s.Arguments='/run /tn \"{task}\"';$s.WindowStyle=7;$s.IconLocation='{exe},0';"
          "$s.Description='LightSwitch (runs as administrator)';$s.Save()").format(task=TASK + " Open", exe=exe_path())
    r = run_quiet(["powershell", "-NoProfile", "-Command", ps])
    log(f"open task + shortcut rc={r.returncode} {r.stderr.strip()[:200]}")


def remove_old_helpers():
    """The quick fixes made before this app existed would fight with it at logon."""
    run_quiet(["schtasks", "/delete", "/tn", "RGB_lights_off", "/f"])
    vbs = Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs\Startup\RGB_lights_off.vbs"
    try:
        vbs.unlink()
    except FileNotFoundError:
        pass


def idle_seconds():
    class LII(ctypes.Structure):
        _fields_ = [("cbSize", wt.UINT), ("dwTime", wt.DWORD)]
    lii = LII()
    lii.cbSize = ctypes.sizeof(LII)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
        return 0
    return (ctypes.windll.kernel32.GetTickCount() - lii.dwTime) / 1000.0


def in_window(now_t, a, b):
    return a <= now_t < b if a <= b else (now_t >= a or now_t < b)


# --------------------------------------------------------------------------- OpenRGB worker (own thread)
class Rgb(QObject):
    status = Signal(str, bool)        # text, ok
    devices = Signal(list)            # [(name, type)]
    applied = Signal(bool)            # lights on?

    def __init__(self, settings):
        super().__init__()
        self.s = settings
        self.client = None
        self.proc = None

    def _port_open(self):
        try:
            with socket.create_connection(("127.0.0.1", PORT), timeout=0.5):
                return True
        except OSError:
            return False

    @Slot()
    def connect(self):
        from openrgb import OpenRGBClient
        try:
            if not self._port_open():
                exe = self.s.get("openrgb") or DEFAULT_ORGB
                if not Path(exe).exists():
                    self.status.emit("OpenRGB not found - set its path in Settings", False)
                    return
                self.status.emit("Starting the light engine…", True)
                self.proc = subprocess.Popen([exe, "--server", "--server-port", str(PORT), "--noautoconnect",
                                              "--startminimized"], cwd=str(Path(exe).parent),
                                             creationflags=CREATE_NO_WINDOW)
                log(f"started OpenRGB pid {self.proc.pid}")
            self.status.emit("Finding your lights…", True)
            t0 = time.time()
            while time.time() - t0 < 90:
                try:
                    self.client = OpenRGBClient("127.0.0.1", PORT, APP)
                    break
                except Exception:
                    time.sleep(1.5)
            if not self.client:
                self.status.emit("Could not reach OpenRGB", False)
                return
            # device detection keeps going for a while after the server opens - wait until the count settles
            last, stable = -1, 0
            while time.time() - t0 < 90 and stable < 3:
                time.sleep(2)
                self.client.update()
                n = len(self.client.devices)
                stable = stable + 1 if n == last and n > 0 else 0
                last = n
            devs = [(d.name, getattr(d.type, "name", str(d.type)).title()) for d in self.client.devices]
            log(f"devices: {devs}")
            self.devices.emit(devs)
            self.status.emit(f"● {len(devs)} connected" + ("" if is_admin() else " (no RAM: not admin)"), True)
        except Exception as e:
            log(f"connect error {e!r}")
            self.status.emit(f"Error: {e}", False)

    @Slot(dict)
    def apply(self, st):
        if not self.client:
            return
        from openrgb.utils import RGBColor, ModeFlags
        on = st["on"]
        col = QColor(st["color"])
        k = max(0, min(100, st.get("brightness", 100))) / 100
        rgb = RGBColor(int(col.red() * k), int(col.green() * k), int(col.blue() * k))
        names = dict((e[0], e[2]) for e in EFFECTS)[st.get("effect", "rainbow")]
        errors = 0
        for d in self.client.devices:
            try:
                want_on = on and st.get("devices", {}).get(d.name, True)
                modes = {m.name.lower(): m for m in d.modes}
                if not want_on:
                    if "off" in modes:
                        d.set_mode(modes["off"])
                    else:
                        m = modes.get("static") or modes.get("direct") or d.modes[0]
                        d.set_mode(m)
                        d.set_color(RGBColor(0, 0, 0))
                    continue
                m = next((modes[n.lower()] for n in names if n.lower() in modes), None)
                if m is None:
                    m = modes.get("static") or modes.get("direct")
                if m is None:
                    continue
                if ModeFlags.HAS_BRIGHTNESS in m.flags and m.brightness_max is not None:
                    lo, hi = m.brightness_min, m.brightness_max
                    m.brightness = int(lo + (hi - lo) * k)
                d.set_mode(m)
                if st.get("effect") in ("static", "breathing") and (
                        ModeFlags.HAS_PER_LED_COLOR in m.flags or ModeFlags.HAS_MODE_SPECIFIC_COLOR in m.flags):
                    d.set_color(rgb)
            except Exception as e:
                errors += 1
                log(f"apply {d.name}: {e!r}")
        log(f"applied on={on} effect={st.get('effect')} color={st.get('color')} errors={errors}")
        self.applied.emit(on)

    def shutdown(self):
        try:
            if self.client:
                self.client.disconnect()
        except Exception:
            pass
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()


# --------------------------------------------------------------------------- custom widgets
class PowerButton(QWidget):
    clicked = Signal()

    def __init__(self):
        super().__init__()
        self.setFixedSize(230, 230)
        self.setCursor(Qt.PointingHandCursor)
        self._on = False
        self._angle = 0.0
        self._glow = 0.0
        self.color = QColor("#7C4DFF")
        self.effect = "rainbow"
        self.busy = False
        self.t = QTimer(self, timeout=self._tick)
        self.t.start(30)
        self.anim = QPropertyAnimation(self, b"glow", self)
        self.anim.setDuration(450)
        self.anim.setEasingCurve(QEasingCurve.OutCubic)

    def _tick(self):
        self._angle = (self._angle + (1.6 if self._on else 0.3)) % 360
        self.update()

    def getGlow(self):
        return self._glow

    def setGlow(self, v):
        self._glow = v
        self.update()

    glow = Property(float, getGlow, setGlow)

    def set_on(self, on):
        self._on = on
        self.anim.stop()
        self.anim.setStartValue(self._glow)
        self.anim.setEndValue(1.0 if on else 0.0)
        self.anim.start()

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton and self.rect().contains(e.position().toPoint()):
            self.clicked.emit()

    def _ring_colors(self):
        if self.effect in ("rainbow", "cycle"):
            return [QColor.fromHsv(int(h), 230, 255) for h in range(0, 361, 45)]
        c = self.color
        return [c, c.lighter(150), c, c.darker(130), c]

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        c = QPointF(self.width() / 2, self.height() / 2)
        g = self._glow
        # outer glow
        if g > 0.01:
            rg = QRadialGradient(c, 115)
            col = QColor(self.color if self.effect in ("static", "breathing") else QColor.fromHsv(int(self._angle), 200, 255))
            col.setAlphaF(0.45 * g * (0.75 + 0.25 * math.sin(self._angle / 18) if self.effect == "breathing" else 1))
            rg.setColorAt(0.55, col)
            col2 = QColor(col); col2.setAlpha(0)
            rg.setColorAt(1.0, col2)
            p.setBrush(rg); p.setPen(Qt.NoPen)
            p.drawEllipse(c, 115, 115)
        # ring
        ring = QConicalGradient(c, -self._angle)
        cols = self._ring_colors()
        for i, cc in enumerate(cols):
            x = QColor(cc)
            if g < 1:
                grey = QColor("#3A3F5C")
                x = QColor(int(grey.red() + (x.red() - grey.red()) * g), int(grey.green() + (x.green() - grey.green()) * g),
                           int(grey.blue() + (x.blue() - grey.blue()) * g))
            ring.setColorAt(i / (len(cols) - 1), x)
        p.setPen(QPen(QBrush(ring), 10))
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(c, 88, 88)
        # face
        face = QLinearGradient(c.x(), c.y() - 80, c.x(), c.y() + 80)
        face.setColorAt(0, QColor("#2A2F55")); face.setColorAt(1, QColor("#161A33"))
        p.setPen(Qt.NoPen); p.setBrush(face)
        p.drawEllipse(c, 78, 78)
        # power glyph
        ic = QColor("#FFFFFF") if self._on else QColor("#8A90B8")
        pen = QPen(ic, 8, Qt.SolidLine, Qt.RoundCap)
        p.setPen(pen)
        r = QRectF(c.x() - 30, c.y() - 26, 60, 60)
        p.drawArc(r, 120 * 16, 300 * 16)
        p.drawLine(QPointF(c.x(), c.y() - 38), QPointF(c.x(), c.y() - 6))
        # label
        p.setPen(ic)
        f = QFont("Segoe UI Variable Display", 11, QFont.DemiBold)
        p.setFont(f)
        txt = "…" if self.busy else ("ON" if self._on else "OFF")
        p.drawText(QRectF(c.x() - 40, c.y() + 40, 80, 22), Qt.AlignCenter, txt)


class Toggle(QCheckBox):
    """iOS-style animated switch."""

    def __init__(self, checked=False):
        super().__init__()
        self.setChecked(checked)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(50, 28)
        self._x = 1.0 if checked else 0.0
        self.a = QPropertyAnimation(self, b"pos_x", self)
        self.a.setDuration(180)
        self.a.setEasingCurve(QEasingCurve.OutCubic)
        self.toggled.connect(self._go)

    def hitButton(self, pos):
        return self.rect().contains(pos)

    def _go(self, v):
        self.a.stop(); self.a.setStartValue(self._x); self.a.setEndValue(1.0 if v else 0.0); self.a.start()

    def getX(self):
        return self._x

    def setX(self, v):
        self._x = v; self.update()

    pos_x = Property(float, getX, setX)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(1, 1, self.width() - 2, self.height() - 2)
        if self._x > 0:
            g = QLinearGradient(0, 0, self.width(), 0)
            a, b = QColor(ACCENT_A), QColor(ACCENT_B)
            a.setAlphaF(0.25 + 0.75 * self._x); b.setAlphaF(0.25 + 0.75 * self._x)
            g.setColorAt(0, a); g.setColorAt(1, b)
            p.setBrush(g)
        else:
            p.setBrush(QColor("#2B3052"))
        p.setPen(Qt.NoPen)
        p.drawRoundedRect(r, r.height() / 2, r.height() / 2)
        d = r.height() - 6
        x = r.left() + 3 + (r.width() - d - 6) * self._x
        p.setBrush(QColor("#FFFFFF"))
        p.drawEllipse(QRectF(x, r.top() + 3, d, d))


class Swatch(QPushButton):
    def __init__(self, color):
        super().__init__()
        self.color = color
        self.setCheckable(True)
        self.setFixedSize(34, 34)
        self.setCursor(Qt.PointingHandCursor)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        if self.isChecked():
            p.setPen(QPen(QColor("#FFFFFF"), 2.5))
            p.setBrush(Qt.NoBrush)
            p.drawEllipse(QRectF(1.5, 1.5, 31, 31))
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(self.color))
        p.drawEllipse(QRectF(6, 6, 22, 22))


def card():
    f = QFrame()
    f.setObjectName("card")
    sh = QGraphicsDropShadowEffect(blurRadius=30, xOffset=0, yOffset=8, color=QColor(0, 0, 0, 110))
    f.setGraphicsEffect(sh)
    return f


def app_icon(on=True, color="#7C4DFF"):
    pm = QPixmap(256, 256)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    c = QPointF(128, 128)
    bg = QLinearGradient(0, 0, 256, 256)
    bg.setColorAt(0, QColor("#2A1B5E")); bg.setColorAt(1, QColor("#0E1230"))
    p.setPen(Qt.NoPen); p.setBrush(bg)
    p.drawRoundedRect(QRectF(8, 8, 240, 240), 60, 60)
    ring = QConicalGradient(c, 90)
    if on:
        for i in range(9):
            ring.setColorAt(i / 8, QColor.fromHsv(i * 45 % 360, 220, 255))
    else:
        ring.setColorAt(0, QColor("#59607F")); ring.setColorAt(1, QColor("#59607F"))
    p.setPen(QPen(QBrush(ring), 22, Qt.SolidLine, Qt.RoundCap))
    p.drawArc(QRectF(58, 62, 140, 140), 120 * 16, 300 * 16)
    p.drawLine(QPointF(128, 44), QPointF(128, 118))
    p.end()
    return QIcon(pm)


QSS = """
QWidget { color: #E9EBFF; font-family: 'Segoe UI Variable Text', 'Segoe UI'; font-size: 14px; }
#root { background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #0E1230, stop:0.55 #151036, stop:1 #24103F); }
#card { background: rgba(255,255,255,0.055); border: 1px solid rgba(255,255,255,0.09); border-radius: 20px; }
#title { font-size: 24px; font-weight: 700; font-family: 'Segoe UI Variable Display', 'Segoe UI'; }
#subtitle { color: #9AA0C8; font-size: 13px; }
#section { font-size: 15px; font-weight: 600; color: #FFFFFF; }
#hint { color: #8C92BA; font-size: 12px; }
#pill { background: rgba(46,229,157,0.13); color: #2EE59D; border-radius: 12px; padding: 4px 12px; font-size: 12px; font-weight: 600; }
#pillBad { background: rgba(255,59,107,0.15); color: #FF6B8E; border-radius: 12px; padding: 4px 12px; font-size: 12px; font-weight: 600; }
QPushButton#nav { background: transparent; border: none; color: #9AA0C8; padding: 8px 18px; border-radius: 14px; font-weight: 600; }
QPushButton#nav:checked { background: qlineargradient(x1:0,y1:0,x2:1,y2:0, stop:0 #7C4DFF, stop:1 #00A8FF); color: white; }
QPushButton#nav:hover:!checked { background: rgba(255,255,255,0.06); color: #E9EBFF; }
QPushButton#chip { background: rgba(255,255,255,0.06); border: 1px solid rgba(255,255,255,0.10); border-radius: 16px; padding: 9px 16px; font-weight: 600; }
QPushButton#chip:hover { background: rgba(255,255,255,0.11); }
QPushButton#chip:checked { background: qlineargradient(x1:0,y1:0,x2:1,y2:0, stop:0 #7C4DFF, stop:1 #FF3B6B); border: 1px solid rgba(255,255,255,0.25); color: white; }
QPushButton#action { background: qlineargradient(x1:0,y1:0,x2:1,y2:0, stop:0 #7C4DFF, stop:1 #00A8FF); border: none; border-radius: 14px; padding: 10px 18px; color: white; font-weight: 700; }
QPushButton#action:hover { background: qlineargradient(x1:0,y1:0,x2:1,y2:0, stop:0 #8C61FF, stop:1 #22B8FF); }
QPushButton#ghost { background: rgba(255,255,255,0.06); border: 1px solid rgba(255,255,255,0.12); border-radius: 14px; padding: 10px 18px; font-weight: 600; }
QPushButton#ghost:hover { background: rgba(255,255,255,0.12); }
QPushButton#plus { background: rgba(255,255,255,0.08); border: 1px dashed rgba(255,255,255,0.35); border-radius: 17px; font-size: 18px; font-weight: 700; }
QSlider::groove:horizontal { height: 8px; border-radius: 4px; background: #2B3052; }
QSlider::sub-page:horizontal { border-radius: 4px; background: qlineargradient(x1:0,y1:0,x2:1,y2:0, stop:0 #7C4DFF, stop:1 #00C2FF); }
QSlider::handle:horizontal { background: white; width: 20px; height: 20px; margin: -6px 0; border-radius: 10px; }
QComboBox, QTimeEdit, QSpinBox { background: #1E2246; border: 1px solid rgba(255,255,255,0.12); border-radius: 10px; padding: 6px 10px; min-height: 22px; }
QComboBox::drop-down { border: none; width: 24px; }
QComboBox QAbstractItemView { background: #1E2246; selection-background-color: #7C4DFF; border-radius: 8px; }
QScrollArea, QScrollArea > QWidget > QWidget { background: transparent; border: none; }
QScrollBar:vertical { background: transparent; width: 8px; }
QScrollBar::handle:vertical { background: rgba(255,255,255,0.18); border-radius: 4px; min-height: 30px; }
QScrollBar::add-line, QScrollBar::sub-line { height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: none; }
QMenu { background: #1A1E40; border: 1px solid rgba(255,255,255,0.12); border-radius: 10px; padding: 6px; }
QMenu::item { padding: 8px 22px; border-radius: 6px; }
QMenu::item:selected { background: #7C4DFF; }
"""

DEV_ICON = {"Gpu": "🎮", "Dram": "🧠", "Motherboard": "🧩", "Cooler": "❄️", "Ledstrip": "💡", "Keyboard": "⌨️",
            "Mouse": "🖱️", "Fan": "🌀", "Headset": "🎧"}


class HotkeyFilter(QAbstractNativeEventFilter):
    def __init__(self, cb):
        super().__init__()
        self.cb = cb

    def nativeEventFilter(self, et, msg):
        if et == b"windows_generic_MSG" or et == "windows_generic_MSG":
            m = wt.MSG.from_address(int(msg))
            if m.message == 0x0312 and m.wParam == 1:
                self.cb()
                return True, 0
        return False, 0


# --------------------------------------------------------------------------- main window
class Main(QWidget):
    want_apply = Signal(dict)
    want_connect = Signal()

    def __init__(self, startup):
        super().__init__()
        self.s = load_settings()
        self.startup = startup
        self.quitting = False
        self.dev_toggles = {}
        self.auto_off_by = None      # "night" | "idle" when the app switched lights off by itself
        self.night_state = None
        self.setObjectName("root")
        self.setWindowTitle(f"{APP}")
        self.setWindowIcon(app_icon(True))
        self.setMinimumSize(560, 780)
        self.resize(580, 840)
        self.setStyleSheet(QSS)

        self.thread = QThread(self)
        self.rgb = Rgb(self.s)
        self.rgb.moveToThread(self.thread)
        self.want_connect.connect(self.rgb.connect)
        self.want_apply.connect(self.rgb.apply)
        self.rgb.status.connect(self.on_status)
        self.rgb.devices.connect(self.on_devices)
        self.rgb.applied.connect(self.on_applied)
        self.thread.start()

        root = QVBoxLayout(self)
        root.setContentsMargins(26, 22, 26, 22)
        root.setSpacing(16)
        # header
        hd = QHBoxLayout()
        logo = QLabel(); logo.setPixmap(app_icon(True).pixmap(44, 44))
        tt = QVBoxLayout(); tt.setSpacing(0)
        t = QLabel(APP); t.setObjectName("title")
        st = QLabel("All your PC lights, one switch"); st.setObjectName("subtitle")
        tt.addWidget(t); tt.addWidget(st)
        hd.addWidget(logo); hd.addSpacing(6); hd.addLayout(tt); hd.addStretch()
        self.pill = QLabel("Starting…"); self.pill.setObjectName("pill")
        hd.addWidget(self.pill)
        root.addLayout(hd)
        # nav
        nav = QHBoxLayout(); nav.setSpacing(6)
        self.navg = QButtonGroup(self)
        for i, name in enumerate(["  Lights  ", "  Devices  ", "  Settings  "]):
            b = QPushButton(name); b.setObjectName("nav"); b.setCheckable(True); b.setCursor(Qt.PointingHandCursor)
            self.navg.addButton(b, i); nav.addWidget(b)
        nav.addStretch()
        root.addLayout(nav)
        self.pages = QStackedWidget()
        root.addWidget(self.pages, 1)
        self.navg.idClicked.connect(self.pages.setCurrentIndex)
        self.navg.button(0).setChecked(True)
        self.pages.addWidget(self.page_lights())
        self.pages.addWidget(self.page_devices())
        self.pages.addWidget(self.page_settings())
        foot = QLabel(f"v{VERSION} · Ctrl+Alt+L toggles the lights from anywhere"); foot.setObjectName("hint")
        foot.setAlignment(Qt.AlignCenter)
        root.addWidget(foot)

        self.tray = QSystemTrayIcon(app_icon(self.s["on"]), self)
        m = QMenu()
        m.addAction("Lights ON", lambda: self.set_on(True))
        m.addAction("Lights OFF", lambda: self.set_on(False))
        m.addSeparator()
        m.addAction("Open LightSwitch", self.bring_up)
        m.addAction("Quit", self.really_quit)
        self.tray.setContextMenu(m)
        self.tray.activated.connect(lambda r: self.bring_up() if r == QSystemTrayIcon.Trigger else None)
        self.tray.setToolTip(APP)
        self.tray.show()

        if self.s.get("hotkey"):
            ctypes.windll.user32.RegisterHotKey(None, 1, 0x0001 | 0x0002 | 0x4000, ord("L"))  # Ctrl+Alt+L, no repeat
        self.timer = QTimer(self, timeout=self.housekeeping)
        self.timer.start(20000)
        remove_old_helpers()
        ensure_open_shortcut()
        if self.s.get("startup"):
            set_startup(True)
        self.refresh_power()
        self.want_connect.emit()

    # ---------------- pages
    def page_lights(self):
        w = QWidget(); v = QVBoxLayout(w); v.setContentsMargins(0, 0, 0, 0); v.setSpacing(16)
        c = card(); cv = QVBoxLayout(c); cv.setContentsMargins(20, 18, 20, 18)
        self.power = PowerButton(); self.power.clicked.connect(lambda: self.set_on(not self.s["on"]))
        cv.addWidget(self.power, 0, Qt.AlignHCenter)
        self.state_lbl = QLabel(""); self.state_lbl.setAlignment(Qt.AlignCenter); self.state_lbl.setObjectName("subtitle")
        cv.addWidget(self.state_lbl)
        row = QHBoxLayout(); row.addStretch()
        on = QPushButton("  All ON  "); on.setObjectName("action"); on.setCursor(Qt.PointingHandCursor)
        off = QPushButton("  All OFF  "); off.setObjectName("ghost"); off.setCursor(Qt.PointingHandCursor)
        on.clicked.connect(lambda: self.set_on(True)); off.clicked.connect(lambda: self.set_on(False))
        row.addWidget(on); row.addWidget(off); row.addStretch()
        cv.addLayout(row)
        v.addWidget(c)

        c2 = card(); g = QVBoxLayout(c2); g.setContentsMargins(20, 18, 20, 18); g.setSpacing(12)
        lab = QLabel("Light style"); lab.setObjectName("section"); g.addWidget(lab)
        er = QHBoxLayout(); er.setSpacing(8)
        self.effg = QButtonGroup(self)
        for i, (k, name, _) in enumerate(EFFECTS):
            b = QPushButton(name); b.setObjectName("chip"); b.setCheckable(True); b.setCursor(Qt.PointingHandCursor)
            b.setProperty("key", k); self.effg.addButton(b, i); er.addWidget(b)
            if k == self.s["effect"]:
                b.setChecked(True)
        er.addStretch(); g.addLayout(er)
        self.effg.buttonClicked.connect(self.on_effect)
        lab2 = QLabel("Color  (for Solid color and Breathing)"); lab2.setObjectName("hint"); g.addWidget(lab2)
        sr = QHBoxLayout(); sr.setSpacing(4)
        self.swg = QButtonGroup(self)
        for i, col in enumerate(SWATCHES):
            s = Swatch(col); self.swg.addButton(s, i); sr.addWidget(s)
            if col.lower() == self.s["color"].lower():
                s.setChecked(True)
        plus = QPushButton("+"); plus.setObjectName("plus"); plus.setFixedSize(34, 34); plus.setCursor(Qt.PointingHandCursor)
        plus.setToolTip("Pick any color"); plus.clicked.connect(self.pick_color)
        sr.addWidget(plus); sr.addStretch(); g.addLayout(sr)
        self.swg.buttonClicked.connect(lambda b: self.set_color(b.color))
        br = QHBoxLayout()
        bl = QLabel("Brightness"); bl.setObjectName("hint")
        self.bri = QSlider(Qt.Horizontal); self.bri.setRange(5, 100); self.bri.setValue(self.s["brightness"])
        self.bri_lbl = QLabel(f"{self.s['brightness']}%"); self.bri_lbl.setFixedWidth(44)
        self.bri.valueChanged.connect(lambda x: self.bri_lbl.setText(f"{x}%"))
        self.bri.sliderReleased.connect(self.on_bright)
        br.addWidget(bl); br.addWidget(self.bri, 1); br.addWidget(self.bri_lbl)
        g.addLayout(br)
        v.addWidget(c2)
        v.addStretch()
        return w

    def page_devices(self):
        w = QWidget(); v = QVBoxLayout(w); v.setContentsMargins(0, 0, 0, 0)
        c = card(); self.dev_box = QVBoxLayout(c); self.dev_box.setContentsMargins(20, 18, 20, 18); self.dev_box.setSpacing(10)
        lab = QLabel("Which lights turn on"); lab.setObjectName("section"); self.dev_box.addWidget(lab)
        h = QLabel("Switch a device off here to keep it dark even when the lights are ON."); h.setObjectName("hint")
        h.setWordWrap(True); self.dev_box.addWidget(h)
        self.dev_wait = QLabel("Looking for devices…"); self.dev_wait.setObjectName("subtitle")
        self.dev_box.addWidget(self.dev_wait)
        self.dev_list = QVBoxLayout(); self.dev_list.setSpacing(8)
        self.dev_box.addLayout(self.dev_list)
        rr = QHBoxLayout(); rr.addStretch()
        rb = QPushButton("  Search again  "); rb.setObjectName("ghost"); rb.setCursor(Qt.PointingHandCursor)
        rb.clicked.connect(lambda: (self.dev_wait.setText("Looking for devices…"), self.dev_wait.show(), self.want_connect.emit()))
        rr.addWidget(rb); self.dev_box.addLayout(rr)
        v.addWidget(c); v.addStretch()
        return w

    def setting_row(self, title, hint, widget):
        r = QHBoxLayout()
        t = QVBoxLayout(); t.setSpacing(2)
        a = QLabel(title); a.setStyleSheet("font-weight:600;")
        t.addWidget(a)
        if hint:
            b = QLabel(hint); b.setObjectName("hint"); b.setWordWrap(True); t.addWidget(b)
        r.addLayout(t, 1); r.addWidget(widget, 0, Qt.AlignVCenter)
        return r

    def page_settings(self):
        w = QWidget()
        sc = QScrollArea(); sc.setWidgetResizable(True); sc.setWidget(w)
        v = QVBoxLayout(w); v.setContentsMargins(0, 0, 6, 0); v.setSpacing(16)

        c = card(); g = QVBoxLayout(c); g.setContentsMargins(20, 18, 20, 18); g.setSpacing(14)
        l = QLabel("When the PC starts"); l.setObjectName("section"); g.addWidget(l)
        self.t_startup = Toggle(self.s["startup"])
        self.t_startup.toggled.connect(self.on_startup)
        g.addLayout(self.setting_row("Run on startup", "Starts quietly when you sign in to Windows (no admin pop-up).",
                                     self.t_startup))
        self.boot = QComboBox()
        for k, txt in [("remember", "Same as when I shut down"), ("off", "Always OFF"), ("on", "Always ON")]:
            self.boot.addItem(txt, k)
        self.boot.setCurrentIndex([self.boot.itemData(i) for i in range(3)].index(self.s["boot"]))
        self.boot.currentIndexChanged.connect(lambda i: self.save(boot=self.boot.itemData(i)))
        g.addLayout(self.setting_row("Lights after a restart", "What the lights do each time the PC is switched on.",
                                     self.boot))
        self.t_tray = Toggle(self.s["start_in_tray"])
        self.t_tray.toggled.connect(lambda x: self.save(start_in_tray=x))
        g.addLayout(self.setting_row("Start hidden in the tray", "Only the small icon near the clock appears.", self.t_tray))
        v.addWidget(c)

        c2 = card(); g2 = QVBoxLayout(c2); g2.setContentsMargins(20, 18, 20, 18); g2.setSpacing(14)
        l2 = QLabel("Automatic"); l2.setObjectName("section"); g2.addWidget(l2)
        self.t_night = Toggle(self.s["night"])
        self.t_night.toggled.connect(lambda x: (self.save(night=x), self.housekeeping()))
        g2.addLayout(self.setting_row("Night mode", "Lights go OFF at the first time and come back ON at the second.",
                                      self.t_night))
        tr = QHBoxLayout(); tr.addStretch()
        self.n_from = QTimeEdit(QTime.fromString(self.s["night_from"], "HH:mm")); self.n_from.setDisplayFormat("HH:mm")
        self.n_to = QTimeEdit(QTime.fromString(self.s["night_to"], "HH:mm")); self.n_to.setDisplayFormat("HH:mm")
        self.n_from.timeChanged.connect(lambda t: self.save(night_from=t.toString("HH:mm")))
        self.n_to.timeChanged.connect(lambda t: self.save(night_to=t.toString("HH:mm")))
        a = QLabel("off at"); a.setObjectName("hint"); b = QLabel("on at"); b.setObjectName("hint")
        tr.addWidget(a); tr.addWidget(self.n_from); tr.addSpacing(10); tr.addWidget(b); tr.addWidget(self.n_to)
        g2.addLayout(tr)
        self.t_idle = Toggle(self.s["idle"])
        self.t_idle.toggled.connect(lambda x: self.save(idle=x))
        g2.addLayout(self.setting_row("Away mode", "Lights go OFF when nobody touches the mouse or keyboard, and come "
                                      "back the moment you return.", self.t_idle))
        ir = QHBoxLayout(); ir.addStretch()
        self.idle_min = QSpinBox(); self.idle_min.setRange(1, 240); self.idle_min.setValue(self.s["idle_min"])
        self.idle_min.setSuffix(" min"); self.idle_min.valueChanged.connect(lambda x: self.save(idle_min=x))
        q = QLabel("after"); q.setObjectName("hint")
        ir.addWidget(q); ir.addWidget(self.idle_min); g2.addLayout(ir)
        v.addWidget(c2)

        c3 = card(); g3 = QVBoxLayout(c3); g3.setContentsMargins(20, 18, 20, 18); g3.setSpacing(14)
        l3 = QLabel("App"); l3.setObjectName("section"); g3.addWidget(l3)
        self.t_close = Toggle(self.s["close_to_tray"])
        self.t_close.toggled.connect(lambda x: self.save(close_to_tray=x))
        g3.addLayout(self.setting_row("Keep running when closed", "The X button hides the window; quit from the tray "
                                      "icon.", self.t_close))
        self.t_hot = Toggle(self.s["hotkey"])
        self.t_hot.toggled.connect(self.on_hotkey)
        g3.addLayout(self.setting_row("Shortcut Ctrl+Alt+L", "Toggle the lights from anywhere.", self.t_hot))
        pr = QHBoxLayout()
        self.orgb_lbl = QLabel(self.s["openrgb"]); self.orgb_lbl.setObjectName("hint"); self.orgb_lbl.setWordWrap(True)
        pb = QPushButton("Change"); pb.setObjectName("ghost"); pb.setCursor(Qt.PointingHandCursor)
        pb.clicked.connect(self.pick_orgb)
        t = QVBoxLayout(); x = QLabel("OpenRGB engine"); x.setStyleSheet("font-weight:600;"); t.addWidget(x)
        t.addWidget(self.orgb_lbl)
        pr.addLayout(t, 1); pr.addWidget(pb); g3.addLayout(pr)
        lg = QPushButton("Open log folder"); lg.setObjectName("ghost"); lg.setCursor(Qt.PointingHandCursor)
        lg.clicked.connect(lambda: os.startfile(str(DATA)))
        g3.addWidget(lg, 0, Qt.AlignLeft)
        v.addWidget(c3); v.addStretch()
        return sc

    # ---------------- logic
    def save(self, **kw):
        self.s.update(kw)
        save_settings(self.s)

    def apply_now(self):
        self.power.busy = True
        self.want_apply.emit(dict(self.s))

    def set_on(self, on, by=None):
        self.auto_off_by = by if not on else None
        self.save(on=on)
        self.refresh_power()
        self.apply_now()

    def toggle(self):
        self.set_on(not self.s["on"])

    def refresh_power(self):
        self.power.color = QColor(self.s["color"])
        self.power.effect = self.s["effect"]
        self.power.set_on(self.s["on"])
        name = dict((e[0], e[1]) for e in EFFECTS)[self.s["effect"]]
        self.state_lbl.setText(f"Lights are ON · {name}" if self.s["on"] else "Lights are OFF")
        self.tray.setIcon(app_icon(self.s["on"])) if hasattr(self, "tray") else None
        if hasattr(self, "tray"):
            self.tray.setToolTip(f"{APP}: lights {'ON' if self.s['on'] else 'OFF'}")

    def on_effect(self, b):
        self.save(effect=b.property("key"))
        if not self.s["on"]:
            self.save(on=True)
        self.refresh_power(); self.apply_now()

    def set_color(self, col):
        self.save(color=col)
        if self.s["effect"] not in ("static", "breathing"):
            self.save(effect="static")
            for b in self.effg.buttons():
                b.setChecked(b.property("key") == "static")
        self.save(on=True)
        self.refresh_power(); self.apply_now()

    def pick_color(self):
        c = QColorDialog.getColor(QColor(self.s["color"]), self, "Pick a light color")
        if c.isValid():
            for b in self.swg.buttons():
                b.setChecked(False)
            self.set_color(c.name())

    def on_bright(self):
        self.save(brightness=self.bri.value())
        if self.s["on"]:
            self.apply_now()

    def on_startup(self, x):
        ok = set_startup(x)
        self.save(startup=x)
        if x and not ok:
            QMessageBox.warning(self, APP, "Could not add LightSwitch to Windows startup.\n"
                                           "Run LightSwitch as administrator once and switch it on again.")

    def on_hotkey(self, x):
        self.save(hotkey=x)
        u = ctypes.windll.user32
        if x:
            u.RegisterHotKey(None, 1, 0x0001 | 0x0002 | 0x4000, ord("L"))
        else:
            u.UnregisterHotKey(None, 1)

    def pick_orgb(self):
        f, _ = QFileDialog.getOpenFileName(self, "Find OpenRGB.exe", str(Path(self.s["openrgb"]).parent), "OpenRGB.exe")
        if f:
            self.save(openrgb=f.replace("/", "\\")); self.orgb_lbl.setText(self.s["openrgb"])
            self.rgb.s = self.s

    @Slot(str, bool)
    def on_status(self, text, ok):
        self.pill.setText(text)
        self.pill.setObjectName("pill" if ok else "pillBad")
        self.pill.style().unpolish(self.pill); self.pill.style().polish(self.pill)

    @Slot(list)
    def on_devices(self, devs):
        self.dev_wait.hide()
        while self.dev_list.count():
            it = self.dev_list.takeAt(0)
            if it.layout():
                while it.layout().count():
                    x = it.layout().takeAt(0).widget()
                    if x:
                        x.deleteLater()
        self.dev_toggles = {}
        for name, typ in devs:
            r = QHBoxLayout()
            ic = QLabel(DEV_ICON.get(typ, "✨")); ic.setStyleSheet("font-size:22px;"); ic.setFixedWidth(34)
            t = QVBoxLayout(); t.setSpacing(0)
            a = QLabel(name); a.setStyleSheet("font-weight:600;")
            b = QLabel(typ.replace("Dram", "Memory (RAM)").replace("Gpu", "Graphics card")); b.setObjectName("hint")
            t.addWidget(a); t.addWidget(b)
            if name in self.dev_toggles:   # identical RAM sticks share a name
                continue
            tg = Toggle(self.s["devices"].get(name, True))
            tg.toggled.connect(lambda x, n=name: self.on_dev(n, x))
            self.dev_toggles[name] = tg
            r.addWidget(ic); r.addLayout(t, 1); r.addWidget(tg)
            self.dev_list.addLayout(r)
        self.apply_now()   # bring the hardware in line with the saved state

    def on_dev(self, name, x):
        d = dict(self.s["devices"]); d[name] = x
        self.save(devices=d)
        if self.s["on"]:
            self.apply_now()

    @Slot(bool)
    def on_applied(self, on):
        self.power.busy = False
        self.power.update()

    def housekeeping(self):
        now_t = dt.datetime.now().strftime("%H:%M")
        if self.s.get("night"):
            inside = in_window(now_t, self.s["night_from"], self.s["night_to"])
            if self.night_state is None:
                self.night_state = inside
            elif inside != self.night_state:
                self.night_state = inside
                if inside and self.s["on"]:
                    self.set_on(False, by="night")
                elif not inside and self.auto_off_by == "night":
                    self.set_on(True)
        if self.s.get("idle"):
            idle = idle_seconds()
            if self.s["on"] and idle >= self.s["idle_min"] * 60:
                self.set_on(False, by="idle")
                self.timer.setInterval(2000)
            elif self.auto_off_by == "idle" and idle < 5:
                self.set_on(True)
                self.timer.setInterval(20000)

    def bring_up(self):
        self.showNormal(); self.raise_(); self.activateWindow()

    def closeEvent(self, e):
        if self.s.get("close_to_tray") and not self.quitting:
            e.ignore(); self.hide()
            self.tray.showMessage(APP, "Still running here. Right-click the icon to quit.", app_icon(self.s["on"]), 2500)
        else:
            e.accept()
            self.really_quit()

    def really_quit(self):
        self.quitting = True
        ctypes.windll.user32.UnregisterHotKey(None, 1)
        self.tray.hide()
        self.rgb.shutdown()
        self.thread.quit(); self.thread.wait(3000)
        QApplication.quit()


def main():
    startup = "--startup" in sys.argv
    app = QApplication(sys.argv)
    app.setApplicationName(APP)
    app.setQuitOnLastWindowClosed(False)
    # single instance: a second launch just shows the first window
    sock = QLocalSocket(); sock.connectToServer(APP)
    if sock.waitForConnected(300):
        sock.write(b"show"); sock.flush(); sock.waitForBytesWritten(300)
        return
    srv = QLocalServer(); QLocalServer.removeServer(APP); srv.listen(APP)
    w = Main(startup)
    srv.newConnection.connect(lambda: (srv.nextPendingConnection(), w.bring_up()))
    hk = HotkeyFilter(w.toggle); app.installNativeEventFilter(hk)
    if startup:
        boot = w.s["boot"]
        if boot in ("on", "off"):
            w.save(on=boot == "on")
            w.refresh_power()
        log(f"startup run, boot={boot}, lights on={w.s['on']}")
        if not w.s.get("start_in_tray"):
            w.showMinimized()
    else:
        w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
