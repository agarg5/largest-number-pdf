#!/usr/bin/env python3
"""
Find the largest number in a PDF -- both the largest "raw" numeric value and
the largest "scale-adjusted" value, where natural-language unit cues in the
document (e.g. a "(Dollars in Millions)" column header) multiply the number.

Approach
--------
1. Extract every word from every page *with its bounding box* (PyMuPDF). Layout
   geometry is what lets us link a number to the unit phrase that governs it --
   a "(in Millions)" header can sit many lines above the number it scales.

2. From that same word stream, pull two kinds of records:
     - numbers   : tokens that parse as a numeric value (with their box + line)
     - scale cues: words containing thousand/million/billion/trillion (with box)
   Each cue is classed as a *banner* ("... in Millions", a column/page header)
   or *inline* (a bare unit word in prose, e.g. the "billion" in "$9.6 billion").

3. For each number, find the *governing* scale cue by geometry, nearest-wins:
     a. same line, adjacent       -- inline OR banner ("$9.6 billion")
     b. banner column header above -- same x-band, smaller y (the table case)
     c. banner page/section above  -- nearest banner above on the page
   A bare prose word never reaches into (b)/(c); only an explicit "in <unit>"
   banner governs distant numbers. No cue -> factor 1.0.

4. A dollar-denominated banner is NOT applied to count rows (end strength,
   workyears, personnel...): 35,110 civilians is a headcount, not $35 billion.

5. Report the largest raw and largest adjusted value, each with a top-N
   candidate list (page + context + applied scale) so a human can audit *why*
   a value won -- the single largest is often a parsing artifact.

Nothing here is specific to one document: units come from a general lookup
table, filtering targets *classes* of false positive, and the geometry rule
survives different table widths and layouts.

Usage:  python3 largest_number.py [path/to.pdf] [--top N] [--verbose]
"""

import argparse
import re
import sys
from dataclasses import dataclass, field

try:
    import fitz  # PyMuPDF
except ImportError:
    sys.exit("PyMuPDF is required:  pip install pymupdf")


# --- Tunable assumptions, kept explicit so they're easy to audit/extend ------

# Natural-language scale words -> multiplier. Add a unit by adding a row.
SCALE_WORDS = {
    "thousand": 1_000,
    "million": 1_000_000,
    "billion": 1_000_000_000,
    "trillion": 1_000_000_000_000,
}

# Compact suffixes attached to a number, e.g. "$3.2M", "700K", "1.5bn".
SUFFIX_SCALES = {
    "k": 1_000, "m": 1_000_000, "mn": 1_000_000,
    "b": 1_000_000_000, "bn": 1_000_000_000, "t": 1_000_000_000_000,
}

# A unit word is a *banner* (governs a whole column/page) when its line phrases
# the unit, e.g. "(Dollars in Millions)" or "amounts in thousands". A bare
# "$9.6 billion" has no such phrasing and only scales its own line.
BANNER_RE = re.compile(r"\bin\s+(thousand|million|billion|trillion)s?\b", re.I)

# A banner that mentions money. Count rows under such a banner are NOT scaled.
MONEY_RE = re.compile(r"dollar|\$", re.I)

# A dollar range/threshold written in full, e.g. "$250,000 - $4,000,000" or
# "between $250,000 and $6,000,000". These are descriptors stated in absolute
# dollars, so a "(in Millions)" table banner on the page must not scale them.
RANGE_RE = re.compile(r"\$[\d,]+(?:\.\d+)?\s*(?:-|–|to|and)\s*\$[\d,]+", re.I)

# Row labels that denote counts of things, not amounts of money.
COUNT_RE = re.compile(
    r"\b(end strength|strength|workyears?|work years?|personnel|"
    r"employees?|fte|headcount|manpower|billets?|positions?|"
    r"authorizations?|aircraft|sorties)\b",
    re.I,
)

# Bare 4-digit integers in this range are treated as years, not quantities.
YEAR_RANGE = (1900, 2100)

