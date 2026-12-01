"""Carga y validacion del .env.

Falla temprano y con un mensaje que dice exactamente que arreglar: es un daemon,
no queremos descubrir a los 20 minutos que faltaba una variable.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Los cinco scopes que necesitan las acciones soportadas.
SCOPES = (
    "user-modify-playback-state "
    "user-read-playback-state "
    "user-read-currently-playing "
    "user-library-modify "
    "user-library-read"
)

_LOG_LEVELS = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"}


class ConfigError(Exception):
    """El .env esta incompleto o tiene valores invalidos."""


@dataclass(frozen=True)
class Config:
    client_id: str
    client_secret: str
    redirect_uri: str
    serial_port: str
    serial_baud: int
    log_level: str
    volume_step: int
    seek_step_ms: int
    poll_interval: float
    scroll_interval: float
    token_cache: Path
    buttons_file: Path

    @classmethod
    def load(cls, env_file: Path | str | None = None, *, require_credentials: bool = True) -> "Config":
        env_path = Path(env_file) if env_file else PROJECT_ROOT / ".env"
        load_dotenv(env_path, override=False)

        problems: list[str] = []

        def required(name: str) -> str:
            value = (os.getenv(name) or "").strip()
            if not value and require_credentials:
                problems.append(f"  {name} esta vacio o no existe en {env_path}")
            return value

        def as_int(name: str, default: int, lo: int, hi: int) -> int:
            raw = (os.getenv(name) or "").strip()
            if not raw:
                return default
            try:
                value = int(raw)
            except ValueError:
                problems.append(f"  {name}={raw!r} no es un entero")
                return default
            if not lo <= value <= hi:
                problems.append(f"  {name}={value} fuera de rango ({lo}..{hi})")
                return default
            return value

        def as_float(name: str, default: float, lo: float, hi: float) -> float:
            raw = (os.getenv(name) or "").strip()
            if not raw:
                return default
            try:
                value = float(raw)
            except ValueError:
                problems.append(f"  {name}={raw!r} no es un numero")
                return default
            if not lo <= value <= hi:
                problems.append(f"  {name}={value} fuera de rango ({lo}..{hi})")
                return default
            return value

        def as_path(name: str, default: str) -> Path:
            raw = (os.getenv(name) or "").strip() or default
            path = Path(raw).expanduser()
            return path if path.is_absolute() else (PROJECT_ROOT / path)

        client_id = required("SPOTIFY_CLIENT_ID")
        client_secret = required("SPOTIFY_CLIENT_SECRET")
        redirect_uri = (os.getenv("SPOTIFY_REDIRECT_URI") or "").strip()
        if not redirect_uri:
            redirect_uri = "http://127.0.0.1:8888/callback"

        serial_port = (os.getenv("SERIAL_PORT") or "/dev/ttyUSB0").strip()
        serial_baud = as_int("SERIAL_BAUD", 115200, 300, 4_000_000)

        log_level = (os.getenv("LOG_LEVEL") or "INFO").strip().upper()
        if log_level not in _LOG_LEVELS:
            problems.append(f"  LOG_LEVEL={log_level!r} no es valido ({', '.join(sorted(_LOG_LEVELS))})")
            log_level = "INFO"

        config = cls(
            client_id=client_id,
            client_secret=client_secret,
            redirect_uri=redirect_uri,
            serial_port=serial_port,
            serial_baud=serial_baud,
            log_level=log_level,
            volume_step=as_int("VOLUME_STEP", 5, 1, 50),
            seek_step_ms=as_int("SEEK_STEP_MS", 10_000, 1_000, 300_000),
            poll_interval=as_float("POLL_INTERVAL", 3.0, 1.0, 60.0),
            scroll_interval=as_float("SCROLL_INTERVAL", 0.4, 0.1, 5.0),
            token_cache=as_path("TOKEN_CACHE", ".spotify-token.json"),
            buttons_file=as_path("BUTTONS_FILE", "buttons.json"),
        )

        if problems:
            raise ConfigError(
                "Configuracion invalida:\n"
                + "\n".join(problems)
                + f"\n\nCopia .env.example a {env_path} y rellenalo."
            )
        return config
