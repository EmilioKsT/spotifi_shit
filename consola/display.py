"""Formateo de texto para un LCD 16x2 (HD44780 por I2C).

Todo lo que sale de aqui va listo para pintar: ASCII puro, exactamente 16
caracteres por linea. El firmware del ESP32 no hace ninguna logica de texto.
"""

from __future__ import annotations

import time
import unicodedata

LCD_COLS = 16
LCD_ROWS = 2

SCROLL_SEPARATOR = "   ~   "
SCROLL_HOLD_TICKS = 4
OVERLAY_TTL = 2.0

# El HD44780 solo tiene ASCII. NFKD resuelve tildes y la enye, pero no
# descompone estos, asi que van a mano.
_MANUAL = {
    "ß": "ss", "æ": "ae", "Æ": "AE", "ø": "o", "Ø": "O",
    "œ": "oe", "Œ": "OE", "đ": "d", "Đ": "D", "ł": "l", "Ł": "L",
    "“": "'", "”": "'", "‘": "'", "’": "'",
    # Ni comillas dobles ni barras invertidas: asi el JSON que sale por el serial
    # nunca lleva secuencias de escape, y el firmware puede parsearlo a mano sin
    # necesitar ArduinoJson.
    '"': "'", "\\": "/",
    "–": "-", "—": "-", "…": "...", "•": "*",
    "×": "x", " ": " ",
}


def to_ascii(text: object) -> str:
    """Translitera a ASCII imprimible. 'Beyonce', 'Nina', y '?' para lo que no tenga equivalente."""
    if text is None:
        return ""
    out: list[str] = []
    for ch in str(text):
        if ch in _MANUAL:
            out.append(_MANUAL[ch])
            continue
        code = ord(ch)
        if code < 32 or code == 127:
            out.append(" ")
            continue
        if code < 128:
            out.append(ch)
            continue
        decomposed = unicodedata.normalize("NFKD", ch)
        stripped = "".join(
            c for c in decomposed if not unicodedata.combining(c) and 32 <= ord(c) < 128
        )
        out.append(stripped if stripped else "?")
    return "".join(out)


def fit(text: object, cols: int = LCD_COLS) -> str:
    """ASCII, recortado a `cols` y rellenado con espacios hasta `cols`."""
    return to_ascii(text).strip()[:cols].ljust(cols)


def volume_bar(percent: int, blocks: int = 10, cols: int = LCD_COLS) -> str:
    """'[####------] 40%'. En 100% quita el espacio para no pasarse de 16."""
    pct = max(0, min(100, int(percent)))
    filled = min(blocks, int(pct * blocks / 100 + 0.5))
    bar = "#" * filled + "-" * (blocks - filled)
    out = f"[{bar}] {pct}%"
    if len(out) > cols:
        out = f"[{bar}]{pct}%"
    return out


class LineScroller:
    """Una linea del LCD. Si el texto cabe se queda quieto; si no, desplaza
    un caracter por tick, en bucle, con una pausa al volver al principio."""

    def __init__(
        self,
        text: object = "",
        cols: int = LCD_COLS,
        separator: str = SCROLL_SEPARATOR,
        hold: int = SCROLL_HOLD_TICKS,
    ) -> None:
        self.cols = cols
        self.separator = separator
        self.hold_ticks = hold
        self._text = ""
        self._loop = ""
        self._offset = 0
        self._hold = hold
        self.set_text(text)

    @property
    def text(self) -> str:
        return self._text

    @property
    def scrolling(self) -> bool:
        return len(self._text) > self.cols

    def set_text(self, text: object) -> bool:
        """Devuelve True si el texto cambio (y por tanto se reinicio el scroll)."""
        value = to_ascii(text).strip()
        if value == self._text:
            return False
        self._text = value
        self._loop = value + self.separator if len(value) > self.cols else value
        self._offset = 0
        self._hold = self.hold_ticks
        return True

    def tick(self) -> None:
        if not self.scrolling:
            return
        if self._hold > 0:
            self._hold -= 1
            return
        self._offset = (self._offset + 1) % len(self._loop)
        if self._offset == 0:
            self._hold = self.hold_ticks

    def render(self) -> str:
        if not self.scrolling:
            return self._text.ljust(self.cols)
        doubled = self._loop + self._loop
        return doubled[self._offset : self._offset + self.cols]


class Display:
    """Dos capas: la base (que sonando ahora) y un overlay temporal
    (volumen, shuffle, 'Sin asignar', errores) que caduca solo."""

    def __init__(self, cols: int = LCD_COLS, clock=time.monotonic) -> None:
        self.cols = cols
        self._clock = clock
        self._l1 = LineScroller(cols=cols)
        self._l2 = LineScroller(cols=cols)
        self._overlay: tuple[str, str] | None = None
        self._overlay_until = 0.0

    def set_base(self, l1: object, l2: object = "") -> bool:
        changed_1 = self._l1.set_text(l1)
        changed_2 = self._l2.set_text(l2)
        return changed_1 or changed_2

    def show_overlay(self, l1: object, l2: object = "", ttl: float = OVERLAY_TTL) -> None:
        self._overlay = (fit(l1, self.cols), fit(l2, self.cols))
        self._overlay_until = self._clock() + ttl

    def clear_overlay(self) -> None:
        self._overlay = None
        self._overlay_until = 0.0

    @property
    def overlay_active(self) -> bool:
        return self._overlay is not None and self._clock() < self._overlay_until

    def tick(self) -> tuple[str, str]:
        """Un paso de reloj de scroll: caduca el overlay y avanza las lineas base."""
        if self._overlay is not None and self._clock() >= self._overlay_until:
            self._overlay = None
        if self._overlay is None:
            self._l1.tick()
            self._l2.tick()
        return self.frame()

    def frame(self) -> tuple[str, str]:
        """Las dos lineas tal cual hay que mandarlas al LCD."""
        if self.overlay_active:
            return self._overlay  # type: ignore[return-value]
        return (self._l1.render(), self._l2.render())
