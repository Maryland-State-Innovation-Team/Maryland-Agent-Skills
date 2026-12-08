#!/usr/bin/env python3
"""Draw a tagged PDF's reading order on its pages, like Acrobat's Reading
Order / Order panel, so a human (or a vision model) can check it by eye.

Each page is rendered and every block-level structure element (headings,
paragraphs, list items, figures, table cells, ...) gets a numbered box in
**structure-tree order** — the order a screen reader reads, and (with page
/Tabs /S) the order Tab moves through links. Thin lines join consecutive
boxes, so a zig-zag that jumps between columns or back up the page stands
out. Link annotations are outlined separately and labelled T1, T2, ... in
tab order.

    red = heading   blue = paragraph / other text   green = figure
    purple = list item   orange = table cell   magenta = link (tab stop)

Usage:
    python3 render_reading_order.py <in.pdf> <outdir> [--dpi 60] [--pages 1-3,7]

Writes <outdir>/<stem>-pNN.png per page and <outdir>/<stem>-order.txt, a
per-page listing of "number, tag, structure path, first words of text".
Structure paths use the same dotted addressing as outline_struct.py and
fix_tagged_pdf.py plans.

Needs: pikepdf, pdfminer.six, Pillow, pdftocairo (poppler-utils).
"""
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import pikepdf
from PIL import Image, ImageDraw, ImageFont
from pdfminer.converter import PDFLayoutAnalyzer
from pdfminer.pdfinterp import PDFPageInterpreter, PDFResourceManager
from pdfminer.pdfpage import PDFPage
from pdfminer.psparser import PSLiteral

BLOCK = {"/P", "/H", "/H1", "/H2", "/H3", "/H4", "/H5", "/H6", "/Figure",
         "/Formula", "/Caption", "/LI", "/TOCI", "/TH", "/TD", "/Note",
         "/Code", "/Title"}
# Inline-level tags: an element whose structure descendants are all inline
# (e.g. a BlockQuote or custom style holding only Spans) is drawn as one block.
INLINE = {"/Span", "/Link", "/Quote", "/Reference", "/BibEntry", "/Annot",
          "/Ruby", "/RB", "/RT", "/RP", "/Warichu", "/WT", "/WP", "/Lbl", "/Form"}
COLORS = {"H": (220, 30, 30), "Figure": (0, 150, 60), "LI": (130, 50, 200),
          "TD": (230, 120, 0), "TH": (230, 120, 0), "Link": (220, 0, 200)}


def color(tag):
    t = tag.lstrip("/")
    if re.fullmatch(r"H\d?|Title", t):
        return COLORS["H"]
    return COLORS.get(t, (30, 90, 220))


class MarkedContentDevice(PDFLayoutAnalyzer):
    """Records, per MCID, the union bbox and text of everything painted."""

    def __init__(self, rsrcmgr):
        super().__init__(rsrcmgr, pageno=1, laparams=None)
        self.props = {}
        self.reset()

    def reset(self):
        self.stack, self.boxes, self.text = [], {}, {}

    def begin_tag(self, tag, props=None):
        mcid = None
        if isinstance(props, dict):
            mcid = props.get("MCID")
        elif isinstance(props, PSLiteral):
            mcid = self.props.get(props.name)
        self.stack.append(mcid)

    def end_tag(self):
        if self.stack:
            self.stack.pop()

    def _mcid(self):
        for m in reversed(self.stack):
            if m is not None:
                return m
        return None

    def _record(self, n_before, text=""):
        m = self._mcid()
        if m is None:
            return
        for o in self.cur_item._objs[n_before:]:
            x0, y0, x1, y1 = o.bbox
            b = self.boxes.get(m)
            self.boxes[m] = (x0, y0, x1, y1) if b is None else (
                min(b[0], x0), min(b[1], y0), max(b[2], x1), max(b[3], y1))
        if text:
            self.text[m] = self.text.get(m, "") + text

    def render_char(self, matrix, font, fontsize, scaling, rise, cid, ncs, graphicstate):
        n = len(self.cur_item._objs)
        adv = super().render_char(matrix, font, fontsize, scaling, rise, cid, ncs, graphicstate)
        try:
            t = font.to_unichr(cid)
        except Exception:
            t = ""
        self._record(n, t)
        return adv

    def render_image(self, name, stream):
        n = len(self.cur_item._objs)
        super().render_image(name, stream)
        self._record(n)

    def paint_path(self, gstate, stroke, fill, evenodd, path):
        n = len(self.cur_item._objs)
        super().paint_path(gstate, stroke, fill, evenodd, path)
        self._record(n)


