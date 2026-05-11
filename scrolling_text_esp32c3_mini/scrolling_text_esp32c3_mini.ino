/*
  Scrolling text for WS2812B 8x32 matrix + ESP32-C3 Mini (or compatible C3 board)

  ============================================================================
  CRITICAL Arduino IDE 2.x SETTINGS (verified against runtime debug session
  6f405c on 2026-04-27 - flashing without these makes COM serial appear
  open from the host but every host->device write times out, because the
  sketch's Serial object goes to UART0 hardware pins instead of USB-CDC):

    Tools -> Board                   : "ESP32C3 Dev Module"
                                       (or your exact C3 Mini variant)
    Tools -> USB CDC On Boot         : Enabled        <-- MANDATORY (USB path)
    Tools -> JTAG Adapter            : Disabled
    Tools -> CPU Frequency           : 160 MHz
    Tools -> Flash Mode              : QIO            (DIO is fine for most)
    Tools -> Flash Frequency         : 80 MHz
    Tools -> Flash Size              : 4MB (32Mb)
    Tools -> Partition Scheme        : Default 4MB with spiffs
    Tools -> Upload Speed            : 921600
    Tools -> Erase All Flash...      : Enabled (just for the first flash)

  ============================================================================
  REQUIRED LIBRARY (BLE path):
    Arduino IDE -> Sketch -> Include Library -> Manage Libraries...
    Install "NimBLE-Arduino" by h2zero (any 1.4+ release).

  After flashing the device:
    - Advertises as BLE GAP name: "LedMatrixC3"
    - Exposes Nordic UART Service (NUS) at 6E400001-...:
        RX char (write) 6E400002-... : host -> device, same line protocol
        TX char (notify) 6E400003-...: device -> host, sends "READY" once
    - USB-CDC Serial still works in parallel: both transports feed the SAME
      line parser, so the desktop app can use either USB or BLE freely.
  ============================================================================

  Wiring (typical C3 Super Mini / Mini):
  - Connect WS2812B DIN to the GPIO below through a 330-470 ohm series resistor.
  - Matrix 5V and GND from a strong 5V supply (not from the 3.3V MCU pin for many LEDs).
  - ESP32 GND must be common with matrix GND. Level-shift 3.3V -> 5V on DIN if your strip is picky.

  Change NEO_DATA_PIN if you wire a different GPIO.
  (Avoid pins reserved for USB-JTAG/flash on your specific board; 4, 5, 6, 7 are
  often safe on generic C3 breakouts - verify your board silkscreen.)
*/
#include <Adafruit_GFX.h>
#include <Adafruit_NeoMatrix.h>
#include <Adafruit_NeoPixel.h>
#include <NimBLEDevice.h>

#define NEO_DATA_PIN 4

#define MTX_W      32
#define MTX_H       8
#define BRIGHTNESS 30
#define BAUD_RATE  115200
#define BUF_SIZE   512
#define COLOR_MARKER '\x01'

#define BLE_DEVICE_NAME      "LedMatrixC3"
#define NUS_SERVICE_UUID     "6E400001-B5A3-F393-E0A9-E50E24DCCA9E"
#define NUS_RX_CHAR_UUID     "6E400002-B5A3-F393-E0A9-E50E24DCCA9E"
#define NUS_TX_CHAR_UUID     "6E400003-B5A3-F393-E0A9-E50E24DCCA9E"

Adafruit_NeoMatrix matrix = Adafruit_NeoMatrix(
  MTX_W, MTX_H, NEO_DATA_PIN,
  NEO_MATRIX_TOP  + NEO_MATRIX_LEFT +
  NEO_MATRIX_COLUMNS + NEO_MATRIX_ZIGZAG,
  NEO_GRB + NEO_KHZ800
);

char currentBuf[BUF_SIZE] = "READY";
char pendingBuf[BUF_SIZE] = "";
bool hasPending = false;

char serialBuf[BUF_SIZE];
int  serialIdx = 0;
int  textX;
int  textWidth;
int  scrollDelay = 30;
int  pendingSpeed = -1;

uint16_t defaultColor;

NimBLECharacteristic *nusTxChar = nullptr;
bool bleClientConnected = false;
bool sendReadyOnConnect = true;

int getVisibleLength(const char *buf) {
  int len = 0;
  for (int i = 0; buf[i]; i++) {
    if (buf[i] == COLOR_MARKER) {
      while (buf[i] && buf[i] != ';') i++;
      if (!buf[i]) break;
    } else {
      len++;
    }
  }
  return len;
}

void recalcText() {
  char plain[BUF_SIZE];
  int j = 0;
  for (int i = 0; currentBuf[i] && j < BUF_SIZE - 1; i++) {
    if (currentBuf[i] == COLOR_MARKER) {
      while (currentBuf[i] && currentBuf[i] != ';') i++;
      if (!currentBuf[i]) break;
    } else {
      plain[j++] = currentBuf[i];
    }
  }
  plain[j] = '\0';

  int16_t  x1, y1;
  uint16_t w, h;
  matrix.getTextBounds(plain, 0, 0, &x1, &y1, &w, &h);
  textWidth = w;
  textX     = matrix.width();
}

