# Largest number in a PDF

Finds the greatest numerical value in a PDF document — both:

- **Raw** — the largest number exactly as printed, and
- **Scale-adjusted** — the largest value after applying natural-language unit
  cues in the document (e.g. under a *"(Dollars in Millions)"* header, `30,704.1`
  is read as `30,704,100,000`).

Self-contained: no network calls, no external APIs. One dependency (PyMuPDF).

## Run

```bash
pip install pymupdf

# Grab the sample document (FY25 Air Force Working Capital Fund):
curl -L -o FY25_Air_Force_Working_Capital_Fund.pdf \
  "https://www.saffm.hq.af.mil/Portals/84/documents/FY25/FY25%20Air%20Force%20Working%20Capital%20Fund.pdf"

python3 largest_number.py FY25_Air_Force_Working_Capital_Fund.pdf --verbose
```

The PDF isn't committed (to keep the repo small); the script works on any PDF
you point it at.

Arguments:

| arg | meaning |
|-----|---------|
| `pdf` | path to the PDF (defaults to the bundled FY25 AFWCF doc) |
| `--verbose` | also print the top-N candidate lists (recommended — see below) |
| `--top N` | how many candidates to list (default 10) |

Example output:

```
LARGEST RAW NUMBER
  6,000,000   (page 93, token '$6,000,000)')
  context: ... between $250,000 and $6,000,000) and are designed ...

LARGEST SCALE-ADJUSTED NUMBER
  30,704,100,000   = 30,704.1 x 1,000,000
  page 13, token '30,704.1'
  scale: page banner 'Millions)' above (p.13)
  context: Total Revenue T 28,239.2 29,176.6 30,704.1
```

Runtime is ~1 second on the 114-page sample document.

## How it works

The hard part isn't finding numbers — it's deciding **which unit cue governs
each number**. The same `3.15` can mean `3.15` or `3,150,000` depending on a
phrase that may sit many lines away. So the tool works geometrically:

1. **Extract every word with its bounding box** (PyMuPDF). Table rows are then
   rebuilt by vertical position, because PDFs often split a row's label from its
   figures into separate text blocks — and we need the label (e.g. *"Civilian
   End Strength"*) to reason about each number.

2. **Collect numbers and scale cues** from the same word stream. A cue is a unit
   word (thousand / million / billion / trillion). It's classed as a **banner**
   when its line phrases the unit (*"… in Millions"*, a column/page header) or
   **inline** when it's a bare word in prose (the *"billion"* in *"$9.6 billion"*).

3. **Assign a governing scale to each number**, nearest-wins by geometry:
   - same line & adjacent (inline *or* banner),
   - a banner column header directly above (same horizontal band),
   - the nearest banner above on the page.
   A bare prose word never reaches distant numbers — only an explicit
   *"in <unit>"* banner does. No cue ⇒ factor 1.

4. **Report both maxima with a top-N audit list** — page, surrounding text, and
   the exact scale applied — so a human can see *why* a value won. The single
   largest value is often a parsing artifact; the candidate list makes that
   obvious at a glance.

### Guards against over-scaling (the interesting bits)

A *"(Dollars in Millions)"* banner does **not** apply to every number beneath
it. Three classes are detected and left unscaled:

- **Count rows** — *end strength, workyears, personnel…* `35,110` civilians is a
  headcount, not `$35 billion`.
- **Quantity columns** — when a row already marks its dollars with `$`
  (`… 4,554,915  $3.58  $15.1`), the bare number is a quantity column, not the
  dollar column.
- **Dollar ranges/thresholds** — `"$250,000 - $4,000,000"` is a descriptor
  written in absolute dollars, not a millions-denominated table value.

And one guard against an inflated **raw** max:

- **Identifier codes** — a bare run of digits with no separators and no `$`
  (document numbers, stock numbers, program-element codes) is treated as an
  identifier, not a quantity. Years (`1900`–`2100`) and runs of `ID_MIN_DIGITS`+
  digits are dropped; a genuine amount that large is written with separators.

Plus two doc-agnostic sanity checks in the output: the adjusted max can never be
less than the raw max, and a warning fires if the winner is a tiny number scaled
up enormously (the signature of a mis-scaling bug).

## Generalization

Nothing is hardcoded to one document: units come from a lookup table, filters
target *classes* of false positive (years, identifiers, counts), and the
geometry rule survives different layouts. Tested on two structurally different
DoD budget PDFs:

| document | largest raw | largest adjusted |
|----------|-------------|------------------|
| FY25 Air Force Working Capital Fund (114 pp) | `6,000,000` | `30,704,100,000` — Total Revenue, *(Dollars in Millions)* |
| FY25 Defense-Wide WCF Operating & Capital Budget (231 pp) | `18,953,795` | `1,800,000,000,000` — *"manages $1.8 trillion in Military Retirement…"* (inline) |

The second doc is downloadable from the [DoD Comptroller site](https://comptroller.war.gov/Portals/45/Documents/defbudget/FY2025/budget_justification/pdfs/06_Defense_Working_Capital_Fund/PB_2025_DWWCF_Operating_and_Capital_Budget_Estimates.pdf)
and is *not* committed here to keep the repo small.

## Known limitations

- **Column-level unit semantics.** When a single banner sits atop a table mixing
  dollar columns with quantity/unit-price columns, association relies on the
  `$`-marker and range heuristics above. A table that omits `$` markers on its
  dollar columns *and* mixes in a large bare quantity could still mis-scale —
  the `--verbose` candidate list is the intended backstop.
- **Scanned PDFs** (no text layer) aren't handled; the tool detects this and
  tells you OCR is needed rather than returning a silently wrong answer.
- Unit words are English only (`thousand`/`million`/`billion`/`trillion`).

## Tests

```bash
python3 test_largest_number.py     # built-in runner, no extra deps
pytest test_largest_number.py      # if you have pytest
```

`test_largest_number.py` covers number parsing (grouping, currency, accounting
negatives, suffixes, year/identifier rejection) and the scaling logic against
tiny in-memory PDFs — millions banner, count-row guard, `$`-marked quantity
column, inline trillion, dollar-range descriptor, and identifier codes — so it
runs without needing the large source PDF on disk.

## Tuning knobs

All assumptions are named constants at the top of `largest_number.py`:
the unit/suffix tables, the banner/count/range regexes, the year range, and the
geometry tolerances. Adding a unit or a count-word is a one-line change.
