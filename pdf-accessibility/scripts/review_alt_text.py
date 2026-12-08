#!/usr/bin/env python3
"""Build a one-page HTML contact sheet for a human to review a remediated
PDF's judgment calls: every figure next to its alt text, every element whose
text was rewritten with /ActualText, and (given the plan) everything that was
marked decorative.

Usage:
    python3 review_alt_text.py <remediated.pdf> <out.html>
        [--original original.pdf --plan plans/<doc>.json] [--dpi 110]

The page is self-contained (images are embedded), so it can be opened
locally or emailed. For each item the reviewer can mark "OK" or "Change",
type a note or replacement text, and click "Export notes" to download a
JSON file listing every flagged item (page, element ID, current text, note).
Hand that file back to whoever maintains the plan.

Automatic flags shown on the sheet:
  * the same alt text on more than one figure (usually a copy/paste or
    region-level mistake);
  * alt text longer than 300 characters (fine for charts, worth a look);
  * alt text that looks auto-generated ("AI generated content", "image of");
  * a figure with no alt text.

Element IDs ("se00123") are the /ID values normalize_struct_order.py
assigns in reading order; they are stable between rebuilds of the same plan.

Needs: pikepdf, pdfminer.six, Pillow, pdftocairo (poppler-utils).
"""
import base64
import html
import io
import json
import re
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

import pikepdf
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
from render_reading_order import is_se, kids, mcid_geometry  # noqa: E402


def collect_mcids(n, pages, pg=None, out=None):
    out = [] if out is None else out
    pg = n.get("/Pg", pg)
    for c in kids(n):
        if is_se(c):
            collect_mcids(c, pages, pg, out)
        elif isinstance(c, pikepdf.Dictionary):
            if c.get("/Type") == "/MCR" and "/MCID" in c:
                p = c.get("/Pg", pg)
                if p is not None and p.objgen in pages:
                    out.append((pages[p.objgen], int(c.MCID)))
        elif isinstance(c, int) and pg is not None and pg.objgen in pages:
            out.append((pages[pg.objgen], c))
    return out


def bbox_by_page(mcs, boxes):
    """{page_index: union bbox} for the given (page, mcid) list."""
    out = {}
    for pi, m in mcs:
        b = boxes[pi].get(m)
        if b is None:
            continue
        u = out.get(pi)
        out[pi] = b if u is None else (min(u[0], b[0]), min(u[1], b[1]),
                                      max(u[2], b[2]), max(u[3], b[3]))
    return out


class PageRenderer:
    def __init__(self, path, pdf, dpi, tmp):
        self.path, self.pdf, self.dpi, self.tmp = path, pdf, dpi, Path(tmp)
        self.cache = {}

    def page(self, pi):
        if pi not in self.cache:
            base = self.tmp / f"{Path(self.path).stem}-{pi}"
            subprocess.run(["pdftocairo", "-png", "-singlefile", "-r", str(self.dpi),
                            "-f", str(pi + 1), "-l", str(pi + 1), str(self.path), str(base)],
                           check=True, capture_output=True)
            self.cache[pi] = Image.open(f"{base}.png").convert("RGB")
        return self.cache[pi]

    def crop(self, pi, b, pad=6):
        im = self.page(pi)
        pg = self.pdf.pages[pi]
        cb = [float(v) for v in pg.obj.get("/CropBox", pg.mediabox)]
        k = self.dpi / 72
        x0 = max(0, int((b[0] - cb[0]) * k) - pad)
        y0 = max(0, int((cb[3] - b[3]) * k) - pad)
        x1 = min(im.width, int((b[2] - cb[0]) * k) + pad)
        y1 = min(im.height, int((cb[3] - b[1]) * k) + pad)
        if x1 - x0 < 4 or y1 - y0 < 4:
            return None
        c = im.crop((x0, y0, x1, y1))
        c.thumbnail((520, 420))
        buf = io.BytesIO()
        c.save(buf, "JPEG", quality=82)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def walk_items(pdf, boxes, texts):
    """Figures and ActualText elements, in reading order."""
    pages = {p.objgen: i for i, p in enumerate(pdf.pages)}
    st = pdf.Root.StructTreeRoot
    items = []

    def walk(n):
        s = str(n.S)
        if s == "/Figure" or "/ActualText" in n:
            mcs = collect_mcids(n, pages)
            if s != "/Figure":
                # Only show ActualText that changes what's read. InDesign
                # puts empty ActualText on invisible spans (soft hyphens,
                # zero-width marks); those aren't judgment calls.
                said = re.sub(r"\s+", " ", str(n.ActualText)).strip()
                printed = re.sub(r"[\s\u00ad\u200b]+", " ",
                                 "".join(texts[pi].get(m, "") for pi, m in mcs)).strip()
                if said == printed or (not said and not printed.strip("-")):
                    for c in kids(n):
                        if is_se(c):
                            walk(c)
                    return
            bb = bbox_by_page(mcs, boxes)
            content = re.sub(r"\s+", " ", "".join(texts[pi].get(m, "") for pi, m in mcs)).strip()
            items.append({
                "kind": "figure" if s == "/Figure" else "actual_text",
                "tag": s[1:], "id": str(n.get("/ID", "")),
                "alt": str(n.get("/Alt", "")).strip(),
                "actual": str(n.get("/ActualText", "")).strip(),
                "content": content, "boxes": bb,
            })
            if s == "/Figure":
                return  # labels inside a chart figure are covered by its alt
        for c in kids(n):
            if is_se(c):
                walk(c)

    for t in kids(st):
        if is_se(t):
            walk(t)
    return items


