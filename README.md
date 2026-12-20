# Consola Spotify ESP32

![Python](https://img.shields.io/badge/python-3.13%2B-3776AB?logo=python&logoColor=white)
![ESP32](https://img.shields.io/badge/ESP32-Arduino-E7352C?logo=espressif&logoColor=white)
![Spotify](https://img.shields.io/badge/Spotify-Premium-1DB954?logo=spotify&logoColor=white)

**Controla Spotify con cualquier mando a distancia infrarrojo.** Un ESP32 lee las
teclas del mando, un programa en Python en tu PC las convierte en órdenes para
Spotify, y una pantalla LCD 16x2 muestra la canción que está sonando.

```
mando IR ──▶ ESP32 ──USB──▶ consola (Python, en tu PC) ──▶ API de Spotify
              ▲                        │
              └──── canción al LCD ────┘
```

## Uso rápido

```bash
git clone https://github.com/EmilioKsT/consola-spotify-esp32.git && cd consola-spotify-esp32
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env               # pon tu SPOTIFY_CLIENT_ID y SPOTIFY_CLIENT_SECRET
.venv/bin/python -m consola.login  # solo la primera vez: autoriza en el navegador
.venv/bin/python -m consola.main   # arranca. Ctrl+C para parar
```

Una vez instalado, para usarlo basta con la última línea.

### Qué necesitas

- **Linux** con Python 3.13 o superior. En Ubuntu, también `sudo apt install python3-venv`.
- **Spotify Premium**: la API de control de reproducción no funciona con cuentas gratis.
- **Una app en el [dashboard de Spotify](https://developer.spotify.com/dashboard)**
  con esta Redirect URI exacta: `http://127.0.0.1:8888/callback` (con `127.0.0.1`, no `localhost`).
- **Tu usuario en el grupo `dialout`** para poder abrir el puerto USB:
  `sudo usermod -aG dialout $USER`, y luego cierra sesión y vuelve a entrar.
- **El ESP32 armado y con el firmware subido**: ver [Hardware](#hardware).

---

## Hardware

| Pieza | Pin del ESP32 |
|---|---|
| Placa: Acebott ESP32-Max (ESP32-WROOM-32) | USB al PC |
| Receptor IR VS1838B (3.3 V) | GPIO 14 |
| LCD 16x2 con adaptador I2C (5 V) | SDA 21 · SCL 22 |
| Buzzer activo | GPIO 27 |
| LED + resistencia de 1 kΩ | GPIO 13 |

**Firmware:** abre [firmware/consola_firmware/consola_firmware.ino](firmware/consola_firmware/consola_firmware.ino)
en el IDE de Arduino, instala las librerías `LiquidCrystal_I2C` e `IRremoteESP8266`
y súbelo. Antes de subirlo, para la consola (`Ctrl+C`), porque si no el IDE no
puede abrir el puerto.

Si todo está bien, al arrancar la consola salen estas dos líneas:

```
ESP32 saluda (fw=1.0.0). Repintando LCD.
[esp32] IR en GPIO 14, LCD en 0x27
```

---

## Asignar las teclas del mando

Cada mando manda códigos distintos. Pulsa una tecla con la consola corriendo y
el log te da la línea lista para copiar:

```
Codigo IR sin asignar: 0xDEADBEEF  ->  pega esto en buttons.json:  "0xDEADBEEF": "play_pause",
```

Pégala en [buttons.json](buttons.json). Se recarga solo en unos 2 segundos, sin
reiniciar nada:

```json
{ "0xDEADBEEF": "play_pause", "0xFFC23D": "next_track" }
```

**Acciones disponibles:** `play_pause`, `next_track`, `prev_track`, `volume_up`,
`volume_down`, `seek_forward`, `seek_backward`, `toggle_shuffle`, `cycle_repeat`,
`save_current_track` (guarda la canción en Tus Canciones, o la quita si ya estaba).

Si mantienes pulsadas las teclas de volumen o de avanzar/retroceder, la acción se repite.

---

## Configuración (`.env`)

Solo son obligatorias `SPOTIFY_CLIENT_ID` y `SPOTIFY_CLIENT_SECRET`. El resto
tiene valores por defecto razonables:

| Variable | Por defecto | Qué hace |
|---|---|---|
| `SERIAL_PORT` | `/dev/ttyUSB0` | Puerto del ESP32 |
| `SERIAL_BAUD` | `115200` | Velocidad del puerto serie |
| `LOG_LEVEL` | `INFO` | `DEBUG` muestra cada mensaje del puerto serie |
| `VOLUME_STEP` | `5` | Puntos de volumen por pulsación |
| `SEEK_STEP_MS` | `10000` | Cuánto avanza o retrocede, en ms |
| `POLL_INTERVAL` | `3.0` | Cada cuántos segundos pregunta a Spotify qué suena |
| `SCROLL_INTERVAL` | `0.4` | Velocidad del scroll del LCD |

Los rangos válidos están en [.env.example](.env.example). El token de Spotify se
guarda en `.spotify-token.json`. Ni ese archivo ni `.env` se suben al repo.

---

## Si algo falla

| Síntoma | Solución |
|---|---|
| `No such file or directory: '/dev/ttyUSB0'` | Linux no ve el ESP32. Casi siempre es un cable USB que solo carga: usa uno de datos. Mira `journalctl -kf` al enchufarlo. Si aparece como `ttyACM0`, cambia `SERIAL_PORT` en `.env`. |
| `Permission denied: '/dev/ttyUSB0'` | No estás en `dialout` o no has reiniciado sesión. Mientras tanto: `sg dialout -c ".venv/bin/python -m consola.main"` |
| `Device or resource busy` | Tienes abierto el Monitor Serie del IDE de Arduino. Ciérralo. |
| `Ya hay otro daemon corriendo (PID N)` | Solo puede correr una consola a la vez. `kill N`. |
| `ModuleNotFoundError` tras actualizar Ubuntu | Cambió la versión de Python. Borra `.venv` y créalo de nuevo (paso 2 del uso rápido). |
| Las teclas no hacen nada y no sale `IR 0x...` en el log | El ESP32 no tiene el firmware. |
| `Sin asignar` en el LCD | Esa tecla no está en `buttons.json`. Cópiala del log. |
| `Volumen / No soportado` | El dispositivo que suena (móvil, reproductor web) no deja cambiar el volumen por la API. Pasa la música al PC. |
| `Cuenta sin Premium` | La API exige Premium. |
| `Sin dispositivo` | No hay nada sonando. Abre Spotify y dale play una vez. |
| LCD en blanco | Dirección I2C incorrecta: el scanner del firmware te dice la real (`0x27` o `0x3F`). Cámbiala en `LCD_ADDR`. |

---

## Cómo funciona por dentro

```
consola/
  main.py         loop principal: lee teclas, llama a Spotify, refresca el LCD
  serial_link.py  hilo lector del puerto serie, con reconexión automática
  actions.py      tecla → acción de Spotify (lee buttons.json)
  spotify.py      cliente de la Web API con manejo de errores
  display.py      prepara el texto del LCD: 16 caracteres, scroll y avisos
  config.py       lee y valida el .env
  login.py        autorización OAuth, se ejecuta una vez
firmware/         sketch de Arduino para el ESP32
tests/            tests de pytest
```

El ESP32 no decide nada: manda los códigos IR y pinta lo que le dicen.

### Protocolo serie

Una línea JSON por mensaje a 115200 8N1. Las líneas que no son JSON válido se
ignoran, así que los `Serial.println()` de depuración no molestan.

**ESP32 → PC**

```json
{"type":"hello","fw":"1.0.0"}
{"type":"ir","code":"0xFF02FD","proto":"NEC","bits":32}
{"type":"log","level":"info","msg":"lo que sea"}
```

Los códigos se normalizan, así que `ff02fd`, `0xFF02FD` y `0x00FF02FD` son el
mismo botón. El código de repetición NEC (`0xFFFFFFFF`) repite la última acción
solo si es de volumen o seek, como mucho 5 veces por segundo.

**PC → ESP32**

```json
{"type":"lcd","l1":"Bohemian Rhapsod","l2":"Queen           "}
{"type":"beep","ms":40,"n":1}
{"type":"led","state":"on"}
```

`l1` y `l2` llegan siempre con exactamente 16 caracteres ASCII, sin comillas ni
barras invertidas, así que el firmware las parsea sin ArduinoJson. Pitidos: 1 = OK,
2 = tecla sin asignar, 3 = error de la API.

### Tests

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```

89 tests sobre el texto del LCD y el mapeo de teclas, con spotipy simulado. El
puerto serie no se prueba con hardware.
