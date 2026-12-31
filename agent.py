import ctypes
import pyautogui
import io
import json
import os
import re
import subprocess
import threading
import time
import wave
import webbrowser
import tkinter as tk
from tkinter import scrolledtext, simpledialog, messagebox
import requests

try:
    from google import genai
    from google.genai import types
    GENAI_OK = True
    GENAI_ERR = ""
except Exception as e:
    GENAI_OK = False
    GENAI_ERR = str(e)

try:
    import numpy as np
    import sounddevice as sd
    VOICE_OK = True
    VOICE_ERR = ""
except Exception as e:
    VOICE_OK = False
    VOICE_ERR = str(e)

# Read keys safely from Windows Environment Variables (never hardcode!)
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()
gemini_client = genai.Client(api_key=GEMINI_API_KEY) if (GENAI_OK and GEMINI_API_KEY) else None

chat_history = []
mic_active = False
stream = None

FS = 16000
BLOCK_SIZE = 1024
SILENCE_THRESHOLD = 450      # Adjust slightly higher if room has fan noise
SILENCE_SECONDS = 0.6        # Pause duration to trigger command
MIN_SPEECH_SECONDS = 0.35

# --- ACTIVE WINDOW DETECTOR (Zero extra packages, Windows built-in) ---
def get_active_window_title():
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        length = user32.GetWindowTextLengthW(hwnd)
        if length == 0:
            return "Unknown"
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        return buf.value.strip() or "Unknown"
    except Exception:
        return "Unknown"

def focus_previous_if_self():
    """If focus is currently on our own Agent window, switch back to the previous app."""
    title = get_active_window_title()
    if "Hybrid System Agent" in title:
        pyautogui.hotkey("alt", "tab")
        time.sleep(0.18)
        return get_active_window_title()
    return title

SYSTEM_PROMPT = """You are a fast, smart Windows 11 desktop assistant for a user speaking English or Hinglish/Hindi.
You are given the user's current Active Window Title and recent conversation history.
Use the Active Window Title to decide smartly:
- If YouTube is already open in the Active Window, use "search_active" instead of opening a new tab!
- If the user says "scroll down/up", "neeche/upar karo", "pause", "play", "close tab", use "gui".
- Understand follow-ups like "uske andar", "usko band karo", "search it", etc.

Always reply with ONLY a valid JSON object (no markdown, no extra text) in ONE of these formats:
1) {"type": "gui", "action": "scroll", "amount": -600, "say": "Scrolling down"}   (negative = down, positive = up)
2) {"type": "gui", "action": "hotkey", "keys": ["ctrl", "w"], "say": "Closing tab"}
3) {"type": "gui", "action": "search_active", "query": "trending song", "say": "Searching in active tab"}
4) {"type": "gui", "action": "click", "say": "Clicking"}
5) {"type": "ps", "cmd": "<single safe Windows PowerShell command>", "say": "<short status>"}
6) {"type": "url", "url": "<https://...>", "say": "<short status>"}
7) {"type": "reply", "say": "<short helpful answer if no system action is needed>"}
"""

