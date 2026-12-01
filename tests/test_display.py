"""Tests de formateo, truncado y scroll del LCD 16x2."""

import pytest

from consola.display import (
    LCD_COLS,
    Display,
    LineScroller,
    fit,
    to_ascii,
    volume_bar,
)


class FakeClock:
    """Reloj controlable, para no dormir en los tests de TTL."""

    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, dt: float) -> None:
        self.now += dt


# --- transliteracion ------------------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("Beyoncé", "Beyonce"),
        ("Niña", "Nina"),
        ("Sigur Rós", "Sigur Ros"),
        ("Motörhead", "Motorhead"),
        ("Blue Öyster Cult", "Blue Oyster Cult"),
        ("Björk", "Bjork"),
        ("Häxan", "Haxan"),
        ("plain ascii", "plain ascii"),
        ("", ""),
    ],
)
def test_to_ascii_translitera_acentos(raw, expected):
    assert to_ascii(raw) == expected


def test_to_ascii_casos_manuales():
    assert to_ascii("Straße") == "Strasse"
    assert to_ascii("Mötley Crüe’s") == "Motley Crue's"
    assert to_ascii("a–b") == "a-b"  # guion largo


def test_to_ascii_sin_equivalente_da_interrogante():
    assert to_ascii("東京") == "??"
    assert to_ascii("Tokyo 東京") == "Tokyo ??"


def test_to_ascii_limpia_control_chars():
    assert to_ascii("linea1\nlinea2\ttab") == "linea1 linea2 tab"


def test_to_ascii_none():
    assert to_ascii(None) == ""


def test_to_ascii_no_deja_comillas_ni_barras():
    # El firmware parsea el JSON a mano: si el texto trae " o \, la linea que
    # sale por el serial llevaria escapes y el ESP32 no sabria leerla.
    assert to_ascii('Say "Hello" \\ Goodbye') == "Say 'Hello' / Goodbye"
    assert to_ascii("“comillas tipograficas”") == "'comillas tipograficas'"


def test_ninguna_linea_del_lcd_lleva_escapes_json():
    import json

    peligrosos = [
        'Say "Hello 2 the Void"',
        "C:\\Windows\\System32",
        '"""',
        "Mix \\ Remaster “2013”",
    ]
    for texto in peligrosos:
        linea = fit(texto)
        assert '"' not in linea and "\\" not in linea, linea
        # El JSON que sale por el serial no tiene ni una barra de escape.
        assert "\\" not in json.dumps({"l1": linea}, ensure_ascii=True)


# --- fit ------------------------------------------------------------------


def test_fit_rellena_hasta_16():
    assert fit("Hola") == "Hola            "
    assert len(fit("Hola")) == LCD_COLS


def test_fit_trunca_a_16():
    resultado = fit("Bohemian Rhapsody Remastered")
    assert resultado == "Bohemian Rhapsod"
    assert len(resultado) == LCD_COLS


def test_fit_vacio_son_16_espacios():
    assert fit("") == " " * LCD_COLS


def test_fit_quita_espacios_de_los_bordes():
    assert fit("   Hola   ") == "Hola            "


def test_fit_translitera_antes_de_truncar():
    assert fit("Café Tacvba") == "Cafe Tacvba     "


# --- barra de volumen -----------------------------------------------------


@pytest.mark.parametrize(
    "pct, expected",
    [
        (0, "[----------] 0%"),
        (40, "[####------] 40%"),
        (50, "[#####-----] 50%"),
        (5, "[#---------] 5%"),
        (95, "[##########] 95%"),
    ],
)
def test_volume_bar_formato(pct, expected):
    assert volume_bar(pct) == expected


def test_volume_bar_100_cabe_en_16():
    barra = volume_bar(100)
    assert barra == "[##########]100%"
    assert len(barra) == LCD_COLS


def test_volume_bar_nunca_pasa_de_16():
    for pct in range(0, 101):
        assert len(volume_bar(pct)) <= LCD_COLS


def test_volume_bar_satura_fuera_de_rango():
    assert volume_bar(-20) == volume_bar(0)
    assert volume_bar(150) == volume_bar(100)


# --- LineScroller ---------------------------------------------------------


def test_scroller_texto_corto_no_scrollea():
    linea = LineScroller("Corto")
    assert not linea.scrolling
    assert linea.render() == "Corto           "
    for _ in range(20):
        linea.tick()
    assert linea.render() == "Corto           "


def test_scroller_exactamente_16_no_scrollea():
    linea = LineScroller("1234567890123456")
    assert not linea.scrolling
    assert linea.render() == "1234567890123456"


