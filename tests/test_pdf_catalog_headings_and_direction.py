"""PDF price lists: tiered/cash discount headings, backwards names, 1% discounts, Arabic digit order."""
from types import SimpleNamespace

import pytest

import app_gui
from src.catalog_diagnostics import CatalogResult, ImportDiagnostics, ReviewIssue
from src.catalog_reader import (
    TableGeometry,
    classify_column_role,
    detect_product_groups,
    is_genuine_header_cell,
    validate_catalog_item,
)
from src.catalog_recovery import _read_arabic_digits_by_position, run_automatic_recovery
from src.catalog_text import is_name_column_reversed, parse_catalog_discount, unreverse_catalog_text
from src.pdf_font_decoder import reconstruct_rtl_line_from_chars
from src.pdf_parser import PDFCatalogParser


def _groups(headers, rows):
    geometry = TableGeometry(
        raw_col_count=len(headers), retained_cols=list(range(len(headers))), header_only_cols=set(),
        merge_into={}, clean_headers=headers, col_bboxes=[None] * len(headers),
    )
    return detect_product_groups(geometry, [headers, *rows])


@pytest.mark.parametrize("header", ["خصم C", "C مصخ", "C ﻢﺼﺧ", "B الخصم"])
def test_tier_letter_beside_discount_heading(header):
    assert is_genuine_header_cell(header)
    assert classify_column_role(header) == "discount"


@pytest.mark.parametrize("cell", ["C", "فيتامين C", "C 1000", "م C"])
def test_tier_letter_rule_ignores_other_cells(cell):
    assert not is_genuine_header_cell(cell)


@pytest.mark.parametrize("header", ["C ﻢﺼﺧ", "ىﺪﻘﻧ", "نقدي"])
def test_discount_column_is_not_taken_as_price(header):
    group = _groups(
        [header, "ﺮﻌﺴﻟﺍ", "ﻒﻨﺼﻟﺍ ﻢﺳﺍ"],
        [["٢٤", "٦٠", "ابيسيفين"], ["٢٢", "٧٧", "اتور"], ["٢٧", "٢٦", "فلوموكس"]],
    )[0]
    assert (group.discount_col, group.price_col, group.name_col) == (0, 1, 2)


def test_cash_heading_over_large_numbers_is_not_a_discount():
    group = _groups(
        ["نقدى", "السعر", "اسم الصنف"], [["240", "300", "اتور"], ["120", "150", "اماريل"]],
    )[0]
    assert group.discount_col is None


@pytest.mark.parametrize("text, expected", [
    ("1", 0.01), ("١", 0.01), ("1%", 0.01), ("٢٩٫٥", 0.295), ("24", 0.24), ("0.24", 0.24), ("90", 0.0),
])
def test_printed_discounts(text, expected):
    assert parse_catalog_discount(text) == expected


def test_one_percent_discount_is_valid():
    assert validate_catalog_item({"item_name": "لانتوس", "base_price": 1244, "discount_rate": "1"})[0]


def test_name_column_direction_reaches_names_without_known_words():
    names = ["صارقا مجم 5 روتا", "لوبما 10 نيفور", "وكاب 20 سوتكا", "هبلعلاب نيلوسنا راتسلوس ارديبا"]
    assert is_name_column_reversed(names)
    assert not is_name_column_reversed(["اتور 5 مجم اقراص", "اكتوس قرص", "ابيدرا سولستار", "روفين امبول"])

    table = [["السعر", "الخصم", "الصنف"]] + [["100", "20", n] for n in names]
    items = PDFCatalogParser("test")._process_table(table)
    assert items[-1]["item_name"] == "ابيدرا سولستار انسولين بالعلبه"


def test_digits_inside_backwards_words_keep_their_order():
    assert unreverse_catalog_text("25.نيرتينوي", force_reverse=True) == "يونيترين.25"


def _chars(text, y=0):
    return [{"c": c, "bbox": (i * 5.0, y, i * 5.0 + 5.0, y + 10.0)} for i, c in enumerate(text)]


def test_arabic_digits_read_left_to_right():
    assert reconstruct_rtl_line_from_chars(_chars("٥٠٠٠")) == "٥٠٠٠"

    page = SimpleNamespace(get_text=lambda *a, **k: {
        "blocks": [{"lines": [{"spans": [{"chars": _chars("١٢٢٥٠")}]}]}],
    })
    word = (0.0, 0.0, 25.0, 10.0, "٠٥٢٢١", 0, 0, 0)
    assert _read_arabic_digits_by_position(page, None, [word])[0][4] == "١٢٢٥٠"


def test_price_above_limit_is_left_for_review():
    issue = ReviewIssue(
        source_id="p1_t1_g0_r14", raw_cells=["١٠", "١٢٢٥٠", "ﻢﺠﻣ ٥ ﻭﺭﺎﺠﻧﻮﻣ"],
        bbox=[0.0, 0.0, 100.0, 10.0], rejection_reason="invalid_price_12250.0",
    )
    import pandas as pd
    columns = ["warehouse_name", "item_name", "base_price", "discount_rate", "stock_status"]
    result = CatalogResult(dataframe=pd.DataFrame(columns=columns), diagnostics=ImportDiagnostics())
    result.review_issues = [issue]
    recovered = run_automatic_recovery(result)
    assert recovered.dataframe.empty
    assert not issue.resolved


def test_letterhead_box_is_not_a_product_table():
    assert PDFCatalogParser._is_letterhead_table([
        ["", None, "شركة نيو كيان"], [None, "١٨ ش الدكتور - ٠١٠١٨٣٦٦٨٦٤", None], ["12/09/2026 06:49:40 م", None, None],
    ])
    assert not PDFCatalogParser._is_letterhead_table([["24", "60", "ابيسيفين"]])
    assert not PDFCatalogParser._is_letterhead_table([["الخصم", "السعر", "الصنف"]])


@pytest.mark.parametrize("answer, saved", [(True, 0.24), (False, 0.0024)])
def test_correction_below_one_percent_is_confirmed(monkeypatch, answer, saved):
    calls = []
    monkeypatch.setattr(app_gui.messagebox, "askyesno", lambda title, text: calls.append(text) or answer)
    monkeypatch.setattr(app_gui.messagebox, "showinfo", lambda *a: None)
    applied = []
    window = SimpleNamespace(
        selected_source_id="s", selected_issue=None, current_page=1,
        disc_var=SimpleNamespace(set=lambda v: None),
        _run_inline_validation=lambda: (True, None, {"discount_rate": 0.0024}),
        service=SimpleNamespace(apply_field_correction=lambda sid, c: applied.append(dict(c)) or SimpleNamespace(review_issues=[])),
        _refresh_issue_list=lambda: None, _update_summary_label=lambda: None, _render_pdf_page=lambda: None,
    )
    app_gui.CatalogReviewWindow._on_apply_correction(window)
    assert applied[0]["discount_rate"] == pytest.approx(saved)
    assert "24%" in calls[0]