def artifact_items(orig_path, plan_path, dpi, tmp):
    """Crops (from the original) of every element the plan artifacted."""
    from fix_tagged_pdf import resolve
    plan = json.load(open(plan_path))
    paths = plan.get("artifact", [])
    if not paths:
        return [], None
    pdf = pikepdf.open(orig_path)
    pages = {p.objgen: i for i, p in enumerate(pdf.pages)}
    boxes, texts = mcid_geometry(orig_path, pdf)
    st = pdf.Root.StructTreeRoot
    top = st.K if is_se(st.K) else st.K[0]  # same root as fix_tagged_pdf.py
    out = []
    for p in paths:
        try:
            n = resolve(top, p)
        except (IndexError, KeyError, TypeError):
            # Paths that point at attached/adopted elements only exist after
            # fix_tagged_pdf's attach step; they can't be shown here.
            out.append({"kind": "artifact", "tag": "?", "path": p, "boxes": {},
                        "content": "(element added by the plan's attach/adopt step — not shown)"})
            continue
        mcs = collect_mcids(n, pages)
        content = re.sub(r"\s+", " ", "".join(texts[pi].get(m, "") for pi, m in mcs)).strip()
        out.append({"kind": "artifact", "tag": str(n.S)[1:], "path": p,
                    "boxes": bbox_by_page(mcs, boxes), "content": content})
    return out, PageRenderer(orig_path, pdf, dpi, tmp)


CSS = """
body{font:15px/1.45 system-ui,Segoe UI,Arial,sans-serif;margin:0;background:#f3f4f6;color:#111}
header{position:sticky;top:0;background:#1f2a5a;color:#fff;padding:10px 20px;z-index:2;display:flex;gap:16px;align-items:center;flex-wrap:wrap}
header h1{font-size:18px;margin:0 12px 0 0}
header button{font:inherit;padding:6px 12px;border-radius:6px;border:0;cursor:pointer}
header label{font-size:14px}
main{padding:16px 20px;max-width:1500px;margin:auto}
h2{margin:28px 0 6px} p.help{margin:0 0 12px;color:#444;max-width:900px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(380px,1fr));gap:14px}
.card{background:#fff;border-radius:8px;padding:12px;border:2px solid transparent;box-shadow:0 1px 3px #0002}
.card.ok{border-color:#2e7d32}.card.change{border-color:#c62828}
.imgs{background:repeating-conic-gradient(#e5e7eb 0 25%,#fff 0 50%) 0 0/16px 16px;text-align:center;border-radius:6px;padding:4px}
.imgs img{max-width:100%;max-height:230px;display:block;margin:2px auto}
.meta{font-size:12px;color:#555;margin:6px 0}
.text{white-space:pre-wrap;margin:4px 0 8px}
.label{font-size:12px;font-weight:600;text-transform:uppercase;color:#555;letter-spacing:.04em}
.flag{display:inline-block;background:#fff3cd;color:#7a5300;border-radius:4px;padding:1px 6px;font-size:12px;margin:2px 4px 2px 0}
.flag.bad{background:#fde2e1;color:#8a1c1c}
.actions{display:flex;gap:8px;align-items:center;margin-top:6px}
.actions button{font:inherit;padding:4px 10px;border-radius:5px;border:1px solid #bbb;background:#fafafa;cursor:pointer}
.actions button.on[data-v=ok]{background:#2e7d32;color:#fff}.actions button.on[data-v=change],.actions button.on[data-v=needs_alt]{background:#c62828;color:#fff}
.actions button.on[data-v=decorative]{background:#6b7280;color:#fff}
.card.decorative{border-color:#6b7280}.card.needs_alt{border-color:#c62828}
textarea{width:100%;box-sizing:border-box;font:inherit;margin-top:6px;min-height:34px}
.hide-ok .card.ok{display:none}
.hint{font-size:12px;color:#555}
"""

