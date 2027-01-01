import base64
import ctypes
import hashlib
import json
import os
import re
import socket
import struct
import subprocess
import threading
import time
import uuid
import webbrowser
from urllib.parse import quote_plus
import pyautogui
import tkinter as tk
from tkinter import scrolledtext, messagebox

WS_HOST = "127.0.0.1"
WS_PORT = 8765
WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
BRIDGE_WATCHDOG_SEC = 30
AUTO_RUN_DELAY_MS = 1200  # Wait after text stops changing before auto-running

chat_history = []
active_ws = None
ws_send_lock = threading.Lock()
pending_lock = threading.Lock()
pending_requests = {}

bridge_lock = threading.Lock()
bridge_busy = False
bridge_busy_since = 0.0
active_req_id = None
queued_command = None
auto_run_after_id = None
mic_is_on = False

BRIDGE_RULES = (
    "You are a fast Windows 11 desktop agent. Reply ONLY with a single-line valid JSON "
    "(no markdown, no explanation) using ONE of these formats: "
    '{"type":"gui","action":"scroll","amount":-600,"say":"..."} | '
    '{"type":"gui","action":"hotkey","keys":["ctrl","w"],"say":"..."} | '
    '{"type":"gui","action":"search_active","query":"...","say":"..."} | '
    '{"type":"gui","action":"type","text":"...","say":"..."} | '
    '{"type":"gui","action":"click","say":"..."} | '
    '{"type":"url","url":"https://...","say":"..."} | '
    '{"type":"ps","cmd":"<safe Windows PowerShell>","say":"..."} | '
    '{"type":"reply","say":"<short answer>"}'
)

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

def open_in_edge(url=None):
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for exe in candidates:
        if os.path.exists(exe):
            subprocess.Popen([exe, url] if url else [exe])
            return
    if url:
        subprocess.Popen(["cmd", "/c", "start", "", "msedge", url])
    else:
        subprocess.Popen(["cmd", "/c", "start", "", "msedge"])

def extract_search_query(raw_text):
    text = raw_text.strip()
    m_hi = re.search(
        r"\b(?:usmein|usme|ismein|isme|mein|me|par|pe)\s+(.+?)\s+search(?:\s+karo|\s+karun|\s+karna|\s+kar)?\s*$",
        text,
        re.IGNORECASE,
    )
    if m_hi:
        q = m_hi.group(1).strip()
        if q:
            return q
    m = re.search(r"\bsearch(?:\s+for)?\s+(.+)$", text, re.IGNORECASE)
    if m:
        q = m.group(1).strip()
        q = re.sub(
            r"\s+(?:on\s+youtube|in\s+youtube|on\s+edge|in\s+edge|on\s+google|on\s+search\s+(?:bar|window)|karo|karun)$",
            "",
            q,
            flags=re.IGNORECASE,
        ).strip()
        if q:
            return q
    m_tail = re.search(r"^(.+?)\s+search\s+(?:karo|karun|kar)\s*$", text, re.IGNORECASE)
    if m_tail:
        q = m_tail.group(1).strip()
        q = re.sub(
            r"^(?:(?:ek\s+)?(?:naya|new)\s+(?:tab|type|page)\s+(?:kholo|khol|open)(?:\s+(?:aur|and))?\s*|google\s+(?:par|pe|mein|me)\s+|youtube\s+(?:par|pe|mein|me)\s+)",
            "",
            q,
            flags=re.IGNORECASE,
        ).strip()
        return q or None
    return None

# --- PURE-PYTHON LOCALHOST WEBSOCKET SERVER (RFC 6455) ---
def recv_exact(conn, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)

