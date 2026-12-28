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


MOUNJARO = {"item_name": "Mounjaro 5mg Vial", "base_price": "12,250", "discount_rate": "15%"}


@pytest.fixture
def corrections_dir(tmp_path):
    from src.catalog_corrections import set_corrections_dir
    set_corrections_dir(str(tmp_path / "corrections"))
    yield
    set_corrections_dir(None)


def _write_pdf_table(path, rows):
    import pymupdf
    doc = pymupdf.open()
    page = doc.new_page()
    xs, height = [40, 280, 400, 520], 24
    for r in range(len(rows) + 1):
        page.draw_line((xs[0], 40 + r * height), (xs[-1], 40 + r * height))
    for x in xs:
        page.draw_line((x, 40), (x, 40 + len(rows) * height))
    for r, row in enumerate(rows):
        for c, cell in enumerate(row):
            page.insert_text((xs[c] + 5, 56 + r * height), cell, fontsize=10)
    doc.save(path)
    doc.close()


@pytest.mark.parametrize("text, price", [
    ("12,250", 12250.0), ("12,250.00", 12250.0), ("١٢٬٢٥٠", 12250.0), ("136,5", 136.5), ("1,250", 1250.0),
])
def test_text_prices_keep_their_thousands(text, price):
    from src.catalog_service import extract_numeric
    assert extract_numeric(text) == price
    item = {"item_name": "Mounjaro 5mg", "base_price": text}
    valid, err = validate_catalog_item(item)
    assert (valid, err) == ((True, None) if price < 10000 else (False, f"invalid_price_out_of_bounds: {price}"))
    assert validate_catalog_item(item, allow_high_price=True) == (True, None)


@pytest.mark.parametrize("price, plain, confirmed", [
    (9999.99, True, True), (10000.0, False, True), (100000.0, False, True), (100000.01, False, False),
])
def test_price_limits(price, plain, confirmed):
    item = {"item_name": "Mounjaro 5mg", "base_price": price}
    assert validate_catalog_item(item)[0] is plain
    assert validate_catalog_item(item, allow_high_price=True)[0] is confirmed
    assert validate_catalog_item(dict(item, _high_price_confirmed=True))[0] is confirmed


def test_high_pdf_price_needs_confirmation_then_persists(tmp_path, corrections_dir):
    from src.catalog_service import CatalogCorrectionService
    from src.controller import inspect_catalog
    from src.manual_search_adapter import ManualSearchAdapter
    from src.pipeline import _build_consolidated_inventory

    path = str(tmp_path / "warehouse.pdf")
    _write_pdf_table(path, [
        ["Item Name", "Price", "Discount"],
        ["Panadol Extra 500mg", "50.00", "20"],
        ["Mounjaro 5mg Vial", "12,250.00", "15"],
        ["Cataflam 50mg", "80.00", "25"],
    ])
    service = CatalogCorrectionService(path)
    before = service.get_refreshed_catalog_result()
    assert sorted(before.dataframe["base_price"]) == [50.0, 80.0]
    issue, = service.list_unresolved_issues()
    assert issue.rejection_reason == "invalid_price_12250.0"

    with pytest.raises(ValueError, match="invalid_price_out_of_bounds"):
        service.apply_field_correction(issue.source_id, MOUNJARO)
    with pytest.raises(ValueError, match="invalid_price_out_of_bounds"):
        service.apply_field_correction(issue.source_id, dict(MOUNJARO, base_price=150000.0), allow_high_price=True)
    assert len(service.list_unresolved_issues()) == 1

    service.apply_field_correction(issue.source_id, MOUNJARO, allow_high_price=True)

    reloaded = CatalogCorrectionService(path)
    assert reloaded._field_corrections[issue.source_id]["_high_price_confirmed"] is True
    for result in (service.get_refreshed_catalog_result(), reloaded.get_refreshed_catalog_result()):
        assert result.issues_by_source_id[issue.source_id].resolved
        row = result.dataframe[result.dataframe["item_name"] == "Mounjaro 5mg Vial"].iloc[0]
        assert (row["base_price"], row["discount_rate"]) == (12250.0, 0.15)

    inventory = _build_consolidated_inventory([inspect_catalog(path).to_dataframe()], allow_partial_imports=True)
    assert sorted(inventory["base_price"]) == [50.0, 80.0, 12250.0]
    assert 12250.0 in ManualSearchAdapter([path])._allocator.valid_inv["base_price"].tolist()


def test_confirmed_row_inside_an_image_region_survives_reload(tmp_path, corrections_dir):
    from src.catalog_diagnostics import SourceIdentity
    from src.catalog_service import CatalogCorrectionService
    path = str(tmp_path / "scan.pdf")
    _write_pdf_table(path, [["Item Name", "Price", "Discount"], ["Panadol Extra 500mg", "50.00", "20"]])
    region = ReviewIssue(
        source_id="p1_t9_region", bbox=[0.0, 200.0, 500.0, 400.0],
        identity=SourceIdentity(page=1, table=9, is_region_issue=True, source_id="p1_t9_region"),
    )
    service = CatalogCorrectionService(path)
    box = [10, 210, 400, 230]
    with pytest.raises(ValueError, match="invalid_price_out_of_bounds"):
        service.apply_region_row_correction(region, box, MOUNJARO)
    service.apply_region_row_correction(region, box, MOUNJARO, allow_high_price=True)
    saved, = CatalogCorrectionService(path)._field_corrections.values()
    assert saved["_high_price_confirmed"] is True
    assert saved["_manual_region_bbox"] == [10.0, 210.0, 400.0, 230.0]


@pytest.mark.parametrize("typed, answer, prompts, saved", [
    ("12,250", True, 1, 12250.0), ("12,250", False, 1, None), ("136,5", True, 0, 136.5), ("150,000", True, 0, None),
])
def test_review_editor_confirms_high_prices(monkeypatch, typed, answer, prompts, saved):
    asked, applied = [], []
    monkeypatch.setattr(app_gui.messagebox, "askyesno", lambda title, text: asked.append(text) or answer)
    monkeypatch.setattr(app_gui.messagebox, "showinfo", lambda *a: None)
    monkeypatch.setattr(app_gui.messagebox, "showwarning", lambda *a: None)
    monkeypatch.setattr(app_gui.CatalogReviewWindow, "_fast_set_label_text", lambda *a, **k: None)

    def apply(sid, candidate, **kwargs):
        applied.append((candidate["base_price"], kwargs))
        return SimpleNamespace(review_issues=[])

    def var(value):
        return SimpleNamespace(get=lambda: value, set=lambda v: None)

    window = SimpleNamespace(
        selected_source_id="s", selected_issue=None, current_page=1, inline_validation_lbl=None,
        name_var=var("Mounjaro 5mg Vial"), price_var=var(typed), disc_var=var("15"), stock_var=var("Available"),
        service=SimpleNamespace(warehouse_name="w", apply_field_correction=apply),
        _refresh_issue_list=lambda: None, _update_summary_label=lambda: None, _render_pdf_page=lambda: None,
    )
    window._run_inline_validation = lambda: app_gui.CatalogReviewWindow._run_inline_validation(window)
    app_gui.CatalogReviewWindow._on_apply_correction(window)
    assert len(asked) == prompts
    expected = [] if saved is None else [(saved, {"allow_high_price": True} if saved >= 10000 else {})]
    assert applied == expected
