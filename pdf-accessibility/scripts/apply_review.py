#!/usr/bin/env python3
"""Apply a review_alt_text.py "Export notes" JSON to a fix_tagged_pdf.py plan.

Usage:
    python3 apply_review.py <plan.json> <review.json> <original.pdf> [--dry-run]

What each reviewer status does to the plan:
  figure       change      alt[path] = the reviewer's note (the new alt text)
  figure       decorative  path added to "artifact"; removed from "alt" and
                           from every "set_children" list
  actual_text  change      actual_text[path] = the note
  artifact     needs_alt   path removed from "artifact"; alt[path] = note.
                           The element also needs a place in "set_children"
                           if its parent has one; this script reports that
                           rather than guessing where it goes.
Items marked "ok", or "change" with an empty note, are skipped.

Matching: the export identifies figures by their current alt text, which is
how they appear in the plan's "alt" dict. When two plan entries share the
same text (the same portrait on two pages), the page number breaks the tie;
the original PDF is needed to find each path's page. Anything that can't be
matched is listed, and the plan is left untouched for that item.

The plan is rewritten in place (2-space JSON); --dry-run prints the changes
without writing. Rebuild with fix_tagged_pdf.py afterwards, then verify.

Needs: pikepdf.
"""
import json
import sys
from pathlib import Path

import pikepdf

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fix_tagged_pdf import is_se, kids_list, resolve  # noqa: E402


def first_page(pdf, n):
    pages = {p.objgen: i + 1 for i, p in enumerate(pdf.pages)}
    if "/Pg" in n and n.Pg.objgen in pages:
        return pages[n.Pg.objgen]
    for c in kids_list(n):
        if is_se(c):
            p = first_page(pdf, c)
            if p:
                return p
        elif isinstance(c, pikepdf.Dictionary) and "/Pg" in c and c.Pg.objgen in pages:
            return pages[c.Pg.objgen]
    return None


def main():
    args = [a for a in sys.argv[1:] if a != "--dry-run"]
    dry = "--dry-run" in sys.argv
    plan_path, review_path, orig = args[:3]
    plan = json.load(open(plan_path))
    review = json.load(open(review_path))
    pdf = pikepdf.open(orig)
    st = pdf.Root.StructTreeRoot
    top = st.K if is_se(st.K) else st.K[0]

    def page_of(path):
        try:
            return first_page(pdf, resolve(top, path))
        except (IndexError, KeyError, TypeError):
            return None  # an attached/adopted element: not in the original tree

    alt = plan.setdefault("alt", {})
    art = plan.setdefault("artifact", [])
    act = plan.setdefault("actual_text", {})
    log, problems = [], []

    def find(mapping, text, page, what):
        cands = [p for p, v in mapping.items() if v == text]
        if len(cands) > 1:
            on_page = [p for p in cands if str(page_of(p)) == str(page).split(",")[0].strip()]
            cands = on_page if len(on_page) == 1 else cands
        if len(cands) != 1:
            problems.append(f"{what} on page {page}: {len(cands)} plan entries match "
                            f"{text[:60]!r}; apply by hand")
            return None
        return cands[0]

    for it in review["items"]:
        status, note = it.get("status", ""), it.get("note", "").strip()
        kind = it["kind"]
        if status in ("", "ok") or (status in ("change", "needs_alt") and not note):
            continue
        if kind == "figure":
            path = find(alt, it.get("alt", ""), it["page"], "figure")
            if path is None:
                continue
            if status == "decorative":
                del alt[path]
                if path not in art:
                    art.append(path)
                for parent, kids in plan.get("set_children", {}).items():
                    if path in kids:
                        kids.remove(path)
                log.append(f"decorative  {path} (p{it['page']}) {it.get('alt', '')[:60]!r}")
            elif status == "change":
                alt[path] = note
                log.append(f"alt         {path} (p{it['page']}) -> {note[:70]!r}")
        elif kind == "actual_text" and status == "change":
            path = find(act, it.get("actual_text", ""), it["page"], "actual_text")
            if path is not None:
                act[path] = note
                log.append(f"actual_text {path} (p{it['page']}) -> {note[:70]!r}")
        elif kind == "artifact" and status == "needs_alt":
            path = it.get("plan_path")
            if path in art:
                art.remove(path)
            alt[path] = note
            log.append(f"un-artifact {path} (p{it['page']}) alt -> {note[:60]!r}")
            parent = path.rsplit(".", 1)[0]
            if parent in plan.get("set_children", {}):
                problems.append(f"{path}: its parent {parent} has a set_children list; "
                                "add the path where it should be read")
        else:
            problems.append(f"unhandled item: {kind} {status} on page {it['page']}")

    print("\n".join(log) or "no changes")
    if problems:
        print("\nNEEDS ATTENTION:\n  " + "\n  ".join(problems))
    if not dry and log:
        json.dump(plan, open(plan_path, "w"), indent=2, ensure_ascii=False)
        open(plan_path, "a").write("\n")
        print(f"\nupdated {plan_path}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
