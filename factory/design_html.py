"""Render .factory/design.md to a standalone dark-mode HTML summary with inline Mermaid SVGs."""
from __future__ import annotations

import html
import os
import re
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

_HEAD_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*$")
_LIST_RE = re.compile(r"^(\s*)(?:([-*•])|(\d+)\.)\s+(.+)$")
_CSS = (
    ":root{--bg:#0d1117;--card:#161b22;--surf:#1c222b;--bdr:#30363d;--fg:#e6edf3;--mut:#8b949e;--acc:#58a6ff;--cbg:#21262d;--cfg:#79c0ff}"
    "*{box-sizing:border-box}html,body{margin:0;background:var(--bg);color:var(--fg);"
    "font:15px/1.65 -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif}"
    ".wrap{max-width:1120px;margin:0 auto;padding:28px 28px 64px}"
    ".hero{background:linear-gradient(135deg,#161b22,#131c2b);border:1px solid var(--bdr);border-radius:14px;padding:24px 28px;margin-bottom:22px}"
    ".hero h1{margin:0 0 10px;font-size:24px;color:#f0f6fc}.meta,.toc{display:flex;flex-wrap:wrap;gap:8px}.meta{margin-bottom:14px}"
    ".pill{padding:2px 10px;border-radius:999px;font-size:12px;background:var(--cbg);border:1px solid var(--bdr);color:var(--mut)}"
    ".pill strong,li strong,td:first-child{color:#f0f6fc}"
    ".toc a{text-decoration:none;font-size:13px;color:var(--acc);background:rgba(88,166,255,.08);border:1px solid rgba(88,166,255,.25);padding:4px 12px;border-radius:8px}"
    ".toc a:hover{background:rgba(88,166,255,.16)}"
    ".card{background:var(--card);border:1px solid var(--bdr);border-radius:12px;padding:22px 26px;margin-bottom:20px}"
    ".card h2{margin:0 0 14px;padding-bottom:10px;border-bottom:1px solid var(--bdr);font-size:18px;color:#f0f6fc}"
    ".card h3{margin:20px 0 10px;font-size:15px;color:var(--acc)}.card h4{margin:16px 0 8px;font-size:13px;color:var(--mut);text-transform:uppercase}"
    "p{margin:0 0 12px}ul,ol{margin:0 0 14px;padding-left:22px}li{margin-bottom:8px}a{color:var(--acc)}"
    "code{background:var(--cbg);color:var(--cfg);padding:1px 6px;border-radius:5px;font:0.88em ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}"
    "pre{background:#0b0f14;border:1px solid var(--bdr);border-radius:8px;padding:14px 16px;overflow-x:auto;margin:12px 0 16px}"
    "pre code{background:transparent;color:#c9d1d9;padding:0;font-size:13px;line-height:1.5}"
    "figure.diagram{margin:18px 0 22px}"
    ".diagram-box{background:var(--surf);border:1px solid var(--bdr);border-radius:10px;padding:18px;resize: both;overflow:hidden;width:100%;min-width:280px;max-width:100%}"
    ".diagram-box svg{display:block;width:100%;height:auto}.diagram-box .mermaid{background:transparent;text-align:center}"
    "figure.diagram figcaption{margin-top:8px;font-size:13px;color:var(--mut);font-style:italic}"
    ".tbl-wrap{overflow-x:auto;margin:12px 0 16px}table{width:100%;border-collapse:collapse;font-size:14px}"
    "th,td{text-align:left;vertical-align:top;padding:11px 14px;border-bottom:1px solid var(--bdr)}"
    "th{background:var(--surf);color:#f0f6fc;font-weight:600}tbody tr:nth-child(even){background:rgba(255,255,255,.015)}"
)


def find_mmdc(configured: str | None = None) -> tuple[str | None, str | None]:
    """Locate mermaid-cli (mmdc) and an optional Puppeteer config (pptr.json)."""
    cands = [Path(p) for p in (configured, shutil.which("mmdc"),
             r"D:\tmp\mmdc\node_modules\.bin\mmdc.cmd" if os.name == "nt" else None) if p]
    for p in cands:
        if p.is_file():
            pptr = next((str(d / "pptr.json") for d in (p.parent, p.parent.parent, p.parent.parent.parent)
                         if (d / "pptr.json").is_file()), None)
            return str(p), pptr
    return None, None


