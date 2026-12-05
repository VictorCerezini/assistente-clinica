"""Draw the architecture diagram as SVG, in Portuguese and English.

    uv run python scripts/make_diagram.py

Writes docs/arquitetura.svg and docs/architecture.svg (hand-made SVG, in the
same colours as the clinic site) and a PNG copy of each, made with headless
Chrome or Edge (set CHROME to the browser's path if it isn't found).
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from html import escape
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

DOCS = Path(__file__).resolve().parent.parent / "docs"

TEXT = {
    "pt": {
        "file": "arquitetura.svg",
        "title": "Como funciona",
        "server": "Servidor · Python + FastAPI",
        "site": ("Paciente no site", "chat no canto da página"),
        "wa": ("Paciente no WhatsApp", "número da clínica"),
        "staff": ("Equipe da clínica", "painel /admin"),
        "meta": ("WhatsApp Cloud API", "API oficial da Meta · recebe e envia"),
        "chat": ("/api/chat", "mensagens do chat do site"),
        "hook": ("/webhooks/whatsapp", "assinatura conferida · responde 200 na hora"),
        "admin": ("/api/admin", "login com senha · cookie assinado"),
        "assistant": ("Assistente", "limites de uso · histórico · uma trava por conversa"),
        "tools": ("Ferramentas", "ver horários livres · marcar consulta · chamar um atendente"),
        "claude": ("Claude", "API da Anthropic · usa as ferramentas"),
        "db": ("SQLite", "conversas · mensagens · pedidos de atendente · consultas · uso"),
        "kb": ("knowledge.json", "serviços · preços · horários · convênios · dúvidas"),
        "kb_arrow": "base de conhecimento",
        "staff_reply": "respostas da equipe",
        "edit": "edita",
        "reads": "conversas e agenda",
        "in_out": "recebe · envia",
        "tool_use": "tool use",
    },
    "en": {
        "file": "architecture.svg",
        "title": "How it works",
        "server": "Server · Python + FastAPI",
        "site": ("Patient on the website", "chat in the page corner"),
        "wa": ("Patient on WhatsApp", "the clinic's number"),
        "staff": ("Clinic staff", "/admin panel"),
        "meta": ("WhatsApp Cloud API", "Meta's official API · in and out"),
        "chat": ("/api/chat", "website chat messages"),
        "hook": ("/webhooks/whatsapp", "signature checked · answers 200 at once"),
        "admin": ("/api/admin", "password login · signed cookie"),
        "assistant": ("Assistant", "usage limits · history · one lock per chat"),
        "tools": ("Tools", "free slots · book a visit · call a person"),
        "claude": ("Claude", "Anthropic API · uses the tools"),
        "db": ("SQLite", "chats · messages · bookings · handoffs · usage"),
        "kb": ("knowledge.json", "services · prices · hours · insurance · FAQ"),
        "kb_arrow": "knowledge base",
        "staff_reply": "staff replies",
        "edit": "edits",
        "reads": "chats and calendar",
        "in_out": "in · out",
        "tool_use": "tool use",
    },
}

STYLE = {
    "actor": ("#f7f3ec", "#d9cbb4"),
    "endpoint": ("#ffffff", "#1f8a84"),
    "core": ("#e3f2ef", "#0f5c5c"),
    "store": ("#ffffff", "#5d6b6a"),
    "external": ("#fff4e8", "#e9964c"),
}


def wrap(text: str, width: int) -> list[str]:
    """Split on " · " first, then between words, so lines stay short."""
    lines: list[str] = []
    current = ""
    for part in text.split(" · "):
        candidate = f"{current} · {part}" if current else part
        if len(candidate) <= width:
            current = candidate
            continue
        if current:
            lines.append(current)
        current = ""
        for word in part.split(" "):
            candidate = f"{current} {word}" if current else word
            if len(candidate) <= width or not current:
                current = candidate
            else:
                lines.append(current)
                current = word
    if current:
        lines.append(current)
    return lines


def box(x, y, w, h, kind, title, subtitle, mono=False):
    fill, stroke = STYLE[kind]
    font = "font-family=\"Consolas, 'Cascadia Mono', monospace\"" if mono else ""
    out = [f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="14" fill="{fill}" stroke="{stroke}" stroke-width="2"/>']
    out.append(f'<text x="{x + w / 2}" y="{y + 32}" class="title" {font}>{escape(title)}</text>')
    for i, line in enumerate(wrap(subtitle, int(w / 7.4))):
        out.append(f'<text x="{x + w / 2}" y="{y + 56 + i * 18}" class="sub">{escape(line)}</text>')
    return "\n".join(out)


def arrow(d, label=None, lx=0, ly=0, dashed=False, both=False):
    dash = ' stroke-dasharray="6 5"' if dashed else ""
    start = ' marker-start="url(#head)"' if both else ""
    out = f'<path d="{d}" fill="none" stroke="#0f5c5c" stroke-width="2"{dash} marker-end="url(#head)"{start}/>'
    if label:
        out += f'\n<text x="{lx}" y="{ly}" class="label">{escape(label)}</text>'
    return out


def render(t: dict) -> str:
    parts = [
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 760" width="1200" height="760" role="img">',
        f"<title>{escape(t['title'])}</title>",
        "<defs>",
        '<marker id="head" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">'
        '<path d="M0,0 L10,5 L0,10 z" fill="#0f5c5c"/></marker>',
        "<style>",
        "text { font-family: 'Segoe UI', system-ui, -apple-system, Arial, sans-serif; fill: #1c2626; text-anchor: middle; }",
        ".title { font-size: 16px; font-weight: 700; fill: #0b3f40; }",
        ".sub { font-size: 13px; fill: #5d6b6a; }",
        ".label { font-size: 12.5px; fill: #0f5c5c; font-weight: 600; }",
        ".heading { font-size: 26px; font-weight: 700; fill: #0b3f40; text-anchor: start; }",
        ".server { font-size: 14px; font-weight: 700; fill: #0f5c5c; text-anchor: start; letter-spacing: .02em; }",
        "</style>",
        "</defs>",
        '<rect width="1200" height="760" fill="#ffffff"/>',
        f'<text x="30" y="40" class="heading">{escape(t["title"])}</text>',
        # server container
        '<rect x="440" y="62" width="500" height="670" rx="20" fill="#f2f8f6" stroke="#dbe5e2" stroke-width="2"/>',
        f'<text x="462" y="90" class="server">{escape(t["server"])}</text>',
        # actors
        box(30, 105, 185, 96, "actor", *t["site"]),
        box(30, 285, 185, 96, "actor", *t["wa"]),
        box(30, 465, 185, 96, "actor", *t["staff"]),
        box(247, 285, 183, 96, "external", *t["meta"]),
        # endpoints
        box(465, 105, 200, 96, "endpoint", *t["chat"], mono=True),
        box(465, 285, 200, 96, "endpoint", *t["hook"], mono=True),
        box(465, 465, 200, 96, "endpoint", *t["admin"], mono=True),
        # core
        box(712, 195, 205, 116, "core", *t["assistant"]),
        box(712, 355, 205, 106, "core", *t["tools"]),
        # storage
        box(465, 598, 200, 116, "store", *t["kb"], mono=True),
        box(712, 598, 205, 116, "store", *t["db"]),
        # external AI
        box(975, 195, 200, 116, "external", *t["claude"]),
        # arrows
        arrow("M215,153 L463,153"),
        arrow("M217,333 L245,333", both=True),
        arrow("M432,333 L463,333", both=True),
        arrow("M215,513 L463,513"),
        arrow("M665,153 C690,153 690,235 710,235"),
        arrow("M665,333 C690,333 690,275 710,275"),
        arrow("M917,253 L973,253", t["tool_use"], 945, 242, both=True),
        arrow("M814,311 L814,353"),
        arrow("M814,461 L814,596"),
        arrow("M565,561 L565,596", t["edit"], 590, 583),
        arrow("M665,530 L770,530 L770,596"),
        arrow("M665,656 L692,656 L692,300 L710,300", dashed=True),
        # a staff reply to a WhatsApp chat goes out through Meta's API
        arrow("M490,463 L490,420 L338,420 L338,383", t["staff_reply"], 414, 410),
        f'<text x="684" y="420" class="label" transform="rotate(-90 684 420)">{escape(t["kb_arrow"])}</text>',
        "</svg>",
    ]
    return "\n".join(parts) + "\n"


def export_png(svg: Path) -> None:
    """Save a sharp PNG copy (2x) with headless Chrome or Edge. The READMEs use
    the PNGs: they look the same everywhere, while an SVG uses the viewer's fonts."""
    from make_media import find_browser  # same folder; finds Chrome or Edge

    png = svg.with_suffix(".png")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
        subprocess.run(
            [find_browser(), "--headless=new", "--disable-gpu", "--hide-scrollbars",
             "--force-device-scale-factor=2", f"--user-data-dir={profile}", f"--screenshot={png}",
             "--window-size=1200,760", svg.as_uri()],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60, check=True,
        )
    print("wrote", png)


def main() -> None:
    DOCS.mkdir(exist_ok=True)
    for t in TEXT.values():
        svg = DOCS / t["file"]
        svg.write_text(render(t), encoding="utf-8")
        print("wrote", svg)
        export_png(svg)


if __name__ == "__main__":
    main()
