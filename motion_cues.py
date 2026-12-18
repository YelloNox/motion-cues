#!/usr/bin/env python3
"""
Vehicle Motion Cues for Linux
Reduces transport/motion sickness by showing animated dots at screen edges.

Works WITHOUT a compositor. Uses X11 ShapeBounding (via Qt's setMask) so the
window is physically cut to only the dot shapes — no transparency needed.
Mouse clicks pass through everywhere via X11 ShapeInput (empty region).

Quit: right-click the tray icon → Quit,  or  Ctrl-C in the terminal.

Requirements: pip install PyQt6   (or PyQt5)
"""

import ctypes
import os
import random
import signal
import sys

# The X11 tricks below (always-on-top, window masks, click-through) don't work
# on native Wayland windows, so under a Wayland session we run through XWayland
# instead, which restores all of them.
#
# Force the X11 platform under Wayland. Hiding WAYLAND_DISPLAY too: if Qt still
# sees the Wayland socket it treats the session as Wayland and skips the X11
# window properties (always-on-top, tool-window type) that KWin needs to keep
# the overlay above other windows.
WAYLAND_SESSION = os.environ.get("XDG_SESSION_TYPE") == "wayland"
if WAYLAND_SESSION and os.environ.get("QT_QPA_PLATFORM") is None:
    if os.environ.get("DISPLAY"):
        os.environ["QT_QPA_PLATFORM"] = "xcb"
        os.environ.pop("WAYLAND_DISPLAY", None)
    elif os.path.exists("/usr/bin/Xwayland"):
        os.environ["QT_QPA_PLATFORM"] = "xcb:x11fallback"

# ON_WAYLAND reflects the platform Qt will actually use (after the override
# above), not the session type — otherwise we'd wrongly take the Wayland
# branch and skip the X11 window flags and click-through.
ON_WAYLAND = os.environ.get("QT_QPA_PLATFORM", "").startswith("wayland")

# ---------------------------------------------------------------------------
# Qt shim — PyQt6 first, PyQt5 fallback
# ---------------------------------------------------------------------------
try:
    from PyQt6.QtCore import Qt, QTimer, QPointF
    from PyQt6.QtGui import QAction, QColor, QIcon, QPainter, QPixmap, QRegion, QLinearGradient, QRadialGradient, QPen, QBrush
    from PyQt6.QtWidgets import QApplication, QMenu, QSystemTrayIcon, QWidget

    Qt_Frameless   = Qt.WindowType.FramelessWindowHint
    Qt_AlwaysOnTop = Qt.WindowType.WindowStaysOnTopHint
    Qt_Tool        = Qt.WindowType.Tool
    Qt_NoFocus     = Qt.WindowType.WindowDoesNotAcceptFocus
    Hint_AA        = QPainter.RenderHint.Antialiasing
    NoPen          = Qt.PenStyle.NoPen
    Pen_Solid      = Qt.PenStyle.SolidLine
    Cap_Flat       = Qt.PenCapStyle.FlatCap
    Reg_Ellipse    = QRegion.RegionType.Ellipse

    def app_exec(a: QApplication) -> int:
        return a.exec()

except ImportError:
    try:
        from PyQt5.QtCore import Qt, QTimer, QPointF  # type: ignore[assignment]
        from PyQt5.QtGui import (  # type: ignore[assignment]
            QColor,
            QIcon,
            QPainter,
            QPixmap,
            QRegion,
            QLinearGradient,
            QRadialGradient,
            QPen,
            QBrush,
        )
        from PyQt5.QtWidgets import (  # type: ignore[assignment]
            QAction,
            QApplication,
            QMenu,
            QSystemTrayIcon,
            QWidget,
        )

        Qt_Frameless   = Qt.FramelessWindowHint
        Qt_AlwaysOnTop = Qt.WindowStaysOnTopHint
        Qt_Tool        = Qt.Tool
        Qt_NoFocus     = Qt.WindowDoesNotAcceptFocus
        Hint_AA        = QPainter.Antialiasing
        NoPen          = Qt.NoPen
        Pen_Solid      = Qt.SolidLine
        Cap_Flat       = Qt.FlatCap
        Reg_Ellipse    = QRegion.Ellipse

        def app_exec(a: QApplication) -> int:  # type: ignore[misc]
            return a.exec_()

    except ImportError:
        sys.exit("PyQt6 or PyQt5 is required.  Install: pip install PyQt6")

