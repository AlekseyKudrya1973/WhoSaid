"""Цвета и палитра WhoSaid — та же тёмная тема, что у KeyFlows."""
BG_TOP = "#1c2027"
BG_BOTTOM = "#101216"
BG = BG_BOTTOM
PANEL = "#1e2127"
PANEL2 = "#262b33"
TEXT = "#e6e9ee"
MUTED = "#8b929b"
ACCENT = "#e8801e"
ACCENT_HOVER = "#f59b3d"
STOP_COLOR = "#b23b3b"
STOP_HOVER = "#cc4a4a"
BORDER = "#39404b"
BLUE = "#4aa3ff"
GREEN = "#3ecf6a"
ORANGE = "#f09030"
DIM = "#5a616b"
EQ_BANDS = tuple(25 * (2 ** (i / 4)) for i in range(40))   # 40 полос, шаг 1/4 октавы


def rgba(hex_colour: str, alpha: float) -> str:
    """Полупрозрачный цвет для заливок на Canvas."""
    rgb = tuple(int(hex_colour[i:i + 2], 16) for i in (1, 3, 5))
    return "#%02x%02x%02x" % tuple(int(channel * alpha + bg * (1 - alpha))
                                   for channel, bg in zip(rgb, (30, 33, 39)))
