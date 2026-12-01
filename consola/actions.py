"""De un codigo IR a una accion de Spotify.

El mapeo vive en buttons.json y se recarga solo si el archivo cambia: puedes
anadir botones con el daemon corriendo.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
import time

from .display import Display, volume_bar
from .spotify import (
    REPEAT_LABEL,
    NoActiveDevice,
    NotAuthenticated,
    PremiumRequired,
    RateLimited,
    SpotifyError,
    VolumeNotSupported,
)

log = logging.getLogger(__name__)

# El protocolo NEC manda este codigo mientras mantienes el boton pulsado.
NEC_REPEAT = "0xFFFFFFFF"

DEBOUNCE_S = 0.25          # el mismo codigo dos veces mas rapido que esto = rebote
REPEAT_MIN_INTERVAL_S = 0.2  # techo de 5 repeticiones por segundo
REPEAT_WINDOW_S = 1.0      # si dejas de pulsar mas de esto, se corta la repeticion
COALESCE_S = 0.25          # espera antes de mandar volumen/seek acumulado

ACTIONS = (
    "play_pause",
    "next_track",
    "prev_track",
    "volume_up",
    "volume_down",
    "toggle_shuffle",
    "cycle_repeat",
    "save_current_track",
    "seek_forward",
    "seek_backward",
)

# Solo estas se repiten al mantener pulsado. Sin esto, dejar el dedo en el boton
# de volumen te dispara veinte skips.
REPEATABLE = frozenset({"volume_up", "volume_down", "seek_forward", "seek_backward"})

# Tras estas conviene repollear enseguida: la API tarda en reflejar el cambio.
NEEDS_REFRESH = frozenset(
    {"play_pause", "next_track", "prev_track", "seek_forward", "seek_backward"}
)


def normalize_code(code: object) -> str:
    """'ff6897', '0xFF6897', '0x00FF6897' -> '0xFF6897'."""
    text = str(code).strip().upper()
    if text.startswith("0X"):
        text = text[2:]
    text = text.lstrip("0") or "0"
    return "0x" + text


class ButtonMap:
    """buttons.json, normalizado y con recarga en caliente."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._map: dict[str, str] = {}
        self._mtime: float | None = None
        self.reload()

    def reload(self) -> None:
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"{self.path} debe ser un objeto JSON {{codigo: accion}}")

        mapping: dict[str, str] = {}
        for code, action in raw.items():
            if code.startswith("_"):
                continue  # claves de comentario, JSON no tiene comentarios
            if action not in ACTIONS:
                log.warning(
                    "%s: accion desconocida %r para %s (ignorada). Validas: %s",
                    self.path.name, action, code, ", ".join(ACTIONS),
                )
                continue
            mapping[normalize_code(code)] = action

        self._map = mapping
        try:
            self._mtime = self.path.stat().st_mtime
        except OSError:
            self._mtime = None

    def refresh_if_changed(self) -> bool:
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            return False
        if mtime == self._mtime:
            return False
        try:
            self.reload()
        except (OSError, ValueError) as exc:
            log.error("No se pudo recargar %s: %s (sigo con el mapeo anterior)", self.path, exc)
            self._mtime = mtime
            return False
        log.info("%s recargado: %d botones", self.path.name, len(self._map))
        return True

    def lookup(self, code: object) -> str | None:
        return self._map.get(normalize_code(code))

    def __len__(self) -> int:
        return len(self._map)