# --- LAYER 1: Instant Local Shortcuts (0 API, 0.1s) ---
def try_local_command(text, active_title):
    cmd = text.lower().strip()
    if any(w in cmd for w in ("scroll down", "neeche scroll", "niche scroll", "neeche karo", "niche karo")):
        focus_previous_if_self()
        pyautogui.scroll(-600)
        return "Scrolled down."
    if any(w in cmd for w in ("scroll up", "upar scroll", "upar karo")):
        focus_previous_if_self()
        pyautogui.scroll(600)
        return "Scrolled up."
    if cmd in ("pause", "play", "roko", "resume"):
        focus_previous_if_self()
        pyautogui.press("space")
        return "Toggled play/pause."
    if any(w in cmd for w in ("close tab", "tab band")):
        focus_previous_if_self()
        pyautogui.hotkey("ctrl", "w")
        return "Closed active tab."
    if cmd in ("click", "left click"):
        focus_previous_if_self()
        pyautogui.click()
        return "Clicked at mouse position."
    if cmd == "double click":
        focus_previous_if_self()
        pyautogui.doubleClick()
        return "Double-clicked."
    if cmd == "right click":
        focus_previous_if_self()
        pyautogui.rightClick()
        return "Right-clicked."
    if cmd.startswith("search ") or "search karo" in cmd:
        query = re.sub(r"^(search|youtube par|youtube pe)\s+|\s*search karo$", "", cmd).strip()
        if query:
            win = focus_previous_if_self()
            if "youtube" in win.lower() or "youtube" in active_title.lower():
                pyautogui.press("/")
            else:
                pyautogui.hotkey("ctrl", "k")
            time.sleep(0.15)
            pyautogui.write(query, interval=0.02)
            pyautogui.press("enter")
            return f"Searched '{query}' in active tab ({win})."
    if cmd in ("new tab", "open new tab"):
        webbrowser.open("https://www.google.com")
        return "Opened a new browser tab."
    if "youtube" in cmd and any(w in cmd for w in ("open", "khol", "chalao")):
        webbrowser.open("https://www.youtube.com")
        return "Opened YouTube."
    if "instagram" in cmd and any(w in cmd for w in ("open", "khol")):
        webbrowser.open("https://www.instagram.com")
        return "Opened Instagram."
    if "github" in cmd and any(w in cmd for w in ("open", "khol")):
        webbrowser.open("https://github.com")
        return "Opened GitHub."
    if "notepad" in cmd and any(w in cmd for w in ("open", "khol")):
        subprocess.Popen(["notepad.exe"])
        return "Opened Notepad."
    if "calculator" in cmd or cmd == "calc":
        subprocess.Popen(["calc.exe"])
        return "Opened Calculator."
    if "downloads" in cmd and any(w in cmd for w in ("open", "khol")):
        os.startfile(os.path.join(os.path.expanduser("~"), "Downloads"))
        return "Opened Downloads folder."
    if "lock screen" in cmd or "lock laptop" in cmd or cmd == "lock":
        subprocess.Popen(["rundll32.exe", "user32.dll,LockWorkStation"])
        return "Locked the screen."
    return None

def parse_json_reply(raw):
    raw = re.sub(r"^```[a-zA-Z]*\n?|```$", "", raw.strip()).strip()
    try:
        return json.loads(raw)
    except Exception:
        return {"type": "reply", "say": raw}

def remember(user_msg, assistant_msg):
    chat_history.append(f"User: {user_msg}")
    chat_history.append(f"Assistant: {assistant_msg}")
    if len(chat_history) > 20:
        del chat_history[:2]

def execute_ai_result(data, user_label):
    kind = data.get("type", "reply")
    say = data.get("say", "")

    if kind == "gui":
        focus_previous_if_self()
        action = data.get("action", "")
        if action == "scroll":
            pyautogui.scroll(int(data.get("amount", -600)))
        elif action == "hotkey" and data.get("keys"):
            pyautogui.hotkey(*data["keys"])
        elif action == "click":
            pyautogui.click()
        elif action == "search_active" and data.get("query"):
            pyautogui.press("/")
            time.sleep(0.15)
            pyautogui.write(data["query"], interval=0.02)
            pyautogui.press("enter")
        log(f"[GUI] {say or action}")
        remember(user_label, f"GUI action: {action} {say}")
        return

    if kind == "url" and data.get("url"):
        webbrowser.open(data["url"])
        log(f"[OPEN] {say or data['url']}")
        remember(user_label, f"Opened URL {data['url']}")
        return

    if kind == "ps" and data.get("cmd"):
        ps_cmd = data["cmd"].strip()
        log(f"[AI PLAN] {ps_cmd}")
        if say:
            log(f"[BOT] {say}")
        if messagebox.askyesno("Confirm AI Command", f"Run this PowerShell command?\n\n{ps_cmd}"):
            subprocess.Popen(["powershell", "-NoProfile", "-Command", ps_cmd])
            log("[DONE] Executed.")
            remember(user_label, f"Executed PowerShell: {ps_cmd}")
        else:
            log("[SKIPPED] Cancelled.")
            remember(user_label, f"User cancelled PowerShell: {ps_cmd}")
        return

    log(f"[BOT] {say}")
    remember(user_label, say)