def send_ws_frame(conn, opcode, payload_bytes):
    if conn is None:
        return False
    length = len(payload_bytes)
    header = bytearray([0x80 | opcode])
    if length <= 125:
        header.append(length)
    elif length <= 65535:
        header.append(126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", length))
    try:
        with ws_send_lock:
            conn.sendall(bytes(header) + payload_bytes)
        return True
    except Exception:
        return False

def send_ws_json(obj):
    if active_ws is None:
        return False
    data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    return send_ws_frame(active_ws, 0x1, data)

def read_ws_frame(conn):
    hdr = recv_exact(conn, 2)
    if not hdr:
        return None
    b0, b1 = hdr[0], hdr[1]
    fin = (b0 >> 7) & 1
    opcode = b0 & 0x0F
    masked = (b1 >> 7) & 1
    length = b1 & 0x7F
    if length == 126:
        ext = recv_exact(conn, 2)
        if not ext:
            return None
        length = struct.unpack("!H", ext)[0]
    elif length == 127:
        ext = recv_exact(conn, 8)
        if not ext:
            return None
        length = struct.unpack("!Q", ext)[0]
    if length > 5 * 1024 * 1024:
        return None
    mask = recv_exact(conn, 4) if masked else b""
    if masked and not mask:
        return None
    payload = recv_exact(conn, length) if length else b""
    if payload is None:
        return None
    if masked:
        payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    return fin, opcode, payload

def ws_handshake(conn):
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(4096)
        if not chunk or len(data) > 16384:
            return False
        data += chunk
    header_text = data.split(b"\r\n\r\n", 1)[0].decode("latin1", errors="ignore")
    headers = {}
    for line in header_text.split("\r\n")[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    if headers.get("upgrade", "").lower() != "websocket":
        return False
    origin = headers.get("origin", "")
    if origin and not origin.startswith("chrome-extension://"):
        conn.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
        return False
    ws_key = headers.get("sec-websocket-key", "")
    if not ws_key:
        return False
    accept = base64.b64encode(hashlib.sha1((ws_key + WS_MAGIC).encode("utf-8")).digest()).decode("utf-8")
    resp = (
        "HTTP/1.1 101 Switching Protocols\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
    )
    conn.sendall(resp.encode("latin1"))
    return True

def schedule_queued_command(cmd, delay=0.35):
    def runner():
        time.sleep(delay)
        process_text(cmd)
    threading.Thread(target=runner, daemon=True).start()

def handle_bridge_message(raw_text):
    global bridge_busy, active_req_id, queued_command
    try:
        msg = json.loads(raw_text)
    except Exception:
        return
    mtype = msg.get("type", "")
    if mtype == "ping":
        send_ws_json({"type": "pong"})
        return
    if mtype == "mic_status":
        set_mic_status(msg.get("state", "off"), msg.get("message", ""))
        return
    if mtype == "voice_command":
        text = (msg.get("text") or "").strip()
        if text:
            threading.Thread(target=process_text, args=(text,), daemon=True).start()
        return
    if mtype == "bridge_reply":
        req_id = msg.get("id", "")
        with pending_lock:
            user_label = pending_requests.pop(req_id, "[bridge]")
        data = parse_json_reply(msg.get("text", ""))
        root.after(0, lambda d=data, lbl=user_label: execute_ai_result(d, lbl))

        next_cmd = None
        with bridge_lock:
            if req_id == active_req_id or active_req_id is None:
                bridge_busy = False
                active_req_id = None
                if queued_command:
                    next_cmd = queued_command
                    queued_command = None
        if next_cmd:
            schedule_queued_command(next_cmd, 0.35)
        return
    if mtype == "bridge_error":
        req_id = msg.get("id", "")
        err_msg = msg.get("message", "Unknown error")
        with pending_lock:
            pending_requests.pop(req_id, None)
        log(f"[BRIDGE ERROR] {err_msg}")

        next_cmd = None
        with bridge_lock:
            if req_id == active_req_id or active_req_id is None:
                bridge_busy = False
                active_req_id = None
                if queued_command and "busy" not in err_msg.lower():
                    next_cmd = queued_command
                    queued_command = None
        if next_cmd:
            schedule_queued_command(next_cmd, 0.5)

def handle_ws_client(conn):
    global active_ws, bridge_busy, active_req_id, queued_command
    try:
        if not ws_handshake(conn):
            conn.close()
            return
        old = active_ws
        active_ws = conn
        if old is not None and old is not conn:
            try:
                old.close()
            except Exception:
                pass
        set_bridge_status(True)
        log("[BRIDGE] Chrome Extension connected!")

        msg_buf = bytearray()
        while True:
            frame = read_ws_frame(conn)
            if frame is None:
                break
            fin, opcode, payload = frame
            if opcode == 0x8:
                send_ws_frame(conn, 0x8, b"")
                break
            if opcode == 0x9:
                send_ws_frame(conn, 0xA, payload)
                continue
            if opcode == 0xA:
                continue
            if opcode in (0x1, 0x0):
                msg_buf.extend(payload)
                if fin:
                    text = msg_buf.decode("utf-8", errors="ignore")
                    msg_buf.clear()
                    handle_bridge_message(text)
    except Exception as e:
        log(f"[BRIDGE DISCONNECT] {e}")
    finally:
        if active_ws is conn:
            active_ws = None
            with bridge_lock:
                bridge_busy = False
                active_req_id = None
                queued_command = None
            set_bridge_status(False)
            set_mic_status("off")
            log("[BRIDGE] Disconnected. Waiting for Chrome Extension...")
        try:
            conn.close()
        except Exception:
            pass

def start_ws_server():
    try:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((WS_HOST, WS_PORT))
        srv.listen(5)
        log(f"[BRIDGE] Listening on ws://{WS_HOST}:{WS_PORT}")
        while True:
            conn, _ = srv.accept()
            threading.Thread(target=handle_ws_client, args=(conn,), daemon=True).start()
    except Exception as e:
        log(f"[BRIDGE SERVER ERROR] {e}")

# --- LAYER 1: Instant Local Shortcuts (0 API, ~0.05s) ---
def try_local_command(text, active_title):
    raw = text.strip()
    cmd = raw.lower()
    open_verb = any(w in cmd for w in ("open", "khol", "chalao", "start", "launch"))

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
        win = focus_previous_if_self()
        if "hybrid continuous mic" in win.lower():
            return "Protected: refused to close Hybrid Continuous Mic tab."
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

    # Always open a fresh tab for search (protects mic & Gemini tabs)
    if "youtube" in cmd and "search" in cmd:
        q = extract_search_query(raw)
        if q:
            webbrowser.open(f"https://www.youtube.com/results?search_query={quote_plus(q)}")
            return f"Searching YouTube for '{q}'."
    if "edge" in cmd and "search" in cmd:
        q = extract_search_query(raw)
        if q:
            open_in_edge(f"https://www.google.com/search?q={quote_plus(q)}")
            return f"Searching '{q}' in Microsoft Edge."
    if any(k in cmd for k in ("new tab", "naya tab", "naya type", "nayatab", "google")) and "search" in cmd:
        q = extract_search_query(raw)
        if q:
            webbrowser.open(f"https://www.google.com/search?q={quote_plus(q)}")
            return f"Searching Google for '{q}'."

    if cmd.startswith("search ") or "search karo" in cmd or "search karun" in cmd:
        query = extract_search_query(raw)
        if query:
            win = focus_previous_if_self()
            if "youtube" in win.lower():
                pyautogui.press("/")
                time.sleep(0.15)
                pyautogui.write(query, interval=0.02)
                pyautogui.press("enter")
                return f"Searched '{query}' on YouTube ({win})."
            webbrowser.open(f"https://www.google.com/search?q={quote_plus(query)}")
            return f"Opened new search tab for '{query}'."

    if any(sep in cmd for sep in (" and ", " aur ", " then ", " phir ")):
        return None

    if cmd == "new tab" or (any(p in cmd for p in ("new tab", "naya tab", "naya type")) and open_verb):
        webbrowser.open("https://www.google.com")
        return "Opened a new browser tab."
    if "youtube" in cmd and open_verb:
        webbrowser.open("https://www.youtube.com")
        return "Opened YouTube."
    if "instagram" in cmd and open_verb:
        webbrowser.open("https://www.instagram.com")
        return "Opened Instagram."
    if "github" in cmd and open_verb:
        webbrowser.open("https://github.com")
        return "Opened GitHub."
    if re.search(r"\bedge\b", cmd) and open_verb:
        open_in_edge()
        return "Opened Microsoft Edge."
    if re.search(r"\bchrome\b", cmd) and open_verb:
        subprocess.Popen(["cmd", "/c", "start", "", "chrome"])
        return "Opened Google Chrome."
    if re.search(r"\bword\b", cmd) and open_verb:
        subprocess.Popen(["cmd", "/c", "start", "", "winword"])
        return "Opened Microsoft Word."
    if (re.search(r"\bpowerpoint\b", cmd) or re.search(r"\bppt\b", cmd)) and open_verb:
        subprocess.Popen(["cmd", "/c", "start", "", "powerpnt"])
        return "Opened Microsoft PowerPoint."
    if re.search(r"\bexcel\b", cmd) and open_verb:
        subprocess.Popen(["cmd", "/c", "start", "", "excel"])
        return "Opened Microsoft Excel."
    if "store" in cmd and open_verb:
        os.startfile("ms-windows-store:")
        return "Opened Microsoft Store."
    if "notepad" in cmd and open_verb:
        subprocess.Popen(["notepad.exe"])
        return "Opened Notepad."
    if "calculator" in cmd or cmd == "calc":
        subprocess.Popen(["calc.exe"])
        return "Opened Calculator."
    if "downloads" in cmd and open_verb:
        os.startfile(os.path.join(os.path.expanduser("~"), "Downloads"))
        return "Opened Downloads folder."
    if "lock screen" in cmd or "lock laptop" in cmd or cmd == "lock":
        subprocess.Popen(["rundll32.exe", "user32.dll,LockWorkStation"])
        return "Locked the screen."
    return None

# --- ACTION EXECUTOR ---
def execute_ai_result(data, user_label):
    kind = data.get("type", "reply")
    say = data.get("say", "")

    if kind == "gui":
        win = focus_previous_if_self()
        action = data.get("action", "")
        if action == "scroll":
            pyautogui.scroll(int(data.get("amount", -600)))
        elif action == "hotkey" and data.get("keys"):
            keys_low = [str(k).lower() for k in data["keys"]]
            if "hybrid continuous mic" in win.lower() and keys_low in (["ctrl", "w"], ["ctrl", "k"], ["ctrl", "l"]):
                log("[PROTECTED] Blocked shortcut on Hybrid Continuous Mic tab.")
                return
            pyautogui.hotkey(*data["keys"])
        elif action == "click":
            pyautogui.click()
        elif action == "type" and data.get("text"):
            pyautogui.write(str(data["text"]), interval=0.02)
        elif action == "search_active" and data.get("query"):
            if "youtube" in win.lower():
                pyautogui.press("/")
                time.sleep(0.15)
                pyautogui.write(data["query"], interval=0.02)
                pyautogui.press("enter")
            else:
                webbrowser.open(f"https://www.google.com/search?q={quote_plus(data['query'])}")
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

# --- ROUTER: Local First -> 1-Slot Queue -> Chrome Web Chat Bridge ---
def process_text(text):
    global bridge_busy, bridge_busy_since, active_req_id, queued_command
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

    if active_ws is None:
        log("[BRIDGE] Not connected yet. Load HybridBridge in Chrome and open a Gemini tab.")
        return

    with bridge_lock:
        if bridge_busy and (time.time() - bridge_busy_since > BRIDGE_WATCHDOG_SEC):
            log("[BRIDGE] Watchdog reset (no reply within 30s).")
            bridge_busy = False
            active_req_id = None

        if bridge_busy:
            queued_command = text
            log(f"[QUEUE] Busy — next command saved: {text}")
            return

        req_id = str(uuid.uuid4())
        bridge_busy = True
        bridge_busy_since = time.time()
        active_req_id = req_id

    context = "\n".join(chat_history[-6:])
    prompt = f"{BRIDGE_RULES}\nActive Window: {active_title}\nRecent:\n{context}\nUser: {text}"
    with pending_lock:
        pending_requests[req_id] = text

    if send_ws_json({"type": "command", "id": req_id, "prompt": prompt}):
        log("[BRIDGE] Sent to Gemini tab...")
    else:
        with pending_lock:
            pending_requests.pop(req_id, None)
        with bridge_lock:
            bridge_busy = False
            active_req_id = None
        log("[BRIDGE] Failed to send. Reconnecting...")

# --- MIC TOGGLE (1-click background Continuous Mic) ---
def set_mic_status(state, note=""):
    global mic_is_on
    was_on = mic_is_on
    if state == "listening":
        mic_is_on = True
        root.after(0, lambda: mic_btn.config(text="Mic: ON (Click to Stop)", bg="#dc2626"))
        if not was_on:
            log("[MIC] Continuous Mic ON — dubara click karne tak chalta rahega.")
    elif state == "error":
        mic_is_on = False
        root.after(0, lambda: mic_btn.config(text="Mic: OFF (Click to Start)", bg="#16a34a"))
        if note:
            log(f"[MIC ERROR] {note}")
    else:
        mic_is_on = False
        root.after(0, lambda: mic_btn.config(text="Mic: OFF (Click to Start)", bg="#16a34a"))
        if was_on:
            log("[MIC] Continuous Mic OFF.")

def toggle_mic():
    if active_ws is None:
        log("[MIC] Chrome Extension connected nahi hai — Chrome khol kar dubara click karo.")
        return
    if mic_is_on:
        send_ws_json({"type": "mic_control", "action": "stop"})
        log("[MIC] Stopping...")
    else:
        mic_btn.config(text="Mic: Starting...", bg="#d97706")
        if send_ws_json({"type": "mic_control", "action": "start"}):
            log("[MIC] Starting background mic...")
        else:
            mic_btn.config(text="Mic: OFF (Click to Start)", bg="#16a34a")
            log("[MIC] Signal send nahi hua — extension reconnect hone do.")

# --- AUTO-RUN WATCHER ---
def cancel_auto_run():
    global auto_run_after_id
    if auto_run_after_id is not None:
        try:
            root.after_cancel(auto_run_after_id)
        except Exception:
            pass
        auto_run_after_id = None

def auto_submit_if_ready():
    global auto_run_after_id
    auto_run_after_id = None
    if auto_run_var.get() and entry_var.get().strip():
        run_command()

def on_entry_change(*_args):
    global auto_run_after_id
    cancel_auto_run()
    if not auto_run_var.get():
        return
    if not entry_var.get().strip():
        return
    auto_run_after_id = root.after(AUTO_RUN_DELAY_MS, auto_submit_if_ready)

def run_command(event=None):
    cancel_auto_run()
    text = entry_var.get().strip()
    if not text:
        return
    entry_var.set("")
    threading.Thread(target=process_text, args=(text,), daemon=True).start()

def on_close():
    if active_ws is not None and mic_is_on:
        try:
            send_ws_json({"type": "mic_control", "action": "stop"})
        except Exception:
            pass
    root.destroy()

# --- Floating UI ---
root = tk.Tk()
root.title("Hybrid System Agent")
root.geometry("460x400")
root.attributes("-topmost", True)
root.configure(bg="#111827")
root.protocol("WM_DELETE_WINDOW", on_close)

status_label = tk.Label(root, text="Bridge: Waiting for Chrome Extension...", bg="#111827", fg="#fbbf24", font=("Segoe UI", 9, "bold"))
status_label.pack(fill="x", padx=10, pady=(6, 0))

def set_bridge_status(connected):
    if connected:
        root.after(0, lambda: status_label.config(text="Bridge: Connected (Gemini Web)", fg="#4ade80"))
    else:
        root.after(0, lambda: status_label.config(text="Bridge: Waiting for Chrome Extension...", fg="#fbbf24"))

log_box = scrolledtext.ScrolledText(root, height=12, bg="#1f2937", fg="#f3f4f6", font=("Consolas", 9))
log_box.pack(fill="both", expand=True, padx=10, pady=6)

def log(msg):
    root.after(0, lambda m=msg: (log_box.insert(tk.END, m + "\n"), log_box.see(tk.END)))

entry_var = tk.StringVar()
auto_run_var = tk.BooleanVar(value=True)
entry_var.trace_add("write", on_entry_change)

entry = tk.Entry(root, textvariable=entry_var, bg="#374151", fg="white", insertbackground="white", font=("Segoe UI", 10))
entry.pack(fill="x", padx=10, pady=(0, 6))
entry.bind("<Return>", run_command)

btn_frame = tk.Frame(root, bg="#111827")
btn_frame.pack(pady=(0, 4))

tk.Button(btn_frame, text="Run", command=run_command, bg="#2563eb", fg="white", width=12).pack(side="left", padx=6)
mic_btn = tk.Button(btn_frame, text="Mic: OFF (Click to Start)", command=toggle_mic, bg="#16a34a", fg="white", width=22)
mic_btn.pack(side="left", padx=6)

auto_chk = tk.Checkbutton(
    root,
    text=f"Auto-Run ({AUTO_RUN_DELAY_MS / 1000:.1f}s after text stops)",
    variable=auto_run_var,
    command=lambda: on_entry_change() if auto_run_var.get() else cancel_auto_run(),
    bg="#111827",
    fg="#4ade80",
    selectcolor="#1f2937",
    activebackground="#111827",
    activeforeground="#4ade80",
    font=("Segoe UI", 9),
)
auto_chk.pack(pady=(0, 8))

threading.Thread(target=start_ws_server, daemon=True).start()
log("Ready! Click 'Mic: OFF (Click to Start)' once for hands-free voice.")
root.mainloop()
