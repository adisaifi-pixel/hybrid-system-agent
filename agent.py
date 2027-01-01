import base64
import ctypes
from ctypes import wintypes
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
AUTO_RUN_DELAY_MS = 1200
AUTO_SCROLL_STEP = 180
AUTO_SCROLL_INTERVAL = 0.28
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SW_MINIMIZE = 6

chat_history = []
active_ws = None
ws_send_lock = threading.Lock()
pending_lock = threading.Lock()
pending_requests = {}

rpc_lock = threading.Lock()
rpc_waiters = {}

bridge_lock = threading.Lock()
bridge_busy = False
bridge_busy_since = 0.0
active_req_id = None
queued_command = None
auto_run_after_id = None
mic_is_on = False

# Continuous auto-scroll state
auto_scroll_lock = threading.Lock()
auto_scroll_dir = None        # "down" | "up" | None

# Screen-map tracking (Symbol Dictionary v1.0)
last_ext_hwnd = None
last_ext_title = "Unknown"
last_scan_source = None       # "chrome" | "windows"
last_scan_tab_id = None
last_scan_hwnd = None
win_ui_map = {}               # id -> {cx, cy, label, sym}
last_sent_sig = {"tabId": None, "url": None, "count": 0}

SENSITIVE_RE = re.compile(
    r"(password|passwd|otp|one.?time|cvv|cvc|\bpin\b|card.?number|credit.?card|debit.?card)",
    re.IGNORECASE,
)

UI_HINT_WORDS = (
    "click", "press", "daba", "select", "first", "second", "third", "last",
    "pehla", "pehli", "dusra", "dusri", "teesra", "teesri", "video", "website",
    "link", "button", "option", "menu", "box", "type", "likh", "fill", "screen",
    "kya", "dekho", "dikh", "read", "padh", "yes", "yash", "no", "ok", "cancel",
    "save", "confirm", "popup", "tab", "close", "band", "search", "skip",
)

BRIDGE_RULES = (
    "Win11 agent. Reply ONLY 1-line JSON (no markdown): "
    '{"type":"act","op":"c|dc|rc|h|t|s","id":"<ID>","val":"","sub":0,"say":""} | '
    '{"type":"gui","action":"scroll","amount":-600,"say":""} | '
    '{"type":"gui","action":"hotkey","keys":["ctrl","w"],"say":""} | '
    '{"type":"gui","action":"type","text":"","say":""} | '
    '{"type":"url","url":"https://...","say":""} | '
    '{"type":"ps","cmd":"<safe PS>","say":""} | '
    '{"type":"reply","say":""}. '
    "For ps cmd: write @D@ instead of dollar-sign and @P@ instead of pipe (no raw dollar or pipe). "
    "Use ONLY IDs from SCREEN (#S=full #D=delta B=btn L=link I=input V=video D=drop C=check M=tab K=icon H=head T=text !=popup *=focus =***=secret). "
    "Fix voice typos ('Yash'='Yes','net app'='new tab','add'='ad','cloud/claud'='Claude desktop app')."
)

# --- WINDOW TRACKER (built-in ctypes, zero extra packages) ---
def get_foreground_info():
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        length = user32.GetWindowTextLengthW(hwnd)
        if not hwnd or length == 0:
            return hwnd, "Unknown"
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        return hwnd, (buf.value.strip() or "Unknown")
    except Exception:
        return None, "Unknown"

def get_window_center(hwnd):
    try:
        rect = wintypes.RECT()
        if hwnd and ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            cx = (rect.left + rect.right) // 2
            cy = (rect.top + rect.bottom) // 2
            if cx > 10 and cy > 10:
                return cx, cy
    except Exception:
        pass
    sw, sh = pyautogui.size()
    return sw // 2, sh // 2

def track_windows_loop():
    global last_ext_hwnd, last_ext_title
    while True:
        hwnd, title = get_foreground_info()
        if hwnd and title and title != "Unknown" and "Hybrid System Agent" not in title:
            last_ext_hwnd = hwnd
            last_ext_title = title
        time.sleep(0.25)

def get_target_window():
    hwnd, title = get_foreground_info()
    if title and "Hybrid System Agent" not in title and title != "Unknown":
        return hwnd, title
    if last_ext_hwnd:
        return last_ext_hwnd, last_ext_title
    return hwnd, title

def is_chrome_target(title):
    t_low = (title or "").lower()
    return "google chrome" in t_low and "hybrid continuous mic" not in t_low

