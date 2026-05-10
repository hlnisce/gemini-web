import asyncio
import json
import subprocess
import sys
import threading
import time
import uuid
from fastapi import FastAPI, UploadFile, File
from fastapi.responses import HTMLResponse, FileResponse
from pydantic import BaseModel
from typing import List, Optional

sys.path.insert(0, "/home/henry/APPS/ContentCreator/Imager")

UPLOAD_DIR    = "/home/henry/APPS/Gemini/uploads"
HISTORY_DIR   = "/home/henry/APPS/Gemini/history"
SESSIONS_FILE = "/home/henry/APPS/Gemini/sessions.json"
DIRS_FILE     = "/home/henry/APPS/Gemini/extra_dirs.json"

import os
os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(HISTORY_DIR, exist_ok=True)

def _load_extra_dirs() -> list:
    try:
        return json.loads(open(DIRS_FILE).read())
    except Exception:
        return []

def _save_extra_dirs(dirs: list):
    with open(DIRS_FILE, "w") as f:
        json.dump(dirs, f, indent=2)

app = FastAPI()
_lock = threading.Lock()

TMUX_SESSION = "geminib"
_GEMINI_ENV = lambda: {**os.environ, "PATH": "/home/henry/.local/bin:" + os.environ.get("PATH", "")}


def _tmux_capture(sid: str) -> str:
    r = subprocess.run(
        ["tmux", "capture-pane", "-p", "-J", "-S", "-5000", "-t", f"{TMUX_SESSION}:{sid}"],
        capture_output=True, text=True,
    )
    return r.stdout


def _ensure_tmux_window(sid: str):
    """Create the geminib tmux session + a window for this chat session if needed."""
    env = _GEMINI_ENV()
    r = subprocess.run(["tmux", "has-session", "-t", TMUX_SESSION], capture_output=True)
    if r.returncode != 0:
        subprocess.run(
            ["tmux", "new-session", "-d", "-s", TMUX_SESSION, "-x", "200", "-y", "50"],
            check=True, env=env,
        )
    r = subprocess.run(
        ["tmux", "list-windows", "-t", TMUX_SESSION, "-F", "#{window_name}"],
        capture_output=True, text=True,
    )
    if sid not in r.stdout.strip().splitlines():
        subprocess.run(
            ["tmux", "new-window", "-t", TMUX_SESSION, "-n", sid],
            check=True, env=env,
        )
        subprocess.run(
            ["tmux", "send-keys", "-t", f"{TMUX_SESSION}:{sid}", "gemini --skip-trust -y", "Enter"],
            check=True, env=env,
        )
        # Wait for Gemini to show its prompt
        deadline = time.time() + 20
        while time.time() < deadline:
            time.sleep(0.5)
            # Gemini prompt is often " > "
            if any(tok in _tmux_capture(sid) for tok in ("❯", "> ", "? ")):
                break


def _extract_gemini_reply(pane: str, user_message: str = "") -> str:
    """Extract Gemini's reply from a Gemini CLI pane capture."""
    lines = pane.splitlines()

    # Find the last prompt line matching the sent message
    # Gemini prompt: " > message"
    search = user_message.strip()[:40] if user_message else ""
    msg_idx = None
    for i in range(len(lines) - 1, -1, -1):
        s = lines[i].strip()
        if s.startswith(">") or s.startswith("❯") or " > " in s:
            if not search or search in s:
                msg_idx = i
                break

    if msg_idx is None:
        return ""

    # Collect reply lines after the user message
    # We look for content until the next prompt or the end of the pane.
    # We also filter out the horizontal bars and status lines.
    reply_lines = []
    for line in lines[msg_idx + 1:]:
        s = line.strip()
        if not s or s.startswith("✻") or s.startswith("⏵") or "▄▄▄" in s or "▀▀▀" in s:
            continue
        if s.startswith(">") or s.startswith("❯") or s.startswith(" > "):
            break  # next user message — stop
        
        # Skip status bar / chrome lines
        if any(tok in s for tok in ("workspace", "sandbox", "model", "quota",
                                    "? for shortcuts", "YOLO", "Ctrl+Y",
                                    "Type your message", "esc to cancel")):
            continue
        if s.startswith("*") and len(s) <= 4:
            continue
        if "────" in s or "━━━━" in s:
            continue

        if any(c.isalpha() or c.isdigit() for c in s):
            reply_lines.append(s)

    return "\n".join(reply_lines).strip()


def _has_reply(pane: str, user_message: str) -> bool:
    """Return True once a reply appears after the user's message."""
    lines = pane.splitlines()
    search = user_message.strip()[:40]
    found_msg = False
    for line in lines:
        s = line.strip()
        if not found_msg:
            if (s.startswith(">") or s.startswith("❯") or " > " in s) and search in s:
                found_msg = True
        else:
            # If we see any content that isn't a prompt or a separator, consider it a reply start
            if any(c.isalpha() or c.isdigit() for c in s) and not (s.startswith(">") or s.startswith("❯") or "▄▄▄" in s):
                # Extra check to avoid status bar
                if not any(tok in s for tok in ("workspace", "sandbox", "model", "quota")):
                    return True
    return False


