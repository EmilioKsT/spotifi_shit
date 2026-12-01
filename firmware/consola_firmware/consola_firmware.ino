/*
 * Consola de Medios - firmware
 * Placa: Acebott ESP32-Max (ESP32-WROOM-32)
 *
 * Habla el contrato JSON Lines del README con el daemon de Python.
 * El ESP32 no decide nada: manda los codigos IR y pinta lo que le digan.
 *
 * Componentes:
 *   - LCD 16x2 con backpack I2C  -> SDA(21) / SCL(22) / 5V / GND
 *   - Receptor IR VS1838B (3.3V) -> OUT en GPIO 14
 *   - Buzzer activo              -> GPIO 27
 *   - LED verde + R 1k           -> GPIO 13
 *
 * Librerias: las mismas que ya tenias. NO hace falta ArduinoJson: el JSON que
 * manda el daemon no lleva escapes nunca (lo garantiza display.py), asi que se
 * parsea a mano con indexOf.
 */

#include <Arduino.h>
#include <Wire.h>
#include <LiquidCrystal_I2C.h>
#include <IRremoteESP8266.h>
#include <IRrecv.h>
#include <IRutils.h>

// ---------------------- Configuración de pines ----------------------
#define PIN_IR     14
#define PIN_BUZZER 27
#define PIN_SDA    21
#define PIN_SCL    22
#define PIN_LED    13

// Dirección I2C del backpack del LCD: normalmente 0x27 o 0x3F.
// Si la pantalla queda en blanco, mira el scanner I2C en el monitor serie.
#define LCD_ADDR   0x27
#define LCD_COLS   16
#define LCD_ROWS   2

#define FW_VERSION "1.0.0"

LiquidCrystal_I2C lcd(LCD_ADDR, LCD_COLS, LCD_ROWS);

// ---------------------- Configuración del receptor IR ----------------------
const uint16_t kCaptureBufferSize = 1024;  // buffer de pulsos
const uint8_t  kTimeout           = 15;    // ms de silencio = fin de mensaje
const uint16_t kMinUnknownSize    = 12;    // ignora ruido muy corto

IRrecv irrecv(PIN_IR, kCaptureBufferSize, kTimeout, true);
decode_results results;

// ---------------------- Buffer de recepción serie ----------------------
String rxBuffer;
const uint16_t RX_MAX = 200;

// ---------------------- Buzzer no bloqueante ----------------------
// Nada de delay(): si bloqueamos el loop, se pierden tramas IR.
uint16_t      beepMs        = 0;
uint8_t       beepPendientes = 0;
unsigned long beepFin       = 0;   // 0 = no esta sonando
unsigned long beepProximo   = 0;

// ---------------------- LED ----------------------
bool          ledParpadea    = false;
bool          ledEncendido   = false;
unsigned long ledProximoTgl  = 0;
const unsigned long LED_BLINK_MS = 400;

// ---------------------- Prototipos ----------------------
void scanI2C();
void escribirLinea(uint8_t fila, const char *texto);
void iniciarBeep(uint16_t ms, uint8_t n);
void atenderBuzzer();
void atenderLed();
void leerSerie();
void procesarLinea(const String &linea);
bool jsonString(const String &src, const char *clave, char *destino, size_t tam);
long jsonNumero(const String &src, const char *clave, long porDefecto);

// ====================================================================
void setup() {
  Serial.begin(115200);
  delay(200);

  // Salidas en LOW desde el arranque
  pinMode(PIN_BUZZER, OUTPUT);
  pinMode(PIN_LED, OUTPUT);
  digitalWrite(PIN_BUZZER, LOW);
  digitalWrite(PIN_LED, LOW);

  // I2C
  Wire.begin(PIN_SDA, PIN_SCL);
  scanI2C();

  // LCD
  lcd.init();            // si tu version de la libreria no lo tiene: lcd.begin(16, 2)
  lcd.backlight();
  escribirLinea(0, "Consola");
  escribirLinea(1, "Esperando PC...");

  // IR
  irrecv.setUnknownThreshold(kMinUnknownSize);
  irrecv.enableIRIn();

  // Saludo: el daemon responde repintando el LCD entero.
  Serial.printf("{\"type\":\"hello\",\"fw\":\"%s\"}\n", FW_VERSION);
  Serial.printf("{\"type\":\"log\",\"level\":\"info\",\"msg\":\"IR en GPIO %d, LCD en 0x%02X\"}\n",
                PIN_IR, LCD_ADDR);
}

// ====================================================================
void loop() {
  // 1) Codigos IR -> PC
  if (irrecv.decode(&results)) {
    // UNKNOWN es casi siempre ruido (fluorescentes, sol). No lo mandamos.
    if (results.decode_type != decode_type_t::UNKNOWN) {
      String hex;
      if (results.repeat || results.value == 0xFFFFFFFFFFFFFFFF) {
        // Mantener pulsado un mando NEC. El daemon espera justo este codigo
        // para repetir volumen y seek.
        hex = "FFFFFFFF";
      } else {
        hex = uint64ToString(results.value, 16);
      }

      Serial.printf("{\"type\":\"ir\",\"code\":\"0x%s\",\"proto\":\"%s\",\"bits\":%d}\n",
                    hex.c_str(),
                    typeToString(results.decode_type, results.repeat).c_str(),
                    results.bits);
    }
    irrecv.resume();  // listo para la siguiente trama
  }

  // 2) Ordenes del PC -> perifericos
  leerSerie();

  // 3) Feedback
  atenderBuzzer();
  atenderLed();
}