def _clean_svg(svg: str, idx: int) -> str:
    svg = re.sub(r"^\s*<\?xml[^>]*\?>\s*", "", svg).strip().replace("my-svg", f"mmd-svg-{idx}")
    fix = lambda m: re.sub(r'\s(?:width|height)="[^"]*"|max-width\s*:\s*[^;"]+;?', "", m.group(0))[:-1] + ' width="100%" height="auto">'
    return re.sub(r"<svg\b[^>]*>", fix, svg, count=1)


def _render_svg_mmdc(code: str, idx: int, mmdc: str, pptr: str | None, timeout: int = 35) -> str | None:
    try:
        with tempfile.TemporaryDirectory(prefix="sf-mmd-") as td:
            inp, out = Path(td) / f"d{idx}.mmd", Path(td) / f"d{idx}.svg"
            inp.write_text(code, encoding="utf-8")
            cmd = [mmdc, "-i", str(inp), "-o", str(out), "-t", "dark", "-b", "transparent"] + (["-p", pptr] if pptr else [])
            if subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False).returncode == 0 and out.is_file():
                svg = out.read_text(encoding="utf-8", errors="replace")
                return _clean_svg(svg, idx) if "<svg" in svg else None
    except Exception:
        return None
    return None


def _inline_html(text: str) -> str:
    toks: list[str] = []
    hold = lambda h: (toks.append(h), f"\x00T{len(toks) - 1}\x00")[1]
    s = re.sub(r"``([^`]+)``|`([^`]+)`", lambda m: hold(f"<code>{html.escape((m.group(1) or m.group(2) or '').strip())}</code>"), text)
    s = html.escape(s)
    s = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", lambda m: f'<a href="{html.escape(m.group(2), quote=True)}" target="_blank" rel="noopener">{m.group(1)}</a>', s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<em>\1</em>", s)
    for i, t in enumerate(toks):
        s = s.replace(f"\x00T{i}\x00", t)
    return s


def _parse_blocks(md: str) -> list[dict[str, Any]]:
    lines, blocks, i = md.splitlines(), [], 0
    n = len(lines)
    while i < n:
        raw, s = lines[i], lines[i].strip()
        if not s:
            i += 1
        elif s.startswith("```"):
            lang, code = (s[3:].strip().split()[:1] or [""])[0].lower(), []
            i += 1
            while i < n and not lines[i].strip().startswith("```"):
                code.append(lines[i]); i += 1
            i += 1
            cap = ""
            if lang == "mermaid" and i < n and (nxt := lines[i].strip()).startswith("*") and nxt.endswith("*") and not nxt.startswith("**"):
                cap, i = nxt.strip("*").strip(), i + 1
            blocks.append({"kind": "mermaid" if lang == "mermaid" else "code", "code": "\n".join(code), "caption": cap})
        elif m := _HEAD_RE.match(s):
            blocks.append({"kind": "heading", "level": len(m.group(1)), "text": m.group(2).strip()}); i += 1
        elif s.startswith("|") and "|" in s[1:] and i + 1 < n and re.fullmatch(r"[\s|:-]+", lines[i + 1].strip()):
            hdr, rows, i = [c.strip() for c in s.strip("|").split("|")], [], i + 2
            while i < n and lines[i].strip().startswith("|") and "|" in lines[i].strip()[1:]:
                rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")]); i += 1
            blocks.append({"kind": "table", "headers": hdr, "rows": rows})
        elif m := _LIST_RE.match(raw):
            ordered, items = bool(m.group(3)), []
            while i < n and (ml := _LIST_RE.match(lines[i])) and bool(ml.group(3)) == ordered:
                items.append((len(ml.group(1)), ml.group(4).strip())); i += 1
            blocks.append({"kind": "list", "ordered": ordered, "items": items})
        else:
            para = []
            while i < n and lines[i].strip() and not lines[i].strip().startswith(("```", "#", "|")) and not _LIST_RE.match(lines[i]):
                para.append(lines[i].strip()); i += 1
            blocks.append({"kind": "para", "text": " ".join(para)})
    return blocks


def _render_list_html(items: list[tuple[int, str]], ordered: bool) -> str:
    tag, base, sub, out = ("ol" if ordered else "ul"), (items[0][0] if items else 0), False, []
    for ind, txt in items:
        if (ind > base) != sub:
            out.append("<ul>" if ind > base else "</ul>"); sub = ind > base
        out.append(f"<li>{_inline_html(txt)}</li>")
    return f"<{tag}>" + "".join(out) + ("</ul>" if sub else "") + f"</{tag}>"


