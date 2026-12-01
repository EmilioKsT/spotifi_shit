"""Loop principal del daemon.

Un solo hilo hace el trabajo (el unico otro es el lector del serial). Cada 100 ms:
drena eventos IR -> vacia acciones acumuladas -> pollea Spotify si toca ->
avanza el scroll si toca -> manda el frame al LCD si cambio.
"""

from __future__ import annotations

import fcntl
import logging
import os
import queue
import signal
import sys
import threading
import time

from .actions import ButtonMap, Dispatcher
from .config import Config, ConfigError
from .display import Display
from .serial_link import SerialLink
from .spotify import (
    NoActiveDevice,
    NotAuthenticated,
    PremiumRequired,
    RateLimited,
    SpotifyClient,
    SpotifyError,
    Unavailable,
)

log = logging.getLogger("consola")

TICK = 0.1
BUTTONS_CHECK_INTERVAL = 2.0
REFRESH_DELAY = 0.5     # tras una accion, repollear a los 0.5s
BACKOFF_FATAL = 30.0    # pausa de polling ante errores que no se arreglan solos
BACKOFF_NETWORK = 5.0


def acquire_lock(path):
    """Candado de instancia unica.

    Dos daemons sobre el mismo puerto se lo roban el uno al otro sin parar
    (pyserial lo reporta como "multiple access on port") y el LCD parpadea.
    Mejor negarse a arrancar y decirlo claro.

    Devuelve el archivo bloqueado (hay que mantenerlo abierto) o None.
    """
    # "a+" y no "w": "w" trunca ANTES del flock, o sea que una segunda
    # instancia borraria el PID de la primera, que es justo lo que hay que
    # poder leer para matarla. Truncamos solo tras ganar el candado.
    handle = open(path, "a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    handle.seek(0)
    handle.truncate()
    handle.write(f"{os.getpid()}\n")
    handle.flush()
    return handle


def read_lock_pid(path):
    try:
        with open(path) as handle:
            return handle.read().strip() or "?"
    except OSError:
        return "?"


def _process_state(pid):
    """Letra de estado de /proc/<pid>/stat: R, S, T (parado), Z, etc."""
    try:
        with open(f"/proc/{pid}/stat") as handle:
            # El nombre va entre parentesis y puede contener espacios, asi que
            # partimos por el ULTIMO parentesis.
            return handle.read().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return ""


def lock_holder_hint(path):
    """Mensaje para cuando otra instancia tiene el candado."""
    pid = read_lock_pid(path)
    if not pid.isdigit():
        return "Ya hay otro daemon corriendo. Cierra la otra terminal."

    if _process_state(pid) == "T":
        # Un proceso parado con Ctrl+Z no atiende señales: el SIGTERM se queda
        # encolado y 'kill' parece no hacer nada, pero el flock sigue tomado.
        return (
            f"Ya hay otro daemon (PID {pid}) SUSPENDIDO con Ctrl+Z. Un proceso parado "
            f"no atiende señales, asi que 'kill {pid}' no hace nada. Reanudalo con "
            f"'kill -CONT {pid}' (procesara el cierre y soltara el puerto), o vuelve "
            f"a su terminal y haz 'fg'."
        )

    return (
        f"Ya hay otro daemon corriendo (PID {pid}). Dos instancias se pelean el puerto "
        f"serie y ninguna funciona bien. Cierra la otra, o matala con: kill {pid}"
    )


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)-18s %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
    )
    # Estas dos son insoportablemente habladoras en DEBUG.
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("spotipy").setLevel(logging.WARNING)