// ====================================================================
// Serie
// ====================================================================

void leerSerie() {
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\n') {
      procesarLinea(rxBuffer);
      rxBuffer = "";
    } else if (c != '\r') {
      if (rxBuffer.length() < RX_MAX) {
        rxBuffer += c;
      } else {
        rxBuffer = "";   // linea absurdamente larga: descartar
      }
    }
  }
}

void procesarLinea(const String &linea) {
  if (linea.length() < 2) return;

  char tipo[12];
  if (!jsonString(linea, "type", tipo, sizeof(tipo))) return;

  if (strcmp(tipo, "lcd") == 0) {
    char l1[LCD_COLS + 1];
    char l2[LCD_COLS + 1];
    if (!jsonString(linea, "l1", l1, sizeof(l1))) l1[0] = '\0';
    if (!jsonString(linea, "l2", l2, sizeof(l2))) l2[0] = '\0';
    escribirLinea(0, l1);
    escribirLinea(1, l2);

  } else if (strcmp(tipo, "beep") == 0) {
    iniciarBeep((uint16_t)jsonNumero(linea, "ms", 40),
                (uint8_t)jsonNumero(linea, "n", 1));

  } else if (strcmp(tipo, "led") == 0) {
    char estado[10];
    if (!jsonString(linea, "state", estado, sizeof(estado))) return;
    if (strcmp(estado, "blink") == 0) {
      ledParpadea = true;
      ledProximoTgl = 0;
    } else {
      ledParpadea = false;
      ledEncendido = (strcmp(estado, "on") == 0);
      digitalWrite(PIN_LED, ledEncendido ? HIGH : LOW);
    }
  }
}

// Extrae el valor de  "clave":"valor"  . Sin manejo de escapes: el daemon
// garantiza que el texto nunca lleva  "  ni  \  .
bool jsonString(const String &src, const char *clave, char *destino, size_t tam) {
  String patron = String("\"") + clave + "\":\"";
  int ini = src.indexOf(patron);
  if (ini < 0) return false;
  ini += patron.length();

  int fin = src.indexOf('"', ini);
  if (fin < 0) return false;

  size_t n = (size_t)(fin - ini);
  if (n > tam - 1) n = tam - 1;
  for (size_t i = 0; i < n; i++) destino[i] = src.charAt(ini + i);
  destino[n] = '\0';
  return true;
}

// Extrae el valor de  "clave":123
long jsonNumero(const String &src, const char *clave, long porDefecto) {
  String patron = String("\"") + clave + "\":";
  int ini = src.indexOf(patron);
  if (ini < 0) return porDefecto;
  ini += patron.length();
  return src.substring(ini).toInt();
}

// ====================================================================
// Perifericos
// ====================================================================

// Escribe una fila entera. El daemon ya manda las lineas rellenadas a 16
// caracteres, asi que no hace falta lcd.clear() y la pantalla no parpadea.
void escribirLinea(uint8_t fila, const char *texto) {
  char buf[LCD_COLS + 1];
  memset(buf, ' ', LCD_COLS);
  buf[LCD_COLS] = '\0';
  if (texto != NULL) {
    size_t n = strnlen(texto, LCD_COLS);
    memcpy(buf, texto, n);
  }
  lcd.setCursor(0, fila);
  lcd.print(buf);
}

void iniciarBeep(uint16_t ms, uint8_t n) {
  if (n == 0 || ms == 0) return;
  beepMs = ms;
  beepPendientes = n;
  beepFin = 0;
  beepProximo = 0;   // que suene ya
}

void atenderBuzzer() {
  unsigned long ahora = millis();

  if (beepFin != 0) {                 // sonando ahora mismo
    if (ahora >= beepFin) {
      digitalWrite(PIN_BUZZER, LOW);
      beepFin = 0;
      beepPendientes--;
      if (beepPendientes > 0) beepProximo = ahora + beepMs;  // silencio
    }
    return;
  }

  if (beepPendientes > 0 && ahora >= beepProximo) {
    digitalWrite(PIN_BUZZER, HIGH);
    beepFin = ahora + beepMs;
  }
}

void atenderLed() {
  if (!ledParpadea) return;
  unsigned long ahora = millis();
  if (ahora >= ledProximoTgl) {
    ledProximoTgl = ahora + LED_BLINK_MS;
    ledEncendido = !ledEncendido;
    digitalWrite(PIN_LED, ledEncendido ? HIGH : LOW);
  }
}

// Scanner I2C: si el LCD no aparece en LCD_ADDR, aca vas a ver su direccion
// real. Sale como texto plano; el daemon descarta lo que no sea JSON.
void scanI2C() {
  Serial.println(F("Escaneando bus I2C..."));
  uint8_t encontrados = 0;
  for (uint8_t addr = 1; addr < 127; addr++) {
    Wire.beginTransmission(addr);
    if (Wire.endTransmission() == 0) {
      Serial.printf("  Dispositivo I2C en 0x%02X\n", addr);
      encontrados++;
    }
  }
  if (encontrados == 0) {
    Serial.println(F("  No se encontro ningun dispositivo I2C. Revisa SDA/SCL y alimentacion."));
  }
}