def mcid_geometry(path, pdf):
    """[{mcid: bbox}], [{mcid: text}] per page, in PDF user space."""
    rsrc = PDFResourceManager()
    dev = MarkedContentDevice(rsrc)
    interp = PDFPageInterpreter(rsrc, dev)
    boxes, texts = [], []
    with open(path, "rb") as fh:
        for i, page in enumerate(PDFPage.get_pages(fh)):
            props = pdf.pages[i].obj.get("/Resources", {}).get("/Properties", {})
            dev.props = {str(k)[1:]: int(v.MCID) for k, v in props.items()
                         if isinstance(v, pikepdf.Dictionary) and "/MCID" in v}
            dev.reset()
            interp.process_page(page)
            boxes.append(dev.boxes)
            texts.append(dev.text)
    return boxes, texts


def kids(n):
    k = n.get("/K")
    return [] if k is None else (list(k) if isinstance(k, pikepdf.Array) else [k])


def is_se(o):
    return isinstance(o, pikepdf.Dictionary) and "/S" in o


def blocks_in_order(pdf):
    """[(tag, path, [(page_idx, mcid)], [annot objgen])] in structure order,
    plus [(path, annot dict)] for Link annotations in tab order."""
    pages = {p.objgen: i for i, p in enumerate(pdf.pages)}
    st = pdf.Root.StructTreeRoot
    rolemap = {str(k): str(v) for k, v in st.get("/RoleMap", {}).items()}

    def std(s):
        seen = set()
        while s in rolemap and s not in seen:
            seen.add(s)
            s = rolemap[s]
        return s

    out, links = [], []

    def content(n, pg, acc):
        pg = n.get("/Pg", pg) if is_se(n) else pg
        for c in kids(n):
            if is_se(c):
                if std(str(c.S)) == "/Link":
                    for a in kids(c):
                        if isinstance(a, pikepdf.Dictionary) and a.get("/Type") == "/OBJR":
                            links.append((acc["path"], a.Obj))
                content(c, pg, acc)
            elif isinstance(c, pikepdf.Dictionary):
                if c.get("/Type") == "/MCR" and "/MCID" in c:
                    p = c.get("/Pg", pg)
                    if p is not None and p.objgen in pages:
                        acc["mc"].append((pages[p.objgen], int(c.MCID)))
            elif isinstance(c, int) and pg is not None and pg.objgen in pages:
                acc["mc"].append((pages[pg.objgen], c))

    def inline_only(n):
        return all(std(str(c.S)) in INLINE and inline_only(c) for c in kids(n) if is_se(c))

    def walk(n, path, pg):
        s = std(str(n.S))
        pg = n.get("/Pg", pg)
        if s in BLOCK or (s not in ("/Document", "/Part", "/Art", "/Sect", "/Div")
                          and s not in INLINE and inline_only(n)):
            acc = {"path": path, "mc": []}
            content(n, pg, acc)
            out.append((s, path, acc["mc"]))
            return
        # Container: its own direct marked content (if any) is a block too.
        direct = {"path": path, "mc": []}
        i = 0
        for c in kids(n):
            if is_se(c):
                if std(str(c.S)) == "/Link":
                    acc = {"path": f"{path}.{i}", "mc": []}
                    content(pikepdf.Dictionary(K=pikepdf.Array([c])), pg, acc)
                    out.append(("/Link", f"{path}.{i}", acc["mc"]))
                else:
                    walk(c, f"{path}.{i}", pg)
                i += 1
            else:
                content(pikepdf.Dictionary(K=pikepdf.Array([c])), pg, direct)
        if direct["mc"]:
            out.append((s, path + " (direct)", direct["mc"]))

    tops = [c for c in kids(st) if is_se(c)]
    for i, t in enumerate(tops):
        walk(t, str(i), None)
    return out, links


def parse_pages(spec, n):
    if not spec:
        return set(range(n))
    sel = set()
    for part in spec.split(","):
        a, _, b = part.partition("-")
        sel.update(range(int(a) - 1, int(b or a)))
    return sel


