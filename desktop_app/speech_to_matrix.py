import io
import json
import math
import os
import pathlib
import struct
import threading
import time
import tkinter as tk
import wave
from tkinter import ttk

import sounddevice as sd
from google import genai
from google.genai import types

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
MAX_HISTORY = 10
COLOR_MARKER = "\x01"

SPEECH_RMS_THRESHOLD = 500
GEMINI_INTERVAL = 1.0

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

EMOTION_COLORS = {
    "neutral": (0, 255, 0),
    "calm": (0, 255, 0),
    "happy": (255, 255, 0),
    "excited": (255, 255, 0),
    "angry": (255, 0, 0),
    "frustrated": (255, 0, 0),
    "sad": (0, 0, 255),
    "crying": (0, 0, 255),
    "surprised": (255, 255, 255),
    "emphasis": (255, 255, 255),
    "sarcastic": (128, 0, 128),
    "ironic": (128, 0, 128),
}

GEMINI_RESPONSE_SCHEMA = types.Schema(
    type=types.Type.OBJECT,
    properties={
        "translation": types.Schema(
            type=types.Type.STRING,
            description="Full translated sentence in the target language.",
        ),
        "words": types.Schema(
            type=types.Type.ARRAY,
            description="Per-word breakdown with emotion and color.",
            items=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "word": types.Schema(type=types.Type.STRING),
                    "emotion": types.Schema(type=types.Type.STRING),
                    "color": types.Schema(
                        type=types.Type.STRING,
                        description="R,G,B color value e.g. '255,0,0'",
                    ),
                },
                required=["word", "emotion", "color"],
            ),
        ),
        "overall_emotion": types.Schema(
            type=types.Type.STRING,
            description="Primary emotion detected from the speaker's voice.",
        ),
        "suggested_speed": types.Schema(
            type=types.Type.INTEGER,
            description="Scroll delay in ms (5-120). Lower = faster.",
        ),
        "context_note": types.Schema(
            type=types.Type.STRING,
            description="Optional brief note about conversation context.",
        ),
    },
    required=["translation", "words", "overall_emotion", "suggested_speed"],
)


def build_gemini_prompt(source_lang, target_lang, history):
    history_block = ""
    if history:
        lines = []
        for entry in history:
            lines.append(
                f"- [{entry['source_lang']}] \"{entry['source']}\" "
                f"-> [{entry['target_lang']}] \"{entry['translation']}\" "
                f"(emotion: {entry['emotion']})"
            )
        history_block = (
            "Previous conversation for context:\n"
            + "\n".join(lines)
            + "\n\n"
        )

    return (
        f"{history_block}"
        f"You are a live interpreter and emotional intelligence assistant.\n\n"
        f"Listen to the audio. The speaker is speaking {source_lang}.\n"
        f"Translate their speech to {target_lang}.\n"
        f"When translating to Portuguese, use European Portuguese (Portugal), "
        f"NOT Brazilian Portuguese.\n\n"
        f"Detect the speaker's emotional state from their voice characteristics "
        f"(tone, volume, pace, trembling, breaks, laughter, sighing).\n\n"
        f"For each word in the translation, assign a color based on emotional weight:\n"
        f"- Green 0,255,0 = calm/neutral\n"
        f"- Yellow 255,255,0 = excited/happy\n"
        f"- Red 255,0,0 = angry/frustrated\n"
        f"- Blue 0,0,255 = sad/crying\n"
        f"- White 255,255,255 = emphasis/surprise\n"
        f"- Purple 128,0,128 = sarcasm/irony\n\n"
        f"Suggest a scroll speed (5-120ms delay, lower=faster) based on speech pace:\n"
        f"- Calm speech: 30-40ms\n"
        f"- Excited/fast speech: 15-25ms\n"
        f"- Slow/sad speech: 50-80ms\n"
        f"- Urgent/shouting: 5-15ms\n\n"
        f"Respond with structured JSON only."
    )


def pcm_to_wav_bytes(pcm_data, sample_rate=SAMPLE_RATE, channels=CHANNELS):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_data)
    return buf.getvalue()