def bring_to_front(hwnd):
    if not hwnd:
        return
    try:
        user32 = ctypes.windll.user32
        cur, _ = get_foreground_info()
        if cur != hwnd:
            user32.SetForegroundWindow(hwnd)
            time.sleep(0.12)
    except Exception:
        pass

def minimize_window(hwnd):
    if not hwnd:
        return False
    try:
        ctypes.windll.user32.ShowWindow(hwnd, SW_MINIMIZE)
        return True
    except Exception:
        return False

def focus_previous_if_self():
    hwnd, title = get_foreground_info()
    if "Hybrid System Agent" in title:
        if last_ext_hwnd:
            bring_to_front(last_ext_hwnd)
            return last_ext_title
        pyautogui.hotkey("alt", "tab")
        time.sleep(0.18)
        return get_foreground_info()[1]
    return title

# --- HELPERS ---
def parse_json_reply(raw):
    text = (raw or "").strip()
    # Cut Gemini web UI action icon labels appended to innerText
    text = re.split(
        r"\n\s*(?:thumb_up|thumb_down|content_copy|more_horiz)\b",
        text,
        maxsplit=1,
    )[0].strip()
    # Strip markdown code fences if present
    text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text).strip()
    # Repair KaTeX pipe/minus artifacts if any leak through
    text = (
        text.replace("\\vert{}", "|")
        .replace("\\vert", "|")
        .replace("\u2223", "|")
        .replace("\u2212", "-")
    )
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        chunk = text[start:end + 1]
        repaired = re.sub(r'\\(?!["\\/bfnrtu])', r'\\\\', chunk)
        for candidate in (chunk, repaired):
            try:
                return json.loads(candidate, strict=False)
            except Exception:
                pass
    return {"type": "reply", "say": text}

def remember(user_msg, assistant_msg):
    chat_history.append(f"User: {user_msg}")
    chat_history.append(f"Assistant: {assistant_msg}")
    if len(chat_history) > 12:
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
    subprocess.Popen(["cmd", "/c", "start", "", "msedge"] + ([url] if url else []))

def launch_claude_desktop():
    ps_script = (
        "$ErrorActionPreference = 'SilentlyContinue'; "
        "$a = Get-StartApps | Where-Object { $_.Name -like '*Claude*' } | Select-Object -First 1; "
        "if ($a) { Start-Process ('shell:AppsFolder\\' + $a.AppID); Write-Output 'LAUNCHED_APP' } "
        "else { "
        "$exe = Join-Path $env:LOCALAPPDATA 'AnthropicClaude\\claude.exe'; "
        "if (Test-Path $exe) { Start-Process $exe; Write-Output 'LAUNCHED_EXE' } "
        "else { Write-Output 'NOT_FOUND' } "
        "}"
    )
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=5.0,
            creationflags=CREATE_NO_WINDOW,
        )
        out = (res.stdout or "").strip()
        if "LAUNCHED" in out:
            return "Opened Claude desktop app."
        return "Claude desktop app Start Menu ya LocalAppData mein nahi mila."
    except Exception as e:
        return f"Claude launch error: {e}"

def clean_search_query(q):
    if not q:
        return None
    q = re.sub(r"\s+", " ", q).strip()
    q = re.sub(
        r"\s+(?:on\s+youtube|in\s+youtube|on\s+edge|in\s+edge|on\s+google|karo|karun|kar|kardo)$",
        "",
        q,
        flags=re.IGNORECASE,
    ).strip()
    q = re.sub(r"^(?:karo|karun|kardo)\s+", "", q, flags=re.IGNORECASE).strip()
    low = q.lower()
    if not q or low in ("karo", "karun", "kar", "kardo", "ab", "is per", "is par", "isme", "usme"):
        return None
    if low.startswith(("is per", "is par")):
        return None
    return q

def extract_search_query(raw_text):
    text = raw_text.strip()
    m_hi = re.search(
        r"\b(?:usmein|usme|ismein|isme|mein|me|par|pe)\s+(.+?)\s+search(?:\s+karo|\s+karun|\s+kardo|\s+kar)?\s*$",
        text,
        re.IGNORECASE,
    )
    if m_hi:
        return clean_search_query(m_hi.group(1))
    m_pre = re.search(r"^(.+?)\s+search\s+(?:karo|karun|kardo|kar)\s*$", text, re.IGNORECASE)
    if m_pre:
        q = re.sub(
            r"^(?:(?:ek\s+)?(?:naya|new)\s+tab\s+(?:kholo|khol|open)(?:\s+(?:aur|and))?\s*|google\s+(?:par|pe|mein|me)\s+|youtube\s+(?:par|pe|mein|me)\s+)",
            "",
            m_pre.group(1).strip(),
            flags=re.IGNORECASE,
        ).strip()
        return clean_search_query(q)
    m_en = re.search(r"\bsearch(?:\s+for|\s+karo|\s+kardo|\s+karun|\s+kar)?\s+(.+)$", text, re.IGNORECASE)
    if m_en:
        return clean_search_query(m_en.group(1))
    return None

