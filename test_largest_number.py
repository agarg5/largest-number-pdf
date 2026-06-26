#!/usr/bin/env python3
"""Tests for largest_number.py.

Runs two ways:
  - `pytest test_largest_number.py`         (if pytest is installed)
  - `python3 test_largest_number.py`        (built-in runner, no deps but fitz)

The integration tests build tiny in-memory PDFs with PyMuPDF so they don't
depend on any particular document being present on disk.
"""

import fitz  # PyMuPDF

from largest_number import (
    parse_number,
    cue_factor,
    extract_doc,
    assign_scales,
)


# --- unit tests: parse_number ------------------------------------------------

def test_parse_plain_and_grouped():
    assert parse_number("3.15") == (3.15, 1.0)
    assert parse_number("30,704.1") == (30704.1, 1.0)
    assert parse_number("1,000.00") == (1000.0, 1.0)
    assert parse_number("42") == (42.0, 1.0)


def test_parse_currency_and_accounting_negative():
    assert parse_number("$6,000,000)") == (6000000.0, 1.0)
    # parentheses are an accounting negative
    assert parse_number("(35,110)") == (-35110.0, 1.0)


def test_parse_compact_suffixes():
    assert parse_number("3.2M") == (3.2, 1_000_000)
    assert parse_number("175K") == (175.0, 1_000)
    assert parse_number("1.5bn") == (1.5, 1_000_000_000)


def test_years_are_dropped():
    assert parse_number("2025") is None
    assert parse_number("1999") is None
    # outside the year window, a bare 4-digit value is a real quantity
    assert parse_number("2101") == (2101.0, 1.0)


def test_long_bare_runs_are_identifiers():
    # document / stock / program numbers, not quantities
    assert parse_number("123456789") is None
    assert parse_number("0123456") is None
    # ...but the same magnitude written as a real amount survives:
    assert parse_number("1,234,567") == (1234567.0, 1.0)
    assert parse_number("$1234567") == (1234567.0, 1.0)  # currency mark = amount


def test_non_numbers_rejected():
    for tok in ("C-5M", "2nd", "1st", "0708055F", "$", "-", "1.2.3", "12,34,567"):
        assert parse_number(tok) is None, tok


# --- unit tests: cue_factor --------------------------------------------------

def test_cue_factor():
    assert cue_factor("Millions)") == 1_000_000
    assert cue_factor("thousands") == 1_000
    assert cue_factor("billion") == 1_000_000_000
    assert cue_factor("$1.8") is None
    assert cue_factor("Revenue") is None


# --- integration helpers -----------------------------------------------------

def build_pdf(lines):
    """Build a one-page in-memory PDF. `lines` is a list of (y, text)."""
    doc = fitz.open()
    page = doc.new_page()
    for y, text in lines:
        page.insert_text((72, y), text)
    # round-trip through bytes so we read it back exactly as a real file would
    return fitz.open("pdf", doc.tobytes())


def scaled(lines):
    """Return the list of Number records for a synthetic page (scales assigned)."""
    numbers, cues = extract_doc(build_pdf(lines))
    assign_scales(numbers, cues)
    return numbers


def maxima(lines):
    """Return (raw_max, adjusted_max) for a synthetic page."""
    numbers = scaled(lines)
    return max(n.value for n in numbers), max(n.adjusted for n in numbers)


def by_value(numbers, value):
    """The single Number whose raw value equals `value`."""
    return next(n for n in numbers if n.value == value)


# --- integration tests -------------------------------------------------------

def test_millions_banner_scales_table_values():
    raw, adj = maxima([
        (72, "(Dollars in Millions)"),
        (100, "Total Revenue   28,239.2   30,704.1"),
    ])
    assert raw == 30704.1
    assert adj == 30704.1 * 1_000_000          # 30,704,100,000


def test_scale_label_is_clean():
    # The cue label in the report should not carry the banner's punctuation,
    # e.g. "Millions" not "Millions)" from "(Dollars in Millions)".
    numbers = scaled([
        (72, "(Dollars in Millions)"),
        (100, "Total Revenue   30,704.1"),
    ])
    src = by_value(numbers, 30704.1).scale_src
    assert "Millions)" not in src and "'Millions'" in src


def test_count_row_not_scaled_by_dollar_banner():
    # End Strength is a headcount; the millions banner must NOT touch it.
    _, adj = maxima([
        (72, "(Dollars in Millions)"),
        (100, "Civilian End Strength   35,110"),
    ])
    assert adj == 35110                         # not 35,110,000,000


def test_dollar_marked_quantity_column_not_scaled():
    # A row whose dollars are marked with "$"; the bare 4,554,915 is a quantity
    # column (units sold), not a millions-denominated dollar figure. The $-marked
    # values on the same row, by contrast, *are* legitimately scaled by millions.
    numbers = scaled([
        (72, "(Dollars in Millions)"),
        (100, "Other Products   4,554,915   $3.58   $15.1"),
    ])
    qty = by_value(numbers, 4_554_915)
    assert qty.scale == 1.0                      # bare quantity NOT scaled
    assert by_value(numbers, 15.1).scale == 1_000_000   # $-marked value IS scaled


def test_inline_trillion_scales_its_own_value():
    raw, adj = maxima([
        (72, "DFAS manages $1.8 trillion in Military Retirement Funds."),
    ])
    assert raw == 1.8
    assert adj == 1.8 * 1_000_000_000_000       # 1,800,000,000,000


def test_dollar_range_descriptor_not_scaled():
    # "$250,000 - $6,000,000" is stated in absolute dollars even on a millions page
    raw, adj = maxima([
        (72, "(Dollars in Millions)"),
        (100, "Minor Construction between $250,000 and $6,000,000 per project"),
    ])
    assert raw == 6_000_000
    assert adj == 6_000_000                      # not 6,000,000,000,000


def test_long_id_code_does_not_win_raw():
    # A big bare ID code on the page must not beat the real largest amount.
    raw, _ = maxima([
        (72, "Document Number 987654321 references the action."),
        (100, "Total cost was 4,554,915 dollars."),
    ])
    assert raw == 4_554_915


# --- built-in runner (so it works without pytest) ----------------------------

if __name__ == "__main__":
    import sys
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS  {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL  {t.__name__}: {e}")
        except Exception as e:                   # noqa: BLE001
            failed += 1
            print(f"ERROR {t.__name__}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
