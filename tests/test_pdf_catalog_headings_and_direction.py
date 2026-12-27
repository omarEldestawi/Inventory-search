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
from src.catalog_text import (
    is_name_column_reversed, parse_catalog_discount, unreverse_catalog_text, unreverse_mixed_name,
)
from src.pdf_font_decoder import _tounicode_has_control_target, inspect_and_repair_pdf_fonts, reconstruct_rtl_line_from_chars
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
    ("1", 0.01), ("١", 0.01), ("1%", 0.01), ("٢٩٫٥", 0.295), ("24", 0.24), ("0.24", 0.24), ("90", 0.0), ("١٪", 0.01), ("٢٤٪", 0.24),
])
def test_printed_discounts(text, expected):
    assert parse_catalog_discount(text) == expected


@pytest.mark.parametrize("discount", ["1", "١٪", "٢٩٫٥", "٢٩٫٥٪", "٠٪"])
def test_printed_discount_is_valid(discount):
    assert validate_catalog_item({"item_name": "لانتوس", "base_price": 1244, "discount_rate": discount})[0]


def test_small_reversed_table_and_mixed_names():
    assert is_name_column_reversed(["صارقا مجم 5 روتا", "لوبما 10 نيفور", "راتسلوس سوتنلا"])
    assert not is_name_column_reversed(["صارقا مجم 5 روتا", "لوبما 10 نيفور", "اكتوس قرص"])
    assert unreverse_mixed_name("Otrivin 0.1% فنا طقن") == "Otrivin 0.1% نقط انف"
    assert unreverse_mixed_name("Otrivin 0.1% نقط انف", True) == "Otrivin 0.1% نقط انف"
    assert unreverse_mixed_name("Augmentin نيتنمجوا") == "Augmentin نيتنمجوا"
    assert unreverse_mixed_name("Augmentin نيتنمجوا", True) == "Augmentin اوجمنتين"
    assert unreverse_catalog_text("نيتنمجوا صارقا Augmentin 1 g") == "اقراص اوجمنتين Augmentin 1 g"


def test_font_repair_needs_a_glyph_mapped_to_a_control_character():
    chars, ranges = "1 beginbfchar\n{}\nendbfchar", "1 beginbfrange\n{}\nendbfrange"
    assert not _tounicode_has_control_target(chars.format("<001E> <0020>\n<001F> <0633>"))
    assert not _tounicode_has_control_target(ranges.format("<001F> <0061> <003C>\n<001D> <001F> <00C8>"))
    assert _tounicode_has_control_target(chars.format("<0123> <001F>"))
    assert _tounicode_has_control_target(ranges.format("<0123> <0125> <001E>"))


@pytest.mark.parametrize("font", ["arial.ttf", "tahoma.ttf", "times.ttf", "calibri.ttf"])
def test_font_repair_leaves_healthy_fonts_alone(font):
    import os
    import pymupdf
    fonts = r"C:\Windows\Fonts"
    if not os.path.exists(os.path.join(fonts, font)):
        pytest.skip("font not installed")
    doc = pymupdf.open()
    doc.new_page().insert_htmlbox(
        (40, 40, 400, 100), "<div dir=rtl>فلوموكس 500 مجم</div>",
        css=f"@font-face{{font-family:ar;src:url({font});}} body{{font-family:ar;}}", archive=pymupdf.Archive(fonts),
    )
    doc = pymupdf.open(stream=doc.tobytes(), filetype="pdf")
    before = doc[0].get_text()
    repaired, _ = inspect_and_repair_pdf_fonts(doc)
    assert repaired[0].get_text() == before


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
    assert not PDFCatalogParser._is_letterhead_table([["بروفين 400 مجم اقراص", ""], ["كونكور 5 مجم اقراص", ""]])
    assert not PDFCatalogParser._is_letterhead_table([["صارقا مجم 400 نيفورب", ""], ["صارقا مجم 5 روكنوك", ""]])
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