JS = """
const KEY='alt-review:'+document.title;
const state=JSON.parse(localStorage.getItem(KEY)||'{}');
function save(){localStorage.setItem(KEY,JSON.stringify(state));count();}
function count(){const v=Object.values(state), n=x=>v.filter(s=>s.status===x).length;
 document.getElementById('cnt').textContent=
 `${n('ok')} OK · ${n('change')+n('needs_alt')} to change · ${n('decorative')} to make decorative · ${document.querySelectorAll('.card').length} items`;}
document.querySelectorAll('.card').forEach(card=>{
 const k=card.dataset.key, s=state[k]||{};
 const ta=card.querySelector('textarea');
 function paint(){['ok','change','decorative','needs_alt'].forEach(v=>card.classList.toggle(v,s.status===v));
  card.querySelectorAll('.actions button').forEach(b=>b.classList.toggle('on',b.dataset.v===s.status));}
 if(s.note) ta.value=s.note; paint();
 card.querySelectorAll('.actions button').forEach(b=>b.onclick=()=>{s.status=(s.status===b.dataset.v?undefined:b.dataset.v);state[k]=s;paint();save();});
 ta.oninput=()=>{s.note=ta.value;if(ta.value&&!s.status){s.status=card.querySelector('[data-v=needs_alt]')?'needs_alt':'change';paint();}state[k]=s;save();};
});
document.getElementById('hide').onchange=e=>document.body.classList.toggle('hide-ok',e.target.checked);
document.getElementById('exp').onclick=()=>{
 const out=[];document.querySelectorAll('.card').forEach(c=>{const s=state[c.dataset.key];
  if(s&&((s.status&&s.status!=='ok')||s.note))out.push({...JSON.parse(c.dataset.info),status:s.status||'',note:s.note||''});});
 const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([JSON.stringify({document:document.title,items:out},null,2)],{type:'application/json'}));
 a.download=document.title.replace(/[^\\w-]+/g,'_')+'-review.json';a.click();};
document.getElementById('clr').onclick=()=>{if(confirm('Clear all marks and notes for this document?')){localStorage.removeItem(KEY);location.reload();}};
count();
"""


BUTTONS = {
    "figure": [("ok", "✓ OK"), ("change", "✎ Change alt"),
               ("decorative", "◌ Decorative")],
    "actual_text": [("ok", "✓ OK"), ("change", "✎ Change")],
    "artifact": [("ok", "✓ OK, decorative"), ("needs_alt", "✎ Needs alt text")],
    # A decorative element that contains text (e.g. a pull quote repeating
    # the body): the question is whether it should be read, not its alt.
    "artifact_text": [("ok", "✓ OK, skip it"), ("needs_alt", "✎ Should be read aloud")],
}
PLACEHOLDER = {
    "figure": "New alt text, or a note (optional)",
    "actual_text": "Corrected wording, or a note (optional)",
    "artifact": "If it needs alt text, type it here",
    "artifact_text": "Why it should be read (optional)",
}


def card(key, info, imgs, body_html, flags, buttons=None):
    buttons = buttons or info["kind"]
    fl = "".join(f'<span class="flag{" bad" if bad else ""}">{html.escape(f)}</span>' for f, bad in flags)
    im = "".join(f'<img src="{s}" alt="">' for s in imgs) or '<div class="meta">(no visible content)</div>'
    return (f'<div class="card" data-key="{html.escape(key)}" data-info="{html.escape(json.dumps(info))}">'
            f'<div class="imgs">{im}</div>{fl and "<div>" + fl + "</div>"}{body_html}'
            '<div class="actions">'
            + "".join(f'<button data-v="{v}">{t}</button>' for v, t in BUTTONS[buttons])
            + f'</div><textarea placeholder="{PLACEHOLDER[buttons]}"></textarea></div>')


