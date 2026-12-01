"""Enlace serial con el ESP32: hilo lector + reconexion con backoff exponencial.

El hilo lector empuja dicts ya parseados a una `queue.Queue`. Ademas de los
mensajes del firmware, inyecta dos eventos internos para que el loop principal
sepa cuando repintar el LCD:

    {"type": "_connected"}      puerto abierto (o reabierto)
    {"type": "_disconnected"}   puerto caido

Cualquier linea que no sea JSON valido se descarta a nivel DEBUG, asi que los
`Serial.println()` de debug del firmware y el boot log de la ROM del ESP32 no
rompen nada.
"""

from __future__ import annotations

import json
import logging
import queue
import random
import threading
import time

import serial

log = logging.getLogger(__name__)

READ_TIMEOUT = 1.0
BACKOFF_BASE = 0.5
BACKOFF_MAX = 30.0
# Tras abrir el puerto el ESP32 se resetea (DTR/RTS), le damos un respiro
# antes de vaciar el buffer de entrada.
OPEN_SETTLE = 0.2


class SerialLink:
    def __init__(
        self,
        port: str,
        baud: int,
        inbox: "queue.Queue[dict]",
        *,
        timeout: float = READ_TIMEOUT,
        backoff_base: float = BACKOFF_BASE,
        backoff_max: float = BACKOFF_MAX,
    ) -> None:
        self._port = port
        self._baud = baud
        self._inbox = inbox
        self._timeout = timeout
        self._backoff_base = backoff_base
        self._backoff_max = backoff_max

        self._ser: serial.Serial | None = None
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._open_warned = False

    # -- ciclo de vida -------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="serial-reader", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=self._timeout + 1.0)
        self._close()

    @property
    def connected(self) -> bool:
        with self._lock:
            return self._ser is not None

    # -- escritura -----------------------------------------------------

    def send(self, msg: dict) -> bool:
        """Manda una linea JSON. Devuelve False si el puerto no esta disponible."""
        line = json.dumps(msg, ensure_ascii=True, separators=(",", ":")) + "\n"
        data = line.encode("ascii", errors="replace")
        with self._lock:
            if self._ser is None:
                return False
            try:
                self._ser.write(data)
                self._ser.flush()
            except (serial.SerialException, OSError) as exc:
                log.warning("Fallo escribiendo al serial: %s", exc)
                self._close()
                return False
        log.debug("-> %s", line.strip())
        return True

    # -- hilo lector ---------------------------------------------------

    def _run(self) -> None:
        backoff = self._backoff_base
        while not self._stop.is_set():
            if self._ser is None:
                if self._open():
                    backoff = self._backoff_base
                    continue
                # Jitter para no martillear el bus en un patron exacto.
                self._stop.wait(backoff + random.uniform(0.0, backoff * 0.25))
                backoff = min(backoff * 2.0, self._backoff_max)
                continue

            try:
                raw = self._ser.readline()
            except (serial.SerialException, OSError, TypeError) as exc:
                log.warning("Serial caido durante la lectura: %s", exc)
                self._close()
                continue

            if raw:
                self._handle_line(raw)

    def _open(self) -> bool:
        try:
            ser = serial.Serial(self._port, self._baud, timeout=self._timeout)
        except (serial.SerialException, OSError) as exc:
            # Solo avisamos la primera vez: si desenchufas el ESP32 diez minutos
            # no queremos 1200 lineas de log identicas.
            if not self._open_warned:
                log.warning("No se pudo abrir %s (%s). Reintentando en segundo plano.", self._port, exc)
                self._open_warned = True
            else:
                log.debug("Reintento fallido en %s: %s", self._port, exc)
            return False

        time.sleep(OPEN_SETTLE)
        try:
            ser.reset_input_buffer()
        except (serial.SerialException, OSError):
            pass

        with self._lock:
            self._ser = ser
        self._open_warned = False
        log.info("Serial conectado en %s @ %d baudios", self._port, self._baud)
        self._inbox.put({"type": "_connected"})
        return True

    def _close(self) -> None:
        with self._lock:
            ser, self._ser = self._ser, None
        if ser is None:
            return
        try:
            ser.close()
        except (serial.SerialException, OSError):
            pass
        log.warning("Serial desconectado de %s", self._port)
        self._inbox.put({"type": "_disconnected"})

    def _handle_line(self, raw: bytes) -> None:
        line = raw.decode("utf-8", errors="replace").strip()
        if not line:
            return
        try:
            msg = json.loads(line)
        except ValueError:
            log.debug("Linea no-JSON descartada: %r", line[:120])
            return
        if not isinstance(msg, dict) or "type" not in msg:
            log.debug("JSON sin 'type' descartado: %r", line[:120])
            return
        log.debug("<- %s", line)
        self._inbox.put(msg)