def parse_ordinal(cmd):
    if re.search(r"\b(first|1st|pehla|pehli|pehle|pahla|pahli)\b", cmd):
        return 1
    if re.search(r"\b(second|2nd|dusra|dusri|doosra|doosri)\b", cmd):
        return 2
    if re.search(r"\b(third|3rd|teesra|teesri|tisra|tisri)\b", cmd):
        return 3
    if re.search(r"\b(fourth|4th|chautha|chauthi)\b", cmd):
        return 4
    return None

def scroll_active_window(direction, target_hwnd, target_title, step=550):
    if is_chrome_target(target_title) and active_ws is not None:
        delta_y = -step if direction == "up" else step
        res = request_chrome_rpc("chrome_cmd", {"op": "scroll", "deltaY": delta_y}, timeout=2.0)
        if res.get("ok"):
            last_sent_sig["count"] = 99
            return res.get("message", f"Scrolled {direction} (Chrome).")
    hwnd = target_hwnd
    if hwnd:
        bring_to_front(hwnd)
    else:
        focus_previous_if_self()
        hwnd = get_foreground_info()[0]
    cx, cy = get_window_center(hwnd)
    pyautogui.moveTo(cx, cy)
    pyautogui.scroll(step if direction == "up" else -step)
    return f"Scrolled {direction} ({target_title[:24]})."

# --- CONTINUOUS AUTO-SCROLL WORKER ---
def start_auto_scroll(direction):
    global auto_scroll_dir
    with auto_scroll_lock:
        auto_scroll_dir = direction

def stop_auto_scroll():
    global auto_scroll_dir
    with auto_scroll_lock:
        was = auto_scroll_dir
        auto_scroll_dir = None
    return was is not None

def auto_scroll_worker():
    while True:
        with auto_scroll_lock:
            direction = auto_scroll_dir
        if not direction:
            time.sleep(0.15)
            continue
        hwnd, title = get_target_window()
        scroll_active_window(direction, hwnd, title, step=AUTO_SCROLL_STEP)
        time.sleep(AUTO_SCROLL_INTERVAL)

# --- 2-STEP SEARCH + OPEN NTH RESULT ---
def search_and_open_nth(url, kind, nth, label):
    last_sent_sig["url"] = None
    webbrowser.open(url)
    def waiter():
        time.sleep(2.8)
        if active_ws is None:
            log("[LOCAL] Chrome bridge disconnected before clicking result.")
            return
        last_msg = "page load slow"
        for _ in range(3):
            res = request_chrome_rpc("chrome_cmd", {"op": "click_nth", "kind": kind, "index": nth}, timeout=2.5)
            if res.get("ok"):
                msg = res.get("message", f"Opened #{nth}.")
                log(f"[LOCAL] {msg}")
                remember("auto-click", msg)
                return
            last_msg = res.get("message", last_msg)
            time.sleep(1.0)
        log(f"[LOCAL] Result #{nth} click nahi hua: {last_msg}")
    threading.Thread(target=waiter, daemon=True).start()
    return label

