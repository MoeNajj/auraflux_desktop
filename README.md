# auraflux_desktop

Desktop apps + ESP32-C3 firmware for a live speech-to-LED-matrix system.

A microphone on a Windows PC streams to either a cloud STT/translate pipeline or a multimodal LLM, and the resulting text is pushed to a WS2812B 8x32 LED matrix driven by an ESP32-C3 Mini. Works over USB-CDC serial or BLE (Nordic UART Service) — same wire protocol either way.

## Project layout

```text
desktop_app/                       Gemini-based agent app (audio in -> contextual translation,
                                   per-word emotion colors, suggested scroll speed)
desktop_app_dg/                    Legacy "dg" stack: Deepgram live STT + Groq translation
scrolling_text_esp32c3_mini/       ESP32-C3 Mini firmware (Adafruit NeoMatrix + NimBLE-Arduino)
```

Both desktop apps share the same `transport.py` abstraction (USB serial via `pyserial`, BLE via `bleak`). A radio in each app's GUI picks the transport at start time.

## Wire protocol (same on USB and BLE)

All commands are `\n`-terminated ASCII. Send to the firmware over either:

- USB-CDC `Serial` at 115200 baud, or
- the BLE Nordic UART Service RX characteristic (`6E400002-B5A3-F393-E0A9-E50E24DCCA9E`).

| Command                          | Effect                                      |
|----------------------------------|---------------------------------------------|
| `<text>\n`                       | Scroll `<text>` (queued; current line finishes first) |
| `#S<ms>\n`                       | Set scroll delay in ms (5-200). Applies to the next message. |
| `#C<r>,<g>,<b>\n`                | Set default text color. Each component 0-255. |
| `\x01<r>,<g>,<b>;<word>` inline  | Per-word color marker inside a text payload. |

`READY` is the firmware's idle/boot message.

## Quick start

### Firmware (one-time)

1. Open `scrolling_text_esp32c3_mini/scrolling_text_esp32c3_mini.ino` in Arduino IDE 2.x.
2. Install the **NimBLE-Arduino** library (Library Manager -> "NimBLE-Arduino" by h2zero).
3. Set every `Tools` option as documented in the header comment of the .ino file. The critical one is `USB CDC On Boot: Enabled`.
4. Upload. The matrix should scroll `READY`. The board also advertises BLE as **`LedMatrixC3`**.

### Desktop app (pick one)

```text
cd desktop_app           # or: cd desktop_app_dg
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env   # if present, then edit with your API keys
python speech_to_matrix.py
```

In each GUI, the **Matrix Transport** frame lets you choose:

- **USB**: pick the COM port, click Start. The serial port opens with `dtr/rts=False` (so the C3 isn't reset on connect) and a 3 s `write_timeout`.
- **BLE**: click Scan to discover advertised matrices (filtered by NUS service UUID), pick the one named `LedMatrixC3`, click Start.

API keys go in a `.env` file inside the app's folder; never commit it (handled by `.gitignore`).

## Hardware

- ESP32-C3 Mini (or ESP32C3 Dev Module compatible board)
- WS2812B 8x32 LED matrix wired to `GPIO4` (configurable in the sketch)
- 5V power supply sized for the matrix. Use a >=3 A supply for safety; brightness in the firmware is capped at 30/255 to keep current modest.
- Add a 330-470 ohm series resistor on DIN and a 1000 uF cap across the matrix's 5V/GND rails for clean signal and inrush protection.

## Notes

- The previous ESP32-S2 USB-only firmware lives in the original workspace; only the C3 firmware is included here because BLE requires the C3's radio.
- BLE pairing is not currently encrypted (LE Just Works). Add bonding/passkey via NimBLE if you need privacy.
- The transport layer enforces a 3 s `write_timeout` so a stalled device surfaces an error fast instead of freezing the GUI.
