"""Matrix transport abstractions: USB serial or BLE-UART (Nordic UART Service).

Both transports expose the same minimal interface used by the speech-to-matrix
desktop apps:

    Transport.write_line(text: str) -> None
    Transport.close() -> None
    Transport.is_connected: bool

A line is whatever the firmware's parser expects: '\\n'-terminated. Callers
pass the payload without the trailing newline; the transport appends it.
"""
from __future__ import annotations

import asyncio
import threading
import time
from typing import List, Optional, Tuple

import serial
import serial.tools.list_ports

NUS_SERVICE_UUID = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
NUS_RX_CHAR_UUID = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
NUS_TX_CHAR_UUID = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"

DEFAULT_BLE_NAME = "LedMatrixC3"
WRITE_TIMEOUT_S = 3.0


def list_serial_ports() -> List[str]:
    return [p.device for p in serial.tools.list_ports.comports()]


class SerialTransport:
    """USB-CDC transport using pyserial.

    Opens with DTR/RTS deasserted to avoid pulsing the ESP32 auto-reset line,
    and uses a bounded write_timeout so a stalled device surfaces an error
    quickly instead of freezing the GUI.
    """

    def __init__(self, port: str, baud: int = 115200):
        self._port = port
        s = serial.Serial()
        s.port = port
        s.baudrate = baud
        s.timeout = 1
        s.write_timeout = WRITE_TIMEOUT_S
        try:
            s.dtr = False
            s.rts = False
        except Exception as e:
            print(f"[SERIAL] warn: setting DTR/RTS pre-open failed: {e!r}")
        s.open()
        self._ser = s
        print(
            f"[SERIAL] opened {port!r} baud={baud} write_timeout={WRITE_TIMEOUT_S} "
            f"is_open={s.is_open}"
        )

    @property
    def is_connected(self) -> bool:
        try:
            return bool(self._ser and self._ser.is_open)
        except Exception:
            return False

    def write_line(self, text: str) -> None:
        if not self.is_connected:
            print("[SERIAL] skip write: not connected")
            return
        encoded = text.encode("ascii", errors="replace")
        if len(encoded) > 500:
            print(f"[SERIAL] warn: truncating payload {len(encoded)} -> 500 bytes")
            encoded = encoded[:500]
        line = encoded + b"\n"
        try:
            self._ser.write(line)
            self._ser.flush()
            preview = encoded[:80].decode("ascii", errors="replace")
            if len(encoded) > 80:
                preview += "..."
            print(
                f"[SERIAL] ok: wrote {len(line)} bytes, payload_len={len(encoded)} "
                f"preview={preview!r}"
            )
        except Exception as e:
            print(f"[SERIAL] FAIL write/flush: {e!r}")
            raise

    def close(self) -> None:
        try:
            if self._ser and self._ser.is_open:
                self._ser.close()
                print(f"[SERIAL] closed {self._port!r}")
        except Exception as e:
            print(f"[SERIAL] FAIL on close: {e!r}")
        finally:
            self._ser = None


