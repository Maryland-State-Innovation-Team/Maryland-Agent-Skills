#!/usr/bin/env python3
"""Generate PDF bookmarks (the outline panel) from the structure tree's headings.

Acrobat's accessibility checker fails "Bookmarks" on any document longer than
20 pages that has none, and WCAG 2.4.5 (Multiple Ways) is easier to meet with
them on shorter documents too. Bookmarks are built from H1..H<levels> in
structure (reading) order and nested by level: an H2 goes under the preceding
H1, and so on. Each one jumps to the heading's position on its page.

A heading's bookmark title is its /ActualText if it has one (which is how
fix_tagged_pdf.py plans merge multi-part titles), otherwise its text.

Usage:
    python3 add_bookmarks.py <in.pdf> <out.pdf> [--levels 2] [--replace]

fix_tagged_pdf.py calls add_bookmarks() itself (plan key "bookmarks"), so use
this script directly only on auto-tagged (Path A) output or a finished file.
Existing bookmarks are kept unless --replace is given.

Needs: pikepdf, pdfminer.six.
"""
import re
import sys
from pathlib import Path

import pikepdf

sys.path.insert(0, str(Path(__file__).resolve().parent))
from render_reading_order import kids, is_se, mcid_geometry  # noqa: E402


def heading_entries(pdf, boxes, texts, max_level):
    """[(level, title, page_index, top_y)] in structure order."""
    pages = {p.objgen: i for i, p in enumerate(pdf.pages)}
    st = pdf.Root.StructTreeRoot
    rolemap = {str(k): str(v) for k, v in st.get("/RoleMap", {}).items()}

    def std(s):
        seen = set()
        while s in rolemap and s not in seen:
            seen.add(s)
            s = rolemap[s]
        return s

    def mcids(n, pg, out):
        pg = n.get("/Pg", pg)
        for c in kids(n):
            if is_se(c):
                mcids(c, pg, out)
            elif isinstance(c, pikepdf.Dictionary):
                if c.get("/Type") == "/MCR" and "/MCID" in c:
                    p = c.get("/Pg", pg)
                    if p is not None and p.objgen in pages:
                        out.append((pages[p.objgen], int(c.MCID)))
            elif isinstance(c, int) and pg is not None and pg.objgen in pages:
                out.append((pages[pg.objgen], c))
        return out

    entries = []

    def walk(n, pg):
        pg = n.get("/Pg", pg)
        s = std(str(n.S))
        m = re.fullmatch(r"/H([1-6])", s)
        if m:
            lvl = int(m.group(1))
            if lvl <= max_level:
                mc = mcids(n, pg, [])
                if "/ActualText" in n:
                    title = str(n.ActualText)
                else:
                    title = "".join(texts[pi].get(k, "") for pi, k in mc)
                title = re.sub(r"\s+", " ", title).strip()
                if "\ufffd" in title:
                    # A glyph pdfminer couldn't map (seen with some ellipses);
                    # drop it rather than show "�" in the bookmark panel.
                    print(f"WARNING: unmappable character dropped from bookmark {title!r}; "
                          "give the heading actual_text to control the title", file=sys.stderr)
                    title = title.replace("\ufffd", "").strip()
                located = [(pi, boxes[pi][k]) for pi, k in mc if k in boxes[pi]]
                if title and located:
                    pi = located[0][0]
                    top = max(b[3] for p, b in located if p == pi)
                    entries.append((lvl, title[:150], pi, top))
            return
        for c in kids(n):
            if is_se(c):
                walk(c, pg)

    for t in kids(st):
        if is_se(t):
            walk(t, None)
    return entries


def add_bookmarks(pdf, src_path, max_level=2, replace=False):
    """Add an outline built from headings. `src_path` is a file with the same
    page content as `pdf` (used to locate headings on the page). Returns the
    number of bookmarks written (0 if an outline already existed)."""
    with pdf.open_outline() as outline:
        if len(outline.root) and not replace:
            return 0
        outline.root.clear()
        boxes, texts = mcid_geometry(src_path, pdf)
        stack = []  # [(level, OutlineItem)]
        n = 0
        for lvl, title, pi, top in heading_entries(pdf, boxes, texts, max_level):
            item = pikepdf.OutlineItem(title, pi, "XYZ", left=0, top=round(top + 12), zoom=0)
            while stack and stack[-1][0] >= lvl:
                stack.pop()
            (stack[-1][1].children if stack else outline.root).append(item)
            stack.append((lvl, item))
            n += 1
    return n


def main():
    args = sys.argv[1:]
    levels, replace = 2, "--replace" in args
    args = [a for a in args if a != "--replace"]
    if "--levels" in args:
        i = args.index("--levels")
        levels = int(args[i + 1])
        del args[i:i + 2]
    src, dst = args[:2]
    pdf = pikepdf.open(src)
    n = add_bookmarks(pdf, src, levels, replace)
    from normalize_struct_order import save
    save(pdf, dst)
    print(f"wrote {dst}: {n} bookmarks" if n else
          f"wrote {dst}: existing bookmarks kept (use --replace to rebuild)")


if __name__ == "__main__":
    main()