# --- WINDOWS UI AUTOMATION READER (Symbol Dictionary v1.0, zero pip packages) ---
def scan_windows_ui(hwnd, title):
    global win_ui_map, last_scan_hwnd
    if not hwnd:
        return None
    ps_script = f"""
$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$win = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]::new({int(hwnd)}))
if (-not $win) {{ exit 0 }}
$wr = $win.Current.BoundingRectangle
if ([double]::IsInfinity($wr.Width) -or [double]::IsInfinity($wr.Height) -or $wr.Width -le 0 -or $wr.Height -le 0) {{ exit 0 }}
$walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
$q = New-Object System.Collections.Generic.Queue[System.Windows.Automation.AutomationElement]
$q.Enqueue($win)
$visited = 0
$items = @()
while ($q.Count -gt 0 -and $visited -lt 220 -and $items.Count -lt 60) {{
  $el = $q.Dequeue()
  $visited++
  if (-not $el) {{ continue }}
  $c = $el.Current
  if ($c.IsOffscreen) {{ continue }}
  $ct = $c.ControlType.ProgrammaticName
  $r = $c.BoundingRectangle
  if ($el -ne $win -and $r.Width -ge 6 -and $r.Height -ge 6) {{
    $sym = switch ($ct) {{
      'ControlType.Button' {{ 'B' }}
      'ControlType.Hyperlink' {{ 'L' }}
      'ControlType.Edit' {{ 'I' }}
      'ControlType.Document' {{ 'I' }}
      'ControlType.ComboBox' {{ 'D' }}
      'ControlType.CheckBox' {{ 'C' }}
      'ControlType.RadioButton' {{ 'C' }}
      'ControlType.TabItem' {{ 'M' }}
      'ControlType.MenuItem' {{ 'M' }}
      'ControlType.Text' {{ 'T' }}
      default {{ '' }}
    }}
    if ($sym -ne '') {{
      $val = ''
      $sec = [bool]$c.IsPassword
      if (-not $sec -and ($sym -eq 'I' -or $sym -eq 'D')) {{
        try {{
          $vp = $null
          if ($el.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$vp)) {{
            $val = [string]$vp.Current.Value
          }}
        }} catch {{}}
      }}
      $items += [PSCustomObject]@{{
        t = $sym
        n = [string]$c.Name
        a = [string]$c.AutomationId
        v = $val
        sec = $sec
        en = [bool]$c.IsEnabled
        foc = [bool]$c.HasKeyboardFocus
        x = [int]($r.Left + $r.Width / 2)
        y = [int]($r.Top + $r.Height / 2)
        rx = [double](($r.Left + $r.Width / 2 - $wr.Left) / $wr.Width)
        ry = [double](($r.Top + $r.Height / 2 - $wr.Top) / $wr.Height)
      }}
    }}
  }}
  try {{
    $child = $walker.GetFirstChild($el)
    $cc = 0
    while ($child -and $cc -lt 40) {{
      $q.Enqueue($child)
      $child = $walker.GetNextSibling($child)
      $cc++
    }}
  }} catch {{}}
}}
$items | ConvertTo-Json -Compress -Depth 2
"""
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3.5,
            creationflags=CREATE_NO_WINDOW,
        )
        raw = (res.stdout or "").strip()
        if not raw:
            return None
        data = json.loads(raw)
        if isinstance(data, dict):
            data = [data]
        if not data:
            return None
    except Exception:
        return None

    new_map = {}
    lines = [f"#S win:{title[:32]} | 0%"]
    nxt = 1
    ctx_count = 0
    is_popup = any(w in title.lower() for w in ("confirm", "dialog", "alert", "save as", "warning", "error"))
    for it in data:
        sym = it.get("t", "")
        name = re.sub(r"\s+", " ", (it.get("n") or it.get("a") or "")).replace('"', "'").strip()
        if len(name) > 40:
            name = name[:38].strip() + ".."
        if not name and sym not in ("I", "B"):
            continue
        rx = float(it.get("rx", 0.5))
        ry = float(it.get("ry", 0.5))
        row = "T" if ry < 0.25 else ("B" if ry > 0.75 else "M")
        col = "L" if rx < 0.28 else ("R" if rx > 0.72 else "")
        zone = row + col
        pop_flag = "!" if is_popup else ""

        if sym == "T":
            if ctx_count >= 5 or len(name) < 2:
                continue
            ctx_count += 1
            lines.append(f'[T@{zone}{pop_flag}] "{name}"')
            continue

        if nxt > 35:
            continue
        eid = f"{sym}{nxt}"
        nxt += 1
        flags = ("*" if it.get("foc") else "") + ("" if it.get("en", True) else "~") + pop_flag
        val_part = ""
        if it.get("sec") or SENSITIVE_RE.search(name):
            val_part = " =***"
        elif it.get("v"):
            v = re.sub(r"\s+", " ", str(it["v"])).replace('"', "'").strip()[:30]
            val_part = f' ="{v}"'
        display_name = name or "icon?"
        lbl = f' "{display_name}"'
        lines.append(f"[{eid}@{zone}{flags}]{lbl}{val_part}")
        new_map[eid] = {"cx": int(it.get("x", 0)), "cy": int(it.get("y", 0)), "label": name, "sym": sym}

    if len(lines) <= 1:
        return None
    win_ui_map = new_map
    last_scan_hwnd = hwnd
    return "\n".join(lines)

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

