# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "pdfplumber",
#   "pymupdf",
#   "pypdf",
#   "pypdfium2",
# ]
# ///
"""Compare PDF text extractors on real ICS statements without leaking their contents.

Usage (in your own terminal, NOT through Claude Code's `!` prefix):

    uv run scripts/compare_extractors.py <private-folder>

Reads every *.pdf in <private-folder>. Writes, inside that same folder:

    _raw/<candidate>/<n>.txt   full extracted text, for your eyes only
    _index.txt                 which statement number is which file

and prints a value-free report (also saved as extractor-report.txt next to this script):
counts, PASS/FAIL checks and masked line shapes. No amounts, names, merchants,
card digits, dates or file names appear in the report. Read it before sharing.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

AMOUNT = r"\d{1,3}(?:\.\d{3})*,\d{2}"
ROW = re.compile(rf"(?P<eur>{AMOUNT})\s+(?P<side>Af|Bij)\s*$")
FOREIGN_ROW = re.compile(rf"{AMOUNT}\s+[A-Z]{{3}}\s+(?P<eur>{AMOUNT})\s+Af\s*$")
FX_LINE = re.compile(r"^\s*Wisselkoers\s+[A-Z]{3}\s+\d+,\d+\s*$")
CARD_HEADER = re.compile(r"Uw Card met als laatste vier cijfers\s+\d{4}")
ANY_AMOUNT = re.compile(AMOUNT)

# The summary box is a label row, then one row of four `€ amount Af|Bij` values in order:
# previous balance, payments received, new spending, new balance. It repeats on later pages.
SUMMARY_LABELS = re.compile(r"Totaal ontvangen betalingen.*Totaal nieuwe uitgaven")
SUMMARY_AMOUNT = re.compile(rf"(?:€\s*)?(?P<eur>{AMOUNT})\s+(?P<side>Af|Bij)")
CARRIED_ROW = re.compile(r"(?i)\bvorig saldo\b")
KEYWORDS = [
    "Volgnummer",
    "Totaal nieuwe uitgaven",
    "Totaal ontvangen betalingen",
    "Wisselkoers",
    "Uw Card met als laatste vier cijfers",
]
# Printed boilerplate on the statement; shown verbatim in the label view only.
LABEL_WORDS = {
    "af",
    "bij",
    "bedrag",
    "beschikbaar",
    "bestedingslimiet",
    "betalen",
    "betaling",
    "betalingen",
    "card",
    "datum",
    "eur",
    "euro",
    "incasso",
    "kredietlimiet",
    "limiet",
    "minimaal",
    "minimum",
    "nieuw",
    "nieuwe",
    "nummer",
    "openstaand",
    "overzicht",
    "periode",
    "per",
    "saldo",
    "te",
    "tegoed",
    "tot",
    "totaal",
    "uitgaven",
    "uw",
    "volgnummer",
    "vorig",
    "vorige",
    "wordt",
    "ontvangen",
}
LABEL_LINE = re.compile(r"(?i)tegoed|saldo|totaal|volgnummer|limiet|incasso|betalen")
LIGATURES = "ﬀﬁﬂﬃﬄ"


def euros(text: str) -> Decimal:
    return Decimal(text.replace(".", "").replace(",", "."))


def mask(line: str, labels: bool = False) -> str:
    """Shape only: every letter run becomes `w`, every digit `9`; known keywords stay.

    With `labels`, the statement's printed boilerplate words (LABEL_WORDS) also stay.
    """
    kept = line
    names = KEYWORDS + ["Af", "Bij"]
    for n, kw in enumerate([] if labels else names):
        kept = re.sub(rf"\b{re.escape(kw)}\b", chr(0xE000 + n), kept)
    kept = re.sub(r"\d", "9", kept)
    kept = re.sub(
        r"[^\W\d_]+", lambda m: m[0] if labels and m[0].lower() in LABEL_WORDS else "w", kept
    )
    kept = re.sub("[\ue000-\ue0ff]", lambda m: f"<{names[ord(m[0]) - 0xE000].split()[0]}>", kept)
    return kept[:120]


def label_view(pages: list[str], limit: int = 30) -> list[str]:
    """Masked label lines plus the two lines after each, to show how labels meet amounts."""
    lines = [ln for ln in "\n".join(pages).splitlines() if ln.strip()]
    picked: list[int] = []
    for n, ln in enumerate(lines):
        if LABEL_LINE.search(ln):
            picked.extend(k for k in range(n, min(n + 3, len(lines))) if k not in picked)
    out: list[str] = []
    for k, n in enumerate(picked[:limit]):
        gap = k and n != picked[k - 1] + 1
        out.append(("  ..." if gap else "") or "")
        out.append(f"{n:4}  {mask(lines[n], labels=True).strip()}")
    return [ln for ln in out if ln]


def ex_pdfplumber(p: Path) -> list[str]:
    import pdfplumber

    with pdfplumber.open(p) as pdf:
        return [page.extract_text() or "" for page in pdf.pages]


def ex_pdfplumber_layout(p: Path) -> list[str]:
    import pdfplumber

    with pdfplumber.open(p) as pdf:
        return [page.extract_text(layout=True) or "" for page in pdf.pages]


def ex_pymupdf(p: Path) -> list[str]:
    import pymupdf

    with pymupdf.open(p) as doc:
        return [page.get_text("text", sort=True) for page in doc]


def ex_pypdf(p: Path) -> list[str]:
    from pypdf import PdfReader

    return [page.extract_text() or "" for page in PdfReader(p).pages]


def ex_pypdf_layout(p: Path) -> list[str]:
    from pypdf import PdfReader

    return [page.extract_text(extraction_mode="layout") or "" for page in PdfReader(p).pages]


def ex_pypdfium2(p: Path) -> list[str]:
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(p)
    try:
        return [pdf[i].get_textpage().get_text_range() for i in range(len(pdf))]
    finally:
        pdf.close()


def ex_pdftotext(p: Path) -> list[str]:
    out = subprocess.run(
        ["pdftotext", "-layout", str(p), "-"], capture_output=True, text=True, check=True
    )
    return out.stdout.split("\f")


CANDIDATES: dict[str, Callable[[Path], list[str]]] = {
    "pdfplumber": ex_pdfplumber,
    "pdfplumber-layout": ex_pdfplumber_layout,
    "pymupdf": ex_pymupdf,
    "pypdf": ex_pypdf,
    "pypdf-layout": ex_pypdf_layout,
    "pypdfium2": ex_pypdfium2,
}
if shutil.which("pdftotext"):
    CANDIDATES["pdftotext-layout"] = ex_pdftotext


@dataclass
class Result:
    pages: int = 0
    lines: int = 0
    seconds: float = 0.0
    rows_af: list[Decimal] = field(default_factory=list)
    rows_bij: list[Decimal] = field(default_factory=list)
    foreign_rows: int = 0
    fx_lines: int = 0
    fx_orphans: int = 0
    carried_rows: int = 0
    summary_rows: int = 0
    card_sections: int = 0
    keywords_missing: list[str] = field(default_factory=list)
    ligature_chars: int = 0
    replacement_chars: int = 0
    private_use_chars: int = 0
    checks: dict[str, str] = field(default_factory=dict)
    unmatched_amount_shapes: list[str] = field(default_factory=list)
    error: str = ""


def analyse(pages: list[str]) -> Result:
    r = Result(pages=len(pages))
    text = "\n".join(pages)
    lines = [ln for ln in text.splitlines() if ln.strip()]
    r.lines = len(lines)
    r.ligature_chars = sum(text.count(c) for c in LIGATURES)
    r.replacement_chars = text.count("�")
    r.private_use_chars = sum(1 for c in text if unicodedata.category(c) == "Co")
    r.keywords_missing = [kw for kw in KEYWORDS if kw not in text]
    summary: list[tuple[Decimal, str]] = []
    carried: list[Decimal] = []
    prev_was_foreign = False
    for n, ln in enumerate(lines):
        if SUMMARY_LABELS.search(ln) and not summary and n + 1 < len(lines):
            found = [(euros(m["eur"]), m["side"]) for m in SUMMARY_AMOUNT.finditer(lines[n + 1])]
            if len(found) == 4:
                summary = found
        if len(SUMMARY_AMOUNT.findall(ln)) >= 2:
            r.summary_rows += 1
            prev_was_foreign = False
            continue
        if CARD_HEADER.search(ln):
            r.card_sections += 1
        if FX_LINE.match(ln):
            r.fx_lines += 1
            if not prev_was_foreign:
                r.fx_orphans += 1
            prev_was_foreign = False
            continue
        fm = FOREIGN_ROW.search(ln)
        m = ROW.search(ln)
        if fm:
            r.foreign_rows += 1
            r.rows_af.append(euros(fm["eur"]))
            prev_was_foreign = True
        elif m and CARRIED_ROW.search(ln):
            r.carried_rows += 1
            carried.append(euros(m["eur"]) * (1 if m["side"] == "Bij" else -1))
            prev_was_foreign = False
        elif m:
            (r.rows_af if m["side"] == "Af" else r.rows_bij).append(euros(m["eur"]))
            prev_was_foreign = False
        else:
            prev_was_foreign = False
            if ANY_AMOUNT.search(ln) and len(r.unmatched_amount_shapes) < 15:
                r.unmatched_amount_shapes.append(mask(ln))

    def check(name: str, ok: bool | None) -> None:
        r.checks[name] = "n/a" if ok is None else ("PASS" if ok else "FAIL")

    if summary:
        (vorig, v_side), (ontv, _), (uit, _), (nieuw, n_side) = summary

        def owed(amount: Decimal, side: str) -> Decimal:
            # Af is a balance owed; Bij is a credit balance.
            return amount if side == "Af" else -amount

        check("Af rows = Totaal nieuwe uitgaven", sum(r.rows_af) == uit)
        check("Bij rows = Totaal ontvangen", sum(r.rows_bij) == ontv)
        if carried:
            check("Bij rows + carried = Totaal ontvangen", sum(r.rows_bij) + sum(carried) == ontv)
        check("Vorig ± totals = Nieuw", owed(vorig, v_side) + uit - ontv == owed(nieuw, n_side))
    else:
        for name in ("Af rows = …", "Bij rows = …", "Vorig ± totals = …"):
            check(name, None)
    return r


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    folder = Path(sys.argv[1]).expanduser().resolve()
    pdfs = sorted(folder.glob("*.pdf"))
    if not pdfs:
        sys.exit(f"No PDFs in {folder}")
    raw = folder / "_raw"
    (folder / "_index.txt").write_text("".join(f"{i}: {p.name}\n" for i, p in enumerate(pdfs, 1)))

    out: list[str] = [f"Statements: {len(pdfs)}   Candidates: {', '.join(CANDIDATES)}", ""]
    fingerprints: dict[int, dict[str, tuple]] = {}
    for i, pdf in enumerate(pdfs, 1):
        out.append(f"=== Statement {i}")
        fingerprints[i] = {}
        label_lines: list[str] = ["(pdfplumber failed)"]
        for name, fn in CANDIDATES.items():
            t0 = time.perf_counter()
            try:
                pages = fn(pdf)
                (raw / name).mkdir(parents=True, exist_ok=True)
                (raw / name / f"{i}.txt").write_text("\n\f\n".join(pages))
                r = analyse(pages)
            except Exception as exc:  # noqa: BLE001 - report any extractor failure
                r = Result(error=type(exc).__name__)
            r.seconds = time.perf_counter() - t0
            if name == "pdfplumber" and not r.error:
                label_lines = label_view(pages)
            if r.error:
                out.append(f"  {name:18} ERROR {r.error}")
                continue
            fingerprints[i][name] = (tuple(sorted(r.rows_af)), tuple(sorted(r.rows_bij)))
            checks = "  ".join(f"{k.split(' =')[0]}:{v}" for k, v in r.checks.items())
            out.append(
                f"  {name:18} pages={r.pages} lines={r.lines} "
                f"af={len(r.rows_af)} bij={len(r.rows_bij)} foreign={r.foreign_rows} "
                f"fx={r.fx_lines} fx_orphans={r.fx_orphans} cards={r.card_sections} "
                f"carried={r.carried_rows} summary_rows={r.summary_rows} "
                f"lig={r.ligature_chars} U+FFFD={r.replacement_chars} "
                f"pua={r.private_use_chars} {r.seconds:.2f}s"
            )
            out.append(f"  {'':18} {checks}")
            if r.keywords_missing:
                out.append(f"  {'':18} missing keywords: {', '.join(r.keywords_missing)}")
            for shape in r.unmatched_amount_shapes:
                out.append(f"  {'':18} unmatched: {shape}")
        out.append("  label view (pdfplumber; line number, masked shape):")
        out.extend(f"    {ln}" for ln in label_lines)
        groups: dict[tuple, list[str]] = {}
        for name, fp in fingerprints[i].items():
            groups.setdefault(fp, []).append(name)
        out.append(
            f"  rows agree in {len(groups)} group(s): "
            + " | ".join(", ".join(g) for g in groups.values())
        )
        out.append("")

    report = "\n".join(out)
    print(report)
    (Path(__file__).parent / "extractor-report.txt").write_text(report)
    print(f"\nRaw text for your eyes only: {raw}")


if __name__ == "__main__":
    main()