# A bare run of digits (no thousands separators, no decimal, no "$") this long
# is treated as an identifier -- a document/contract number, stock number (NSN),
# program code, etc. -- not a quantity. Any genuine amount this large is written
# with separators in a formal document, so a bare 12-digit run is almost never a
# value we want to win "largest raw". This generalises the year rule above.
ID_MIN_DIGITS = 7

# A same-line inline cue must sit within this many points of the number to
# govern it (roughly a few words); banners on the same line have no such limit.
INLINE_MAX_GAP = 80.0
# "same line" = vertical centres within this fraction of the line height.
SAME_LINE_TOL = 0.6
# Words whose vertical centres are within this many points are one visual row.
# We rebuild rows by geometry because a PDF often splits a table row (label in
# one text block, figures in others) -- losing the row label the number needs.
ROW_TOL = 3.0


# --- Data model --------------------------------------------------------------

@dataclass
class Number:
    value: float          # parsed value (negative for accounting parentheses)
    inline_scale: float   # multiplier from an attached suffix like "M" (else 1)
    page: int             # 1-based page number
    block: int
    line: int
    x0: float; y0: float; x1: float; y1: float
    text: str             # original token as printed
    context: str = ""     # text of the line it sits on (for the report)
    scale: float = 1.0    # governing scale factor (inline or proximity)
    scale_src: str = ""   # human-readable explanation of where scale came from

    @property
    def cy(self):
        return (self.y0 + self.y1) / 2

    @property
    def height(self):
        return max(self.y1 - self.y0, 1.0)

    @property
    def adjusted(self):
        return self.value * self.scale


@dataclass
class Cue:
    factor: float         # the multiplier this cue implies
    kind: str             # "banner" (column/page header) or "inline" (prose)
    money: bool           # banner mentions dollars/$ -> don't scale count rows
    page: int
    x0: float; y0: float; x1: float; y1: float
    text: str

    @property
    def cy(self):
        return (self.y0 + self.y1) / 2


# --- Parsing -----------------------------------------------------------------

# A token is number-ish if, after stripping currency/grouping/sign wrappers,
# its core is digits with an optional decimal, plus an optional unit suffix.
_CORE = re.compile(
    r"""^[\(\[]?            # optional opening paren/bracket (accounting negative)
        \$?                  # optional currency symbol
        (?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?   # grouped: 1,234 or 12,345.6
              |\d+\.\d+                          # plain decimal: 3.15
              |\d+)                              # plain integer: 42
        (?P<suffix>[a-zA-Z]{1,2})?               # optional unit suffix: M, bn
        [\)\]]?              # optional closing paren/bracket
        %?$                  # optional percent
    """,
    re.VERBOSE,
)


def parse_number(token: str):
    """Return (value, inline_scale) for a numeric token, or None if not numeric."""
    m = _CORE.match(token)
    if not m:
        return None
    grouped = m.group("num")
    raw = grouped.replace(",", "")
    try:
        value = float(raw)
    except ValueError:
        return None

    inline_scale = 1.0
    suffix = (m.group("suffix") or "").lower()
    if suffix:
        if suffix not in SUFFIX_SCALES:
            return None  # trailing letters that aren't a known unit -> not numeric
        inline_scale = SUFFIX_SCALES[suffix]

    # Bare integers (no separators, no decimal) are suspicious: a genuine amount
    # this shape would normally be grouped. Two classes are dropped as
    # identifiers rather than quantities:
    #   - values in the calendar-year range (1900-2100), and
    #   - long code-like runs (>= ID_MIN_DIGITS): document/stock/program numbers.
    # A "$"-prefixed token is exempt -- the currency mark makes it an amount.
    if inline_scale == 1.0 and "." not in grouped and "," not in grouped:
        if YEAR_RANGE[0] <= value <= YEAR_RANGE[1]:
            return None
        if "$" not in token and len(grouped) >= ID_MIN_DIGITS:
            return None

    if token[:1] in "([":  # accounting negative
        value = -value
    return value, inline_scale


def cue_factor(token: str):
    """Return the scale factor if a token contains a unit word, else None."""
    letters = re.sub(r"[^a-z]", "", token.lower())
    for word, factor in sorted(SCALE_WORDS.items(), key=lambda kv: -kv[1]):
        if word in letters:
            return factor
    return None