def request_chrome_rpc(msg_type, payload, timeout=2.5):
    if active_ws is None:
        return {"ok": False, "reason": "disconnected"}
    rpc_id = str(uuid.uuid4())
    ev = threading.Event()
    slot = {"event": ev, "data": None}
    with rpc_lock:
        rpc_waiters[rpc_id] = slot
    body = {"type": msg_type, "id": rpc_id}
    body.update(payload)
    if not send_ws_json(body):
        with rpc_lock:
            rpc_waiters.pop(rpc_id, None)
        return {"ok": False, "reason": "send_failed"}
    if not ev.wait(timeout):
        with rpc_lock:
            rpc_waiters.pop(rpc_id, None)
        return {"ok": False, "reason": "timeout"}
    return slot["data"] or {"ok": False, "reason": "empty"}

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
    if mtype in ("screen_map", "action_result"):
        rpc_id = msg.get("id", "")
        with rpc_lock:
            slot = rpc_waiters.pop(rpc_id, None)
        if slot:
            slot["data"] = msg
            slot["event"].set()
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
        threading.Thread(target=execute_ai_result, args=(data, user_label), daemon=True).start()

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

def wake_all_rpcs(reason="disconnected"):
    with rpc_lock:
        items = list(rpc_waiters.values())
        rpc_waiters.clear()
    for slot in items:
        slot["data"] = {"ok": False, "reason": reason}
        slot["event"].set()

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
            stop_auto_scroll()
            wake_all_rpcs("disconnected")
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