class Dispatcher:
    """Traduce codigos IR a llamadas de Spotify y pinta el overlay del LCD."""

    def __init__(self, buttons: ButtonMap, spotify, display: Display, config, *, beep=None, clock=time.monotonic) -> None:
        self.buttons = buttons
        self.spotify = spotify
        self.display = display
        self.cfg = config
        self._beep_fn = beep
        self._clock = clock

        self._last_code: str | None = None
        self._last_code_at = 0.0
        self._last_action: str | None = None
        self._last_action_at = 0.0

        self._pending_volume: int | None = None
        self._pending_volume_at = 0.0
        self._pending_seek_ms = 0
        self._pending_seek_at = 0.0
        self._volume_warned_device: str | None = None

        self.refresh_requested = False

    # -- entrada ---------------------------------------------------------

    def handle_ir(self, code: object) -> None:
        now = self._clock()
        normalized = normalize_code(code)

        if normalized == NEC_REPEAT:
            self._handle_repeat(now)
            return

        if normalized == self._last_code and (now - self._last_code_at) < DEBOUNCE_S:
            log.debug("Rebote ignorado: %s", normalized)
            return
        self._last_code = normalized
        self._last_code_at = now

        action = self.buttons.lookup(normalized)
        if action is None:
            log.warning(
                'Codigo IR sin asignar: %s   ->   pega esto en %s:   "%s": "play_pause",',
                normalized, self.buttons.path.name, normalized,
            )
            self.display.show_overlay("Sin asignar", normalized)
            self._beep(60, 2)
            return

        self._run(action, now)

    def _handle_repeat(self, now: float) -> None:
        if self._last_action not in REPEATABLE:
            return
        since = now - self._last_action_at
        if since > REPEAT_WINDOW_S or since < REPEAT_MIN_INTERVAL_S:
            return
        self._run(self._last_action, now, repeat=True)

    def tick(self) -> None:
        """Vacia el volumen y el seek acumulados cuando dejas de pulsar."""
        now = self._clock()

        if self._pending_volume is not None and (now - self._pending_volume_at) >= COALESCE_S:
            target, self._pending_volume = self._pending_volume, None
            self._guard(lambda: self.spotify.set_volume(target), "volumen")

        if self._pending_seek_ms and (now - self._pending_seek_at) >= COALESCE_S:
            delta, self._pending_seek_ms = self._pending_seek_ms, 0
            self._guard(lambda: self.spotify.seek_relative(delta), "seek")
            self.refresh_requested = True

    # -- ejecucion -------------------------------------------------------

    def _run(self, action: str, now: float, *, repeat: bool = False) -> None:
        self._last_action = action
        self._last_action_at = now

        handler = getattr(self, f"_do_{action}", None)
        if handler is None:
            log.error("Accion %r sin implementacion", action)
            return

        if not self._guard(lambda: handler(now), action):
            return
        if action in NEEDS_REFRESH:
            self.refresh_requested = True
        if not repeat:
            self._beep(40, 1)

    def _guard(self, call, what: str) -> bool:
        """Ejecuta `call` traduciendo cualquier fallo de Spotify a una pantalla."""
        try:
            call()
        except NoActiveDevice:
            log.warning("%s: no hay dispositivo activo", what)
            self.display.show_overlay("Sin dispositivo", "Abre Spotify")
            self._beep(80, 3)
        except VolumeNotSupported as exc:
            log.warning("%s", exc)
            self.display.show_overlay("Volumen", "No soportado")
            self._beep(80, 2)
        except PremiumRequired as exc:
            log.error("%s", exc)
            self.display.show_overlay("Cuenta sin", "Premium")
            self._beep(80, 3)
        except NotAuthenticated as exc:
            log.error("%s", exc)
            self.display.show_overlay("Sin autorizar", "consola.login")
            self._beep(80, 3)
        except RateLimited as exc:
            log.warning("%s en %s", exc, what)
            self.display.show_overlay("Espera", f"{exc.retry_after:.0f}s (429)")
            self._beep(80, 3)
        except SpotifyError as exc:
            log.error("Fallo en %s: %s", what, exc)
            self.display.show_overlay("Error Spotify", what)
            self._beep(80, 3)
        else:
            return True
        return False

    def _beep(self, ms: int, n: int) -> None:
        if self._beep_fn is not None:
            self._beep_fn(ms, n)

    # -- handlers --------------------------------------------------------

    def _do_play_pause(self, now: float) -> None:
        playing = self.spotify.toggle_play()
        state = self.spotify.state()
        title = state.track if state else ""
        self.display.show_overlay("Reproduciendo" if playing else "Pausado", title)

    def _do_next_track(self, now: float) -> None:
        self.spotify.next_track()
        self.display.show_overlay("Siguiente", ">>")

    def _do_prev_track(self, now: float) -> None:
        self.spotify.prev_track()
        self.display.show_overlay("Anterior", "<<")

    def _do_volume_up(self, now: float) -> None:
        self._queue_volume(+self.cfg.volume_step, now)

    def _do_volume_down(self, now: float) -> None:
        self._queue_volume(-self.cfg.volume_step, now)

    def _queue_volume(self, delta: int, now: float) -> None:
        state = self.spotify.state()

        # Telefonos y reproductor web no dejan tocar el volumen por API. Lo
        # decimos en vez de pintar una barra optimista que nunca va a cumplirse.
        if state is not None and not state.supports_volume:
            if self._volume_warned_device != state.device:
                self._volume_warned_device = state.device
                log.warning(
                    "El dispositivo activo (%s) no permite cambiar el volumen por API. "
                    "Pasa la reproduccion a la app de escritorio para controlarlo.",
                    state.device,
                )
            self.display.show_overlay("Volumen", "No soportado")
            return

        base = self._pending_volume
        if base is None:
            base = self.spotify.volume
        if base is None:
            base = state.volume if state and state.volume is not None else 50
        target = max(0, min(100, int(base) + delta))
        self._pending_volume = target
        self._pending_volume_at = now
        # El LCD se actualiza ya; la llamada real sale en tick().
        self.display.show_overlay("Volumen", volume_bar(target))

    def _do_seek_forward(self, now: float) -> None:
        self._queue_seek(+self.cfg.seek_step_ms, now)

    def _do_seek_backward(self, now: float) -> None:
        self._queue_seek(-self.cfg.seek_step_ms, now)

    def _queue_seek(self, delta_ms: int, now: float) -> None:
        self._pending_seek_ms += delta_ms
        self._pending_seek_at = now
        seconds = int(self._pending_seek_ms / 1000)
        self.display.show_overlay("Avanzar" if delta_ms > 0 else "Retroceder", f"{seconds:+d}s")

    def _do_toggle_shuffle(self, now: float) -> None:
        enabled = self.spotify.toggle_shuffle()
        self.display.show_overlay("Aleatorio", "Activado" if enabled else "Desactivado")

    def _do_cycle_repeat(self, now: float) -> None:
        mode = self.spotify.cycle_repeat()
        self.display.show_overlay("Repetir", REPEAT_LABEL.get(mode, mode))

    def _do_save_current_track(self, now: float) -> None:
        saved, title = self.spotify.toggle_saved()
        self.display.show_overlay("Guardada" if saved else "Quitada", title)