# --- GROQ (Ultra-Fast Primary) ---
def groq_transcribe(wav_bytes):
    if not GROQ_API_KEY:
        raise RuntimeError("No GROQ_API_KEY")
    resp = requests.post(
        "https://api.groq.com/openai/v1/audio/transcriptions",
        headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
        files={"file": ("audio.wav", wav_bytes, "audio/wav")},
        data={"model": "whisper-large-v3-turbo"},
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json().get("text", "").strip()

def groq_chat(user_text, active_title):
    if not GROQ_API_KEY:
        raise RuntimeError("No GROQ_API_KEY")
    context = "\n".join(chat_history[-10:])
    resp = requests.post(
        "https://api.groq.com/openai/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {GROQ_API_KEY}",
            "Content-Type": "application/json",
        },
        json={
            "model": "llama-3.1-8b-instant",
            "temperature": 0.1,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": f"Active Window: {active_title}\nRecent conversation:\n{context}\n\nUser: {user_text}"},
            ],
        },
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json()["choices"][0]["message"]["content"]

# --- GEMINI (Smart Backup / Fallback) ---
def gemini_chat(user_text, active_title):
    if gemini_client is None:
        raise RuntimeError("No GEMINI_API_KEY")
    context = "\n".join(chat_history[-10:])
    resp = gemini_client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=f"Active Window: {active_title}\nRecent conversation:\n{context}\n\nUser: {user_text}",
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            temperature=0.1,
        ),
    )
    return resp.text

def gemini_audio_action(wav_bytes, active_title):
    if gemini_client is None:
        raise RuntimeError("No GEMINI_API_KEY")
    context = "\n".join(chat_history[-10:])
    resp = gemini_client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=[
            types.Part.from_bytes(data=wav_bytes, mime_type="audio/wav"),
            f"Active Window: {active_title}\nRecent conversation:\n{context}\n\nListen to the user's audio and respond in the required JSON format.",
        ],
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            temperature=0.1,
        ),
    )
    return resp.text

# --- SMART ROUTER: Local -> Groq -> Gemini Fallback ---
def process_text(text):
    text = text.strip()
    if not text:
        return
    active_title = get_active_window_title()
    log(f"> {text}   [Window: {active_title[:35]}]")

    local_result = try_local_command(text, active_title)
    if local_result:
        log(f"[LOCAL] {local_result}")
        remember(text, local_result)
        return

    # Try Groq first (fast)
    if GROQ_API_KEY:
        try:
            raw = groq_chat(text, active_title)
            data = parse_json_reply(raw)
            root.after(0, lambda: execute_ai_result(data, text))
            return
        except Exception as e:
            log(f"[GROQ FALLBACK] {e}")

    # Fallback to Gemini
    if gemini_client is not None:
        try:
            raw = gemini_chat(text, active_title)
            data = parse_json_reply(raw)
            root.after(0, lambda: execute_ai_result(data, text))
            return
        except Exception as e:
            log(f"[GEMINI ERROR] {e}")
    else:
        log("[ERROR] No working API key found (set GROQ_API_KEY or GEMINI_API_KEY).")

def process_audio(wav_bytes):
    active_title = get_active_window_title()
    # Fast path: Groq Whisper -> Local/LLM Router
    if GROQ_API_KEY:
        try:
            text = groq_transcribe(wav_bytes)
            if text:
                process_text(text)
                return
        except Exception as e:
            log(f"[GROQ MIC FALLBACK] {e}")

    # Fallback: Direct Audio to Gemini (1-call)
    if gemini_client is not None:
        try:
            raw = gemini_audio_action(wav_bytes, active_title)
            data = parse_json_reply(raw)
            root.after(0, lambda: execute_ai_result(data, "[voice]"))
        except Exception as e:
            log(f"[GEMINI MIC ERROR] {e}")
    else:
        log("[ERROR] No API key available for voice.")

