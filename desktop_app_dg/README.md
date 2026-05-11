# desktop_app_dg ("dg" stack)

Legacy **Deepgram** live streaming STT + **Groq** (`llama-3.3-70b-versatile`) context translation. Same idea as the old standalone `desktop_app_old` folder. The main app under `../desktop_app/` uses Gemini + optional Deepgram preview.

**Nickname:** "dg" = Deepgram + Groq.

## Run

```text
cd desktop_app_dg
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
# edit .env with your keys
python speech_to_matrix.py
```

## Keys

- `DEEPGRAM_API_KEY` — required for live transcription
- `GROQ_API_KEY` — required for translation

## Serial

Sends plain translated text + `#S<ms>\\n` for scroll speed (same as the main app). Use any ESP32 firmware that implements that protocol.