void drawColoredText(int startX, int y) {
  int cx = startX;
  uint16_t curColor = defaultColor;
  matrix.setTextColor(curColor);

  for (int i = 0; currentBuf[i]; i++) {
    if (currentBuf[i] == COLOR_MARKER) {
      i++;
      int r = 0, g = 0, b = 0;
      r = atoi(&currentBuf[i]);
      while (currentBuf[i] && currentBuf[i] != ',') i++;
      if (currentBuf[i]) i++;
      g = atoi(&currentBuf[i]);
      while (currentBuf[i] && currentBuf[i] != ',') i++;
      if (currentBuf[i]) i++;
      b = atoi(&currentBuf[i]);
      while (currentBuf[i] && currentBuf[i] != ';') i++;
      if (!currentBuf[i]) break;
      curColor = matrix.Color(r, g, b);
      matrix.setTextColor(curColor);
    } else {
      matrix.setCursor(cx, y);
      matrix.print(currentBuf[i]);
      cx += 6;
    }
  }
}

// Shared line parser. Both USB-CDC bytes and BLE NUS RX bytes route through
// this so #S, #C, color markers and plain text behave identically on either
// transport. A line ends at '\n'; '\r' is ignored.
void feedByte(char c) {
  if (c == '\n') {
    serialBuf[serialIdx] = '\0';
    if (serialIdx > 0) {
      if (serialBuf[0] == '#' && serialBuf[1] == 'S') {
        pendingSpeed = atoi(&serialBuf[2]);
        if (pendingSpeed < 5)  pendingSpeed = 5;
        if (pendingSpeed > 200) pendingSpeed = 200;
      } else if (serialBuf[0] == '#' && serialBuf[1] == 'C') {
        int r = 0, g = 0, b = 0;
        char *p = &serialBuf[2];
        r = atoi(p);
        while (*p && *p != ',') p++;
        if (*p) p++;
        g = atoi(p);
        while (*p && *p != ',') p++;
        if (*p) p++;
        b = atoi(p);
        defaultColor = matrix.Color(r, g, b);
      } else {
        strncpy(pendingBuf, serialBuf, BUF_SIZE - 1);
        pendingBuf[BUF_SIZE - 1] = '\0';
        hasPending = true;
      }
    }
    serialIdx = 0;
  } else if (c != '\r' && serialIdx < BUF_SIZE - 1) {
    serialBuf[serialIdx++] = c;
  }
}

class NusRxCallbacks : public NimBLECharacteristicCallbacks {
  void onWrite(NimBLECharacteristic *chr, NimBLEConnInfo &) override {
    std::string v = chr->getValue();
    for (size_t i = 0; i < v.size(); i++) feedByte(v[i]);
  }
};

class NusServerCallbacks : public NimBLEServerCallbacks {
  void onConnect(NimBLEServer *server, NimBLEConnInfo &info) override {
    bleClientConnected = true;
    server->updateConnParams(info.getConnHandle(), 6, 12, 0, 200);
    sendReadyOnConnect = true;
  }
  void onDisconnect(NimBLEServer *server, NimBLEConnInfo &, int) override {
    bleClientConnected = false;
    NimBLEDevice::startAdvertising();
  }
  void onMTUChange(uint16_t, NimBLEConnInfo &) override {}
};

void setupBle() {
  NimBLEDevice::init(BLE_DEVICE_NAME);
  NimBLEDevice::setMTU(247);
  NimBLEDevice::setPower(ESP_PWR_LVL_P9);

  NimBLEServer *server = NimBLEDevice::createServer();
  server->setCallbacks(new NusServerCallbacks(), true);

  NimBLEService *svc = server->createService(NUS_SERVICE_UUID);

  NimBLECharacteristic *rxChar = svc->createCharacteristic(
    NUS_RX_CHAR_UUID,
    NIMBLE_PROPERTY::WRITE | NIMBLE_PROPERTY::WRITE_NR
  );
  rxChar->setCallbacks(new NusRxCallbacks());

  nusTxChar = svc->createCharacteristic(
    NUS_TX_CHAR_UUID,
    NIMBLE_PROPERTY::NOTIFY
  );

  svc->start();

  NimBLEAdvertising *adv = NimBLEDevice::getAdvertising();
  adv->setName(BLE_DEVICE_NAME);
  adv->addServiceUUID(NUS_SERVICE_UUID);
  adv->enableScanResponse(true);
  adv->start();
}

void setup() {
  Serial.begin(BAUD_RATE);
  Serial.println("READY");
  matrix.begin();
  matrix.setTextWrap(false);
  matrix.setBrightness(BRIGHTNESS);
  defaultColor = matrix.Color(0, 255, 0);
  matrix.setTextColor(defaultColor);
  recalcText();
  setupBle();
}

void loop() {
  while (Serial.available()) {
    feedByte((char)Serial.read());
  }

  if (bleClientConnected && sendReadyOnConnect && nusTxChar) {
    nusTxChar->setValue((const uint8_t *)"READY\n", 6);
    nusTxChar->notify();
    sendReadyOnConnect = false;
  }

  matrix.fillScreen(0);
  drawColoredText(textX, 0);
  matrix.show();

  if (--textX < -textWidth) {
    if (hasPending) {
      strncpy(currentBuf, pendingBuf, BUF_SIZE - 1);
      currentBuf[BUF_SIZE - 1] = '\0';
      hasPending = false;
      recalcText();
      if (pendingSpeed > 0) {
        scrollDelay = pendingSpeed;
        pendingSpeed = -1;
      }
    } else {
      textX = matrix.width();
    }
  }
  delay(scrollDelay);
}