# --- LAYER 1: Instant Local & Extension Shortcuts (~0.05-0.15s, zero Gemini wait) ---
def try_local_command(text, target_hwnd, target_title):
    raw = text.strip()
    cmd = raw.lower()
    open_verb = any(w in cmd for w in ("open", "khol", "chalao", "start", "launch"))
    has_followup = any(w in cmd for w in (" and ", " aur ", " then ", " phir "))

    # 1. Stop continuous auto-scroll (skip if negated like "rukna mat")
    negated_stop = any(
        p in cmd for p in ("rukna mat", "rukna nahin", "rukna nahi", "nahi rukna", "nahin rukna", "don't stop", "dont stop")
    )
    is_stop_cmd = (
        (not negated_stop and bool(re.search(r"\b(stop|ruko|ruk jao|rukjao|rok do|bas karo|bus karo|band karo)\b", cmd)))
        or cmd in ("ruk", "bas", "bus")
    )
    if is_stop_cmd and stop_auto_scroll():
        return "Continuous scrolling stopped."

    # 2. Continuous auto-scroll ("continuously scroll / roll", "karte raho", "rukna mat")
    wants_cont = any(
        p in cmd for p in (
            "continuous", "continuously", "auto scroll", "autoscroll", "keep scrolling",
            "lagatar", "karte raho", "karte rahana", "rukna mat", "rukna nahin", "rukna nahi",
        )
    )
    if wants_cont and any(w in cmd for w in ("scroll", "roll", "page", "neeche", "niche", "upar")):
        direction = "up" if any(w in cmd for w in ("up", "upar")) else "down"
        start_auto_scroll(direction)
        return f"Continuous scroll {direction} ON ('stop' ya 'ruko' bolo rukne ke liye)."

    # 3. Single-step Scroll UP / DOWN (also stops active auto-scroll)
    is_up_scroll = (
        any(p in cmd for p in ("scroll up", "upar scroll", "upar karo", "thoda upar", "aur upar", "upar aao", "upar ja"))
        or cmd in ("upar", "up")
    )
    if is_up_scroll:
        stop_auto_scroll()
        return scroll_active_window("up", target_hwnd, target_title)
    is_down_scroll = (
        any(p in cmd for p in ("scroll", "neeche scroll", "niche scroll", "neeche karo", "niche karo", "thoda niche", "thoda neeche", "aur niche", "aur neeche"))
        or cmd in ("neeche", "niche", "down")
    )
    if is_down_scroll:
        stop_auto_scroll()
        return scroll_active_window("down", target_hwnd, target_title)

    # 4. Skip Ad (direct YouTube button click, catches voice typo "add")
    skip_hit = (
        cmd in ("skip", "skip it", "ad skip", "add skip", "click skip", "click on skip")
        or ("skip" in cmd and any(w in cmd for w in ("ad", "add", "click", "this", "karo", "button")))
        or (any(w in cmd for w in ("ad ", "add ")) and "hata" in cmd)
    )
    if skip_hit and is_chrome_target(target_title) and active_ws is not None:
        res = request_chrome_rpc("chrome_cmd", {"op": "skip_ad"}, timeout=2.5)
        return f"Skip Ad -> {res.get('message', 'Done.')}"

        # 5. Minimize / Home Screen / Desktop & Claude Desktop App (never opens claude.ai)
    has_file_op = any(
        w in cmd for w in (
            "folder", "file", "bnao", "banao", "bana", "create", "make",
            "delete", "move", "copy", "rename", "likh", "write", "txt", "notes", "note"
        )
    )
    wants_minimize = any(w in cmd for w in ("minimize", "minimise"))
    wants_desktop = (not has_file_op) and bool(re.search(
        r"\b(home\s*screen|show\s+desktop|desktop\s+dikhao|go\s+to\s+desktop|desktop\s+(?:par|pe|per)\s+(?:jao|ja|aao|aa|chalo|chal|chale))\b",
        cmd,
    ))
    wants_claude = bool(re.search(r"\b(claude|claud|cloud|klod)\b", cmd))

    if wants_claude and any(w in cmd for w in ("open", "khol", "chalao", "start", "launch", "app", "application", "click")):
        if wants_minimize:
            minimize_window(target_hwnd)
            time.sleep(0.25)
        return launch_claude_desktop()

    if wants_desktop or (wants_minimize and any(w in cmd for w in ("all", "sab", "home"))):
        pyautogui.hotkey("win", "d")
        return "Minimized windows (Desktop)."

    if wants_minimize:
        if minimize_window(target_hwnd):
            return f"Minimized {target_title[:28]}."
        pyautogui.hotkey("win", "down")
        return "Minimized active window."

    # 6. Direct 1st / 2nd / 3rd / 4th video or website click (no search in same line)
    if not has_followup and "search" not in cmd and is_chrome_target(target_title) and active_ws is not None:
        nth = parse_ordinal(cmd)
        if nth:
            if any(w in cmd for w in ("video", "reel", "short", "song", "gaana")):
                res = request_chrome_rpc("chrome_cmd", {"op": "click_nth", "kind": "video", "index": nth}, timeout=2.5)
                last_sent_sig["url"] = None
                return res.get("message", f"Clicked video #{nth}.")
            if any(w in cmd for w in ("website", "link", "result", "site")):
                res = request_chrome_rpc("chrome_cmd", {"op": "click_nth", "kind": "link", "index": nth}, timeout=2.5)
                last_sent_sig["url"] = None
                return res.get("message", f"Clicked link #{nth}.")

    # 7. 2-Step Search + Auto-open Nth website/video
    if "search" in cmd:
        nth = parse_ordinal(cmd)
        wants_vid = any(w in cmd for w in ("video", "reel", "short", "song", "gaana"))
        wants_web = any(w in cmd for w in ("website", "link", "result", "site"))
        if nth and (wants_vid or wants_web) and active_ws is not None:
            trimmed = re.sub(
                r"\s+(?:aur|and|then|phir)\s+(?:jo\s+)?(?:first|1st|pehla|pehli|pahla|pahli|second|2nd|dusra|dusri|doosra|doosri|third|3rd|teesra|teesri|fourth|4th)\b.*$",
                "",
                raw,
                flags=re.IGNORECASE,
            ).strip()
            q = extract_search_query(trimmed)
            if q:
                if "youtube" in cmd or wants_vid:
                    url = f"https://www.youtube.com/results?search_query={quote_plus(q)}"
                    return search_and_open_nth(url, "video", nth, f"Searching YouTube for '{q}' and opening #{nth}...")
                url = f"https://www.google.com/search?q={quote_plus(q)}"
                return search_and_open_nth(url, "link", nth, f"Searching Google for '{q}' and opening #{nth}...")

    # 8. Play / Pause & Close Tab
    if cmd in ("pause", "play", "roko", "resume"):
        focus_previous_if_self()
        pyautogui.press("space")
        return "Toggled play/pause."
    if any(w in cmd for w in ("close tab", "tab band", "tap band", "ye tab band", "is tab ko band")):
        win = focus_previous_if_self()
        if "hybrid continuous mic" in win.lower():
            return "Protected: refused to close Hybrid Continuous Mic tab."
        pyautogui.hotkey("ctrl", "w")
        return "Closed active tab."

    # 9. Single-step search only
    if not has_followup and "search" in cmd:
        q = extract_search_query(raw)
        if q:
            last_sent_sig["url"] = None
            if "youtube" in cmd:
                webbrowser.open(f"https://www.youtube.com/results?search_query={quote_plus(q)}")
                return f"Searching YouTube for '{q}'."
            if "edge" in cmd:
                open_in_edge(f"https://www.google.com/search?q={quote_plus(q)}")
                return f"Searching '{q}' in Microsoft Edge."
            webbrowser.open(f"https://www.google.com/search?q={quote_plus(q)}")
            return f"Searching Google for '{q}'."

    if has_followup:
        return None

    # 10. New tab (includes voice typos like "net app", "tap open", "naya tap")
    new_tab_phrases = ("new tab", "naya tab", "naye tab", "net app", "net tab", "new tap", "naya tap", "tab open", "tap open")
    if cmd in new_tab_phrases or (any(p in cmd for p in new_tab_phrases) and open_verb):
        webbrowser.open("https://www.google.com")
        return "Opened a new browser tab."

    # 11. Apps & Sites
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