# --- Extraction --------------------------------------------------------------

def visual_rows(words):
    """Cluster a page's words into visual rows by vertical centre.

    PyMuPDF's own line grouping splits table rows (label and figures land in
    different text blocks), so we recluster by y to recover the whole row --
    that row's text carries the label ("Civilian End Strength") and any unit
    banner the numbers in it depend on.
    """
    rows = []
    for w in sorted(words, key=lambda w: (w[1] + w[3]) / 2):
        cy = (w[1] + w[3]) / 2
        if rows and cy - rows[-1][0] <= ROW_TOL:
            rows[-1][1].append(w)
        else:
            rows.append((cy, [w]))
    return [ws for _, ws in rows]


def extract(pdf_path: str):
    """Open the PDF and return (numbers, cues)."""
    doc = fitz.open(pdf_path)
    try:
        return extract_doc(doc)
    finally:
        doc.close()


def extract_doc(doc):
    """Walk an open PyMuPDF document once, returning (numbers, cues).

    Split out from extract() so tests can feed a small in-memory document
    instead of needing a file on disk.
    """
    numbers, cues = [], []
    total_words = 0

    for pno in range(doc.page_count):
        words = doc[pno].get_text("words")  # x0,y0,x1,y1, word, block, line, no
        total_words += len(words)
        for row, ws in enumerate(visual_rows(words)):
            row_text = " ".join(w[4] for w in sorted(ws, key=lambda w: w[0]))
            is_banner = bool(BANNER_RE.search(row_text))
            is_money = bool(MONEY_RE.search(row_text))
            for x0, y0, x1, y1, word, block, _l, _n in ws:
                parsed = parse_number(word)
                if parsed is not None:
                    value, inline = parsed
                    numbers.append(Number(
                        value, inline, pno + 1, block, row,
                        x0, y0, x1, y1, word, context=row_text[:140]))
                factor = cue_factor(word)
                if factor is not None:
                    kind = "banner" if is_banner else "inline"
                    # Strip surrounding punctuation so the label reads cleanly in
                    # the report ("Millions" not "Millions)" from "(in Millions)").
                    label = re.sub(r"^\W+|\W+$", "", word)
                    cues.append(Cue(factor, kind, is_money, pno + 1,
                                    x0, y0, x1, y1, label))

    if total_words == 0:
        sys.exit(
            "No text extracted -- this PDF is likely scanned images with no text "
            "layer. OCR (e.g. ocrmypdf) would be needed before this tool can run."
        )
    return numbers, cues


# --- Proximity: assign a governing scale to each number ----------------------

def x_overlap(n: Number, c: Cue):
    return n.x0 < c.x1 and c.x0 < n.x1


def x_gap(n: Number, c: Cue):
    return max(c.x0 - n.x1, n.x0 - c.x1, 0.0)