class Daemon:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.stop_event = threading.Event()
        self.inbox: "queue.Queue[dict]" = queue.Queue()

        self.display = Display()
        self.link = SerialLink(cfg.serial_port, cfg.serial_baud, self.inbox)
        self.buttons = ButtonMap(cfg.buttons_file)
        self.spotify = SpotifyClient(cfg)
        self.dispatcher = Dispatcher(
            self.buttons, self.spotify, self.display, cfg, beep=self._beep
        )

        self._last_frame: tuple[str, str] | None = None
        self._last_led: str | None = None
        self._force_resend = False

    # -- salidas hacia el ESP32 -----------------------------------------

    def _beep(self, ms: int, n: int) -> None:
        self.link.send({"type": "beep", "ms": ms, "n": n})

    def _set_led(self, state: str) -> None:
        if state == self._last_led:
            return
        if self.link.send({"type": "led", "state": state}):
            self._last_led = state

    def _push_frame(self) -> None:
        frame = self.display.frame()
        if frame == self._last_frame and not self._force_resend:
            return
        if self.link.send({"type": "lcd", "l1": frame[0], "l2": frame[1]}):
            self._last_frame = frame
            self._force_resend = False
        else:
            # Sin puerto: olvidamos el ultimo frame para repintar al reconectar.
            self._last_frame = None

    # -- entrada desde el ESP32 -----------------------------------------

    def _drain_inbox(self) -> None:
        while True:
            try:
                msg = self.inbox.get_nowait()
            except queue.Empty:
                return

            kind = msg.get("type")
            if kind == "ir":
                code = msg.get("code")
                if not code:
                    log.warning("Evento ir sin 'code': %s", msg)
                    continue
                log.info("IR %s (proto=%s bits=%s)", code, msg.get("proto"), msg.get("bits"))
                self.dispatcher.handle_ir(code)
            elif kind == "hello":
                log.info("ESP32 saluda (fw=%s). Repintando LCD.", msg.get("fw"))
                self._force_resend = True
                self._last_led = None
            elif kind == "log":
                log.info("[esp32] %s", msg.get("msg"))
            elif kind == "_connected":
                self._force_resend = True
                self._last_led = None
            elif kind == "_disconnected":
                self._last_frame = None
                self._last_led = None
            else:
                log.debug("Mensaje ignorado del ESP32: %s", msg)

    # -- polling de Spotify ----------------------------------------------

    def _poll(self) -> float:
        """Refresca la pantalla base. Devuelve cuantos segundos pausar el polling."""
        try:
            state = self.spotify.state(force=True)
        except RateLimited as exc:
            log.warning("429 al consultar el estado: pausando el poll %.0fs", exc.retry_after)
            return exc.retry_after
        except PremiumRequired as exc:
            log.error("%s", exc)
            self.display.set_base("Cuenta sin", "Premium")
            return BACKOFF_FATAL
        except NotAuthenticated as exc:
            log.error("%s", exc)
            self.display.set_base("Sin autorizar", "consola.login")
            return BACKOFF_FATAL
        except NoActiveDevice:
            self.display.set_base("Sin dispositivo", "Abre Spotify")
            self._set_led("off")
            return 0.0
        except Unavailable as exc:
            log.warning("%s", exc)
            self.display.set_base("Spotify", "sin conexion")
            return BACKOFF_NETWORK
        except SpotifyError as exc:
            log.error("Error consultando el estado: %s", exc)
            self.display.set_base("Error Spotify", "ver log")
            return BACKOFF_NETWORK

        if state is None:
            self.display.set_base("Sin dispositivo", "Abre Spotify")
            self._set_led("off")
            return 0.0

        if state.playing:
            self.display.set_base(state.track, state.artist)
        else:
            self.display.set_base(state.track or "Pausado", "Pausado")
        self._set_led("on" if state.playing else "off")
        return 0.0

    # -- loop --------------------------------------------------------------

    def run(self) -> int:
        log.info(
            "Consola de medios lista. Puerto %s @ %d, %d botones mapeados en %s",
            self.cfg.serial_port, self.cfg.serial_baud, len(self.buttons), self.cfg.buttons_file.name,
        )
        self.display.set_base("Consola lista", "Conectando...")
        self.link.start()

        now = time.monotonic()
        next_poll = now
        next_scroll = now
        next_buttons_check = now
        poll_paused_until = 0.0

        try:
            while not self.stop_event.is_set():
                now = time.monotonic()

                self._drain_inbox()
                self.dispatcher.tick()

                if now >= next_buttons_check:
                    next_buttons_check = now + BUTTONS_CHECK_INTERVAL
                    self.buttons.refresh_if_changed()

                if self.dispatcher.refresh_requested:
                    self.dispatcher.refresh_requested = False
                    next_poll = min(next_poll, now + REFRESH_DELAY)

                if now >= next_poll and now >= poll_paused_until:
                    pause = self._poll()
                    now = time.monotonic()
                    next_poll = now + self.cfg.poll_interval
                    if pause:
                        poll_paused_until = now + pause

                if now >= next_scroll:
                    next_scroll = now + self.cfg.scroll_interval
                    self.display.tick()

                self._push_frame()
                self.stop_event.wait(TICK)
        finally:
            log.info("Cerrando el puerto serie")
            self.link.send({"type": "lcd", "l1": "Consola apagada", "l2": ""})
            self.link.send({"type": "led", "state": "off"})
            self.link.stop()

        return 0


def _install_signal_handlers(stop_event: threading.Event) -> None:
    def handler(signum, _frame):
        log.info("Senal %s recibida, cerrando limpiamente", signal.Signals(signum).name)
        stop_event.set()

    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)


def main() -> int:
    try:
        cfg = Config.load()
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 1

    setup_logging(cfg.log_level)

    lock_path = cfg.token_cache.parent / ".consola.lock"
    lock = acquire_lock(lock_path)
    if lock is None:
        log.error("%s", lock_holder_hint(lock_path))
        return 1

    try:
        daemon = Daemon(cfg)
    except NotAuthenticated as exc:
        log.error("%s", exc)
        return 1
    except FileNotFoundError as exc:
        log.error("Falta un archivo: %s", exc)
        return 1
    except ValueError as exc:
        log.error("buttons.json invalido: %s", exc)
        return 1

    _install_signal_handlers(daemon.stop_event)
    return daemon.run()


if __name__ == "__main__":
    raise SystemExit(main())
