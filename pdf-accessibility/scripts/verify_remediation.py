#!/usr/bin/env python3
"""Check what veraPDF can't: did remediation change how the PDF looks, or
leave tagged content stranded outside the structure tree?

Usage: python3 verify_remediation.py <original.pdf> <remediated.pdf> [--dpi 50]

Checks
------
1. Visual identity. Every page of both files is rendered (pdftocairo) and
   pixel-diffed. Structure edits, artifact marking, and metadata fixes
   should never change a pixel; any diff means a content-stream edit went
   wrong (e.g. a paint operator was dropped).
2. Orphaned MCIDs. Every marked-content ID on every page must map, via
   the ParentTree, to a structure element that is still reachable from
   StructTreeRoot. Content that fails this is invisible to screen readers
   even though veraPDF may still pass (it only sees what's in the tree).
3. Upload-scanner emulation, modeled on Drupal's pdfa11y module: tagged,
   has a title that isn't a filename, has /Lang, PDF version >= 1.4, and
   headings read in *object-number order* with raw tag names must exist,
   start at H1, and never skip a level (no heading-like custom names such
   as /H5_Overline). Stricter than pdfa11y on purpose.
4. Acrobat-checker emulation: the Adobe Acrobat Pro accessibility-checker
   rules that auditors cite by name. Tab order (/Tabs /S on every page),
   Bookmarks (required over 20 pages), Alternate text (Figures, Nested,
   Associated with content, Hides annotation, Other elements), Tables
   (TR/TH/TD nesting, header cells, regular rows) and Lists (LI in L,
   Lbl/LBody in LI). Acrobat's "Logical Reading Order" is a manual check
   there too: review it with render_reading_order.py.
5. Outline summary. Prints the heading sequence (with skipped levels
   flagged) and every Figure's /Alt so a human can eyeball both.

Exit code 0 if checks 1–4 pass, 1 otherwise.
Needs: pikepdf, Pillow, pdftocairo (poppler-utils).
"""
import subprocess
import sys
import tempfile
from pathlib import Path

import pikepdf
from PIL import Image, ImageChops


def render_all(pdf, outdir, stem, dpi):
    subprocess.run(["pdftocairo", "-png", "-r", str(dpi), str(pdf), str(outdir / stem)],
                   check=True, capture_output=True)
    return sorted(outdir.glob(f"{stem}-*.png"))


def kids(n):
    k = n.get("/K")
    return [] if k is None else (list(k) if isinstance(k, pikepdf.Array) else [k])


def is_se(o):
    return isinstance(o, pikepdf.Dictionary) and "/S" in o


def acrobat_checks(pdf, st):
    """Emulate the Adobe Acrobat Pro accessibility checker rules that
    auditors cite by name ("Tab order", "Bookmarks", "Alternate text", ...).
    Returns failure messages. Logical Reading Order is manual in Acrobat
    too; review it with render_reading_order.py."""
    fails = []
    # Tab order: Acrobat wants /Tabs /S on every page, links or not.
    bad = [i for i, p in enumerate(pdf.pages, 1) if p.obj.get("/Tabs") != "/S"]
    if bad:
        fails.append(f"Tab order: {len(bad)} page(s) lack /Tabs /S (e.g. page {bad[0]})")
    # Bookmarks: required when the document has more than 20 pages.
    n_bm = 0
    if "/Outlines" in pdf.Root:
        with pdf.open_outline() as o:
            n_bm = len(o.root)
    if len(pdf.pages) > 20 and not n_bm:
        fails.append(f"Bookmarks: {len(pdf.pages)} pages and no bookmarks")

    rolemap = {str(k): str(v) for k, v in st.get("/RoleMap", {}).items()}

    def std(n):
        s, seen = str(n.S), set()
        while s in rolemap and s not in seen:
            seen.add(s)
            s = rolemap[s]
        return s

    def has_content(n):
        for c in kids(n):
            if is_se(c):
                if has_content(c):
                    return True
            elif not (isinstance(c, pikepdf.Dictionary) and c.get("/Type") == "/OBJR"):
                return True  # MCID int or MCR
        return False

    def has_annot(n):
        for c in kids(n):
            if isinstance(c, pikepdf.Dictionary) and c.get("/Type") == "/OBJR":
                return True
            if is_se(c) and has_annot(c):
                return True
        return False

    counts = {}

    def note(rule, path):
        counts.setdefault(rule, []).append(path)

    def walk(n, path, parent_std, alt_above):
        s = std(n)
        alt = str(n.get("/Alt", "")).strip()
        if s == "/Figure" and not alt and "/ActualText" not in n:
            note("Figures alternate text: Figure without /Alt", path)
        if s in ("/Formula",) and not alt:
            note("Other elements alternate text: Formula without /Alt", path)
        if alt:
            if alt_above:
                note("Nested alternate text: /Alt inside an element that already has /Alt", path)
            if not has_content(n):
                note("Associated with content: /Alt on an element with no content", path)
            if has_annot(n):
                note("Hides annotation: /Alt on an element containing a link/annotation "
                     "(screen readers would skip the link)", path)
        if s == "/LI" and parent_std != "/L":
            note("Lists: LI not inside L", path)
        if s in ("/Lbl", "/LBody") and parent_std != "/LI":
            note("Lists: Lbl/LBody not inside LI", path)
        if s == "/TR" and parent_std not in ("/Table", "/THead", "/TBody", "/TFoot"):
            note("Tables: TR not inside Table/THead/TBody/TFoot", path)
        if s in ("/TH", "/TD") and parent_std != "/TR":
            note("Tables: TH/TD not inside TR", path)
        if s == "/Table":
            rows = []

            def collect(t):
                for c in kids(t):
                    if is_se(c):
                        if std(c) == "/TR":
                            rows.append(c)
                        elif std(c) in ("/THead", "/TBody", "/TFoot"):
                            collect(c)
            collect(n)
            widths = set()
            any_th = False
            for r in rows:
                w = 0
                for c in kids(r):
                    if is_se(c) and std(c) in ("/TH", "/TD"):
                        any_th |= std(c) == "/TH"
                        a = c.get("/A")
                        w += int(a.get("/ColSpan", 1)) if isinstance(a, pikepdf.Dictionary) else 1
                widths.add(w)
            if not any_th:
                note("Tables: table has no header cells (TH)", path)
            if len(widths) > 1:
                note(f"Tables: rows have different cell counts {sorted(widths)} (regularity)", path)
        i = 0
        for c in kids(n):
            if is_se(c):
                walk(c, f"{path}.{i}", s, alt_above or bool(alt))
                i += 1

    tops = [c for c in kids(st) if is_se(c)]
    for i, t in enumerate(tops):
        walk(t, str(i), None, False)
    for rule, paths in counts.items():
        more = f" (+{len(paths) - 3} more)" if len(paths) > 3 else ""
        fails.append(f"{rule}: {', '.join(paths[:3])}{more}")
    return fails