# ---------------------------------------------------------------------------
# X11: make the window receive no mouse/touch events at all (click-through).
# Uses ShapeInput extension — independent from ShapeBounding / setMask.
# ---------------------------------------------------------------------------
def _apply_click_through(win_id: int) -> None:
    if ON_WAYLAND:
        return
    try:
        xlib = ctypes.cdll.LoadLibrary("libX11.so.6")
        xext = ctypes.cdll.LoadLibrary("libXext.so.6")
        # Declare types so ctypes passes a real Display* pointer. Without
        # restype, XOpenDisplay returns a plain int and the pointer gets
        # mangled -> libXext segfaults.
        xlib.XOpenDisplay.restype = ctypes.c_void_p
        xlib.XOpenDisplay.argtypes = [ctypes.c_char_p]
        xext.XShapeCombineRectangles.restype = None
        xext.XShapeCombineRectangles.argtypes = [
            ctypes.c_void_p,      # Display*
            ctypes.c_ulong,       # Window
            ctypes.c_int,         # shape_kind (ShapeInput = 2)
            ctypes.c_int, ctypes.c_int,  # x, y
            ctypes.c_void_p,      # const XRectangle *rectangles (NULL)
            ctypes.c_int,         # nrect
            ctypes.c_int,         # op (ShapeSet = 0)
            ctypes.c_int,         # ordering (Unsorted = 0)
        ]
        xlib.XFlush.argtypes = [ctypes.c_void_p]
        xlib.XCloseDisplay.argtypes = [ctypes.c_void_p]
        dpy = xlib.XOpenDisplay(None)
        if not dpy:
            return
        xext.XShapeCombineRectangles(
            dpy, ctypes.c_ulong(win_id),
            ctypes.c_int(2),    # ShapeInput
            ctypes.c_int(0), ctypes.c_int(0),
            None, ctypes.c_int(0),
            ctypes.c_int(0),    # ShapeSet
            ctypes.c_int(0),    # Unsorted
        )
        xlib.XFlush(dpy)
        xlib.XCloseDisplay(dpy)
    except Exception as e:
        print(f"Warning: click-through not applied ({e})")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
EDGE_WIDTH = 80     # px strip on each side where dots live
DOT_COUNT  = 60
FPS        = 60
BASE_VY    = 0.35   # gentle downward drift = forward-travel feeling
DECAY      = 0.92   # impulse decay rate

# ---------------------------------------------------------------------------
# Dot
# ---------------------------------------------------------------------------
class Dot:
    """A glass-like sphere rendered with gradients, highlights, and reflections."""

    PALETTE = [
        (255, 210, 120),   # warm amber
        (140, 220, 255),   # sky blue
        (190, 255, 175),   # mint green
        (255, 170, 200),   # rose pink
        (210, 180, 255),   # lavender
        (255, 230, 180),   # soft peach
        (170, 255, 240),   # aqua
        (255, 190, 140),   # apricot
    ]

    def __init__(self, sw: int, sh: int):
        self.sw, self.sh = sw, sh
        self._place()

    def _place(self) -> None:
        ew   = EDGE_WIDTH
        edge = random.randint(0, 3)
        if edge == 0:
            self.x = random.uniform(0, self.sw)
            self.y = random.uniform(0, ew)
        elif edge == 1:
            self.x = random.uniform(0, self.sw)
            self.y = random.uniform(self.sh - ew, self.sh)
        elif edge == 2:
            self.x = random.uniform(0, ew)
            self.y = random.uniform(0, self.sh)
        else:
            self.x = random.uniform(self.sw - ew, self.sw)
            self.y = random.uniform(0, self.sh)

        self.r, self.g, self.b = random.choice(self.PALETTE)
        self.size  = random.uniform(10, 20)
        self.alpha = random.uniform(0.75, 1.0)
        self.sfac  = random.uniform(0.65, 1.35)
        # Glass properties
        self.highlight_angle = random.uniform(0, 2 * 3.14159)

    def _on_edge(self) -> bool:
        ew = EDGE_WIDTH
        return not (ew < self.x < self.sw - ew and ew < self.y < self.sh - ew)

    def update(self, vx: float, vy: float) -> None:
        self.x += vx * self.sfac
        self.y += vy * self.sfac
        m = 20
        if (self.x < -m or self.x > self.sw + m
                or self.y < -m or self.y > self.sh + m
                or not self._on_edge()):
            self._place()

    def draw(self, p: QPainter) -> None:
        """
        Draw a translucent glass sphere. Transparency comes from the ARGB
        window (the real desktop shows through the sphere body); lens effects
        are drawn cheaply on top: chromatic-aberration color fringes plus
        concentric refraction rings suggesting distortion.
        """
        cx, cy = self.x, self.y
        r = self.size / 2
        base = self.alpha

        # --- 1. Translucent pastel body: clear center, denser toward the rim ---
        body = QRadialGradient(QPointF(cx, cy), r)
        body.setColorAt(0.0, QColor(self.r, self.g, self.b, int(base * 25)))
        body.setColorAt(0.5, QColor(self.r, self.g, self.b, int(base * 60)))
        body.setColorAt(0.8, QColor(self.r, self.g, self.b, int(base * 110)))
        body.setColorAt(1.0, QColor(self.r, self.g, self.b, int(base * 150)))
        p.setBrush(body)
        p.setPen(NoPen)
        p.drawEllipse(int(cx - r), int(cy - r), int(self.size), int(self.size))

        # --- 2. Distortion: concentric refraction rings (bright center,
        #       compressed toward the edge like a lens) ---
        for frac in (0.30, 0.55, 0.78):
            rr = r * frac
            a = int(base * (95 - 55 * frac))
            p.setBrush(QColor(0, 0, 0, 0))
            p.setPen(QPen(QColor(255, 255, 255, a), 0.7, Pen_Solid, Cap_Flat))
            p.drawEllipse(int(cx - rr), int(cy - rr), int(rr * 2), int(rr * 2))

        # --- 3. Hard glass edges: thin pastel rim + bright inner rim ---
        p.setBrush(QColor(0, 0, 0, 0))
        rim = QColor(
            int(self.r * 0.45),
            int(self.g * 0.45),
            int(self.b * 0.45),
            int(base * 190),
        )
        p.setPen(QPen(rim, 0.6, Pen_Solid, Cap_Flat))
        p.drawEllipse(int(cx - r), int(cy - r), int(self.size), int(self.size))

        inner_r = r * 0.82
        p.setPen(QPen(QColor(250, 250, 250, int(base * 120)), 0.7, Pen_Solid, Cap_Flat))
        p.drawEllipse(int(cx - inner_r), int(cy - inner_r),
                      int(inner_r * 2), int(inner_r * 2))


