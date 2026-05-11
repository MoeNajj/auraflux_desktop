import os
import pathlib
import threading
import time
import tkinter as tk
from tkinter import ttk

import sounddevice as sd
from deepgram import DeepgramClient
from deepgram.core.events import EventType
from groq import Groq

from transport import (
    BleTransport,
    SerialTransport,
    list_serial_ports,
    scan_ble_devices,
)


def load_env():
    env_path = pathlib.Path(__file__).parent / ".env"
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                os.environ.setdefault(key.strip(), value.strip())


load_env()

SAMPLE_RATE = 16000
CHANNELS = 1
BLOCK_SIZE = 4096
IDLE_TIMEOUT = 50

LANGUAGES = {
    "English": "en",
    "Portuguese (PT)": "pt",
    "Arabic": "ar",
}

DG_LANG_CODES = {
    "en": "en",
    "pt": "pt-PT",
    "ar": "ar",
}


def list_input_devices():
    devices = sd.query_devices()
    result = []
    for i, dev in enumerate(devices):
        if dev["max_input_channels"] > 0:
            result.append((i, dev["name"]))
    return result


def translate(client, text, source_lang, target_lang):
    try:
        response = client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            messages=[
                {
                    "role": "system",
                    "content": (
                        f"Translate from {source_lang} to {target_lang}. "
                        "When translating to Portuguese, use European Portuguese "
                        "(Portugal), NOT Brazilian Portuguese. "
                        "Output ONLY the translation, nothing else. "
                        "Preserve meaning and context."
                    ),
                },
                {"role": "user", "content": text},
            ],
            temperature=0.3,
            max_tokens=256,
        )
    except Exception as e:
        print(f"[GROQ] FAIL chat.completions: {e!r}")
        raise
    return response.choices[0].message.content.strip()