def compute_rms(pcm_bytes):
    n_samples = len(pcm_bytes) // 2
    if n_samples == 0:
        return 0.0
    samples = struct.unpack(f"<{n_samples}h", pcm_bytes)
    sum_sq = sum(s * s for s in samples)
    return math.sqrt(sum_sq / n_samples)


def process_with_gemini(client, wav_bytes, source_lang, target_lang, history):
    prompt_text = build_gemini_prompt(source_lang, target_lang, history)
    print(f"[GEMINI] Sending {len(wav_bytes)} bytes ({len(wav_bytes)/SAMPLE_RATE/2:.1f}s audio)...")

    t0 = time.time()
    try:
        response = client.models.generate_content(
            model="gemini-2.5-flash-lite",
            contents=[
                prompt_text,
                types.Part.from_bytes(data=wav_bytes, mime_type="audio/wav"),
            ],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=GEMINI_RESPONSE_SCHEMA,
                temperature=0.3,
            ),
        )
    except Exception as e:
        print(f"[GEMINI] FAIL generate_content: {e!r}")
        raise
    elapsed = time.time() - t0
    txt = response.text
    if txt is None or not str(txt).strip():
        print("[GEMINI] FAIL: empty or missing response text")
        raise ValueError("Gemini returned empty text")
    print(f"[GEMINI] Response in {elapsed:.2f}s: {str(txt)[:200]}")
    try:
        return json.loads(txt)
    except json.JSONDecodeError as e:
        print(f"[GEMINI] FAIL JSON parse: {e!r} text[:500]={str(txt)[:500]!r}")
        raise


def build_colored_serial(words):
    parts = []
    for w in words:
        color_str = w.get("color", "0,255,0")
        parts.append(f"{COLOR_MARKER}{color_str};{w['word']}")
    return " ".join(parts)


def list_input_devices():
    devices = sd.query_devices()
    result = []
    for i, dev in enumerate(devices):
        if dev["max_input_channels"] > 0:
            result.append((i, dev["name"]))
    return result


