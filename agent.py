import io
import os
import re
import subprocess
import threading
import wave
import webbrowser
import tkinter as tk
from tkinter import scrolledtext, simpledialog, messagebox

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

client = None

# --- TIER 1: Fast Local Commands (0 API Calls, Instant) ---
def try_local_command(text):
    cmd = text.lower().strip()

    if cmd in ("new tab", "open new tab"):
        webbrowser.open("https://www.google.com")
        return "Opened a new browser tab."
    if "youtube" in cmd:
        webbrowser.open("https://www.youtube.com")
        return "Opened YouTube."
    if "instagram" in cmd:
        webbrowser.open("https://www.instagram.com")
        return "Opened Instagram."
    if "github" in cmd:
        webbrowser.open("https://github.com")
        return "Opened GitHub."
    if cmd.startswith("search "):
        query = cmd.replace("search ", "", 1).strip()
        webbrowser.open(f"https://www.google.com/search?q={query}")
        return f"Searched Google for: {query}"
    if "chrome" in cmd:
        subprocess.Popen(["cmd", "/c", "start", "chrome"], shell=True)
        return "Opened Chrome."
    if "notepad" in cmd:
        subprocess.Popen(["notepad.exe"])
        return "Opened Notepad."
    if "calculator" in cmd or cmd == "calc":
        subprocess.Popen(["calc.exe"])
        return "Opened Calculator."
    if "downloads" in cmd:
        os.startfile(os.path.join(os.path.expanduser("~"), "Downloads"))
        return "Opened Downloads folder."
    if "lock screen" in cmd or "lock laptop" in cmd or cmd == "lock":
        subprocess.Popen(["rundll32.exe", "user32.dll,LockWorkStation"])
        return "Locked the screen."

    return None

# --- TIER 2: Text-Only Gemini Brain (For Unfamiliar Tasks) ---
def ask_gemini_for_command(user_task):
    system_prompt = (
        "You are a Windows 11 command assistant. "
        "Convert the user's request into a SINGLE safe Windows PowerShell command. "
        "Reply ONLY with the raw PowerShell command—no explanations, no markdown backticks."
    )
    response = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=user_task,
        config=types.GenerateContentConfig(
            system_instruction=system_prompt,
            temperature=0.1,
        ),
    )
    raw = response.text.strip()
    raw = re.sub(r"^```[a-zA-Z]*\n?|```$", "", raw).strip()
    return raw

# --- Voice Recording (5s, Direct to Gemini — No FLAC / No WinError 50) ---
def record_and_transcribe():
    fs = 16000
    seconds = 5
    log("[MIC] Listening for 5 seconds... speak now!")
    root.after(0, lambda: speak_btn.config(state="disabled", text="Listening..."))

    try:
        audio = sd.rec(int(seconds * fs), samplerate=fs, channels=1, dtype="int16")
        sd.wait()

        peak = int(np.max(np.abs(audio)))
        log(f"[MIC] Peak level: {peak} / 32767")
        if peak < 200:
            log("[MIC] Audio is almost silent! Speak closer to the mic.")
            return

        if peak < 15000:
            audio = np.clip(audio.astype(np.float32) * (20000.0 / peak), -32768, 32767).astype(np.int16)

        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(fs)
            wf.writeframes(audio.tobytes())
        wav_bytes = buf.getvalue()

        # Send WAV directly to Gemini (understands Hindi, English & Hinglish)
        resp = client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=[
                types.Part.from_bytes(data=wav_bytes, mime_type="audio/wav"),
                "Transcribe what the user said in a single short English or Hinglish command. Return ONLY the command text, nothing else.",
            ],
        )
        text = resp.text.strip()
        log(f"[HEARD] {text}")
        root.after(0, lambda: (entry.delete(0, tk.END), entry.insert(0, text), run_command()))
    except Exception as e:
        log(f"[MIC ERROR] {e}")
    finally:
        root.after(0, lambda: speak_btn.config(state="normal", text="Speak"))

# --- Main-thread handler for Speak button (fixes TclError) ---
def on_speak():
    global client
    if not VOICE_OK:
        log(f"[VOICE DISABLED] {VOICE_ERR}")
        return
    if not GENAI_OK:
        log(f"[AI DISABLED] {GENAI_ERR}")
        return

    if client is None:
        key = simpledialog.askstring("Gemini API Key", "Paste your Gemini API Key to enable voice:", show="*")
        if not key:
            log("[MIC] Cancelled (no API key).")
            return
        client = genai.Client(api_key=key.strip())

    threading.Thread(target=record_and_transcribe, daemon=True).start()

# --- Floating UI ---
root = tk.Tk()
root.title("Hybrid System Agent")
root.geometry("430x320")
root.attributes("-topmost", True)
root.configure(bg="#111827")

log_box = scrolledtext.ScrolledText(root, height=11, bg="#1f2937", fg="#f3f4f6", font=("Consolas", 9))
log_box.pack(fill="both", expand=True, padx=10, pady=8)

def log(msg):
    root.after(0, lambda: (log_box.insert(tk.END, msg + "\n"), log_box.see(tk.END)))

entry = tk.Entry(root, bg="#374151", fg="white", insertbackground="white", font=("Segoe UI", 10))
entry.pack(fill="x", padx=10, pady=(0, 6))

def run_command(event=None):
    global client
    text = entry.get().strip()
    if not text:
        return
    entry.delete(0, tk.END)
    log(f"> {text}")

    local_result = try_local_command(text)
    if local_result:
        log(f"[LOCAL] {local_result}")
        return

    if not GENAI_OK:
        log(f"[AI DISABLED] {GENAI_ERR}")
        return

    if client is None:
        key = simpledialog.askstring("Gemini API Key", "Paste your Gemini API Key (only used for unfamiliar tasks):", show="*")
        if not key:
            log("[AI] Cancelled (no API key).")
            return
        client = genai.Client(api_key=key.strip())

    try:
        ps_cmd = ask_gemini_for_command(text)
        log(f"[AI PLAN] {ps_cmd}")
        if messagebox.askyesno("Confirm AI Command", f"Run this PowerShell command?\n\n{ps_cmd}"):
            subprocess.Popen(["powershell", "-NoProfile", "-Command", ps_cmd])
            log("[DONE] Executed command.")
        else:
            log("[SKIPPED] Command cancelled by user.")
    except Exception as e:
        log(f"[ERROR] {e}")

entry.bind("<Return>", run_command)

btn_frame = tk.Frame(root, bg="#111827")
btn_frame.pack(pady=(0, 10))

tk.Button(btn_frame, text="Run", command=run_command, bg="#2563eb", fg="white", width=14).pack(side="left", padx=6)
speak_btn = tk.Button(btn_frame, text="Speak", command=on_speak, bg="#16a34a", fg="white", width=14)
speak_btn.pack(side="left", padx=6)

log("Ready! Type in the small bar below or click Speak (5s mic).")
if not VOICE_OK:
    log(f"[WARNING] Voice issue: {VOICE_ERR}")
if not GENAI_OK:
    log(f"[WARNING] Gemini issue: {GENAI_ERR}")
root.mainloop()