class App:
    def __init__(self, root):
        self.root = root
        self.root.title("Speech to LED Matrix (dg)")
        self.root.resizable(False, False)

        self.running = False
        self.transport = None
        self.groq_client = None
        self.dg_connection = None
        self.mic_stream = None
        self.last_speech_time = 0.0
        self.sent_ready = True
        self.idle_checker_id = None
        self._dg_thread = None
        self._stop_event = threading.Event()
        self._dg_send_fail_n = 0
        self._ble_devices = []

        self._build_gui()
        self._update_transport_visibility()

    def _build_gui(self):
        pad = {"padx": 8, "pady": 4}

        frm_dg = ttk.LabelFrame(self.root, text="Deepgram API Key")
        frm_dg.pack(fill="x", **pad)
        self.dg_var = tk.StringVar(value=os.environ.get("DEEPGRAM_API_KEY", ""))
        ttk.Entry(frm_dg, textvariable=self.dg_var, show="*", width=50).pack(fill="x", **pad)

        frm_groq = ttk.LabelFrame(self.root, text="Groq API Key (for translation)")
        frm_groq.pack(fill="x", **pad)
        self.groq_var = tk.StringVar(value=os.environ.get("GROQ_API_KEY", ""))
        ttk.Entry(frm_groq, textvariable=self.groq_var, show="*", width=50).pack(fill="x", **pad)

        frm_xport = ttk.LabelFrame(self.root, text="Matrix Transport")
        frm_xport.pack(fill="x", **pad)

        frm_radio = ttk.Frame(frm_xport)
        frm_radio.pack(fill="x", **pad)
        self.transport_var = tk.StringVar(value="usb")
        ttk.Radiobutton(
            frm_radio, text="USB", variable=self.transport_var, value="usb",
            command=self._update_transport_visibility,
        ).pack(side="left", **pad)
        ttk.Radiobutton(
            frm_radio, text="BLE", variable=self.transport_var, value="ble",
            command=self._update_transport_visibility,
        ).pack(side="left", **pad)
        self.transport_status_var = tk.StringVar(value="Disconnected")
        ttk.Label(frm_radio, textvariable=self.transport_status_var).pack(side="left", **pad)

        self.frm_usb = ttk.Frame(frm_xport)
        ports = list_serial_ports()
        self.port_var = tk.StringVar(value=ports[0] if ports else "")
        self.port_combo = ttk.Combobox(
            self.frm_usb, textvariable=self.port_var, values=ports,
            state="readonly", width=20,
        )
        self.port_combo.pack(side="left", **pad)
        ttk.Button(self.frm_usb, text="Refresh", command=self._refresh_ports).pack(
            side="left", **pad
        )

        self.frm_ble = ttk.Frame(frm_xport)
        self.ble_var = tk.StringVar(value="")
        self.ble_combo = ttk.Combobox(
            self.frm_ble, textvariable=self.ble_var, values=[],
            state="readonly", width=40,
        )
        self.ble_combo.pack(side="left", fill="x", expand=True, **pad)
        self.scan_btn = ttk.Button(self.frm_ble, text="Scan", command=self._scan_ble)
        self.scan_btn.pack(side="left", **pad)

        frm_mic = ttk.LabelFrame(self.root, text="Microphone")
        frm_mic.pack(fill="x", **pad)
        self._input_devices = list_input_devices()
        mic_names = [f"{idx}: {name}" for idx, name in self._input_devices]
        default_idx = sd.default.device[0]
        default_label = ""
        for idx, name in self._input_devices:
            if idx == default_idx:
                default_label = f"{idx}: {name}"
                break
        self.mic_var = tk.StringVar(value=default_label or (mic_names[0] if mic_names else ""))
        self.mic_combo = ttk.Combobox(
            frm_mic, textvariable=self.mic_var, values=mic_names, state="readonly", width=45
        )
        self.mic_combo.pack(side="left", fill="x", expand=True, **pad)
        ttk.Button(frm_mic, text="Refresh", command=self._refresh_mics).pack(
            side="left", **pad
        )

        frm_src = ttk.LabelFrame(self.root, text="Source Language (you speak)")
        frm_src.pack(fill="x", **pad)
        self.src_lang_var = tk.StringVar(value="English")
        for name in LANGUAGES:
            ttk.Radiobutton(frm_src, text=name, variable=self.src_lang_var, value=name).pack(
                side="left", **pad
            )

        frm_tgt = ttk.LabelFrame(self.root, text="Target Language (matrix shows)")
        frm_tgt.pack(fill="x", **pad)
        self.tgt_lang_var = tk.StringVar(value="Portuguese (PT)")
        for name in LANGUAGES:
            ttk.Radiobutton(frm_tgt, text=name, variable=self.tgt_lang_var, value=name).pack(
                side="left", **pad
            )

        frm_speed = ttk.LabelFrame(self.root, text="Scroll Speed")
        frm_speed.pack(fill="x", **pad)
        self.speed_label_var = tk.StringVar(value="Speed: 30 ms")
        self.speed_scale = tk.Scale(
            frm_speed, from_=5, to=120, orient="horizontal",
            command=self._on_speed_change, showvalue=False,
        )
        self.speed_scale.set(30)
        self.speed_scale.pack(side="left", fill="x", expand=True, **pad)
        ttk.Label(frm_speed, textvariable=self.speed_label_var, width=16).pack(
            side="left", **pad
        )

        frm_ctrl = ttk.Frame(self.root)
        frm_ctrl.pack(fill="x", **pad)
        self.start_btn = ttk.Button(frm_ctrl, text="Start", command=self._toggle)
        self.start_btn.pack(side="left", **pad)
        self.status_var = tk.StringVar(value="Stopped")
        ttk.Label(frm_ctrl, textvariable=self.status_var).pack(side="left", **pad)

        frm_live = ttk.LabelFrame(self.root, text="Live Preview (Deepgram)")
        frm_live.pack(fill="x", **pad)
        self.live_var = tk.StringVar(value="")
        ttk.Label(frm_live, textvariable=self.live_var, wraplength=450, anchor="w").pack(
            fill="x", **pad
        )

        frm_log = ttk.LabelFrame(self.root, text="Transcription & Translation")
        frm_log.pack(fill="both", expand=True, **pad)
        self.log_text = tk.Text(frm_log, height=14, width=60, state="disabled", wrap="word")
        self.log_text.pack(fill="both", expand=True, **pad)

    def _on_speed_change(self, val):
        ms = int(float(val))
        self.speed_label_var.set(f"Speed: {ms} ms")
        self._send_speed(ms)

    def _send_speed(self, ms):
        if not (self.transport and self.transport.is_connected):
            print(f"[XPORT] skip #S: not connected (ms={ms})")
            return
        try:
            self.transport.write_line(f"#S{ms}")
            print(f"[XPORT] ok #S: {ms} ms")
        except Exception as e:
            print(f"[XPORT] FAIL #S: {e!r} (ms={ms})")

    def _update_transport_visibility(self):
        if self.transport_var.get() == "usb":
            self.frm_ble.forget()
            self.frm_usb.pack(fill="x")
        else:
            self.frm_usb.forget()
            self.frm_ble.pack(fill="x")

    def _refresh_ports(self):
        ports = list_serial_ports()
        self.port_combo["values"] = ports
        if ports and not self.port_var.get():
            self.port_var.set(ports[0])

    def _scan_ble(self):
        self.scan_btn.config(state="disabled")
        self.transport_status_var.set("Scanning...")
        self._log("[BLE] Scanning for matrix devices...")

        def _do_scan():
            try:
                devs = scan_ble_devices(timeout=4.0)
            except Exception as e:
                self.root.after(0, self._log, f"[BLE] Scan failed: {e}")
                self.root.after(0, self.transport_status_var.set, "Scan failed")
                self.root.after(0, lambda: self.scan_btn.config(state="normal"))
                return
            self.root.after(0, self._on_scan_done, devs)

        threading.Thread(target=_do_scan, daemon=True).start()

    def _address_from_label(self, label):
        if not label:
            return None
        for addr, name in self._ble_devices:
            if label == f"{name} ({addr})":
                return addr
        return None

    def _on_scan_done(self, devs):
        self._ble_devices = devs
        labels = [f"{name} ({addr})" for addr, name in devs]
        self.ble_combo["values"] = labels
        if labels:
            self.ble_var.set(labels[0])
            self.transport_status_var.set(f"Found {len(labels)} device(s)")
            self._log(f"[BLE] Found {len(labels)} device(s).")
        else:
            self.ble_var.set("")
            self.transport_status_var.set("No devices found")
            self._log("[BLE] No matrix devices found. Is the board powered and advertising?")
        self.scan_btn.config(state="normal")

    def _refresh_mics(self):
        self._input_devices = list_input_devices()
        mic_names = [f"{idx}: {name}" for idx, name in self._input_devices]
        self.mic_combo["values"] = mic_names
        if mic_names and not self.mic_var.get():
            self.mic_var.set(mic_names[0])

    def _get_selected_mic_index(self):
        val = self.mic_var.get()
        if val:
            try:
                return int(val.split(":")[0])
            except (ValueError, IndexError):
                pass
        return None

    def _log(self, msg):
        self.log_text.config(state="normal")
        self.log_text.insert("end", msg + "\n")
        self.log_text.see("end")
        self.log_text.config(state="disabled")

    def _toggle(self):
        if self.running:
            self._stop()
        else:
            self._start()

    def _start(self):
        if self._dg_thread and self._dg_thread.is_alive():
            self._log("Waiting for previous session to close...")
            self._dg_thread.join(timeout=5.0)

        dg_key = self.dg_var.get().strip()
        if not dg_key:
            print("[STARTUP] FAIL: no Deepgram API key")
            self._log("ERROR: Enter your Deepgram API key.")
            return

        groq_key = self.groq_var.get().strip()
        if not groq_key:
            print("[STARTUP] FAIL: no Groq API key")
            self._log("ERROR: Enter your Groq API key.")
            return

        self.transport = None
        mode = self.transport_var.get()
        if mode == "usb":
            port = self.port_var.get()
            if port:
                try:
                    self.transport = SerialTransport(port)
                    self.transport_status_var.set(f"Connected (USB): {port}")
                except Exception as e:
                    print(f"[SERIAL] FAIL open {port!r}: {e!r}")
                    self._log(f"WARNING: Cannot open {port}: {e}")
                    self._log("Continuing without matrix output.")
                    self.transport_status_var.set("Error")
            else:
                print("[SERIAL] no COM port selected; running without matrix output")
                self._log("No serial port selected. Running without LED matrix.")
                self.transport_status_var.set("No port selected")
        else:
            label = self.ble_var.get()
            address = self._address_from_label(label)
            if not address:
                self._log("No BLE device selected. Click Scan and choose a device.")
                self.transport_status_var.set("No BLE device selected")
            else:
                try:
                    name = label.rsplit("(", 1)[0].strip() if "(" in label else address
                    self.transport_status_var.set(f"Connecting (BLE): {name}")
                    bt = BleTransport(address, name=name)
                    bt.connect(timeout=8.0)
                    self.transport = bt
                    self.transport_status_var.set(f"Connected (BLE): {name}")
                except Exception as e:
                    print(f"[BLE] FAIL connect {address!r}: {e!r}")
                    self._log(f"WARNING: Cannot connect BLE {address}: {e}")
                    self._log("Continuing without matrix output.")
                    self.transport_status_var.set("BLE error")

        self.groq_client = Groq(api_key=groq_key)
        print("[GROQ] client created (key from UI)")
        self._send_speed(int(self.speed_scale.get()))
        self._stop_event.clear()
        self.running = True
        self.sent_ready = True
        self.last_speech_time = 0.0
        self.dg_connection = None
        self.mic_stream = None
        self._dg_send_fail_n = 0
        self.start_btn.config(text="Stop")
        self.status_var.set("Connecting...")

        self._dg_thread = threading.Thread(
            target=self._run_deepgram, args=(dg_key,), daemon=True
        )
        self._dg_thread.start()

        self._start_idle_checker()

    def _stop(self):
        self.running = False
        self._stop_event.set()
        self.start_btn.config(text="Start")
        self.status_var.set("Stopping...")
        self.live_var.set("")

        if self.idle_checker_id:
            self.root.after_cancel(self.idle_checker_id)
            self.idle_checker_id = None

        if self.transport:
            try:
                self.transport.close()
            except Exception as e:
                print(f"[XPORT] FAIL on stop/close: {e!r}")
            self.transport = None
        self.transport_status_var.set("Disconnected")

        self._log("[Stopped]")
        self.status_var.set("Stopped")

    def _start_idle_checker(self):
        if not self.running:
            return
        if (
            not self.sent_ready
            and self.last_speech_time > 0
            and time.monotonic() - self.last_speech_time >= IDLE_TIMEOUT
        ):
            self.sent_ready = True
            if self.transport and self.transport.is_connected:
                try:
                    self.transport.write_line("READY")
                except Exception as e:
                    print(f"[XPORT] FAIL idle READY: {e!r}")
            else:
                print("[XPORT] skip idle READY: not connected")
            self._log("[Idle] READY")
            self.live_var.set("")
        self.idle_checker_id = self.root.after(5000, self._start_idle_checker)

    def _run_deepgram(self, api_key):
        mic = None
        try:
            dg_client = DeepgramClient(api_key=api_key)
            src_code = LANGUAGES[self.src_lang_var.get()]
            dg_lang = DG_LANG_CODES.get(src_code, src_code)

            with dg_client.listen.v1.connect(
                model="nova-3",
                language=dg_lang,
                encoding="linear16",
                sample_rate=str(SAMPLE_RATE),
                interim_results="true",
                utterance_end_ms="1500",
                endpointing="300",
                punctuate="true",
                smart_format="true",
            ) as connection:
                self.dg_connection = connection

                ready_event = threading.Event()

                def on_open(_):
                    ready_event.set()
                    self.root.after(0, self._on_dg_open)

                def on_err(e):
                    print(f"[DG] connection ERROR: {e!r}")
                    self.root.after(0, self._log, f"ERROR: {e}")

                connection.on(EventType.OPEN, on_open)
                connection.on(EventType.MESSAGE, self._on_dg_message)
                connection.on(EventType.ERROR, on_err)
                connection.on(EventType.CLOSE, lambda _: self.root.after(
                    0, self._on_dg_close
                ))

                listen_thread = threading.Thread(
                    target=connection.start_listening, daemon=True
                )
                listen_thread.start()

                if not ready_event.wait(timeout=10):
                    print("[DG] FAIL: ready_event timeout (10s), no OPEN")
                    self.root.after(0, self._log, "ERROR: Deepgram connection timed out.")
                    self.root.after(0, self._force_stop_ui)
                    return

                mic_idx = self._get_selected_mic_index()
                mic = sd.RawInputStream(
                    samplerate=SAMPLE_RATE,
                    channels=CHANNELS,
                    dtype="int16",
                    blocksize=BLOCK_SIZE,
                    device=mic_idx,
                    callback=self._mic_callback,
                )
                mic.start()
                self.mic_stream = mic
                mic_label = self.mic_var.get() or f"device {mic_idx}"
                self.root.after(0, self._log, f"[Mic] Recording from: {mic_label}")

                self._stop_event.wait()

                mic.stop()
                mic.close()
                self.mic_stream = None
                mic = None

                try:
                    connection.send_close_stream()
                except Exception as e:
                    print(f"[DG] send_close_stream: {e!r}")
                self.dg_connection = None
                listen_thread.join(timeout=5.0)

        except Exception as e:
            import traceback
            print(f"[DG] _run_deepgram exception: {e!r}")
            traceback.print_exc()
            self.root.after(0, self._log, f"ERROR: {e}")
            self.root.after(0, self._force_stop_ui)
        finally:
            if mic is not None:
                try:
                    mic.stop()
                    mic.close()
                except Exception:
                    pass
                self.mic_stream = None
            self.dg_connection = None

    def _force_stop_ui(self):
        print("[UI] _force_stop_ui (error path)")
        self.running = False
        self._stop_event.set()
        self.start_btn.config(text="Start")
        self.status_var.set("Stopped")
        self.live_var.set("")
        if self.idle_checker_id:
            self.root.after_cancel(self.idle_checker_id)
            self.idle_checker_id = None

    def _mic_callback(self, indata, frames, time_info, status):
        if status and str(status) != "input overflow":
            print(f"[MIC] status: {status}")
        conn = self.dg_connection
        if not self.running or conn is None:
            return
        try:
            conn.send_media(bytes(indata))
        except Exception as e:
            self._dg_send_fail_n += 1
            n = self._dg_send_fail_n
            if n <= 5 or n % 200 == 0:
                print(f"[DG] send_media fail #{n}: {e!r}")

    def _on_dg_open(self):
        self.status_var.set("Listening...")
        self._log("[Connected] Deepgram stream open")

    def _on_dg_close(self):
        if self.running:
            self.status_var.set("Disconnected")
            self._log("[Disconnected] Deepgram stream closed")

    def _on_dg_message(self, message):
        msg_type = getattr(message, "type", None)
        if msg_type != "Results":
            return

        try:
            channel = message.channel
            alternatives = channel.alternatives
            if not alternatives:
                return
            transcript = alternatives[0].transcript
        except (AttributeError, IndexError):
            return

        if not transcript or not transcript.strip():
            return

        is_final = getattr(message, "is_final", False)

        self.last_speech_time = time.monotonic()
        self.sent_ready = False

        if not is_final:
            self.root.after(0, self.live_var.set, f"... {transcript}")
            return

        self.root.after(0, self.live_var.set, "")

        src_name = self.src_lang_var.get()
        tgt_name = self.tgt_lang_var.get()

        if src_name == tgt_name:
            self.root.after(0, self._log, f"[{src_name}] {transcript}")
            output = transcript
        else:
            self.root.after(0, self._log, f"[{src_name} -> {tgt_name}] {transcript}")
            try:
                output = translate(self.groq_client, transcript, src_name, tgt_name)
            except Exception as e:
                import traceback
                print(f"[GROQ] translate fail: {e!r}")
                traceback.print_exc()
                self.root.after(0, self._log, f"ERROR translating: {e}")
                output = transcript
            self.root.after(0, self._log, f"[Translation] {output}")

        if self.transport and self.transport.is_connected:
            try:
                self.transport.write_line(output)
            except Exception as e:
                import traceback
                print(f"[XPORT] FAIL in _on_dg_message: {e!r}")
                traceback.print_exc()
                self.root.after(0, self._log, f"ERROR transport: {e}")
        else:
            print(
                f"[XPORT] skip translation send: transport="
                f"{'set' if self.transport else 'None'} "
                f"connected={self.transport.is_connected if self.transport else False}"
            )


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