# --- SCREEN CAPTURE (Chrome Symbol Map -> Windows UI fallback) ---
def capture_screen_map(text, target_hwnd, target_title):
    global last_scan_source, last_scan_tab_id, last_sent_sig
    t_low = (target_title or "").lower()
    wants_ui = any(w in text.lower() for w in UI_HINT_WORDS)

    if is_chrome_target(target_title) and active_ws is not None:
        if "google gem" in t_low or "gemini - google" in t_low:
            return ""
        force_full = (
            last_sent_sig["count"] >= 2
            or last_sent_sig["url"] is None
            or any(w in text.lower() for w in ("click", "skip", "button", "video", "link", "dekho", "kya"))
        )
        res = request_chrome_rpc("scan_screen", {"forceFull": force_full}, timeout=2.5)
        if res.get("ok") and res.get("mapText"):
            last_scan_source = "chrome"
            last_scan_tab_id = res.get("tabId")
            url = res.get("url", "")
            if not res.get("isDelta") or url != last_sent_sig["url"] or last_scan_tab_id != last_sent_sig["tabId"]:
                last_sent_sig = {"tabId": last_scan_tab_id, "url": url, "count": 0}
            else:
                last_sent_sig["count"] += 1
            return res["mapText"]
        return ""

    is_popup = any(w in t_low for w in ("confirm", "dialog", "alert", "save as", "warning", "error"))
    if target_hwnd and (wants_ui or is_popup):
        wmap = scan_windows_ui(target_hwnd, target_title)
        if wmap:
            last_scan_source = "windows"
            last_scan_tab_id = None
            return wmap
    return ""

# --- ACTION EXECUTOR (Thread-safe for modal Confirm Command clicks) ---
def ask_and_run_ps(ps_cmd, user_label):
    if messagebox.askyesno("Confirm Command", f"Run this PowerShell command?\n\n{ps_cmd}"):
        subprocess.Popen(["powershell", "-NoProfile", "-Command", ps_cmd])
        log("[DONE] Executed.")
        remember(user_label, f"Executed PowerShell: {ps_cmd}")
    else:
        log("[SKIPPED] Cancelled.")
        remember(user_label, f"User cancelled PowerShell: {ps_cmd}")