def main():
    args = sys.argv[1:]
    dpi, spec = 60, None
    for flag in ("--dpi", "--pages"):
        if flag in args:
            i = args.index(flag)
            if flag == "--dpi":
                dpi = int(args[i + 1])
            else:
                spec = args[i + 1]
            del args[i:i + 2]
    src, outdir = Path(args[0]), Path(args[1])
    outdir.mkdir(parents=True, exist_ok=True)
    pdf = pikepdf.open(src)
    sel = parse_pages(spec, len(pdf.pages))
    boxes, texts = mcid_geometry(src, pdf)
    blocks, links = blocks_in_order(pdf)

    per_page = {i: [] for i in range(len(pdf.pages))}
    for tag, path, mcs in blocks:
        by_page = {}
        for pi, m in mcs:
            by_page.setdefault(pi, []).append(m)
        for pi, ms in by_page.items():
            bb = [boxes[pi][m] for m in ms if m in boxes[pi]]
            if not bb:
                continue
            u = (min(b[0] for b in bb), min(b[1] for b in bb),
                 max(b[2] for b in bb), max(b[3] for b in bb))
            t = "".join(texts[pi].get(m, "") for m in ms)
            per_page[pi].append((tag, path, u, re.sub(r"\s+", " ", t).strip()))

    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", max(10, dpi // 5))
    except OSError:
        font = ImageFont.load_default()

    lines = []
    with tempfile.TemporaryDirectory() as td:
        for pi in sorted(sel):
            page = pdf.pages[pi]
            cb = [float(v) for v in page.obj.get("/CropBox", page.mediabox)]
            base = Path(td) / f"p{pi}"
            subprocess.run(["pdftocairo", "-png", "-singlefile", "-r", str(dpi),
                            "-f", str(pi + 1), "-l", str(pi + 1), str(src), str(base)],
                           check=True, capture_output=True)
            im = Image.open(f"{base}.png").convert("RGB")
            ov = Image.new("RGBA", im.size, (0, 0, 0, 0))
            d = ImageDraw.Draw(ov)
            k = dpi / 72

            def px(b):
                return (int((b[0] - cb[0]) * k), int((cb[3] - b[3]) * k),
                        int((b[2] - cb[0]) * k), int((cb[3] - b[1]) * k))
            lines.append(f"\n=== page {pi + 1} ===")
            prev = None
            for n, (tag, path, b, t) in enumerate(per_page[pi], 1):
                r = px(b)
                c = color(tag)
                # Figures are outlined only, so text drawn over a full-bleed
                # photo stays visible.
                fill = None if tag == "/Figure" else c + (28,)
                d.rectangle(r, outline=c + (255,), width=2, fill=fill)
                ctr = ((r[0] + r[2]) // 2, (r[1] + r[3]) // 2)
                if prev:
                    d.line([prev, ctr], fill=(0, 0, 0, 110), width=1)
                prev = ctr
                lbl = str(n)
                tw = d.textlength(lbl, font=font)
                d.rectangle((r[0], r[1], r[0] + tw + 4, r[1] + font.size + 2), fill=c + (230,))
                d.text((r[0] + 2, r[1]), lbl, fill="white", font=font)
                lines.append(f"{n:3d} {tag:8s} {path:18s} {t[:80]}")
            tab = 0
            # Annotations often lack /P, so use the page's /Annots membership.
            on_page = {a.objgen for a in page.obj.get("/Annots", [])}
            for path, a in links:
                if a.objgen not in on_page or "/Rect" not in a:
                    continue
                tab += 1
                x0, y0, x1, y1 = [float(v) for v in a.Rect]
                r = px((min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)))
                d.rectangle(r, outline=COLORS["Link"] + (255,), width=3)
                d.text((r[2] + 2, r[1]), f"T{tab}", fill=COLORS["Link"] + (255,), font=font)
                lines.append(f"  T{tab} link in {path}")
            out = outdir / f"{src.stem}-p{pi + 1:02d}.png"
            Image.alpha_composite(im.convert("RGBA"), ov).convert("RGB").save(out)
    (outdir / f"{src.stem}-order.txt").write_text("\n".join(lines).lstrip() + "\n")
    print(f"wrote {len(sel)} page images and {src.stem}-order.txt to {outdir}")


if __name__ == "__main__":
    main()