def main():
    args = sys.argv[1:]
    dpi = 50
    if "--dpi" in args:
        i = args.index("--dpi")
        dpi = int(args[i + 1])
        del args[i:i + 2]
    orig, fixed = map(Path, args[:2])
    ok = True

    # 1. Visual identity
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        a = render_all(orig, td, "a", dpi)
        b = render_all(fixed, td, "b", dpi)
        if len(a) != len(b):
            print(f"FAIL page count differs: {len(a)} vs {len(b)}")
            ok = False
        diffs = []
        for i, (pa, pb) in enumerate(zip(a, b), 1):
            # Two-tier test. Anti-aliasing noise from re-encoding is tiny and
            # sparse (measured: max 11/255 on 2 pixels). A dropped element is
            # either strong (any pixel > 32) or, for a faint hairline, weak but
            # spread along its length (> 20 pixels above 8). Either fails.
            d = ImageChops.difference(Image.open(pa).convert("RGB"),
                                      Image.open(pb).convert("RGB")).convert("L")
            hist = d.histogram()
            strong = sum(hist[33:])
            weak = sum(hist[9:])
            bbox = d.point(lambda v: 255 if v > 8 else 0).getbbox() \
                if (strong or weak > 20) else None
            if bbox:
                diffs.append((i, bbox))
        if diffs:
            ok = False
            for i, bbox in diffs:
                print(f"FAIL page {i} renders differently (diff bbox {bbox} at {dpi} dpi)")
        else:
            print(f"PASS all {len(a)} pages render identically (no pixel > 32/255; ≤ 20 pixels > 8/255) at {dpi} dpi")

    # 2. Orphaned MCIDs
    pdf = pikepdf.open(fixed)
    st = pdf.Root.get("/StructTreeRoot")
    if st is None:
        print("FAIL no StructTreeRoot")
        return 1
    reach = set()

    def walk(n):
        reach.add(n.objgen)
        for c in kids(n):
            if is_se(c):
                walk(c)
    for top in kids(st):
        if is_se(top):
            walk(top)
    nt = pikepdf.NumberTree(st.ParentTree)
    total = orphans = 0
    for pno, page in enumerate(pdf.pages, 1):
        sp = page.obj.get("/StructParents")
        arr = nt.get(int(sp)) if sp is not None else None
        props = page.Resources.get("/Properties", {})
        for operands, op in pikepdf.parse_content_stream(page):
            if str(op) != "BDC" or len(operands) != 2:
                continue
            d = operands[1]
            if isinstance(d, pikepdf.Name):
                d = props.get(str(d))
            if not isinstance(d, pikepdf.Dictionary) or d.get("/MCID") is None:
                continue
            total += 1
            m = int(d.MCID)
            e = arr[m] if arr is not None and m < len(arr) else None
            if not isinstance(e, pikepdf.Dictionary) or e.objgen not in reach:
                orphans += 1
                if orphans <= 20:
                    print(f"FAIL orphaned MCID {m} on page {pno} (tag {operands[0]})")
    if orphans:
        ok = False
        print(f"FAIL {orphans}/{total} MCIDs are not reachable from the structure tree")
    else:
        print(f"PASS all {total} page MCIDs reachable from the structure tree")

    # 3. Upload-scanner emulation, modeled on Drupal's pdfa11y module
    #    (https://www.drupal.org/project/pdfa11y, smalot/pdfparser-based).
    #    It collects heading levels from every object with an /S name in
    #    *object order* (not tree order), and its parser can misread custom
    #    names such as /H5_Overline as H5. We are deliberately stricter: raw
    #    names, no RoleMap. Fix heading failures with normalize_struct_order.py.
    import re
    naive = []
    mark = pdf.Root.get("/MarkInfo")
    if not (isinstance(mark, pikepdf.Dictionary) and bool(mark.get("/Marked", False))):
        naive.append("not tagged (/MarkInfo /Marked true missing)")
    title = str(pdf.docinfo.get("/Title", "")).strip()
    if not title:
        try:
            with pdf.open_metadata() as meta:
                title = str(meta.get("dc:title", "")).strip()
        except Exception:
            pass
    if not title:
        naive.append("no document title")
    elif re.search(r"\.(pdf|docx?|xlsx?|pptx?|indd|txt|rtf|odt|ods|odp)$", title, re.I):
        naive.append(f'title "{title}" looks like a filename')
    if not str(pdf.Root.get("/Lang", "")).strip():
        naive.append("no document language (/Lang)")
    version = float(pdf.pdf_version)
    heads = sorted((o.objgen[0], str(o.S)) for o in pdf.objects
                   if is_se(o) and "/P" in o and re.match(r"/[Hh]\d", str(o.S)))
    levels = [int(re.match(r"/[Hh](\d)", s).group(1)) for _, s in heads]
    if version < 1.4:
        naive.append(f"PDF version {pdf.pdf_version} < 1.4")
    if not levels:
        naive.append("no headings (H1-H6) in the structure tree")
    elif levels[0] != 1:
        naive.append(f"first heading in object order is H{levels[0]}, not H1")
    last = 0
    for (num, s), lvl in zip(heads, levels):
        if lvl > last + 1 and last:
            naive.append(f"object-order skip H{last} -> H{lvl} (obj {num}, tag {s})")
        last = lvl
    odd = sorted({s for _, s in heads if not re.fullmatch(r"/H[1-6]", s)})
    if odd:
        naive.append(f"heading-like custom tag names: {', '.join(odd)}")
    if naive:
        ok = False
        for m in naive:
            print(f"FAIL upload scanner (pdfa11y-style): {m}")
    else:
        print(f"PASS upload-scanner emulation (tagged, titled, lang set, PDF {pdf.pdf_version}, "
              f"{len(levels)} headings in object order starting at H1, no skips)")

    # 4. Acrobat-checker emulation (the rules auditors report by name)
    acro = acrobat_checks(pdf, st)
    if acro:
        ok = False
        for m in acro[:40]:
            print(f"FAIL Acrobat-style: {m}")
        if len(acro) > 40:
            print(f"FAIL Acrobat-style: ... and {len(acro) - 40} more")
    else:
        print("PASS Acrobat-checker emulation (tab order, bookmarks, alternate text, "
              "tables, lists)")
    print("NOTE Acrobat always reports 'Logical Reading Order' as a manual check: "
          "review it with render_reading_order.py")

    # 5. Outline summary (informational)
    rolemap = {str(k): str(v) for k, v in st.get("/RoleMap", {}).items()}
    print("\nHeading sequence / figures (review by eye):")
    last = 0

    def outline(n):
        nonlocal last
        s = str(n.S)
        std = rolemap.get(s, s)
        if std in ("/H1", "/H2", "/H3", "/H4", "/H5", "/H6"):
            lvl = int(std[2])
            flag = "  <-- skips a level" if lvl > last + 1 else ""
            at = f' "{n.ActualText}"' if "/ActualText" in n else ""
            print(f"  {'  ' * (lvl - 1)}{std[1:]}{at}{flag}")
            last = lvl
        elif std == "/Figure":
            alt = str(n.get("/Alt", "")).strip()
            print(f"  [Figure] {alt if alt else '(NO ALT)'}")
        for c in kids(n):
            if is_se(c):
                outline(c)
    for top in kids(st):
        if is_se(top):
            outline(top)
    print("\n(For heading text, run outline_struct.py.)")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