def execute_ai_result(data, user_label):
    kind = data.get("type", "reply")
    say = data.get("say", "")

    if kind == "act" and data.get("id"):
        aid = str(data["id"]).strip()
        op = str(data.get("op", "c")).lower()

        if last_scan_source == "chrome" and last_scan_tab_id is not None:
            res = request_chrome_rpc(
                "exec_action",
                {"tabId": last_scan_tab_id, "action": data},
                timeout=4.0,
            )
            detail = res.get("message", aid)
            if res.get("ok"):
                log(f"[ACT] {detail}")
                remember(user_label, f"ACT {op} {detail}")
            else:
                log(f"[ACT FAIL] {detail}")
                remember(user_label, f"ACT failed: {detail}")
            return

        if last_scan_source == "windows" and aid in win_ui_map:
            el = win_ui_map[aid]
            cx, cy = el["cx"], el["cy"]
            if cx <= 2 or cy <= 2:
                log(f"[ACT FAIL] Invalid coords for {aid}.")
                return
            bring_to_front(last_scan_hwnd)
            if op == "c":
                pyautogui.click(cx, cy)
            elif op == "dc":
                pyautogui.doubleClick(cx, cy)
            elif op == "rc":
                pyautogui.rightClick(cx, cy)
            elif op == "h":
                pyautogui.moveTo(cx, cy)
            elif op == "t":
                pyautogui.click(cx, cy)
                time.sleep(0.08)
                pyautogui.hotkey("ctrl", "a")
                pyautogui.write(str(data.get("val", "")), interval=0.02)
                if data.get("sub"):
                    pyautogui.press("enter")
            fallback_msg = f"{op} {aid} ({el['label']})"
            log(f"[ACT] {fallback_msg}")
            remember(user_label, f"ACT {fallback_msg}")
            return

        log(f"[ACT FAIL] Element '{aid}' active map mein nahi mila.")
        return

    if kind == "gui":
        action = data.get("action", "")
        if action == "scroll":
            amt = int(data.get("amount", -600))
            direction = "up" if amt > 0 else "down"
            hwnd, title = get_target_window()
            msg = scroll_active_window(direction, hwnd, title)
            log(f"[GUI] {msg}")
            remember(user_label, msg)
            return
        win = focus_previous_if_self()
        if action == "hotkey" and data.get("keys"):
            keys_low = [str(k).lower() for k in data["keys"]]
            if "hybrid continuous mic" in win.lower() and keys_low in (["ctrl", "w"], ["ctrl", "k"], ["ctrl", "l"]):
                log("[PROTECTED] Blocked shortcut on Hybrid Continuous Mic tab.")
                return
            pyautogui.hotkey(*data["keys"])
        elif action == "click":
            pyautogui.click()
        elif action == "type" and data.get("text"):
            pyautogui.write(str(data["text"]), interval=0.02)
        log(f"[GUI] {say or action}")
        remember(user_label, f"GUI {action}: {say}")
        return

    if kind == "url" and data.get("url"):
        last_sent_sig["url"] = None
        last_sent_sig["count"] = 0
        webbrowser.open(data["url"])
        log(f"[OPEN] {say or data['url']}")
        remember(user_label, f"Opened URL {data['url']}")
        return

    if kind == "ps" and data.get("cmd"):
        ps_cmd = str(data["cmd"]).replace("@D@", "$").replace("@P@", "|").strip()
        log(f"[PLAN] {ps_cmd}")
        if say:
            log(f"[BOT] {say}")
        root.after(0, lambda c=ps_cmd, lbl=user_label: ask_and_run_ps(c, lbl))
        return

    log(f"[BOT] {say}")
    remember(user_label, say)

# --- ROUTER: Local -> Symbol Map -> Gemini Web Bridge ---
def process_text(text):
    global bridge_busy, bridge_busy_since, active_req_id, queued_command
    text = text.strip()
    if not text:
        return
    target_hwnd, target_title = get_target_window()
    log(f"> {text}   [Win: {target_title[:32]}]")

    local_result = try_local_command(text, target_hwnd, target_title)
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
            log(f"[QUEUE] Busy — saved next: {text}")
            return
        req_id = str(uuid.uuid4())
        bridge_busy = True
        bridge_busy_since = time.time()
        active_req_id = req_id

    screen_map = capture_screen_map(text, target_hwnd, target_title)
    if screen_map:
        first_line = screen_map.split("\n", 1)[0]
        log(f"[MAP] {first_line} ({len(screen_map)} chars)")

    context = "\n".join(chat_history[-4:])
    parts = [BRIDGE_RULES, f"WIN: {target_title}"]
    if screen_map:
        parts.append(f"SCREEN:\n{screen_map}")
    if context:
        parts.append(f"Recent:\n{context}")
    parts.append(f"User: {text}")
    prompt = "\n".join(parts)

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
    if not auto_run_var.get() or not entry_var.get().strip():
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
    stop_auto_scroll()
    if active_ws is not None and mic_is_on:
        try:
            send_ws_json({"type": "mic_control", "action": "stop"})
        except Exception:
            pass
    root.destroy()

# --- Floating UI ---
root = tk.Tk()
root.title("Hybrid System Agent v2.2")
root.geometry("460x400")
root.attributes("-topmost", True)
root.configure(bg="#111827")
root.protocol("WM_DELETE_WINDOW", on_close)

status_label = tk.Label(root, text="Bridge: Waiting for Chrome Extension...", bg="#111827", fg="#fbbf24", font=("Segoe UI", 9, "bold"))
status_label.pack(fill="x", padx=10, pady=(6, 0))

def set_bridge_status(connected):
    if connected:
        root.after(0, lambda: status_label.config(text="Bridge: Connected (Symbol Vision v2.2)", fg="#4ade80"))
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

threading.Thread(target=track_windows_loop, daemon=True).start()
threading.Thread(target=auto_scroll_worker, daemon=True).start()
threading.Thread(target=start_ws_server, daemon=True).start()
log("Ready! v2.2 (Auto-Scroll + LaTeX-safe PS + Claude App) ON.")
log("Click 'Mic: OFF (Click to Start)' once for hands-free voice.")
root.mainloop()