class BleTransport:
    """BLE-UART (Nordic UART Service) transport using bleak.

    A single asyncio loop runs in a background daemon thread. write_line()
    posts a coroutine to that loop and waits up to WRITE_TIMEOUT_S for the
    GATT write to complete, mirroring SerialTransport's bounded write semantics.
    """

    def __init__(self, address: str, name: Optional[str] = None):
        self._address = address
        self._name = name or address
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._loop_thread: Optional[threading.Thread] = None
        self._client = None
        self._connected = False
        self._on_notify_text = None
        self._start_loop()

    def _start_loop(self) -> None:
        ready = threading.Event()

        def _run():
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            ready.set()
            self._loop.run_forever()

        self._loop_thread = threading.Thread(target=_run, name="BleLoop", daemon=True)
        self._loop_thread.start()
        ready.wait(timeout=2.0)

    def _submit(self, coro, timeout: float = WRITE_TIMEOUT_S):
        if self._loop is None:
            raise RuntimeError("BLE loop not running")
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return fut.result(timeout=timeout)

    def set_notify_callback(self, cb) -> None:
        """Optional: callback invoked with each decoded notify payload (str)."""
        self._on_notify_text = cb

    def connect(self, timeout: float = 8.0) -> None:
        from bleak import BleakClient

        async def _do_connect():
            client = BleakClient(self._address, timeout=timeout)
            await client.connect()
            return client

        self._client = self._submit(_do_connect(), timeout=timeout + 2.0)

        def _notify_handler(_char, data: bytearray):
            try:
                txt = bytes(data).decode("utf-8", errors="replace")
            except Exception:
                txt = repr(bytes(data))
            print(f"[BLE] notify: {txt!r}")
            if self._on_notify_text:
                try:
                    self._on_notify_text(txt)
                except Exception as e:
                    print(f"[BLE] notify cb error: {e!r}")

        async def _start_notify():
            try:
                await self._client.start_notify(NUS_TX_CHAR_UUID, _notify_handler)
            except Exception as e:
                print(f"[BLE] start_notify failed: {e!r}")

        try:
            self._submit(_start_notify(), timeout=4.0)
        except Exception as e:
            print(f"[BLE] start_notify submit failed: {e!r}")

        self._connected = True
        print(f"[BLE] connected to {self._name!r} ({self._address})")

    @property
    def is_connected(self) -> bool:
        try:
            return bool(self._connected and self._client and self._client.is_connected)
        except Exception:
            return False

    def write_line(self, text: str) -> None:
        if not self.is_connected:
            print("[BLE] skip write: not connected")
            return
        encoded = text.encode("utf-8", errors="replace")
        if len(encoded) > 500:
            print(f"[BLE] warn: truncating payload {len(encoded)} -> 500 bytes")
            encoded = encoded[:500]
        payload = encoded + b"\n"

        async def _do_write():
            await self._client.write_gatt_char(NUS_RX_CHAR_UUID, payload, response=False)

        try:
            self._submit(_do_write(), timeout=WRITE_TIMEOUT_S)
            preview = encoded[:80].decode("ascii", errors="replace")
            if len(encoded) > 80:
                preview += "..."
            print(
                f"[BLE] ok: wrote {len(payload)} bytes, payload_len={len(encoded)} "
                f"preview={preview!r}"
            )
        except Exception as e:
            print(f"[BLE] FAIL write_gatt_char: {e!r}")
            raise

    def close(self) -> None:
        client = self._client
        loop = self._loop

        async def _do_close():
            try:
                if client and client.is_connected:
                    try:
                        await client.stop_notify(NUS_TX_CHAR_UUID)
                    except Exception:
                        pass
                    await client.disconnect()
            except Exception as e:
                print(f"[BLE] FAIL on disconnect: {e!r}")

        try:
            if loop and loop.is_running():
                self._submit(_do_close(), timeout=4.0)
        except Exception as e:
            print(f"[BLE] close submit error: {e!r}")
        finally:
            self._connected = False
            self._client = None
            try:
                if loop and loop.is_running():
                    loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass
            print(f"[BLE] closed {self._name!r}")


def scan_ble_devices(timeout: float = 4.0) -> List[Tuple[str, str]]:
    """Synchronously scan for advertised NUS-equipped devices.

    Returns a list of (address, display_name). display_name falls back to
    "<unknown>" if the device doesn't advertise a name.
    """
    from bleak import BleakScanner

    found: List[Tuple[str, str]] = []

    async def _do_scan():
        devices = await BleakScanner.discover(
            timeout=timeout, return_adv=True, service_uuids=[NUS_SERVICE_UUID]
        )
        out: List[Tuple[str, str]] = []
        for addr, (dev, adv) in devices.items():
            name = (dev.name or adv.local_name or "<unknown>")
            out.append((addr, name))
        return out

    loop = asyncio.new_event_loop()
    try:
        found = loop.run_until_complete(_do_scan())
    finally:
        try:
            loop.close()
        except Exception:
            pass

    return found