class App:
    def __init__(self, root):
        self.root = root
        self.root.title("Speech to LED Matrix")
        self.root.resizable(False, False)

        self.running = False
        self.transport = None
        self.gemini_client = None
        self.dg_connection = None
        self.mic_stream = None
        self.last_speech_time = 0.0
        self.sent_ready = True
        self.idle_checker_id = None
        self._mic_thread = None
        self._dg_thread = None
        self._stop_event = threading.Event()
        self._audio_buffer = bytearray()
        self._audio_lock = threading.Lock()
        self.conversation_history = []
        self._user_dragging_speed = False

        self._smoothed_rms = 0.0
        self._has_speech = False
        self._last_gemini_send = 0.0
        self._gemini_seq = 0
        self._latest_result_seq = 0
        self._latest_result_lock = threading.Lock()
        self._gemini_busy = False
        self._dg_send_fail_n = 0
        self._ble_devices = []

        self._build_gui()
        self._update_transport_visibility()

    def _build_gui(self):
        pad = {"padx": 8, "pady": 4}

        frm_gemini = ttk.LabelFrame(self.root, text="Gemini API Key")
        frm_gemini.pack(fill="x", **pad)
        self.gemini_var = tk.StringVar(
            value=os.environ.get("GEMINI_API_KEY", "")
        )
        ttk.Entry(frm_gemini, textvariable=self.gemini_var, show="*", width=50).pack(
            fill="x", **pad
        )

        frm_dg = ttk.LabelFrame(self.root, text="Deepgram API Key (optional, for live preview)")
        frm_dg.pack(fill="x", **pad)
        self.dg_var = tk.StringVar(value=os.environ.get("DEEPGRAM_API_KEY", ""))
        ttk.Entry(frm_dg, textvariable=self.dg_var, show="*", width=50).pack(
            fill="x", **pad
        )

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
        self.mic_var = tk.StringVar(
            value=default_label or (mic_names[0] if mic_names else "")
        )
        self.mic_combo = ttk.Combobox(
            frm_mic, textvariable=self.mic_var, values=mic_names,
            state="readonly", width=45,
        )
        self.mic_combo.pack(side="left", fill="x", expand=True, **pad)
        ttk.Button(frm_mic, text="Refresh", command=self._refresh_mics).pack(
            side="left", **pad
        )

        frm_src = ttk.LabelFrame(self.root, text="Source Language (you speak)")
        frm_src.pack(fill="x", **pad)
        self.src_lang_var = tk.StringVar(value="English")
        for name in LANGUAGES:
            ttk.Radiobutton(
                frm_src, text=name, variable=self.src_lang_var, value=name
            ).pack(side="left", **pad)

        frm_tgt = ttk.LabelFrame(self.root, text="Target Language (matrix shows)")
        frm_tgt.pack(fill="x", **pad)
        self.tgt_lang_var = tk.StringVar(value="Portuguese (PT)")
        for name in LANGUAGES:
            ttk.Radiobutton(
                frm_tgt, text=name, variable=self.tgt_lang_var, value=name
            ).pack(side="left", **pad)

        frm_speed = ttk.LabelFrame(self.root, text="Scroll Speed (auto / manual)")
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

        frm_emotion = ttk.LabelFrame(self.root, text="Detected Emotion")
        frm_emotion.pack(fill="x", **pad)
        self.emotion_var = tk.StringVar(value="--")
        self.emotion_dot = tk.Canvas(frm_emotion, width=16, height=16)
        self.emotion_dot.pack(side="left", **pad)
        self._dot_id = self.emotion_dot.create_oval(2, 2, 14, 14, fill="gray")
        ttk.Label(frm_emotion, textvariable=self.emotion_var).pack(
            side="left", **pad
        )

        frm_log = ttk.LabelFrame(self.root, text="Transcription & Translation")
        frm_log.pack(fill="both", expand=True, **pad)
        self.log_text = tk.Text(
            frm_log, height=14, width=60, state="disabled", wrap="word"
        )
        self.log_text.pack(fill="both", expand=True, **pad)

    def _on_speed_change(self, val):
        ms = int(float(val))
        self.speed_label_var.set(f"Speed: {ms} ms")
        self._user_dragging_speed = True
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

    def _update_speed_from_gemini(self, ms):
        self.speed_label_var.set(f"Speed: {ms} ms (auto)")
        self.speed_scale.set(ms)
        self._send_speed(ms)

    def _set_emotion_display(self, emotion):
        self.emotion_var.set(emotion.capitalize())
        r, g, b = EMOTION_COLORS.get(emotion.lower(), (128, 128, 128))
        hex_color = f"#{r:02x}{g:02x}{b:02x}"
        self.emotion_dot.itemconfig(self._dot_id, fill=hex_color)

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
        if self._mic_thread and self._mic_thread.is_alive():
            self._log("Waiting for previous session to close...")
            self._mic_thread.join(timeout=5.0)

        gemini_key = self.gemini_var.get().strip()
        if not gemini_key:
            print("[STARTUP] FAIL: no Gemini API key in UI")
            self._log("ERROR: Enter your Gemini API key.")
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

        print(f"[STARTUP] Gemini key: {gemini_key[:8]}...{gemini_key[-4:]}")
        self.gemini_client = genai.Client(api_key=gemini_key)
        print("[STARTUP] Gemini client created")
        self._send_speed(int(self.speed_scale.get()))
        self._stop_event.clear()
        self.running = True
        self.sent_ready = True
        self.last_speech_time = 0.0
        self.dg_connection = None
        self.mic_stream = None
        self._user_dragging_speed = False
        self._smoothed_rms = 0.0
        self._has_speech = False
        self._last_gemini_send = 0.0
        self._gemini_seq = 0
        self._latest_result_seq = 0
        self._gemini_busy = False
        self._dg_send_fail_n = 0
        with self._audio_lock:
            self._audio_buffer = bytearray()
        self.conversation_history = []
        self.start_btn.config(text="Stop")
        self.status_var.set("Starting...")

        self._mic_thread = threading.Thread(
            target=self._run_mic_loop, daemon=True
        )
        self._mic_thread.start()

        dg_key = self.dg_var.get().strip()
        if dg_key:
            self._dg_thread = threading.Thread(
                target=self._run_deepgram, args=(dg_key,), daemon=True
            )
            self._dg_thread.start()
        else:
            self._log("No Deepgram key -- live preview disabled.")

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

    # ── Mic loop with continuous Gemini streaming ──

    def _run_mic_loop(self):
        try:
            mic_idx = self._get_selected_mic_index()
            mic = sd.RawInputStream(
                samplerate=SAMPLE_RATE,
                channels=CHANNELS,
                dtype="int16",
                blocksize=BLOCK_SIZE,
                device=mic_idx,
            )
            mic.start()
            self.mic_stream = mic
            mic_label = self.mic_var.get() or f"device {mic_idx}"
            self.root.after(0, self._log, f"[Mic] Recording from: {mic_label}")
            self.root.after(0, lambda: self.status_var.set("Listening..."))
            print(f"[MIC] Started recording from: {mic_label}")

            while not self._stop_event.is_set():
                data, overflowed = mic.read(BLOCK_SIZE)
                if overflowed:
                    print("[MIC] WARN: input buffer overflow; audio may be dropped")
                audio_bytes = bytes(data)

                conn = self.dg_connection
                if conn is not None:
                    try:
                        conn.send_media(audio_bytes)
                    except Exception as e:
                        self._dg_send_fail_n += 1
                        n = self._dg_send_fail_n
                        if n <= 5 or n % 200 == 0:
                            print(f"[DG] send_media fail #{n}: {e!r}")

                rms = compute_rms(audio_bytes)
                self._smoothed_rms = 0.3 * rms + 0.7 * self._smoothed_rms
                now = time.monotonic()

                if rms >= SPEECH_RMS_THRESHOLD:
                    if not self._has_speech:
                        self._has_speech = True
                        self._last_gemini_send = now
                        print(f"[VAD] Speech detected (RMS={rms:.0f})")
                    self.last_speech_time = now
                    self.sent_ready = False

                with self._audio_lock:
                    self._audio_buffer.extend(audio_bytes)

                if (
                    self._has_speech
                    and not self._gemini_busy
                    and now - self._last_gemini_send >= GEMINI_INTERVAL
                ):
                    with self._audio_lock:
                        pcm_copy = bytes(self._audio_buffer)

                    if len(pcm_copy) >= 3200:
                        self._gemini_busy = True
                        self._last_gemini_send = now
                        self._gemini_seq += 1
                        seq = self._gemini_seq
                        src_name = self.src_lang_var.get()
                        tgt_name = self.tgt_lang_var.get()
                        print(f"[VAD] Sending chunk #{seq} ({len(pcm_copy)/SAMPLE_RATE/2:.1f}s)")
                        threading.Thread(
                            target=self._process_gemini_async,
                            args=(pcm_copy, src_name, tgt_name, seq),
                            daemon=True,
                        ).start()

            mic.stop()
            mic.close()
            self.mic_stream = None
            print("[MIC] Stopped")

        except Exception as e:
            import traceback
            print(f"[MIC] ERROR: {e}")
            traceback.print_exc()
            self.root.after(0, self._log, f"ERROR mic: {e}")
            self.root.after(0, self._force_stop_ui)

    # ── Deepgram (optional, preview only) ──

    def _run_deepgram(self, api_key):
        try:
            from deepgram import DeepgramClient
            from deepgram.core.events import EventType

            print("[DG] Creating Deepgram client (preview only)...")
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

                def on_open(_):
                    print("[DG] Preview connected")
                    self.root.after(0, self._log, "[DG Preview] Connected")

                def on_msg(message):
                    if getattr(message, "type", None) != "Results":
                        return
                    try:
                        transcript = message.channel.alternatives[0].transcript
                    except (AttributeError, IndexError):
                        return
                    if transcript and transcript.strip():
                        is_final = getattr(message, "is_final", False)
                        if not is_final:
                            self.root.after(0, self.live_var.set, f"... {transcript}")
                        else:
                            self.root.after(0, self.live_var.set, transcript)

                def on_close(_):
                    print("[DG] Preview closed")

                def on_error(e):
                    import traceback
                    print(f"[DG] Preview error: {e!r}")
                    traceback.print_exc()

                connection.on(EventType.OPEN, on_open)
                connection.on(EventType.MESSAGE, on_msg)
                connection.on(EventType.CLOSE, on_close)
                connection.on(EventType.ERROR, on_error)

                listen_thread = threading.Thread(
                    target=connection.start_listening, daemon=True
                )
                listen_thread.start()

                self._stop_event.wait()

                try:
                    connection.send_close_stream()
                except Exception as e:
                    print(f"[DG] send_close_stream: {e!r}")
                self.dg_connection = None
                listen_thread.join(timeout=5.0)

        except Exception as e:
            import traceback
            print(f"[DG] Preview failed (non-critical): {e!r}")
            traceback.print_exc()
            self.root.after(0, self._log, f"[DG Preview] Failed: {e}")
            self.dg_connection = None

    # ── Helpers ──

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

    # ── Gemini processing ──

    def _process_gemini_async(self, pcm_data, src_name, tgt_name, seq):
        print(f"[GEMINI #{seq}] Processing {len(pcm_data)/SAMPLE_RATE/2:.1f}s of audio...")

        try:
            try:
                wav_bytes = pcm_to_wav_bytes(pcm_data)
            except Exception as e:
                print(f"[PROCESS] FAIL pcm_to_wav_bytes seq={seq}: {e!r}")
                raise

            result = process_with_gemini(
                self.gemini_client,
                wav_bytes,
                src_name,
                tgt_name,
                self.conversation_history,
            )

            with self._latest_result_lock:
                if seq < self._latest_result_seq:
                    print(f"[GEMINI #{seq}] Stale result (latest is #{self._latest_result_seq}), discarding")
                    return
                self._latest_result_seq = seq

            translation = result.get("translation", "?")
            words = result.get("words", [])
            overall_emotion = result.get("overall_emotion", "neutral")
            suggested_speed = result.get("suggested_speed", 30)
            context_note = result.get("context_note", "")
            suggested_speed = max(5, min(120, suggested_speed))

            print(f"[GEMINI #{seq}] -> \"{translation}\" [{overall_emotion}] {suggested_speed}ms")

            self.conversation_history = self.conversation_history[-(MAX_HISTORY - 1):]
            self.conversation_history.append({
                "source_lang": src_name,
                "target_lang": tgt_name,
                "source": translation,
                "translation": translation,
                "emotion": overall_emotion,
            })

            self.root.after(0, self._set_emotion_display, overall_emotion)
            if context_note:
                self.root.after(0, self._log, f"[Context] {context_note}")
            self.root.after(
                0, self._log,
                f"[{overall_emotion}] {translation}",
            )

            if not self._user_dragging_speed:
                self.root.after(0, self._update_speed_from_gemini, suggested_speed)
            else:
                print(
                    f"[SERIAL] user holds speed slider: skip auto #S in GUI "
                    f"(gemini wanted {suggested_speed}ms); worker still sends #S+text for matrix"
                )

            if self.transport and self.transport.is_connected:
                try:
                    self._send_speed(suggested_speed)
                    if words:
                        self.transport.write_line(build_colored_serial(words))
                        print(f"[XPORT] sent colored seq={seq}")
                    else:
                        self.transport.write_line(translation)
                        print(f"[XPORT] sent plain seq={seq}")
                except Exception as e:
                    print(f"[PROCESS] FAIL transport after Gemini seq={seq}: {e!r}")
            else:
                print(
                    f"[XPORT] skip matrix line after Gemini: "
                    f"connected={self.transport.is_connected if self.transport else False} "
                    f"seq={seq}"
                )

        except Exception as e:
            import traceback
            print(f"[GEMINI #{seq}] ERROR: {e}")
            traceback.print_exc()
            self.root.after(0, self._log, f"ERROR Gemini: {e}")
        finally:
            self._gemini_busy = False
            self._last_gemini_send = time.monotonic()
            if self._has_speech and not self._stop_event.is_set():
                with self._audio_lock:
                    fresh = bytes(self._audio_buffer)
                if len(fresh) > len(pcm_data):
                    self._gemini_busy = True
                    self._gemini_seq += 1
                    new_seq = self._gemini_seq
                    src = self.src_lang_var.get()
                    tgt = self.tgt_lang_var.get()
                    print(f"[VAD] Re-triggering chunk #{new_seq} ({len(fresh)/SAMPLE_RATE/2:.1f}s)")
                    threading.Thread(
                        target=self._process_gemini_async,
                        args=(fresh, src, tgt, new_seq),
                        daemon=True,
                    ).start()


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
