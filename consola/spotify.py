"""Wrapper sobre spotipy con manejo explicito de errores y cache de estado.

Ningun error de la API tumba el proceso: todo sale como una excepcion de la
familia SpotifyError, que el loop principal traduce a una pantalla del LCD.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

import requests
import spotipy
from spotipy.cache_handler import CacheFileHandler
from spotipy.exceptions import SpotifyException
from spotipy.oauth2 import SpotifyOAuth

from .config import SCOPES, Config

log = logging.getLogger(__name__)

REPEAT_CYCLE = ("off", "context", "track")
REPEAT_LABEL = {"off": "Desactivado", "context": "Lista", "track": "Cancion"}

# Un 429 corto lo dormimos aqui mismo; uno largo se lo pasamos al loop para que
# pause el polling en vez de bloquear el manejo de botones.
INLINE_SLEEP_MAX = 2.0
SAVED_CACHE_MAX = 200


class SpotifyError(Exception):
    """Cualquier fallo hablando con Spotify."""


class NotAuthenticated(SpotifyError):
    """No hay token cacheado o el refresh fallo."""


class NoActiveDevice(SpotifyError):
    """404 / 'No active device': no hay donde reproducir."""


class PremiumRequired(SpotifyError):
    """403: la API de reproduccion exige Premium."""


class VolumeNotSupported(SpotifyError):
    """El dispositivo activo no deja cambiar el volumen por API.

    No tiene nada que ver con Premium: pasa con los telefonos (en Android el
    volumen es el del sistema) y con el reproductor web. Spotify lo avisa en
    el campo `supports_volume` de cada dispositivo.
    """


class RateLimited(SpotifyError):
    """429 con un Retry-After demasiado largo para dormirlo aqui."""

    def __init__(self, retry_after: float) -> None:
        self.retry_after = retry_after
        super().__init__(f"Rate limit de Spotify, reintentar en {retry_after:.0f}s")


class Unavailable(SpotifyError):
    """Fallo de red / DNS / timeout."""


@dataclass
class PlaybackState:
    playing: bool = False
    track: str = ""
    artist: str = ""
    album: str = ""
    track_id: str | None = None
    volume: int | None = None
    device: str | None = None
    supports_volume: bool = True
    shuffle: bool = False
    repeat: str = "off"
    progress_ms: int = 0
    duration_ms: int = 0


def _retry_after(exc: SpotifyException) -> float:
    headers = getattr(exc, "headers", None) or {}
    try:
        return max(1.0, float(headers.get("Retry-After", 1)))
    except (TypeError, ValueError):
        return 1.0


class SpotifyClient:
    def __init__(self, config: Config, *, client=None, auth_manager=None, clock=time.monotonic) -> None:
        self.cfg = config
        self._clock = clock
        self._state: PlaybackState | None = None
        self._state_at = 0.0
        self._volume: int | None = None
        self._saved_cache: dict[str, bool] = {}

        if client is not None:
            # Inyeccion para tests.
            self._sp = client
            self._auth = auth_manager
            return

        self._auth = SpotifyOAuth(
            client_id=config.client_id,
            client_secret=config.client_secret,
            redirect_uri=config.redirect_uri,
            scope=SCOPES,
            cache_handler=CacheFileHandler(cache_path=str(config.token_cache)),
            open_browser=False,
        )
        if self._auth.cache_handler.get_cached_token() is None:
            raise NotAuthenticated(
                f"No hay token cacheado en {config.token_cache}. "
                "Autoriza una vez con: python -m consola.login"
            )
        # retries=0 porque el 429 lo manejamos nosotros respetando Retry-After.
        self._sp = spotipy.Spotify(auth_manager=self._auth, requests_timeout=10, retries=0)

    # -- nucleo de llamadas --------------------------------------------

    def _call(self, method: str, *args, _retry: bool = True, **kwargs):
        fn = getattr(self._sp, method)
        try:
            return fn(*args, **kwargs)
        except SpotifyException as exc:
            status = getattr(exc, "http_status", None)
            msg = (getattr(exc, "msg", "") or str(exc)).lower()

            if status == 401 and _retry:
                log.info("401 en %s: refrescando token y reintentando una vez", method)
                self._refresh()
                return self._call(method, *args, _retry=False, **kwargs)

            if status == 403 and "cannot control device volume" in msg:
                raise VolumeNotSupported(
                    "El dispositivo activo no permite cambiar el volumen por API "
                    "(pasa con telefonos y con el reproductor web). Cambia la "
                    "reproduccion a la app de escritorio para controlarlo desde aqui."
                ) from exc

            if status == 403:
                raise PremiumRequired(
                    "403 de Spotify. La API de control de reproduccion solo funciona con "
                    "cuentas Premium; si la tuya lo es, revisa que la app tenga los scopes "
                    "y que tu usuario este en User Management (app en Development mode)."
                ) from exc

            if status == 429:
                delay = _retry_after(exc)
                if _retry and delay <= INLINE_SLEEP_MAX:
                    log.warning("429 en %s: respetando Retry-After de %.0fs", method, delay)
                    time.sleep(delay)
                    return self._call(method, *args, _retry=False, **kwargs)
                raise RateLimited(delay) from exc

            if status == 404 or "no active device" in msg or "player command failed" in msg:
                raise NoActiveDevice("No hay ningun dispositivo activo de Spotify") from exc

            if status == 401:
                raise NotAuthenticated(
                    "401 tras refrescar el token. Vuelve a autorizar: python -m consola.login"
                ) from exc

            raise SpotifyError(f"{method}: HTTP {status} {msg}") from exc

        except requests.RequestException as exc:
            raise Unavailable(f"Fallo de red hablando con Spotify: {exc}") from exc

    def _refresh(self) -> None:
        if self._auth is None:
            raise NotAuthenticated("Cliente sin auth_manager: no se puede refrescar")
        token = self._auth.cache_handler.get_cached_token()
        if not token or not token.get("refresh_token"):
            raise NotAuthenticated(
                "No hay refresh token guardado. Autoriza de nuevo: python -m consola.login"
            )
        try:
            self._auth.refresh_access_token(token["refresh_token"])
        except (SpotifyException, requests.RequestException) as exc:
            raise NotAuthenticated(f"No se pudo refrescar el token: {exc}") from exc

    def _invalidate(self) -> None:
        self._state_at = 0.0

    # -- estado ---------------------------------------------------------

    @property
    def volume(self) -> int | None:
        return self._volume

    def state(self, *, force: bool = False, max_age: float = 1.0) -> PlaybackState | None:
        """Estado de reproduccion. Cacheado para no gastar rate limit al pedo:
        una accion que consulte el estado justo despues del poll reusa el ultimo."""
        now = self._clock()
        if not force and self._state is not None and (now - self._state_at) < max_age:
            return self._state

        raw = self._call("current_playback")
        self._state_at = now

        if not raw:
            # Spotify devuelve 204/None cuando no hay nada activo.
            self._state = None
            return None

        item = raw.get("item") or {}
        device = raw.get("device") or {}
        artists = item.get("artists") or []

        self._state = PlaybackState(
            playing=bool(raw.get("is_playing")),
            track=item.get("name") or "",
            artist=", ".join(a.get("name", "") for a in artists).strip(", "),
            album=(item.get("album") or {}).get("name", ""),
            track_id=item.get("id"),
            volume=device.get("volume_percent"),
            device=device.get("name"),
            supports_volume=bool(device.get("supports_volume", True)),
            shuffle=bool(raw.get("shuffle_state")),
            repeat=raw.get("repeat_state") or "off",
            progress_ms=raw.get("progress_ms") or 0,
            duration_ms=item.get("duration_ms") or 0,
        )
        if self._state.volume is not None:
            self._volume = self._state.volume
        return self._state

    def _require_state(self) -> PlaybackState:
        state = self.state()
        if state is None:
            raise NoActiveDevice("No hay ningun dispositivo activo de Spotify")
        return state

    # -- acciones -------------------------------------------------------

    def toggle_play(self) -> bool:
        state = self._require_state()
        if state.playing:
            self._call("pause_playback")
            state.playing = False
        else:
            self._call("start_playback")
            state.playing = True
        return state.playing

    def next_track(self) -> None:
        self._call("next_track")
        self._invalidate()

    def prev_track(self) -> None:
        self._call("previous_track")
        self._invalidate()

    def set_volume(self, percent: int) -> int:
        # Si ya sabemos que el dispositivo no lo soporta, ni gastamos la llamada.
        if self._state is not None and not self._state.supports_volume:
            raise VolumeNotSupported(
                f"El dispositivo activo ({self._state.device}) no permite cambiar "
                "el volumen por API. Pasa la reproduccion a la app de escritorio."
            )
        value = max(0, min(100, int(percent)))
        self._call("volume", value)
        self._volume = value
        if self._state is not None:
            self._state.volume = value
        return value

    def toggle_shuffle(self) -> bool:
        state = self._require_state()
        new_value = not state.shuffle
        self._call("shuffle", new_value)
        state.shuffle = new_value
        return new_value

    def cycle_repeat(self) -> str:
        state = self._require_state()
        try:
            index = REPEAT_CYCLE.index(state.repeat)
        except ValueError:
            index = 0
        new_mode = REPEAT_CYCLE[(index + 1) % len(REPEAT_CYCLE)]
        self._call("repeat", new_mode)
        state.repeat = new_mode
        return new_mode

    def seek_relative(self, delta_ms: int) -> int:
        state = self.state(force=True)
        if state is None:
            raise NoActiveDevice("No hay ningun dispositivo activo de Spotify")
        target = state.progress_ms + int(delta_ms)
        target = max(0, min(target, state.duration_ms - 1000) if state.duration_ms else max(0, target))
        self._call("seek_track", target)
        state.progress_ms = target
        self._invalidate()
        return target

    def is_saved(self, track_id: str) -> bool:
        if track_id in self._saved_cache:
            return self._saved_cache[track_id]
        result = self._call("current_user_saved_tracks_contains", tracks=[track_id])
        value = bool(result and result[0])
        if len(self._saved_cache) >= SAVED_CACHE_MAX:
            self._saved_cache.clear()
        self._saved_cache[track_id] = value
        return value

    def toggle_saved(self) -> tuple[bool, str]:
        """Guarda la cancion actual, o la quita si ya estaba. Devuelve (guardada, titulo)."""
        state = self._require_state()
        if not state.track_id:
            raise NoActiveDevice("No hay ninguna cancion identificable sonando")
        if self.is_saved(state.track_id):
            self._call("current_user_saved_tracks_delete", tracks=[state.track_id])
            saved = False
        else:
            self._call("current_user_saved_tracks_add", tracks=[state.track_id])
            saved = True
        self._saved_cache[state.track_id] = saved
        return saved, state.track