# ---------------------------------------------------------------------------
# Overlay
# ---------------------------------------------------------------------------
class MotionCuesOverlay(QWidget):

    def __init__(self) -> None:
        super().__init__()
        geom    = QApplication.primaryScreen().geometry()
        self.sw = geom.width()
        self.sh = geom.height()

        # True transparency: use an ARGB visual so the window can blend with
        # whatever is behind it. (The old setMask approach made the window
        # fully opaque and could never show real translucency.)
        self.setWindowFlags(Qt_Frameless | Qt_AlwaysOnTop | Qt_Tool | Qt_NoFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setGeometry(geom)
        self.show()

        # Click-through: set ShapeInput to empty after native handle exists
        if not ON_WAYLAND:
            QTimer.singleShot(150, lambda: _apply_click_through(int(self.winId())))

        self.vx   = 0.0
        self.vy   = BASE_VY
        self.dots = [Dot(self.sw, self.sh) for _ in range(DOT_COUNT)]

        timer = QTimer(self)
        timer.timeout.connect(self._tick)
        timer.start(1000 // FPS)

    def _tick(self) -> None:
        self.vx = self.vx * DECAY
        self.vy = self.vy * DECAY + BASE_VY * (1.0 - DECAY)
        for dot in self.dots:
            dot.update(self.vx, self.vy)

        self.update()

    def paintEvent(self, _event) -> None:  # type: ignore[override]
        p = QPainter(self)
        p.setRenderHint(Hint_AA)
        for dot in self.dots:
            dot.draw(p)
        p.end()

    def push(self, dvx: float = 0.0, dvy: float = 0.0) -> None:
        self.vx += dvx
        self.vy += dvy

# ---------------------------------------------------------------------------
# Tray icon
# ---------------------------------------------------------------------------
def _make_tray(overlay: MotionCuesOverlay) -> QSystemTrayIcon:
    px = QPixmap(22, 22)
    px.fill(QColor(0, 0, 0, 0))
    p = QPainter(px)
    p.setRenderHint(Hint_AA)
    p.setBrush(QColor(100, 200, 255))
    p.setPen(NoPen)
    p.drawEllipse(2, 2, 18, 18)
    p.end()

    tray = QSystemTrayIcon(QIcon(px))
    tray.setToolTip("Vehicle Motion Cues")

    menu = QMenu()
    menu.addSection("Inject motion")
    for label, dvx, dvy in [
        ("↓  Accelerate",  0.0,  5.0),
        ("↑  Brake",       0.0, -5.0),
        ("←  Turn left",   5.0,  0.0),
        ("→  Turn right", -5.0,  0.0),
    ]:
        a = QAction(label)
        a.triggered.connect(lambda _checked=False, x=dvx, y=dvy: overlay.push(x, y))
        menu.addAction(a)
    menu.addSeparator()
    q = QAction("Quit")
    q.triggered.connect(QApplication.quit)
    menu.addAction(q)

    tray.setContextMenu(menu)
    tray.show()
    return tray

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> None:
    app = QApplication(sys.argv)
    app.setApplicationName("Vehicle Motion Cues")
    app.setQuitOnLastWindowClosed(False)

    signal.signal(signal.SIGINT, lambda *_: QApplication.quit())
    # Give Python's signal handler a chance to run every 500 ms
    pulse = QTimer()
    pulse.start(500)
    pulse.timeout.connect(lambda: None)

    overlay = MotionCuesOverlay()
    _tray   = _make_tray(overlay)  # kept alive via reference

    if not QSystemTrayIcon.isSystemTrayAvailable():
        print("No system tray detected — quit with Ctrl-C.")

    print("Vehicle Motion Cues running. Right-click tray icon to quit.")

    sys.exit(app_exec(app))


if __name__ == "__main__":
    main()
