"""Autorizacion inicial contra Spotify. Se corre una vez, a mano.

    python -m consola.login

Abre el navegador, te pide el consentimiento y deja el refresh token cacheado
en disco. A partir de ahi el daemon arranca solo. Se hace aparte a proposito:
un daemon no deberia intentar abrir un navegador.
"""

from __future__ import annotations

import sys

import spotipy
from spotipy.cache_handler import CacheFileHandler
from spotipy.oauth2 import SpotifyOAuth

from .config import SCOPES, Config, ConfigError


def main() -> int:
    try:
        cfg = Config.load()
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 1

    print(f"Redirect URI: {cfg.redirect_uri}")
    print("Tiene que estar registrada TAL CUAL en developer.spotify.com -> tu app -> Edit settings.\n")

    auth = SpotifyOAuth(
        client_id=cfg.client_id,
        client_secret=cfg.client_secret,
        redirect_uri=cfg.redirect_uri,
        scope=SCOPES,
        cache_handler=CacheFileHandler(cache_path=str(cfg.token_cache)),
        open_browser=True,
    )

    try:
        client = spotipy.Spotify(auth_manager=auth)
        me = client.current_user()
    except Exception as exc:  # spotipy lanza de todo en el flujo de auth
        print(f"\nFallo la autorizacion: {exc}", file=sys.stderr)
        print(
            "\nRevisa:\n"
            "  - La Redirect URI del dashboard coincide exactamente con la del .env\n"
            "  - El Client ID y el Client Secret son los de esa misma app\n"
            "  - Si la app esta en Development mode, tu usuario esta en User Management",
            file=sys.stderr,
        )
        return 1

    name = me.get("display_name") or me.get("id")
    # 'product' solo viene con el scope user-read-private, que no pedimos: sin el
    # llega como None y no podemos saber el plan. No avisamos a lo tonto.
    product = me.get("product")
    print(f"\nAutorizado como {name}")
    print(f"Token cacheado en {cfg.token_cache}")
    if product is not None and product != "premium":
        print(
            f"\nAviso: plan '{product}'. La API de control de reproduccion solo funciona "
            "con Premium; el daemon va a mostrar 'Cuenta sin Premium' al pulsar botones."
        )
    print("\nYa puedes arrancar el daemon: python -m consola.main")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
