import ctypes
import pyautogui
import json
import os
import re
import subprocess
import threading
import time
import webbrowser
import tkinter as tk
from tkinter import scrolledtext, messagebox

chat_history = []

# --- ACTIVE WINDOW DETECTOR (Windows built-in, zero extra packages) ---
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

# --- LAYER 1: Instant Local Shortcuts (0 API, ~0.05s) ---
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
            win_low = win.lower()
            if "youtube" in win_low:
                pyautogui.press("/")
                time.sleep(0.15)
                pyautogui.write(query, interval=0.02)
                pyautogui.press("enter")
                return f"Searched '{query}' on YouTube ({win})."
            if any(b in win_low for b in ("chrome", "edge", "brave", "firefox")):
                pyautogui.hotkey("ctrl", "k")
                time.sleep(0.15)
                pyautogui.write(query, interval=0.02)
                pyautogui.press("enter")
                return f"Searched '{query}' in browser ({win})."
            return None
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

# --- ACTION EXECUTOR (Ready for Chrome Web Chat Bridge replies) ---
def execute_ai_result(data, user_label):
    kind = data.get("type", "reply")
    say = data.get("say", "")

    if kind == "gui":
        win = focus_previous_if_self()
        action = data.get("action", "")
        if action == "scroll":
            pyautogui.scroll(int(data.get("amount", -600)))
        elif action == "hotkey" and data.get("keys"):
            pyautogui.hotkey(*data["keys"])
        elif action == "click":
            pyautogui.click()
        elif action == "search_active" and data.get("query"):
            if "youtube" in win.lower():
                pyautogui.press("/")
            else:
                pyautogui.hotkey("ctrl", "k")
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
        log(f"[PLAN] {ps_cmd}")
        if say:
            log(f"[BOT] {say}")
        if messagebox.askyesno("Confirm Command", f"Run this PowerShell command?\n\n{ps_cmd}"):
            subprocess.Popen(["powershell", "-NoProfile", "-Command", ps_cmd])
            log("[DONE] Executed.")
            remember(user_label, f"Executed PowerShell: {ps_cmd}")
        else:
            log("[SKIPPED] Cancelled.")
            remember(user_label, f"User cancelled PowerShell: {ps_cmd}")
        return

    log(f"[BOT] {say}")
    remember(user_label, say)

# --- ROUTER: Local First -> Web Chat Bridge (next step) ---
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

    # API removed — complex commands will go to the Chrome Extension WebSocket Bridge
    log("[BRIDGE] Not connected yet. Next step: attach Chrome Extension bridge.")

def trigger_win_voice():
    entry.focus_force()
    root.after(120, lambda: pyautogui.hotkey("win", "h"))

def run_command(event=None):
    text = entry.get().strip()
    if not text:
        return
    entry.delete(0, tk.END)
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
    root.after(0, lambda m=msg: (log_box.insert(tk.END, m + "\n"), log_box.see(tk.END)))

entry = tk.Entry(root, bg="#374151", fg="white", insertbackground="white", font=("Segoe UI", 10))
entry.pack(fill="x", padx=10, pady=(0, 6))
entry.bind("<Return>", run_command)

btn_frame = tk.Frame(root, bg="#111827")
btn_frame.pack(pady=(0, 10))

tk.Button(btn_frame, text="Run", command=run_command, bg="#2563eb", fg="white", width=14).pack(side="left", padx=6)
tk.Button(btn_frame, text="Voice (Win+H)", command=trigger_win_voice, bg="#16a34a", fg="white", width=14).pack(side="left", padx=6)

log("Ready! API-free mode ON (Layer 1 local shortcuts active).")
log("Click 'Voice (Win+H)' or type a command.")
root.mainloop()