# --- CONTINUOUS MIC LOOP (Always-On with Silence Detection) ---
def continuous_listen():
    global mic_active
    speech_chunks = []
    speaking = False
    last_voice_time = 0.0
    speech_start_time = 0.0

    def callback(indata, frames, time_info, status):
        nonlocal speech_chunks, speaking, last_voice_time, speech_start_time
        if not mic_active:
            return
        peak = int(np.max(np.abs(indata)))
        now = time.time()

        if peak > SILENCE_THRESHOLD:
            if not speaking:
                speaking = True
                speech_start_time = now
                speech_chunks = []
            last_voice_time = now
            speech_chunks.append(indata.copy())
        elif speaking:
            speech_chunks.append(indata.copy())
            if (now - last_voice_time) >= SILENCE_SECONDS:
                duration = now - speech_start_time
                chunks_copy = speech_chunks[:]
                speaking = False
                speech_chunks = []

                if duration >= MIN_SPEECH_SECONDS:
                    audio = np.concatenate(chunks_copy, axis=0)
                    max_p = int(np.max(np.abs(audio)))
                    if max_p < 15000 and max_p > 0:
                        audio = np.clip(audio.astype(np.float32) * (20000.0 / max_p), -32768, 32767).astype(np.int16)
                    buf = io.BytesIO()
                    with wave.open(buf, "wb") as wf:
                        wf.setnchannels(1)
                        wf.setsampwidth(2)
                        wf.setframerate(FS)
                        wf.writeframes(audio.tobytes())
                    wav_bytes = buf.getvalue()
                    threading.Thread(target=process_audio, args=(wav_bytes,), daemon=True).start()

    try:
        with sd.InputStream(samplerate=FS, channels=1, dtype="int16", blocksize=BLOCK_SIZE, callback=callback):
            log("[MIC] Continuous listening ON... speak anytime!")
            while mic_active:
                time.sleep(0.1)
    except Exception as e:
        log(f"[MIC ERROR] {e}")
    finally:
        mic_active = False
        root.after(0, lambda: speak_btn.config(text="Start Mic", bg="#16a34a"))
        log("[MIC] Listening stopped.")

def ensure_keys_if_missing():
    global GROQ_API_KEY, GEMINI_API_KEY, gemini_client
    if not GROQ_API_KEY and not GEMINI_API_KEY:
        key = simpledialog.askstring("API Key Setup", "Paste GEMINI_API_KEY (or leave blank to set later):", show="*")
        if key:
            GEMINI_API_KEY = key.strip()
            if GENAI_OK:
                gemini_client = genai.Client(api_key=GEMINI_API_KEY)
        gkey = simpledialog.askstring("Groq API Key (Optional)", "Paste GROQ_API_KEY for super-fast voice:", show="*")
        if gkey:
            GROQ_API_KEY = gkey.strip()

def toggle_mic():
    global mic_active
    if not VOICE_OK:
        log(f"[VOICE DISABLED] {VOICE_ERR}")
        return
    ensure_keys_if_missing()
    if not mic_active:
        mic_active = True
        speak_btn.config(text="Stop Mic", bg="#dc2626")
        threading.Thread(target=continuous_listen, daemon=True).start()
    else:
        mic_active = False

def run_command(event=None):
    text = entry.get().strip()
    if not text:
        return
    entry.delete(0, tk.END)
    ensure_keys_if_missing()
    threading.Thread(target=process_text, args=(text,), daemon=True).start()

# --- Floating UI ---
root = tk.Tk()
root.title("Hybrid System Agent")
root.geometry("460x350")
root.attributes("-topmost", True)
root.configure(bg="#111827")

log_box = scrolledtext.ScrolledText(root, height=12, bg="#1f2937", fg="#f3f4f6", font=("Consolas", 9))
log_box.pack(fill="both", expand=True, padx=10, pady=8)

def log(msg):
    root.after(0, lambda: (log_box.insert(tk.END, msg + "\n"), log_box.see(tk.END)))

entry = tk.Entry(root, bg="#374151", fg="white", insertbackground="white", font=("Segoe UI", 10))
entry.pack(fill="x", padx=10, pady=(0, 6))
entry.bind("<Return>", run_command)

btn_frame = tk.Frame(root, bg="#111827")
btn_frame.pack(pady=(0, 10))

tk.Button(btn_frame, text="Run", command=run_command, bg="#2563eb", fg="white", width=14).pack(side="left", padx=6)
speak_btn = tk.Button(btn_frame, text="Start Mic", command=toggle_mic, bg="#16a34a", fg="white", width=14)
speak_btn.pack(side="left", padx=6)

status_groq = "OK" if GROQ_API_KEY else "Missing"
status_gemini = "OK" if gemini_client else "Missing"
log(f"Ready! Groq: {status_groq} | Gemini: {status_gemini}")
log("Click 'Start Mic' for always-on listening.")
root.mainloop()