def test_scroller_largo_espera_y_luego_avanza_un_caracter():
    linea = LineScroller("Bohemian Rhapsody Remastered", hold=4)
    assert linea.scrolling
    assert linea.render() == "Bohemian Rhapsod"

    for _ in range(4):  # los 4 ticks de pausa inicial
        linea.tick()
    assert linea.render() == "Bohemian Rhapsod"

    linea.tick()
    assert linea.render() == "ohemian Rhapsody"
    linea.tick()
    assert linea.render() == "hemian Rhapsody "


def test_scroller_render_siempre_mide_16():
    linea = LineScroller("Un titulo bastante largo para el LCD", hold=1)
    for _ in range(200):
        assert len(linea.render()) == LCD_COLS
        linea.tick()


def test_scroller_da_la_vuelta_con_separador():
    # cols y separador chicos para que el ciclo completo sea comprobable a mano.
    linea = LineScroller("abcdef", cols=4, separator="|", hold=0)
    vistos = [linea.render()]
    for _ in range(7):
        linea.tick()
        vistos.append(linea.render())
    assert vistos == ["abcd", "bcde", "cdef", "def|", "ef|a", "f|ab", "|abc", "abcd"]


def test_scroller_repone_la_pausa_al_dar_la_vuelta():
    linea = LineScroller("abcdef", cols=4, separator="|", hold=2)
    for _ in range(2 + 7):  # pausa inicial + vuelta completa
        linea.tick()
    assert linea.render() == "abcd"
    linea.tick()  # primera de las dos pausas nuevas
    assert linea.render() == "abcd"


def test_scroller_set_text_reinicia_el_scroll():
    linea = LineScroller("Bohemian Rhapsody Remastered", hold=0)
    for _ in range(5):
        linea.tick()
    assert linea.render() != "Bohemian Rhapsod"

    assert linea.set_text("Another One Bites The Dust") is True
    assert linea.render() == "Another One Bite"


def test_scroller_set_text_igual_no_reinicia():
    linea = LineScroller("Bohemian Rhapsody Remastered", hold=0)
    for _ in range(5):
        linea.tick()
    antes = linea.render()
    assert linea.set_text("Bohemian Rhapsody Remastered") is False
    assert linea.render() == antes


def test_scroller_set_text_normaliza_para_comparar():
    linea = LineScroller("Cafe Tacvba")
    assert linea.set_text("  Café Tacvba  ") is False


# --- Display --------------------------------------------------------------


def test_display_base_devuelve_dos_lineas_de_16():
    pantalla = Display()
    pantalla.set_base("Cancion", "Artista")
    l1, l2 = pantalla.frame()
    assert (l1, l2) == ("Cancion         ", "Artista         ")


def test_display_overlay_tapa_la_base_y_caduca():
    reloj = FakeClock()
    pantalla = Display(clock=reloj)
    pantalla.set_base("Cancion", "Artista")
    pantalla.show_overlay("Volumen", volume_bar(40), ttl=2.0)

    assert pantalla.frame() == ("Volumen         ", "[####------] 40%")
    assert pantalla.overlay_active

    reloj.advance(1.9)
    assert pantalla.frame()[0] == "Volumen         "

    reloj.advance(0.2)
    assert not pantalla.overlay_active
    assert pantalla.frame() == ("Cancion         ", "Artista         ")


def test_display_overlay_congela_el_scroll_de_la_base():
    reloj = FakeClock()
    pantalla = Display(clock=reloj)
    pantalla.set_base("Bohemian Rhapsody Remastered", "Queen")
    for _ in range(6):  # sale de la pausa y avanza un par de caracteres
        pantalla.tick()
    antes = pantalla.frame()[0]

    pantalla.show_overlay("Volumen", "[####------] 40%", ttl=2.0)
    for _ in range(10):
        pantalla.tick()
    reloj.advance(2.1)

    # El overlay ya caduco, y la base sigue justo donde la dejamos.
    assert pantalla.frame()[0] == antes


def test_display_clear_overlay():
    pantalla = Display()
    pantalla.set_base("Cancion", "Artista")
    pantalla.show_overlay("Sin asignar", "0xFF6897")
    pantalla.clear_overlay()
    assert pantalla.frame() == ("Cancion         ", "Artista         ")


def test_display_overlay_se_trunca():
    pantalla = Display()
    pantalla.show_overlay("Una linea de overlay larguisima", "otra igual de larga")
    l1, l2 = pantalla.frame()
    assert l1 == "Una linea de ove"
    assert l2 == "otra igual de la"


def test_display_set_base_informa_si_cambio():
    pantalla = Display()
    assert pantalla.set_base("Cancion", "Artista") is True
    assert pantalla.set_base("Cancion", "Artista") is False
    assert pantalla.set_base("Cancion", "Otro") is True