def render_design_html(
    md: str, out_path: Path, *, title: str = "Design Summary",
    mmdc_path: str | None = None, use_mmdc: bool = True, meta: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Render design Markdown to a standalone dark-mode HTML file with inline Mermaid SVGs."""
    blocks = _parse_blocks(md)
    mmd_ids = [i for i, b in enumerate(blocks) if b["kind"] == "mermaid"]
    svgs: dict[int, str] = {}
    if mmd_ids and use_mmdc and (found := find_mmdc(mmdc_path))[0]:
        with ThreadPoolExecutor(max_workers=min(4, len(mmd_ids))) as pool:
            futs = {idx: pool.submit(_render_svg_mmdc, blocks[idx]["code"], n, found[0], found[1]) for n, idx in enumerate(mmd_ids)}
            svgs = {idx: svg for idx, f in futs.items() if (svg := f.result())}

    doc_title = next((b["text"] for b in blocks if b["kind"] == "heading" and b["level"] == 1), title)
    sections: list[tuple[str, str, list[tuple[int, dict[str, Any]]]]] = []
    cur_t, cur_id, cur_items = "", "", []
    for idx, b in enumerate(blocks):
        if b["kind"] == "heading" and b["level"] == 1 and b["text"] == doc_title:
            continue
        if b["kind"] == "heading" and b["level"] == 2:
            if cur_items or cur_t:
                sections.append((cur_t, cur_id, cur_items))
            cur_t, cur_id, cur_items = b["text"], re.sub(r"[^a-z0-9]+", "-", b["text"].lower()).strip("-") or f"sec-{len(sections)}", []
        else:
            cur_items.append((idx, b))
    if cur_items or cur_t:
        sections.append((cur_t or "Design", cur_id or "design", cur_items))

    sec_html, toc = [], []
    for st, sid, items in sections:
        if st:
            toc.append(f'<a href="#{html.escape(sid)}">{html.escape(st)}</a>')
        parts = [f'<section class="card" id="{html.escape(sid)}">', f"<h2>{_inline_html(st)}</h2>" if st else ""]
        for idx, b in items:
            k = b["kind"]
            if k == "heading":
                lvl = min(4, max(3, b["level"]))
                parts.append(f"<h{lvl}>{_inline_html(b['text'])}</h{lvl}>")
            elif k == "para":
                parts.append(f"<p>{_inline_html(b['text'])}</p>")
            elif k == "list":
                parts.append(_render_list_html(b["items"], b["ordered"]))
            elif k == "table":
                ths = "".join(f"<th>{_inline_html(h)}</th>" for h in b["headers"])
                trs = "".join("<tr>" + "".join(f"<td>{_inline_html(c)}</td>" for c in r) + "</tr>" for r in b["rows"])
                parts.append(f'<div class="tbl-wrap"><table><thead><tr>{ths}</tr></thead><tbody>{trs}</tbody></table></div>')
            elif k == "code":
                parts.append(f"<pre><code>{html.escape(b['code'])}</code></pre>")
            elif k == "mermaid":
                inner = svgs[idx] if idx in svgs else f'<div class="mermaid">{html.escape(b["code"])}</div>'
                cap = f"<figcaption>{_inline_html(b['caption'])}</figcaption>" if b["caption"] else ""
                parts.append(f'<figure class="diagram"><div class="diagram-box">{inner}</div>{cap}</figure>')
        sec_html.append("\n".join(p for p in parts if p) + "\n</section>")

    pills = [f'<span class="pill"><strong>{html.escape(k)}:</strong> {html.escape(str(v))}</span>' for k, v in (meta or {}).items() if v]
    if mmd_ids:
        pills.append(f'<span class="pill"><strong>diagrams:</strong> {len(mmd_ids)} ({"inline SVG" if len(svgs) == len(mmd_ids) else "Mermaid"})</span>')
    js = ('<script type="module">import mermaid from "https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.esm.min.mjs";'
          'mermaid.initialize({startOnLoad:true,theme:"dark",securityLevel:"loose"});</script>'
          if any(i not in svgs for i in mmd_ids) else "")
    page = (
        f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{html.escape(doc_title)}</title><style>{_CSS}</style></head><body><div class="wrap">'
        f'<header class="hero"><h1>{_inline_html(doc_title)}</h1>'
        + (f'<div class="meta">{"".join(pills)}</div>' if pills else "")
        + (f'<nav class="toc">{"".join(toc)}</nav>' if toc else "")
        + f'</header>\n{"".join(sec_html)}</div>{js}</body></html>\n'
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(page, encoding="utf-8")
    return {"path": out_path, "diagrams": len(mmd_ids), "svg_rendered": len(svgs)}
