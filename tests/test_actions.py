"""Tests del dispatch de codigos IR. Spotify va mockeado, no se toca la red."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from consola.actions import (
    COALESCE_S,
    DEBOUNCE_S,
    NEC_REPEAT,
    ButtonMap,
    Dispatcher,
    normalize_code,
)
from consola.display import Display
from consola.spotify import (
    NoActiveDevice,
    PlaybackState,
    PremiumRequired,
    VolumeNotSupported,
)

MAPEO = {
    "0xFF6897": "play_pause",
    "0xFF9867": "next_track",
    "0xFFB04F": "prev_track",
    "0xFFA857": "volume_up",
    "0xFFE01F": "volume_down",
    "0xFF02FD": "seek_forward",
    "0xFF22DD": "seek_backward",
    "0xFF906F": "toggle_shuffle",
    "0xFF629D": "cycle_repeat",
    "0xFFA25D": "save_current_track",
}


class FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, dt: float) -> None:
        self.now += dt


@pytest.fixture
def buttons_file(tmp_path):
    path = tmp_path / "buttons.json"
    path.write_text(json.dumps(MAPEO), encoding="utf-8")
    return path


@pytest.fixture
def config():
    return SimpleNamespace(volume_step=5, seek_step_ms=10_000)


@pytest.fixture
def spotify():
    mock = MagicMock()
    mock.volume = 40
    mock.state.return_value = PlaybackState(
        playing=True, track="Bohemian Rhapsody", artist="Queen",
        track_id="abc123", volume=40, device="PC",
    )
    mock.toggle_play.return_value = False
    mock.toggle_shuffle.return_value = True
    mock.cycle_repeat.return_value = "context"
    mock.toggle_saved.return_value = (True, "Bohemian Rhapsody")
    return mock


@pytest.fixture
def setup(buttons_file, config, spotify):
    reloj = FakeClock()
    display = Display(clock=reloj)
    beep = MagicMock()
    dispatcher = Dispatcher(
        ButtonMap(buttons_file), spotify, display, config, beep=beep, clock=reloj
    )
    return SimpleNamespace(
        dispatcher=dispatcher, spotify=spotify, display=display,
        beep=beep, clock=reloj, buttons_file=buttons_file,
    )


# --- normalizacion de codigos --------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("0xFF6897", "0xFF6897"),
        ("0xff6897", "0xFF6897"),
        ("FF6897", "0xFF6897"),
        ("ff6897", "0xFF6897"),
        ("0x00FF6897", "0xFF6897"),
        ("  0XFF6897  ", "0xFF6897"),
        ("0x0", "0x0"),
        ("0", "0x0"),
    ],
)
def test_normalize_code(raw, expected):
    assert normalize_code(raw) == expected


# --- ButtonMap ------------------------------------------------------------


def test_buttonmap_lookup_normaliza(buttons_file):
    mapa = ButtonMap(buttons_file)
    assert mapa.lookup("0xFF6897") == "play_pause"
    assert mapa.lookup("ff6897") == "play_pause"
    assert mapa.lookup("0x00FF6897") == "play_pause"
    assert mapa.lookup("0xDEADBEEF") is None
    assert len(mapa) == len(MAPEO)


def test_buttonmap_ignora_acciones_invalidas(tmp_path, caplog):
    path = tmp_path / "buttons.json"
    path.write_text(json.dumps({"0xFF6897": "play_pause", "0xFF1111": "hacer_cafe"}), encoding="utf-8")
    mapa = ButtonMap(path)
    assert len(mapa) == 1
    assert mapa.lookup("0xFF1111") is None


def test_buttonmap_ignora_claves_de_comentario(tmp_path):
    path = tmp_path / "buttons.json"
    path.write_text(
        json.dumps({"_nota": "mando barato NEC", "0xFF6897": "play_pause"}), encoding="utf-8"
    )
    assert len(ButtonMap(path)) == 1


def test_buttonmap_recarga_en_caliente(buttons_file):
    mapa = ButtonMap(buttons_file)
    assert mapa.lookup("0xFF1111") is None

    nuevo = dict(MAPEO, **{"0xFF1111": "toggle_shuffle"})
    buttons_file.write_text(json.dumps(nuevo), encoding="utf-8")
    import os
    os.utime(buttons_file, (0, 0))  # fuerza un mtime distinto

    assert mapa.refresh_if_changed() is True
    assert mapa.lookup("0xFF1111") == "toggle_shuffle"


def test_buttonmap_json_roto_conserva_el_mapeo_anterior(buttons_file):
    mapa = ButtonMap(buttons_file)
    buttons_file.write_text("{ esto no es json", encoding="utf-8")
    import os
    os.utime(buttons_file, (0, 0))

    assert mapa.refresh_if_changed() is False
    assert mapa.lookup("0xFF6897") == "play_pause"


# --- dispatch -------------------------------------------------------------


def test_dispatch_play_pause(setup):
    setup.dispatcher.handle_ir("0xFF6897")
    setup.spotify.toggle_play.assert_called_once_with()
    assert setup.display.frame()[0].startswith("Pausado")


def test_dispatch_next_y_prev(setup):
    setup.dispatcher.handle_ir("0xFF9867")
    setup.spotify.next_track.assert_called_once_with()

    setup.clock.advance(1.0)
    setup.dispatcher.handle_ir("0xFFB04F")
    setup.spotify.prev_track.assert_called_once_with()


def test_dispatch_toggle_shuffle(setup):
    setup.dispatcher.handle_ir("0xFF906F")
    setup.spotify.toggle_shuffle.assert_called_once_with()
    assert setup.display.frame() == ("Aleatorio       ", "Activado        ")


def test_dispatch_cycle_repeat_muestra_la_etiqueta(setup):
    setup.dispatcher.handle_ir("0xFF629D")
    setup.spotify.cycle_repeat.assert_called_once_with()
    assert setup.display.frame() == ("Repetir         ", "Lista           ")


def test_dispatch_save_current_track(setup):
    setup.dispatcher.handle_ir("0xFFA25D")
    setup.spotify.toggle_saved.assert_called_once_with()
    assert setup.display.frame() == ("Guardada        ", "Bohemian Rhapsod")


def test_dispatch_acepta_el_codigo_en_minusculas(setup):
    setup.dispatcher.handle_ir("ff9867")
    setup.spotify.next_track.assert_called_once_with()


def test_dispatch_hace_beep_de_confirmacion(setup):
    setup.dispatcher.handle_ir("0xFF9867")
    setup.beep.assert_called_once_with(40, 1)


def test_dispatch_marca_refresh_para_las_acciones_de_transporte(setup):
    setup.dispatcher.handle_ir("0xFF9867")
    assert setup.dispatcher.refresh_requested is True


def test_dispatch_no_marca_refresh_para_shuffle(setup):
    setup.dispatcher.handle_ir("0xFF906F")
    assert setup.dispatcher.refresh_requested is False


# --- codigo desconocido ---------------------------------------------------


def test_codigo_sin_asignar_no_llama_a_spotify(setup, caplog):
    with caplog.at_level("WARNING"):
        setup.dispatcher.handle_ir("0xDEADBEEF")

    assert setup.spotify.method_calls == []
    assert setup.display.frame() == ("Sin asignar     ", "0xDEADBEEF      ")
    setup.beep.assert_called_once_with(60, 2)


def test_codigo_sin_asignar_loguea_el_hex_pegable(setup, caplog):
    with caplog.at_level("WARNING"):
        setup.dispatcher.handle_ir("0xdeadbeef")
    assert '"0xDEADBEEF": "play_pause",' in caplog.text


# --- rebotes y repeticion NEC ---------------------------------------------


def test_rebote_del_mismo_codigo_se_ignora(setup):
    setup.dispatcher.handle_ir("0xFF9867")
    setup.clock.advance(DEBOUNCE_S / 2)
    setup.dispatcher.handle_ir("0xFF9867")
    assert setup.spotify.next_track.call_count == 1


def test_pasado_el_debounce_vuelve_a_disparar(setup):
    setup.dispatcher.handle_ir("0xFF9867")
    setup.clock.advance(DEBOUNCE_S * 2)
    setup.dispatcher.handle_ir("0xFF9867")
    assert setup.spotify.next_track.call_count == 2


def test_codigos_distintos_no_se_debouncean_entre_si(setup):
    setup.dispatcher.handle_ir("0xFF9867")
    setup.dispatcher.handle_ir("0xFFB04F")
    setup.spotify.next_track.assert_called_once_with()
    setup.spotify.prev_track.assert_called_once_with()


def test_repeat_nec_repite_el_volumen(setup):
    setup.dispatcher.handle_ir("0xFFA857")   # volume_up -> 45
    setup.clock.advance(0.3)
    setup.dispatcher.handle_ir(NEC_REPEAT)   # -> 50
    setup.clock.advance(0.3)
    setup.dispatcher.handle_ir(NEC_REPEAT)   # -> 55

    setup.clock.advance(COALESCE_S)
    setup.dispatcher.tick()
    setup.spotify.set_volume.assert_called_once_with(55)


def test_repeat_nec_no_repite_next_track(setup):
    setup.dispatcher.handle_ir("0xFF9867")
    setup.clock.advance(0.3)
    setup.dispatcher.handle_ir(NEC_REPEAT)
    setup.clock.advance(0.3)
    setup.dispatcher.handle_ir(NEC_REPEAT)
    assert setup.spotify.next_track.call_count == 1


def test_repeat_nec_respeta_el_techo_de_frecuencia(setup):
    setup.dispatcher.handle_ir("0xFFA857")   # 45
    setup.clock.advance(0.05)                # demasiado pronto
    setup.dispatcher.handle_ir(NEC_REPEAT)

    setup.clock.advance(COALESCE_S + 0.1)
    setup.dispatcher.tick()
    setup.spotify.set_volume.assert_called_once_with(45)


def test_repeat_nec_caduca_si_sueltas_el_boton(setup):
    setup.dispatcher.handle_ir("0xFFA857")   # 45
    setup.clock.advance(2.0)                 # fuera de la ventana de repeticion
    setup.dispatcher.handle_ir(NEC_REPEAT)

    setup.dispatcher.tick()
    setup.spotify.set_volume.assert_called_once_with(45)


def test_repeat_nec_sin_accion_previa_no_hace_nada(setup):
    setup.dispatcher.handle_ir(NEC_REPEAT)
    assert setup.spotify.method_calls == []


def test_repeat_no_hace_beep(setup):
    setup.dispatcher.handle_ir("0xFFA857")
    setup.beep.reset_mock()
    setup.clock.advance(0.3)
    setup.dispatcher.handle_ir(NEC_REPEAT)
    setup.beep.assert_not_called()


# --- volumen y seek acumulados -------------------------------------------


def test_volumen_no_se_manda_hasta_que_dejas_de_pulsar(setup):
    for _ in range(3):
        setup.dispatcher.handle_ir("0xFFA857")
        setup.clock.advance(DEBOUNCE_S + 0.01)

    setup.spotify.set_volume.assert_not_called()
    # El LCD ya muestra el valor optimista: 40 + 3*5 = 55
    assert setup.display.frame() == ("Volumen         ", "[######----] 55%")

    setup.clock.advance(COALESCE_S)
    setup.dispatcher.tick()
    setup.spotify.set_volume.assert_called_once_with(55)


def test_volumen_baja_y_satura_en_cero(setup):
    setup.spotify.volume = 5
    setup.dispatcher.handle_ir("0xFFE01F")   # 0
    setup.clock.advance(DEBOUNCE_S + 0.01)
    setup.dispatcher.handle_ir("0xFFE01F")   # se queda en 0

    setup.clock.advance(COALESCE_S)
    setup.dispatcher.tick()
    setup.spotify.set_volume.assert_called_once_with(0)


def test_volumen_sin_valor_conocido_arranca_en_50(setup):
    setup.spotify.volume = None
    setup.spotify.state.return_value = PlaybackState(playing=True, volume=None)
    setup.dispatcher.handle_ir("0xFFA857")

    setup.clock.advance(COALESCE_S)
    setup.dispatcher.tick()
    setup.spotify.set_volume.assert_called_once_with(55)


def test_dispositivo_sin_control_de_volumen_no_pinta_barra_falsa(setup, caplog):
    # Telefonos y reproductor web: supports_volume=False. El LCD no debe
    # mostrar una barra optimista que nunca se va a cumplir.
    setup.spotify.state.return_value = PlaybackState(
        playing=True, track="X", volume=100, device="SM-A066M", supports_volume=False
    )
    with caplog.at_level("WARNING"):
        setup.dispatcher.handle_ir("0xFFA857")

    assert setup.display.frame() == ("Volumen         ", "No soportado    ")
    setup.clock.advance(COALESCE_S + 0.1)
    setup.dispatcher.tick()
    setup.spotify.set_volume.assert_not_called()
    assert "SM-A066M" in caplog.text


def test_volumen_no_soportado_solo_avisa_una_vez_por_dispositivo(setup, caplog):
    setup.spotify.state.return_value = PlaybackState(
        playing=True, volume=100, device="SM-A066M", supports_volume=False
    )
    with caplog.at_level("WARNING"):
        for _ in range(4):
            setup.dispatcher.handle_ir("0xFFA857")
            setup.clock.advance(DEBOUNCE_S + 0.01)
    assert caplog.text.count("no permite cambiar el volumen") == 1


def test_403_de_volumen_muestra_no_soportado_no_premium(setup):
    setup.spotify.set_volume.side_effect = VolumeNotSupported("nope")
    setup.dispatcher.handle_ir("0xFFA857")
    setup.clock.advance(COALESCE_S + 0.1)
    setup.dispatcher.tick()
    assert setup.display.frame() == ("Volumen         ", "No soportado    ")


def test_tick_no_manda_nada_si_no_hay_nada_pendiente(setup):
    setup.dispatcher.tick()
    setup.spotify.set_volume.assert_not_called()
    setup.spotify.seek_relative.assert_not_called()


def test_seek_acumula_y_manda_una_sola_llamada(setup):
    setup.dispatcher.handle_ir("0xFF02FD")
    setup.clock.advance(DEBOUNCE_S + 0.01)
    setup.dispatcher.handle_ir("0xFF02FD")

    assert setup.display.frame() == ("Avanzar         ", "+20s            ")
    setup.spotify.seek_relative.assert_not_called()

    setup.clock.advance(COALESCE_S)
    setup.dispatcher.tick()
    setup.spotify.seek_relative.assert_called_once_with(20_000)


def test_seek_hacia_atras_es_negativo(setup):
    setup.dispatcher.handle_ir("0xFF22DD")
    assert setup.display.frame() == ("Retroceder      ", "-10s            ")

    setup.clock.advance(COALESCE_S)
    setup.dispatcher.tick()
    setup.spotify.seek_relative.assert_called_once_with(-10_000)


# --- errores de la API ----------------------------------------------------


def test_sin_dispositivo_activo_muestra_pantalla_y_no_revienta(setup):
    setup.spotify.next_track.side_effect = NoActiveDevice("nope")
    setup.dispatcher.handle_ir("0xFF9867")
    assert setup.display.frame() == ("Sin dispositivo ", "Abre Spotify    ")
    setup.beep.assert_called_once_with(80, 3)


def test_cuenta_sin_premium_muestra_pantalla_y_no_revienta(setup):
    setup.spotify.toggle_play.side_effect = PremiumRequired("403")
    setup.dispatcher.handle_ir("0xFF6897")
    assert setup.display.frame() == ("Cuenta sin      ", "Premium         ")


def test_error_de_api_no_marca_refresh(setup):
    setup.spotify.next_track.side_effect = NoActiveDevice("nope")
    setup.dispatcher.handle_ir("0xFF9867")
    assert setup.dispatcher.refresh_requested is False


def test_error_al_vaciar_el_volumen_no_revienta(setup):
    setup.spotify.set_volume.side_effect = NoActiveDevice("nope")
    setup.dispatcher.handle_ir("0xFFA857")
    setup.clock.advance(COALESCE_S)
    setup.dispatcher.tick()  # no debe propagar
    assert setup.display.frame() == ("Sin dispositivo ", "Abre Spotify    ")