def main():
    args = sys.argv[1:]
    opts = {"--original": None, "--plan": None, "--dpi": "110"}
    for f in list(opts):
        if f in args:
            i = args.index(f)
            opts[f] = args[i + 1]
            del args[i:i + 2]
    src, out = Path(args[0]), Path(args[1])
    dpi = int(opts["--dpi"])
    pdf = pikepdf.open(src)
    title = str(pdf.docinfo.get("/Title", src.stem))
    boxes, texts = mcid_geometry(src, pdf)
    items = walk_items(pdf, boxes, texts)
    alt_counts = Counter(i["alt"] for i in items if i["kind"] == "figure" and i["alt"])

    with tempfile.TemporaryDirectory() as tmp:
        rend = PageRenderer(src, pdf, dpi, tmp)
        figs, acts = [], []
        for n, it in enumerate(items):
            imgs = [c for pi, b in sorted(it["boxes"].items()) if (c := rend.crop(pi, b))]
            pages = ", ".join(str(pi + 1) for pi in sorted(it["boxes"])) or "?"
            info = {"kind": it["kind"], "page": pages, "id": it["id"], "tag": it["tag"]}
            if it["kind"] == "figure":
                flags = []
                if not it["alt"]:
                    flags.append(("no alt text", True))
                elif alt_counts[it["alt"]] > 1:
                    flags.append((f"same alt on {alt_counts[it['alt']]} figures — fine if it's the same image", False))
                if len(it["alt"]) > 300:
                    flags.append((f"{len(it['alt'])} characters", False))
                if re.search(r"AI generated content|^(an? )?(image|picture|photo) of\b", it["alt"], re.I):
                    flags.append(("looks auto-generated", True))
                info["alt"] = it["alt"]
                body = (f'<div class="meta">Page {pages} · {html.escape(it["id"])}</div>'
                        f'<div class="label">Alt text</div><div class="text">{html.escape(it["alt"]) or "<em>(none)</em>"}</div>')
                figs.append(card(f"fig:{it['id'] or n}", info, imgs, body, flags))
            else:
                info["actual_text"] = it["actual"]
                body = (f'<div class="meta">Page {pages} · {html.escape(it["tag"])} · {html.escape(it["id"])}</div>'
                        f'<div class="label">Screen readers say</div><div class="text">{html.escape(it["actual"])}</div>'
                        f'<div class="label">Printed text</div><div class="text">{html.escape(it["content"][:400])}</div>')
                acts.append(card(f"act:{it['id'] or n}", info, imgs, body, []))

        arts = []
        if opts["--original"] and opts["--plan"]:
            a_items, orend = artifact_items(opts["--original"], opts["--plan"], dpi, tmp)
            for it in a_items:
                imgs = [c for pi, b in sorted(it["boxes"].items()) if (c := orend.crop(pi, b))]
                pages = ", ".join(str(pi + 1) for pi in sorted(it["boxes"])) or "?"
                info = {"kind": "artifact", "page": pages, "plan_path": it["path"], "tag": it["tag"]}
                text = f'<div class="label">Text it contained</div><div class="text">{html.escape(it["content"][:300])}</div>' \
                    if it["content"] else ""
                body = (f'<div class="meta">Page {pages} · plan path {html.escape(it["path"])} · was {html.escape(it["tag"])}</div>'
                        '<div class="label">Marked decorative (screen readers skip it)</div>' + text)
                kind = "artifact" if it["tag"] in ("Figure", "?") else "artifact_text"
                arts.append(card(f"art:{it['path']}", info, imgs, body, [], kind))

    sections = [
        ("Figures and their alt text", "Does the alt text say what a sighted reader gets from the image? "
         "For charts: are the numbers right? For people: are the names right? Logos: is it the right organization? "
         "If the image adds nothing a reader would miss (it repeats nearby text, or is pure decoration), click Decorative: "
         "it will be marked as an artifact, the PDF equivalent of alt=\"\" in HTML.", figs),
        ("Rewritten text (ActualText)", "These elements are read aloud with the text on the left instead of the printed "
         "text, usually to join a heading split across lines or to make a big number read as a phrase. Check that nothing was lost.", acts),
        ("Marked decorative", "These were judged decorative and are hidden from screen readers (PDF artifacts, the "
         "equivalent of alt=\"\" in HTML). If one carries information a reader would miss, click Needs alt text and type it.", arts),
    ]
    body = "".join(f'<h2 id="s{i}">{t} ({len(c)})</h2><p class="help">{h}</p><div class="grid">{"".join(c)}</div>'
                   for i, (t, h, c) in enumerate(sections) if c)
    out.write_text(
        f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{html.escape(title)}</title>'
        f'<style>{CSS}</style></head><body><header><h1>Review: {html.escape(title)}</h1>'
        '<span id="cnt"></span><label><input type="checkbox" id="hide"> hide OK items</label>'
        '<button id="exp">Export notes</button><button id="clr">Clear</button></header>'
        f'<main>{body}</main><script>{JS}</script></body></html>', encoding="utf-8")
    print(f"wrote {out}: {len(figs)} figures, {len(acts)} ActualText, {len(arts)} decorative")


if __name__ == "__main__":
    main()
