import os
import re
import subprocess
import webbrowser
import tkinter as tk
from tkinter import scrolledtext, simpledialog, messagebox
from google import genai
from google.genai import types

client = None

# --- TIER 1: Fast Local Commands (0 API Calls, Instant) ---
def try_local_command(text):
    cmd = text.lower().strip()

    if cmd in ("new tab", "open new tab"):
        webbrowser.open("https://www.google.com")
        return "Opened a new browser tab."
    if cmd.startswith("open youtube") or cmd == "youtube":
        webbrowser.open("https://www.youtube.com")
        return "Opened YouTube."
    if cmd.startswith("open instagram") or cmd == "instagram":
        webbrowser.open("https://www.instagram.com")
        return "Opened Instagram."
    if cmd.startswith("open github") or cmd == "github":
        webbrowser.open("https://github.com")
        return "Opened GitHub."
    if cmd.startswith("search "):
        query = cmd.replace("search ", "", 1).strip()
        webbrowser.open(f"https://www.google.com/search?q={query}")
        return f"Searched Google for: {query}"
    if cmd in ("open chrome", "chrome"):
        subprocess.Popen(["cmd", "/c", "start", "chrome"], shell=True)
        return "Opened Chrome."
    if cmd in ("open notepad", "notepad"):
        subprocess.Popen(["notepad.exe"])
        return "Opened Notepad."
    if cmd in ("open calculator", "calculator", "calc"):
        subprocess.Popen(["calc.exe"])
        return "Opened Calculator."
    if cmd in ("open downloads", "downloads"):
        os.startfile(os.path.join(os.path.expanduser("~"), "Downloads"))
        return "Opened Downloads folder."
    if cmd in ("lock", "lock screen", "lock laptop"):
        subprocess.Popen(["rundll32.exe", "user32.dll,LockWorkStation"])
        return "Locked the screen."

    return None  # Not a local command -> pass to Gemini text brain

# --- TIER 2: Text-Only Gemini Brain (For Unfamiliar Tasks) ---
def ask_gemini_for_command(user_task):
    system_prompt = (
        "You are a Windows 11 command assistant. "
        "Convert the user's request into a SINGLE safe Windows PowerShell command. "
        "Reply ONLY with the raw PowerShell command—no explanations, no markdown backticks."
    )
    response = client.models.generate_content(
        model="gemini-2.5-flash-lite",
        contents=user_task,
        config=types.GenerateContentConfig(
            system_instruction=system_prompt,
            temperature=0.1,
        ),
    )
    raw = response.text.strip()
    # Strip accidental markdown fences if any
    raw = re.sub(r"^```[a-zA-Z]*\n?|```$", "", raw).strip()
    return raw

# --- Simple Floating UI ---
root = tk.Tk()
root.title("Hybrid System Agent")
root.geometry("430x310")
root.attributes("-topmost", True)
root.configure(bg="#111827")

log_box = scrolledtext.ScrolledText(root, height=11, bg="#1f2937", fg="#f3f4f6", font=("Consolas", 9))
log_box.pack(fill="both", expand=True, padx=10, pady=8)

def log(msg):
    log_box.insert(tk.END, msg + "\n")
    log_box.see(tk.END)

entry = tk.Entry(root, bg="#374151", fg="white", insertbackground="white", font=("Segoe UI", 10))
entry.pack(fill="x", padx=10, pady=(0, 6))

def run_command(event=None):
    global client
    text = entry.get().strip()
    if not text:
        return
    entry.delete(0, tk.END)
    log(f"> {text}")

    # 1. Try fast local command first (0 API cost)
    local_result = try_local_command(text)
    if local_result:
        log(f"[LOCAL] {local_result}")
        return

    # 2. Unfamiliar task -> Ask Gemini (Text Only)
    if client is None:
        key = simpledialog.askstring("Gemini API Key", "Paste your Gemini API Key (only used for unfamiliar tasks):", show="*")
        if not key:
            log("[AI] Cancelled (no API key).")
            return
        client = genai.Client(api_key=key.strip())

    try:
        ps_cmd = ask_gemini_for_command(text)
        log(f"[AI PLAN] {ps_cmd}")

        # Safety check: ask before running AI-generated PowerShell
        if messagebox.askyesno("Confirm AI Command", f"Run this PowerShell command?\n\n{ps_cmd}"):
            subprocess.Popen(["powershell", "-NoProfile", "-Command", ps_cmd])
            log("[DONE] Executed command.")
        else:
            log("[SKIPPED] Command cancelled by user.")
    except Exception as e:
        log(f"[ERROR] {e}")

entry.bind("<Return>", run_command)
tk.Button(root, text="Run", command=run_command, bg="#2563eb", fg="white").pack(pady=(0, 10))

log("Ready! Local commands run instantly with 0 API calls.")
log("Unfamiliar tasks use Gemini (text only) + your confirmation.")
root.mainloop()
