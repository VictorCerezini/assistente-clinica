"""Make the README screenshots, the cover image and the 1-minute demo video.

    uv run python scripts/make_media.py               # everything
    uv run python scripts/make_media.py --only shots  # screenshots and cover
    uv run python scripts/make_media.py --only video

Starts a throwaway copy of the app (its own database in a temp folder, scripted
AI replies from scripts/seed_demo.py, nothing sent anywhere), drives headless
Chrome or Edge through the Chrome DevTools Protocol, and writes:

    docs/site.png  docs/whatsapp.png  docs/painel.png  docs/cover.png  docs/demo.mp4

No ffmpeg needed: the video is recorded from the page's frames and encoded by
the browser itself (canvas + MediaRecorder). Set CHROME to the browser's path
if it isn't found.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import functools
import http.server
import json
import logging
import os
import random
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

import uvicorn  # noqa: E402
# websockets comes with uvicorn[standard], one of the app's dependencies.
from websockets.asyncio.client import connect  # noqa: E402

from app.main import create_app  # noqa: E402
from seed_demo import DemoProvider, build_chats, demo_settings, plan_days, seed  # noqa: E402

DOCS = ROOT / "docs"
VIDEO_SIZE = (1280, 720)
VIDEO_VIEWPORT = (1280, 656)   # a common laptop browser window; the rest is the caption band
SHOT_VIEWPORT = (1280, 800)
PHONE_VIEWPORT = (390, 844)
BACKGROUND_CHATS = ["wa_questions", "site_handoff", "wa_booking"]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def find_browser() -> str:
    candidates = [
        os.environ.get("CHROME", ""),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        shutil.which("google-chrome") or "",
        shutil.which("chromium") or "",
        shutil.which("chromium-browser") or "",
    ]
    for path in candidates:
        if path and Path(path).exists():
            return path
    raise SystemExit("Chrome or Edge not found. Set CHROME to the browser's path.")


# ---- a small DevTools Protocol client ---------------------------------------------


class CDP:
    def __init__(self, ws):
        self.ws = ws
        self.next_id = 0
        self.pending: dict[int, asyncio.Future] = {}
        self.handlers: dict[str, callable] = {}
        self.reader = asyncio.create_task(self._read())

    async def _read(self) -> None:
        try:
            async for raw in self.ws:
                msg = json.loads(raw)
                if "id" in msg:
                    future = self.pending.pop(msg["id"], None)
                    if future and not future.done():
                        if "error" in msg:
                            future.set_exception(RuntimeError(f"CDP error: {msg['error']}"))
                        else:
                            future.set_result(msg.get("result", {}))
                elif msg.get("method") in self.handlers:
                    self.handlers[msg["method"]](msg.get("params", {}))
        finally:
            # The browser went away: fail whatever is still waiting for an answer.
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(RuntimeError("The browser connection closed."))
            self.pending.clear()

    async def send(self, method: str, _timeout: float = 120, **params):
        self.next_id += 1
        future = asyncio.get_running_loop().create_future()
        self.pending[self.next_id] = future
        await self.ws.send(json.dumps({"id": self.next_id, "method": method, "params": params}))
        return await asyncio.wait_for(future, _timeout)

    async def js(self, expression: str, timeout: float = 120):
        result = await self.send("Runtime.evaluate", _timeout=timeout, expression=expression,
                                 awaitPromise=True, returnByValue=True)
        if "exceptionDetails" in result:
            raise RuntimeError(f"JS error in {expression[:80]!r}: {result['exceptionDetails']}")
        return result.get("result", {}).get("value")


@dataclass
class Frame:
    t: float
    name: str


@dataclass
class Scene:
    start: float
    end: float = 0.0
    frames: list[Frame] = field(default_factory=list)
    captions: list[tuple[float, str]] = field(default_factory=list)


class Director:
    """Drives the page. In video mode it types like a person and records the
    screen; in screenshot mode it goes fast and takes screenshots."""

    def __init__(self, cdp: CDP, base: str, video: bool, frames_dir: Path):
        self.cdp, self.base, self.video, self.frames_dir = cdp, base, video, frames_dir
        self.scenes: list[Scene] = []
        self.frame_count = 0
        self.acks: set[asyncio.Task] = set()
        cdp.handlers["Page.screencastFrame"] = self._on_frame

    def _on_frame(self, params: dict) -> None:
        # The browser sends the next frame only after this one is acknowledged.
        ack = asyncio.ensure_future(self.cdp.send("Page.screencastFrameAck", sessionId=params["sessionId"]))
        self.acks.add(ack)
        ack.add_done_callback(lambda task: (self.acks.discard(task), task.cancelled() or task.exception()))
        if not self.scenes or self.scenes[-1].end:
            return
        self.frame_count += 1
        name = f"{self.frame_count:05d}.jpg"
        (self.frames_dir / name).write_bytes(base64.b64decode(params["data"]))
        self.scenes[-1].frames.append(Frame(time.time(), name))

    async def viewport(self, width: int, height: int, scale: float, mobile: bool = False) -> None:
        await self.cdp.send("Emulation.setDeviceMetricsOverride", width=width, height=height,
                            deviceScaleFactor=scale, mobile=mobile)

    async def goto(self, path: str, ready: str = "true") -> None:
        await self.cdp.send("Page.navigate", url=self.base + path)
        await asyncio.sleep(0.2)
        await self.wait_for(f"document.readyState === 'complete' && ({ready})")
        await asyncio.sleep(0.4)

    async def wait_for(self, expression: str, timeout: float = 20) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if await self.cdp.js(f"(() => {{ try {{ return !!({expression}); }} catch (e) {{ return false; }} }})()"):
                return
            await asyncio.sleep(0.05)
        raise RuntimeError(f"Timed out waiting for: {expression}")

    async def count(self, selector: str) -> int:
        return await self.cdp.js(f"document.querySelectorAll({json.dumps(selector)}).length")

    async def click(self, selector: str) -> None:
        await self.cdp.js(f"document.querySelector({json.dumps(selector)}).click()")

    async def type(self, selector: str, text: str) -> None:
        await self.cdp.js(f"document.querySelector({json.dumps(selector)}).focus()")
        if not self.video:
            await self.cdp.send("Input.insertText", text=text)
            return
        for char in text:
            await self.cdp.send("Input.insertText", text=char)
            await asyncio.sleep(0.028 + random.random() * 0.03)

    async def submit(self, form: str) -> None:
        await self.cdp.js(f"document.querySelector({json.dumps(form)}).requestSubmit()")

    async def pause(self, seconds: float) -> None:
        await asyncio.sleep(seconds if self.video else 0.25)

    async def scene(self, caption: str) -> None:
        if not self.video:
            return
        self.scenes.append(Scene(time.time(), captions=[(time.time(), caption)]))
        await self.cdp.send("Page.startScreencast", format="jpeg", quality=88,
                            maxWidth=VIDEO_VIEWPORT[0], maxHeight=VIDEO_VIEWPORT[1])

    def caption(self, text: str) -> None:
        if self.video:
            self.scenes[-1].captions.append((time.time(), text))

    async def end_scene(self) -> None:
        if not self.video:
            return
        self.scenes[-1].end = time.time()
        await self.cdp.send("Page.stopScreencast")
        await asyncio.sleep(0.1)

    async def shot(self, path: Path) -> None:
        if self.video:
            return
        await asyncio.sleep(0.3)
        data = await self.cdp.send("Page.captureScreenshot", format="png")
        path.write_bytes(base64.b64decode(data["data"]))
        print("wrote", path.relative_to(ROOT))


# ---- the story --------------------------------------------------------------------


async def site_booking(d: Director, provider: DemoProvider, chat) -> None:
    await d.goto("/", "document.querySelector('[data-services]').children.length > 0")
    await d.scene("1. Um paciente tira uma dúvida e marca uma consulta pelo chat do site")
    await d.pause(1.2)
    await d.click(".chat-launcher")
    await d.wait_for("!document.querySelector('#chat-panel').hidden")
    await d.pause(1.0)
    for i, turn in enumerate(chat.turns):
        if i == 2:
            d.caption("A IA confere os horários livres e grava o agendamento de verdade")
        provider.turns.append(turn.steps)
        before = await d.count(".chat-log .msg-assistant")
        await d.type("#chat-input", turn.user)
        await d.pause(0.4)
        await d.submit("[data-chat-form]")
        await d.wait_for(f"document.querySelectorAll('.chat-log .msg-assistant').length > {before}")
        await d.pause(3.2 if i < 2 else 3.6)
    await d.shot(DOCS / "site.png")
    await d.end_scene()


async def whatsapp_handoff(d: Director, provider: DemoProvider, chat) -> None:
    await d.goto("/whatsapp", "document.querySelector('[data-number]').textContent.trim() !== '–'")
    await d.scene("2. Outra paciente escreve no WhatsApp e pede para falar com uma pessoa")
    await d.pause(1.0)
    for i, turn in enumerate(chat.turns):
        provider.turns.append(turn.steps)
        before = await d.count(".wa-log .wa-in")
        await d.type("#wa-input", turn.user)
        await d.pause(0.4)
        await d.submit("[data-form]")
        await d.wait_for(f"document.querySelectorAll('.wa-log .wa-in').length > {before}")
        await d.pause(3.0)
    await d.end_scene()


async def panel_reply(d: Director, password: str, conv_id: str, text: str) -> None:
    # Sign in before the scene (same origin, so the cookie is set for /admin).
    await d.cdp.js(
        "fetch('/api/admin/login', {method: 'POST', headers: {'Content-Type': 'application/json',"
        f" 'X-Requested-With': 'admin-panel'}}, body: JSON.stringify({{password: {json.dumps(password)}}})}})"
        ".then((r) => { if (!r.ok) throw new Error('login ' + r.status); })"
    )
    await d.goto("/admin", f"document.querySelector('[data-convo-list] button[data-id=\"{conv_id}\"]')")
    await d.scene("3. A equipe vê o pedido de atendente no painel e responde")
    await d.pause(1.6)
    await d.click(f"[data-convo-list] button[data-id=\"{conv_id}\"]")
    await d.wait_for("!document.querySelector('[data-detail-body]').hidden")
    await d.pause(1.8)
    await d.type("#reply-input", text)
    await d.pause(0.5)
    await d.submit("[data-reply-form]")
    await d.wait_for("document.querySelector('[data-detail-log] .msg-agent')")
    await d.pause(2.4)
    await d.shot(DOCS / "painel.png")
    await d.end_scene()


async def reply_arrives(d: Director, shot_name: str | None = None) -> None:
    await d.goto("/whatsapp", "document.querySelector('.wa-agent-label')")
    await d.scene("A resposta da equipe chega no WhatsApp da paciente")
    await d.pause(3.6)
    if shot_name:
        await d.shot(DOCS / shot_name)
    await d.end_scene()


# ---- one run: app + browser -------------------------------------------------------


@dataclass
class Run:
    work: Path
    base: str
    password: str
    provider: DemoProvider
    chats: dict
    db_path: Path


def start_app(work: Path) -> tuple[Run, uvicorn.Server, threading.Thread]:
    settings = demo_settings(work / "clinica.db")
    knowledge = work / "knowledge.json"
    shutil.copyfile(settings.knowledge_path, knowledge)
    settings.knowledge_path = knowledge
    seed(settings, DemoProvider(), BACKGROUND_CHATS)

    provider = DemoProvider(delay=1.3)
    app = create_app(settings, provider)
    chats = build_chats(*plan_days(settings, app.state.db, app.state.kb))
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise SystemExit(f"The app didn't start on port {port}.")
        time.sleep(0.05)
    run = Run(work, f"http://127.0.0.1:{port}", settings.admin_password, provider, chats, settings.database_path)
    return run, server, thread


def latest_whatsapp_handoff(db_path: Path) -> str:
    with closing(sqlite3.connect(db_path)) as conn:  # "with connect()" alone doesn't close it
        row = conn.execute(
            "SELECT id FROM conversations WHERE channel = 'whatsapp' AND status = 'human'"
            " ORDER BY updated_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
    return row[0]


class Browser:
    def __init__(self, work: Path):
        self.port = free_port()
        self.process = subprocess.Popen(
            [find_browser(), "--headless=new", f"--remote-debugging-port={self.port}",
             f"--user-data-dir={work / 'browser-profile'}", "--no-first-run", "--no-default-browser-check",
             "--hide-scrollbars", "--mute-audio", "--window-size=1280,800", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

    def page_socket(self) -> str:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json/list", timeout=2) as res:
                    pages = [t for t in json.load(res) if t.get("type") == "page"]
                if pages:
                    return pages[0]["webSocketDebuggerUrl"]
            except OSError:
                pass
            time.sleep(0.2)
        raise SystemExit("The browser didn't start.")

    def close(self) -> None:
        """Wait for the clean exit asked by with_page; otherwise end the browser
        and its helper processes, so they let go of the temp profile."""
        try:
            self.process.wait(5)
            return
        except subprocess.TimeoutExpired:
            pass
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/PID", str(self.process.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            self.process.terminate()
        try:
            self.process.wait(10)
        except subprocess.TimeoutExpired:
            self.process.kill()


async def with_page(work: Path, job) -> None:
    browser = Browser(work)
    try:
        async with connect(browser.page_socket(), max_size=None) as ws:
            cdp = CDP(ws)
            await cdp.send("Page.enable")
            await cdp.send("Runtime.enable")
            try:
                await job(cdp)
            finally:
                # Ask for a clean exit; the browser closes the socket instead of answering.
                try:
                    await ws.send(json.dumps({"id": 0, "method": "Browser.close"}))
                except Exception:  # already gone
                    pass
                cdp.reader.cancel()
    finally:
        browser.close()


# ---- screenshots and cover --------------------------------------------------------


async def element_shot(cdp: CDP, selector: str, path: Path) -> None:
    """A screenshot of one element only (for the cover)."""
    await cdp.js("document.activeElement && document.activeElement.blur()")  # no text cursor
    await asyncio.sleep(0.4)
    box = await cdp.js(f"(() => {{ const r = document.querySelector({json.dumps(selector)}).getBoundingClientRect();"
                       " return {x: r.left + scrollX, y: r.top + scrollY, width: r.width, height: r.height}; })()")
    data = await cdp.send("Page.captureScreenshot", format="png", clip={**box, "scale": 1})
    path.write_bytes(base64.b64decode(data["data"]))


async def make_shots(run: Run, cdp: CDP) -> None:
    d = Director(cdp, run.base, video=False, frames_dir=run.work)
    await d.viewport(*SHOT_VIEWPORT, scale=2)
    await site_booking(d, run.provider, run.chats["site_booking"])
    chat = run.work / "chat.png"
    await element_shot(cdp, "#chat-panel", chat)
    await whatsapp_handoff(d, run.provider, run.chats["wa_handoff"])
    conv_id = latest_whatsapp_handoff(run.db_path)
    await panel_reply(d, run.password, conv_id, run.chats["wa_handoff"].staff_reply)
    await reply_arrives(d, "whatsapp.png")
    await d.viewport(*PHONE_VIEWPORT, scale=3, mobile=True)
    await reply_arrives(d, None)
    phone = run.work / "phone.png"
    await element_shot(cdp, ".wa-phone", phone)

    cover = run.work / "cover.html"
    cover.write_text(COVER_HTML.replace("{chat}", chat.as_uri()).replace("{phone}", phone.as_uri()),
                     encoding="utf-8")
    await d.viewport(1280, 640, scale=2)
    await cdp.send("Page.navigate", url=cover.as_uri())
    await d.wait_for("document.readyState === 'complete' && [...document.images].every((i) => i.complete)")
    await asyncio.sleep(0.5)
    data = await cdp.send("Page.captureScreenshot", format="png")
    (DOCS / "cover.png").write_bytes(base64.b64decode(data["data"]))
    print("wrote docs/cover.png")


COVER_HTML = """<!doctype html>
<html lang="pt-BR"><head><meta charset="utf-8"><style>
  * { box-sizing: border-box; margin: 0; }
  body { width: 1280px; height: 640px; overflow: hidden; font-family: 'Segoe UI', system-ui, Arial, sans-serif;
         background: radial-gradient(circle at 85% 20%, #e3f2ef 0, #f7f3ec 55%); color: #1c2626; position: relative; }
  .text { position: absolute; left: 72px; top: 88px; width: 470px; }
  .kicker { color: #1f8a84; font-weight: 700; letter-spacing: .08em; text-transform: uppercase; font-size: 15px; }
  h1 { font-size: 64px; line-height: 1.02; color: #0b3f40; margin: 14px 0 18px; letter-spacing: -.02em; }
  .lead { font-size: 24px; line-height: 1.35; color: #3c4a49; }
  ul { list-style: none; padding: 0; margin: 28px 0 0; display: grid; gap: 10px; font-size: 20px; color: #0b3f40; }
  li::before { content: ""; display: inline-block; width: 10px; height: 10px; border-radius: 50%;
               background: #e9964c; margin-right: 12px; vertical-align: middle; }
  .chips { position: absolute; left: 72px; bottom: 64px; display: flex; gap: 10px; }
  .chips span { background: #0f5c5c; color: #fff; padding: 8px 14px; border-radius: 999px; font-size: 16px; font-weight: 600; }
  figure { position: absolute; margin: 0; }
  figcaption { position: absolute; left: 0; right: 0; text-align: center; color: #1f8a84; font-weight: 700;
               letter-spacing: .08em; text-transform: uppercase; font-size: 14px; }
  .chat { left: 610px; top: 56px; width: 320px; }
  .chat img { display: block; width: 100%; border-radius: 18px; box-shadow: 0 24px 60px rgba(11, 63, 64, .25); }
  .chat figcaption { top: calc(100% + 18px); }
  .phone { left: 985px; top: 170px; width: 230px; border-radius: 30px; padding: 9px;
           background: #10201f; box-shadow: 0 24px 60px rgba(0, 0, 0, .3); }
  .phone img { display: block; width: 100%; border-radius: 22px; }
  .phone figcaption { top: calc(100% + 18px); }
</style></head><body>
  <div class="text">
    <div class="kicker">Projeto de portfólio · clínica fictícia</div>
    <h1>Aurora</h1>
    <p class="lead">Assistente de atendimento com IA para uma clínica odontológica</p>
    <ul><li>Tira dúvidas e marca consultas</li><li>Chat no site e WhatsApp</li><li>Painel para a equipe responder</li></ul>
  </div>
  <div class="chips"><span>Python</span><span>FastAPI</span><span>Claude</span><span>WhatsApp Cloud API</span></div>
  <figure class="chat"><img src="{chat}" alt=""><figcaption>Chat do site</figcaption></figure>
  <figure class="phone"><img src="{phone}" alt=""><figcaption>WhatsApp</figcaption></figure>
</body></html>
"""


# ---- video ------------------------------------------------------------------------

INTRO = {"kind": "card", "dur": 3.4, "title": "Aurora",
         "lines": ["Assistente de atendimento com IA para uma clínica odontológica",
                   "Chat no site · WhatsApp · Painel da equipe"],
         "small": "Clínica fictícia · respostas de exemplo neste vídeo"}
OUTRO = {"kind": "card", "dur": 4.0, "title": "Python · FastAPI · Claude",
         "lines": ["Uso de ferramentas (tool use) · WhatsApp Cloud API · SQLite",
                   "github.com/VictorCerezini/assistente-clinica"],
         "small": ""}


async def record_video(run: Run, cdp: CDP, frames_dir: Path) -> list[Scene]:
    d = Director(cdp, run.base, video=True, frames_dir=frames_dir)
    await d.viewport(*VIDEO_VIEWPORT, scale=1)
    await site_booking(d, run.provider, run.chats["site_booking"])
    await whatsapp_handoff(d, run.provider, run.chats["wa_handoff"])
    conv_id = latest_whatsapp_handoff(run.db_path)
    await panel_reply(d, run.password, conv_id, run.chats["wa_handoff"].staff_reply)
    await reply_arrives(d)
    return d.scenes


def build_timeline(scenes: list[Scene]) -> list[dict]:
    timeline = [INTRO]
    for scene in scenes:
        if not scene.frames:
            continue
        for i, frame in enumerate(scene.frames):
            start = scene.start if i == 0 else frame.t
            end = scene.frames[i + 1].t if i + 1 < len(scene.frames) else scene.end
            caption = [text for t, text in scene.captions if t <= max(start, frame.t)][-1]
            timeline.append({"kind": "frame", "src": f"frames/{frame.name}", "dur": max(end - start, 0.001),
                             "caption": caption})
    timeline.append(OUTRO)
    return timeline


ENCODER_HTML = """<!doctype html><html><head><meta charset="utf-8"></head><body style="margin:0;background:#000">
<canvas id="c"></canvas>
<script>
const W = __W__, H = __H__, VIEW_H = __VH__;
const canvas = document.getElementById("c");
canvas.width = W; canvas.height = H;
const ctx = canvas.getContext("2d");
const FONT = "'Segoe UI', system-ui, Arial, sans-serif";
const sleep = (ms) => new Promise((r) => setTimeout(r, Math.max(0, ms)));

function load(src) {
  const img = new Image();
  img.src = src;
  return img.decode().then(() => img);
}

function drawCard(seg) {
  const g = ctx.createLinearGradient(0, 0, W, H);
  g.addColorStop(0, "#0b3f40"); g.addColorStop(1, "#1f8a84");
  ctx.fillStyle = g; ctx.fillRect(0, 0, W, H);
  ctx.textAlign = "center"; ctx.textBaseline = "middle"; ctx.fillStyle = "#fff";
  ctx.font = `700 64px ${FONT}`; ctx.fillText(seg.title, W / 2, H / 2 - 80);
  ctx.font = `400 28px ${FONT}`;
  seg.lines.forEach((line, i) => ctx.fillText(line, W / 2, H / 2 + 4 + i * 46));
  if (seg.small) { ctx.font = `400 20px ${FONT}`; ctx.fillStyle = "rgba(255,255,255,.75)"; ctx.fillText(seg.small, W / 2, H - 70); }
}

function drawFrame(img, caption) {
  ctx.fillStyle = "#0b3f40"; ctx.fillRect(0, 0, W, H);
  ctx.drawImage(img, 0, 0, W, VIEW_H);
  ctx.textAlign = "center"; ctx.textBaseline = "middle"; ctx.fillStyle = "#fff";
  ctx.font = `600 24px ${FONT}`;
  ctx.fillText(caption, W / 2, VIEW_H + (H - VIEW_H) / 2 + 1);
}

async function encode(timeline) {
  const types = ["video/mp4;codecs=avc1.4d002a", "video/mp4;codecs=avc1.42E01E", "video/mp4", "video/webm;codecs=vp9", "video/webm"];
  const mimeType = types.find((t) => MediaRecorder.isTypeSupported(t));
  const recorder = new MediaRecorder(canvas.captureStream(30), { mimeType, videoBitsPerSecond: 5000000 });
  const chunks = [];
  recorder.ondataavailable = (e) => { if (e.data.size) chunks.push(e.data); };
  const stopped = new Promise((r) => { recorder.onstop = r; });

  let next = timeline[0].kind === "frame" ? load(timeline[0].src) : null;
  drawCard(timeline[0]);
  recorder.start(1000);
  const t0 = performance.now();
  let at = 0;
  for (let i = 0; i < timeline.length; i++) {
    const seg = timeline[i];
    let draw;
    if (seg.kind === "card") draw = () => drawCard(seg);
    else { const img = await next; draw = () => drawFrame(img, seg.caption); }
    const following = timeline[i + 1];
    next = following && following.kind === "frame" ? load(following.src) : null;
    draw();
    at += seg.dur * 1000;
    // Repaint while holding a frame, so the stream keeps producing frames.
    while (performance.now() - t0 < at) { await sleep(Math.min(100, at - (performance.now() - t0))); draw(); }
  }
  recorder.stop();
  await stopped;
  window.__video = new Blob(chunks, { type: mimeType });
  return { mimeType, size: window.__video.size, seconds: (performance.now() - t0) / 1000 };
}

async function chunk(start, end) {
  const bytes = new Uint8Array(await window.__video.slice(start, end).arrayBuffer());
  let text = "";
  for (let i = 0; i < bytes.length; i += 32768) text += String.fromCharCode(...bytes.subarray(i, i + 32768));
  return btoa(text);
}
</script></body></html>
"""


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass


async def encode_video(cdp: CDP, site: Path, timeline: list[dict]) -> Path:
    """`site` holds only encode.html and frames/; it is served to the browser."""
    page = ENCODER_HTML.replace("__W__", str(VIDEO_SIZE[0])).replace("__H__", str(VIDEO_SIZE[1]))
    (site / "encode.html").write_text(page.replace("__VH__", str(VIDEO_VIEWPORT[1])), encoding="utf-8")
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(QuietHandler, directory=str(site)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        await cdp.send("Emulation.setDeviceMetricsOverride", width=VIDEO_SIZE[0], height=VIDEO_SIZE[1],
                       deviceScaleFactor=1, mobile=False)
        await cdp.send("Page.navigate", url=f"http://127.0.0.1:{server.server_address[1]}/encode.html")
        await asyncio.sleep(1.0)
        total = sum(seg["dur"] for seg in timeline)
        print(f"encoding {total:.1f} s of video in real time...")
        info = await cdp.js(f"encode({json.dumps(timeline)})", timeout=total + 120)
        extension = "mp4" if info["mimeType"].startswith("video/mp4") else "webm"
        out = DOCS / f"demo.{extension}"
        parts = []
        step = 4 * 1024 * 1024
        for start in range(0, info["size"], step):
            parts.append(base64.b64decode(await cdp.js(f"chunk({start}, {start + step})")))
        out.write_bytes(b"".join(parts))
        print(f"wrote {out.relative_to(ROOT)} ({info['mimeType']}, {info['size'] / 1e6:.1f} MB, {info['seconds']:.1f} s)")
        return out
    finally:
        server.shutdown()


# ---- main -------------------------------------------------------------------------


def remove_folder(path: Path) -> None:
    """Delete the temp folder; on Windows a file can stay locked for a moment."""
    for _ in range(10):
        shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            return
        time.sleep(0.5)
    print(f"warning: couldn't delete the temp folder {path}; delete it by hand")


def run_job(kind: str) -> None:
    work = Path(tempfile.mkdtemp(prefix=f"assistente-media-{kind}-"))
    server = thread = None
    try:
        run, server, thread = start_app(work)
        if kind == "shots":
            asyncio.run(with_page(work, lambda cdp: make_shots(run, cdp)))
        else:
            site = work / "encode"
            frames = site / "frames"
            frames.mkdir(parents=True)

            async def job(cdp: CDP) -> None:
                scenes = await record_video(run, cdp, frames)
                await encode_video(cdp, site, build_timeline(scenes))

            asyncio.run(with_page(work, job))
    finally:
        if server is not None:
            server.should_exit = True
            thread.join(10)
        remove_folder(work)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--only", choices=["shots", "video"])
    args = parser.parse_args()
    logging.getLogger().setLevel(logging.WARNING)
    DOCS.mkdir(exist_ok=True)
    for kind in (["shots", "video"] if args.only is None else [args.only]):
        run_job(kind)


if __name__ == "__main__":
    main()