def _tmux_send_and_wait(sid: str, message: str, timeout: int = 300) -> str:
    """Send a message to the interactive Gemini pane and return the new output."""
    subprocess.run(["tmux", "load-buffer", "-"], input=message, text=True, check=True)
    subprocess.run(["tmux", "paste-buffer", "-t", f"{TMUX_SESSION}:{sid}"], check=True)
    time.sleep(0.2)
    subprocess.run(["tmux", "send-keys", "-t", f"{TMUX_SESSION}:{sid}", "Enter"], check=True)

    time.sleep(1.5)

    last = _tmux_capture(sid)
    stable = 0
    replied = False
    start = time.time()
    while time.time() - start < timeout:
        time.sleep(1.0)
        cur = _tmux_capture(sid)
        if not replied:
            replied = _has_reply(cur, message)
        if cur == last:
            stable += 1
            # Wait for Gemini to actually reply before accepting stability
            if stable >= 3 and replied:
                break
            if stable >= 15:  # hard cap
                break
        else:
            stable = 0
            last = cur

    return _extract_gemini_reply(last, message) or "(no response)"


# ── Session storage helpers ────────────────────────────────────────────────
def _load_sessions() -> list:
    try:
        return json.loads(open(SESSIONS_FILE).read())
    except Exception:
        return []

def _save_sessions(sessions: list):
    with open(SESSIONS_FILE, "w") as f:
        json.dump(sessions, f, indent=2)


# ── Session API ────────────────────────────────────────────────────────────
@app.get("/api/sessions")
def get_sessions():
    with _lock:
        sessions = _load_sessions()
    return [{"id": s["id"], "title": s["title"], "createdAt": s["createdAt"]} for s in sessions]


@app.get("/api/sessions/{sid}")
def get_session(sid: str):
    with _lock:
        sessions = _load_sessions()
    s = next((s for s in sessions if s["id"] == sid), None)
    if not s:
        return {}
    return s


class NewSession(BaseModel):
    title: str = "New chat"

@app.post("/api/sessions")
def create_session(body: NewSession):
    s = {"id": str(int(__import__("time").time() * 1000)), "title": body.title, "messages": [], "createdAt": int(__import__("time").time() * 1000)}
    with _lock:
        sessions = _load_sessions()
        sessions.insert(0, s)
        _save_sessions(sessions)
    return s


class UpdateSession(BaseModel):
    title: Optional[str] = None
    messages: Optional[list] = None

@app.put("/api/sessions/{sid}")
def update_session(sid: str, body: UpdateSession):
    with _lock:
        sessions = _load_sessions()
        for s in sessions:
            if s["id"] == sid:
                if body.title is not None:
                    s["title"] = body.title
                if body.messages is not None:
                    s["messages"] = body.messages
                break
        _save_sessions(sessions)
    return {"ok": True}


@app.delete("/api/sessions/{sid}")
def delete_session(sid: str):
    with _lock:
        sessions = _load_sessions()
        sessions = [s for s in sessions if s["id"] != sid]
        _save_sessions(sessions)
    subprocess.run(
        ["tmux", "kill-window", "-t", f"{TMUX_SESSION}:{sid}"],
        capture_output=True,
    )
    return {"ok": True}


# ── Extra dirs API ────────────────────────────────────────────────────────
class DirRequest(BaseModel):
    path: str

@app.post("/api/dirs")
def add_dir(body: DirRequest):
    dirs = _load_extra_dirs()
    if body.path not in dirs:
        dirs.append(body.path)
        _save_extra_dirs(dirs)
    return dirs


# ── Static ─────────────────────────────────────────────────────────────────
@app.get("/", response_class=HTMLResponse)
async def index():
    return HTMLResponse(open("/home/henry/APPS/Gemini/index.html").read())


@app.post("/api/upload")
async def upload(file: UploadFile = File(...)):
    ext  = os.path.splitext(file.filename or "img.png")[1] or ".png"
    name = f"{uuid.uuid4().hex}{ext}"
    path = os.path.join(UPLOAD_DIR, name)
    with open(path, "wb") as f:
        f.write(await file.read())
    return {"path": path}


# ── Image generation ────────────────────────────────────────────────────────
class ImageRequest(BaseModel):
    prompt: str

@app.post("/api/image")
async def generate_image(req: ImageRequest):
    from core.browser_proxy_image import BrowserProxyImageGenerator
    gen = BrowserProxyImageGenerator(provider="GeminiProxy", cdp_port=9222)
    fname = f"{uuid.uuid4().hex}.png"
    out = os.path.join(UPLOAD_DIR, fname)
    result = await asyncio.to_thread(gen.generate_image, req.prompt, out)
    if result.get("success"):
        return {"url": f"/api/image-file/{os.path.basename(result['output_path'])}"}
    return {"error": result.get("error", "Generation failed")}

@app.get("/api/image-file/{fname}")
def serve_image(fname: str):
    return FileResponse(os.path.join(UPLOAD_DIR, fname))

@app.get("/api/local-image")
def serve_local_image(path: str):
    if not os.path.isfile(path):
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(path)


# ── Chat ───────────────────────────────────────────────────────────────────
class HistoryMessage(BaseModel):
    role: str
    text: str

class ChatRequest(BaseModel):
    message: str = ""
    images: List[str] = []
    history: List[HistoryMessage] = []
    session_id: str = ""
    session_title: str = ""


@app.post("/api/chat")
async def chat(req: ChatRequest):
    if req.message.strip().lower() == "/off":
        subprocess.Popen(["sudo", "shutdown", "now"])
        return {"reply": "Shutting down the machine now. Goodbye!"}

    if not req.session_id:
        return {"reply": "Error: no session_id provided."}

    parts = []
    for path in req.images:
        parts.append(f"[image: {path}]")
    parts.append(req.message)
    full_message = "\n".join(p for p in parts if p)

    try:
        await asyncio.to_thread(_ensure_tmux_window, req.session_id)
        reply = await asyncio.to_thread(_tmux_send_and_wait, req.session_id, full_message)
    except Exception as e:
        reply = f"Error: {e}"
    return {"reply": reply}