def assign_scales(numbers, cues):
    """Set .scale and .scale_src on each number using nearest-wins geometry."""
    banners_by_page, all_by_page = {}, {}
    for c in cues:
        all_by_page.setdefault(c.page, []).append(c)
        if c.kind == "banner":
            banners_by_page.setdefault(c.page, []).append(c)

    for n in numbers:
        # An inline suffix (e.g. "3.2M") is the most local cue possible.
        if n.inline_scale != 1.0:
            n.scale, n.scale_src = n.inline_scale, f"inline suffix in '{n.text}'"
            continue

        # A "Dollars in X" banner must not be applied to this number when it is
        # clearly not a dollar amount:
        #   - the row is a count of things (headcounts, workyears), or
        #   - the row already marks its dollars with "$" and THIS token is bare,
        #     i.e. it sits in a quantity/unit column, not the dollar column.
        self_dollar = n.text.lstrip("([").startswith("$")
        money_blocked = (
            bool(COUNT_RE.search(n.context))
            or ("$" in n.context and not self_dollar)
            or (self_dollar and bool(RANGE_RE.search(n.context)))
        )

        # (a) same line: an inline word must be adjacent; a banner needn't be.
        same_line = [
            c for c in all_by_page.get(n.page, [])
            if abs(n.cy - c.cy) < SAME_LINE_TOL * n.height
            and (c.kind == "banner" or x_gap(n, c) <= INLINE_MAX_GAP)
        ]
        if same_line:
            c = min(same_line, key=lambda c: x_gap(n, c))
            if not (c.money and money_blocked):
                n.scale = c.factor
                n.scale_src = f"same-line {c.kind} '{c.text}' (p.{c.page})"
                continue

        # Banners only from here down -- a bare prose word never reaches distant
        # numbers. Dollar banners skip rows that clearly aren't dollar amounts.
        page_banners = banners_by_page.get(n.page, [])
        if money_blocked:
            page_banners = [c for c in page_banners if not c.money]

        # (b) banner column header directly above (shares x-band, sits higher)
        above_col = [c for c in page_banners if x_overlap(n, c) and c.y1 <= n.y0]
        if above_col:
            c = min(above_col, key=lambda c: n.y0 - c.y1)
            n.scale = c.factor
            n.scale_src = f"column header '{c.text}' above (p.{c.page})"
            continue

        # (c) nearest banner above on the page -- section/page header
        banner = [c for c in page_banners if c.y1 <= n.y0]
        if banner:
            c = min(banner, key=lambda c: n.y0 - c.y1)
            n.scale = c.factor
            n.scale_src = f"page banner '{c.text}' above (p.{c.page})"
            continue

        n.scale, n.scale_src = 1.0, "no cue (unscaled)"


# --- Reporting ---------------------------------------------------------------

def human(x: float):
    return f"{x:,.2f}".rstrip("0").rstrip(".") if x % 1 else f"{int(x):,}"


def top(numbers, key, n):
    return sorted(numbers, key=key, reverse=True)[:n]


def report(numbers, top_n, verbose):
    raw_best = max(numbers, key=lambda n: n.value)
    adj_best = max(numbers, key=lambda n: n.adjusted)

    print("=" * 78)
    print("LARGEST RAW NUMBER")
    print(f"  {human(raw_best.value)}   (page {raw_best.page}, token '{raw_best.text}')")
    print(f"  context: {raw_best.context}")
    print()
    print("LARGEST SCALE-ADJUSTED NUMBER")
    print(f"  {human(adj_best.adjusted)}   "
          f"= {human(adj_best.value)} x {human(adj_best.scale)}")
    print(f"  page {adj_best.page}, token '{adj_best.text}'")
    print(f"  scale: {adj_best.scale_src}")
    print(f"  context: {adj_best.context}")
    print("=" * 78)

    # Doc-agnostic sanity checks.
    if adj_best.adjusted < raw_best.value:
        print("WARNING: adjusted max < raw max -- this should be impossible.")
    if adj_best.scale > 1 and adj_best.value < 100:
        print("NOTE: adjusted winner has a tiny raw value scaled up a lot -- "
              "worth eyeballing the source page to confirm the cue applies.")

    if verbose:
        print("\nTop raw candidates:")
        for n in top(numbers, lambda n: n.value, top_n):
            print(f"  {human(n.value):>22}  p.{n.page:<4} '{n.text}'  | {n.context[:80]}")
        print("\nTop adjusted candidates:")
        for n in top(numbers, lambda n: n.adjusted, top_n):
            print(f"  {human(n.adjusted):>22}  p.{n.page:<4} '{n.text}' x{human(n.scale)}"
                  f"  [{n.scale_src}]")


def main():
    ap = argparse.ArgumentParser(description="Find the largest number in a PDF.")
    ap.add_argument("pdf", nargs="?", default="FY25_Air_Force_Working_Capital_Fund.pdf")
    ap.add_argument("--top", type=int, default=10, help="candidates to list")
    ap.add_argument("--verbose", action="store_true", help="show candidate lists")
    args = ap.parse_args()

    numbers, cues = extract(args.pdf)
    if not numbers:
        sys.exit("No numbers found in document.")
    assign_scales(numbers, cues)
    report(numbers, args.top, args.verbose)


if __name__ == "__main__":
    main()
