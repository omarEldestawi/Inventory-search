# -*- coding: utf-8 -*-
"""
Regression tests for real-world Egyptian wholesaler Excel/CSV catalog formats:
- Banner + blank leading rows ('أرصده المخازن\\n06/12/2026' + 4 blank rows)
- Leading blank row before header ('صنف,سعر جمهور,خصم خاص %')
- Code column ('رقم الصنف' / 'الكود') before or after item name
- Stock quantity column ('الكميه') alongside price & discount
- Varying column orders ('الخصم,سعر ج,الصنف,الكود' and 'الصنف,سعر ج,جملة,الكود')
- Multi-sheet Excel catalogs and Eastern Arabic price digits
- End-to-end multi-warehouse procurement allocation across all Excel formats
"""
import os
from types import SimpleNamespace

import openpyxl
import pandas as pd
import pytest

from src.controller import classify_files, inspect_catalog
from src.pipeline import (
    EXCEL_CATALOG_NO_DISCOUNTS,
    EXCEL_CATALOG_NO_HEADER,
    EXCEL_CATALOG_NO_ITEMS,
    EXCEL_CATALOG_NO_PRICES,
    parse_excel_catalog,
    run_procurement_pipeline,
)


def _write_xlsx_rows(path: str, rows: list[list], sheet_name: str = "Sheet1"):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet_name
    for r in rows:
        ws.append(r)
    wb.save(path)


def _build_seven_warehouse_catalogs(tmp_path) -> dict[str, str]:
    files = {}

    # Format 1: Banner + 4 blank rows + [رقم الصنف, إسم الصنف, الكميه, السعر, خصم اساسى]
    p1 = str(tmp_path / "مخزن_النور.xlsx")
    _write_xlsx_rows(p1, [
        ["أرصده المخازن\n06/12/2026", None, None, None, None],
        [None, None, None, None, None],
        [None, None, None, None, None],
        [None, None, None, None, None],
        [None, None, None, None, None],
        ["رقم الصنف", "إسم الصنف", "الكميه", "السعر", " خصم اساسى"],
        [6315, "AE", 0, 99, 20],
        [15294, "ابياموكس 500 مجم 12 كبسوله", 0, 45, 30],
        [11186, "اوجمنتين 1 جم 14 قرص س ج", 0, 210, 21],
        [15462, "بروفين 400 مجم 30 قرص س ج", 0, 78, 30],
    ])
    files["wh1"] = p1

    # Format 2: Banner + 4 blank rows + [رقم الصنف, إسم الصنف, خصم اساسى, السعر]
    p2 = str(tmp_path / "مخزن_الفجر.xlsx")
    _write_xlsx_rows(p2, [
        ["أرصده المخازن\n06/12/2026", None, None, None],
        [None, None, None, None],
        [None, None, None, None],
        [None, None, None, None],
        [None, None, None, None],
        ["رقم الصنف", "إسم الصنف", " خصم اساسى", "السعر"],
        [258, "بروفين 400 مجم 30 قرص", 35, 78],
        [1309, "ازروليد 500 مجم 3 اقراص", 41, 63],
    ])
    files["wh2"] = p2

    # Format 3: Banner + 4 blank rows + [رقم الصنف, إسم الصنف, السعر, خصم اساسى]
    p3 = str(tmp_path / "مخزن_الامل.xlsx")
    _write_xlsx_rows(p3, [
        ["أرصده المخازن\n05/12/2026", None, None, None],
        [None, None, None, None],
        [None, None, None, None],
        [None, None, None, None],
        [None, None, None, None],
        ["رقم الصنف", "إسم الصنف", "السعر", " خصم اساسى"],
        [464, "ازروليد 500 مجم 3 اقراص", 63, 42],
        [4709, "انتوبرال 40 مجم 14 قرص س ج", 126, 39],
    ])
    files["wh3"] = p3

    # Format 4: Row 0 header [الخصم, سعر ج, الصنف, الكود]
    p4 = str(tmp_path / "مخزن_الشروق.xlsx")
    _write_xlsx_rows(p4, [
        ["الخصم", "سعر ج", "الصنف", "الكود"],
        [44.0, 45.0, "ابياموكس 500 مجم 12 كبسولة", 24541.0],
        [25.01, 210.0, "اوجمنتين 1 جم 14 قرص", 47624.0],
    ])
    files["wh4"] = p4

    # Format 5: Leading blank row + [صنف, سعر جمهور, خصم خاص %]
    p5 = str(tmp_path / "مخزن_الحياة.xlsx")
    _write_xlsx_rows(p5, [
        [None, None, None],
        ["صنف", "سعر جمهور", "خصم خاص %"],
        ["ابياموكس 500 مجم 12 كبسولة", 45, 36],
        ["انتوبرال 40 مجم 14 قرص", 126, 36.5],
    ])
    files["wh5"] = p5

    # Format 6: Row 0 header [الصنف, سعر ج, جملة, الكود]
    p6 = str(tmp_path / "مخزن_الصفوة.xlsx")
    _write_xlsx_rows(p6, [
        ["الصنف", "سعر ج", "جملة", "الكود"],
        ["بروفين 400 مجم 30 قرص", 78, 38.5, 100002],
        ["انتوبرال 40 مجم 14 قرص", 126, 40.0, 109790],
    ])
    files["wh6"] = p6

    # Format 7: Banner + 4 blank rows + [رقم الصنف, إسم الصنف, السعر, خصم اساسى] (duplicate ERP style)
    p7 = str(tmp_path / "مخزن_المستقبل.xlsx")
    _write_xlsx_rows(p7, [
        ["أرصده المخازن\n05/12/2026", None, None, None],
        [None, None, None, None],
        [None, None, None, None],
        [None, None, None, None],
        [None, None, None, None],
        ["رقم الصنف", "إسم الصنف", "السعر", " خصم اساسى"],
        [2538, "ابياموكس 500 مجم 12 كبسول", 45, 45],
        [15012, "اوجمنتين 1 جم 14 قرص", 210, 25.5],
    ])
    files["wh7"] = p7

    return files


def test_parse_all_seven_real_excel_catalog_formats(tmp_path):
    files = _build_seven_warehouse_catalogs(tmp_path)

    for key, path in files.items():
        df = parse_excel_catalog(path, warehouse_name=key)
        assert not df.empty, f"{key} parsed empty!"
        assert (df["base_price"] > 0.0).all(), f"{key} had zero prices: {df[['item_name', 'base_price']]}"
        assert df["discount_rate"].notna().all(), f"{key} had missing discounts"
        assert ((df["discount_rate"] > 0.0) & (df["discount_rate"] <= 0.85)).all()
        # Ensure 'رقم الصنف' / numeric codes were NEVER picked as item_name
        assert not df["item_name"].str.fullmatch(r"\d+(?:\.0+)?").any(), f"{key} picked code column as item_name!"

    # Verify 'AE' junk row was filtered out from wh1
    df1 = parse_excel_catalog(files["wh1"], warehouse_name="wh1")
    assert "AE" not in set(df1["item_name"])
    assert len(df1) == 3


def test_classify_files_routes_all_seven_excel_catalogs_correctly(tmp_path):
    # Use neutral filenames (without 'مخزن' / 'كتالوج' keywords) to test Tier 3 content classification
    p1 = str(tmp_path / "alpha.xlsx")
    _write_xlsx_rows(p1, [
        ["أرصده المخازن\n06/12/2026", None, None, None, None],
        [None, None, None, None, None],
        ["رقم الصنف", "إسم الصنف", "الكميه", "السعر", " خصم اساسى"],
        [15294, "ابياموكس 500 مجم 12 كبسوله", 0, 45, 30],
    ])

    p2 = str(tmp_path / "beta.xlsx")
    _write_xlsx_rows(p2, [
        ["الخصم", "سعر ج", "الصنف", "الكود"],
        [44.0, 45.0, "ابياموكس 500 مجم 12 كبسولة", 24541.0],
    ])

    p3 = str(tmp_path / "gamma.xlsx")
    _write_xlsx_rows(p3, [
        [None, None, None],
        ["صنف", "سعر جمهور", "خصم خاص %"],
        ["ابياموكس 500 مجم 12 كبسولة", 45, 36],
    ])

    p4 = str(tmp_path / "delta.xlsx")
    _write_xlsx_rows(p4, [
        ["الصنف", "سعر ج", "جملة", "الكود"],
        ["بروفين 400 مجم 30 قرص", 78, 38.5, 100002],
    ])

    # A real purchase order with neutral filename must still classify as order
    order_p = str(tmp_path / "req_list.xlsx")
    _write_xlsx_rows(order_p, [
        ["رقم الصنف", "إسم الصنف", "الكمية المطلوبة"],
        [1, "بروفين 400 مجم 30 قرص", 5],
    ])

    res = classify_files([p1, p2, p3, p4, order_p])
    assert set(res["catalogs"]) == {p1, p2, p3, p4}
    assert res["orders"] == [order_p]


def test_e2e_procurement_uses_all_excel_warehouses(tmp_path):
    files = _build_seven_warehouse_catalogs(tmp_path)

    order_path = str(tmp_path / "0912.xlsx")
    _write_xlsx_rows(order_path, [
        ["إسم الصنف", "الكمية"],
        ["ابياموكس 500 مجم 12 كبسولة", 10],   # Best discount: wh7 (45%)
        ["بروفين 400 مجم 30 قرص", 5],         # Best discount: wh6 (38.5%)
        ["ازروليد 500 مجم 3 اقراص", 4],       # Best discount: wh3 (42%)
        ["انتوبرال 40 مجم 14 قرص", 6],        # Best discount: wh6 (40%)
        ["اوجمنتين 1 جم 14 قرص", 3],          # Best discount: wh7 (25.5%)
    ])

    out_dir = str(tmp_path / "out")
    result = run_procurement_pipeline(
        order_files=[order_path],
        catalog_files=list(files.values()),
        output_dir=out_dir,
    )

    assert result["diagnostics"]["catalogs_processed"] == 7
    allocated_orders = result["results"]["allocated_orders"]
    assert isinstance(allocated_orders, dict)
    # Must allocate across multiple distinct Excel warehouses (not just 1!)
    assert len(allocated_orders) >= 3, f"Expected winners from multiple warehouses, got: {list(allocated_orders.keys())}"
    assert result["kpis"]["matched_items"] == 5


def test_multi_sheet_and_eastern_arabic_price(tmp_path):
    p = str(tmp_path / "multi_sheet_catalog.xlsx")
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "Cover"
    ws1.append(["تقرير مخزن التجربة"])
    ws2 = wb.create_sheet("Sheet2")
    ws2.append(["كود الصنف", "اسم الصنف", "سعر الجمهور", "نسبة الخصم"])
    ws2.append([101, "بانادول اكسترا 24 قرص", "١٢٥٫٥ ج", "30%"])
    wb.save(p)

    df = parse_excel_catalog(p, warehouse_name="مخزن التجربة")
    assert len(df) == 1
    assert df.iloc[0]["item_name"] == "بانادول اكسترا 24 قرص"
    assert df.iloc[0]["base_price"] == pytest.approx(125.5, abs=0.01)
    assert df.iloc[0]["discount_rate"] == pytest.approx(0.30, abs=0.01)


LEGACY_XLS = os.path.join(os.path.dirname(__file__), "fixtures", "legacy_catalog.xls")
HEADER = ["الصنف", "سعر الجمهور", "نسبة الخصم"]
ITEMS = [["اوجمنتين 1 جم 14 قرص", 100, 20], ["ابيموكس 500 مجم 12 كبسولة", 50, 25]]


def test_legacy_xls_catalog_loads():
    assert classify_files([LEGACY_XLS])["catalogs"] == [LEGACY_XLS]
    result = inspect_catalog(LEGACY_XLS, refresh=True)
    assert result.status == "complete"
    assert result.dataframe["base_price"].tolist() == [100.0, 50.0, 80.0]
    assert result.dataframe["discount_rate"].tolist() == pytest.approx([0.20, 0.25, 0.15])


@pytest.mark.parametrize("rows, expected", [
    (ITEMS, EXCEL_CATALOG_NO_HEADER),
    ([HEADER] + [[name, None, disc] for name, _, disc in ITEMS], EXCEL_CATALOG_NO_PRICES),
    ([HEADER], EXCEL_CATALOG_NO_ITEMS),
])
def test_unusable_list_fails_with_a_clear_reason(tmp_path, rows, expected):
    path = str(tmp_path / "مخزن.xlsx")
    _write_xlsx_rows(path, rows)
    result = inspect_catalog(path, refresh=True)
    assert result.status == "failed"
    assert result.dataframe.empty
    assert result.diagnostics.errors == [expected]


def test_headerless_csv_and_unreadable_file_fail_with_a_reason(tmp_path):
    csv_path = tmp_path / "a.csv"
    csv_path.write_text("\n".join(",".join(map(str, row)) for row in ITEMS), encoding="utf-8-sig")
    assert inspect_catalog(str(csv_path), refresh=True).diagnostics.errors == [EXCEL_CATALOG_NO_HEADER]
    bad = tmp_path / "b.xls"
    bad.write_text("not a workbook", encoding="utf-8")
    assert "Could not open this Excel file" in inspect_catalog(str(bad), refresh=True).diagnostics.errors[0]


def test_semicolon_csv_loads(tmp_path):
    path = tmp_path / "مخزن.csv"
    path.write_text("الصنف;السعر;الخصم\nبانادول اقراص;50,5;24\nلانتوس اقلام;1244;10\n", encoding="utf-8-sig")
    df = inspect_catalog(str(path), refresh=True).dataframe
    assert df["discount_rate"].tolist() == [0.24, 0.10]
    assert df["base_price"].tolist() == [50.5, 1244]


def test_list_without_discounts_stays_viewable_but_warns(tmp_path):
    path = str(tmp_path / "مخزن.xlsx")
    _write_xlsx_rows(path, [HEADER] + [[name, price, None] for name, price, _ in ITEMS])
    result = inspect_catalog(path, refresh=True)
    assert len(result.dataframe) == 2
    assert result.diagnostics.warnings == [EXCEL_CATALOG_NO_DISCOUNTS]


def test_pipeline_reports_a_skipped_supplier(tmp_path):
    good, bad, order = (str(tmp_path / n) for n in ("good.xlsx", "bad.xlsx", "order.xlsx"))
    _write_xlsx_rows(good, [HEADER] + ITEMS)
    _write_xlsx_rows(bad, ITEMS)
    _write_xlsx_rows(order, [["الصنف", "الكمية المطلوبة"], [ITEMS[0][0], 2]])
    result = run_procurement_pipeline([order], [good, bad], output_dir=str(tmp_path / "out"))
    assert list(result["diagnostics"]["catalog_warnings"].values()) == [EXCEL_CATALOG_NO_HEADER]


def test_gui_shows_one_warning_for_a_batch(monkeypatch):
    import app_gui
    shown, scheduled = [], []
    monkeypatch.setattr(app_gui.messagebox, "showwarning", lambda title, text: shown.append(text))
    paths = ["C:/x/a.xlsx", "C:/x/b.xls", "C:/x/c.pdf", "C:/x/removed.csv"]
    app = SimpleNamespace(
        after=lambda ms, fn: scheduled.append(fn),
        file_model=SimpleNamespace(files=[SimpleNamespace(path=p, category="Catalog") for p in paths[:3]]),
        _show_excel_catalog_warnings=lambda: app_gui.PharmaProcurementApp._show_excel_catalog_warnings(app),
    )
    for p in paths:
        app_gui.PharmaProcurementApp._queue_excel_catalog_warning(app, p, "reason")
    assert len(scheduled) == 1
    scheduled[0]()
    assert len(shown) == 1
    assert "a.xlsx" in shown[0] and "b.xls" in shown[0]
    assert "c.pdf" not in shown[0] and "removed.csv" not in shown[0]


@pytest.mark.parametrize("discounts, expected", [
    ([24, 1], [0.24, 0.01]), ([0.24, 1], [0.24, None]), ([0.24, "1.00"], [0.24, None]), ([0.24, "١"], [0.24, None]),
    (["٠٫٢٤", "١"], [0.24, None]), ([24, "١"], [0.24, 0.01]),
])
def test_discount_of_one_depends_on_the_column_format(tmp_path, discounts, expected):
    path = str(tmp_path / "list.xlsx")
    _write_xlsx_rows(path, [["الصنف", "السعر", "الخصم"], ["بانادول اقراص", 50, discounts[0]], ["لانتوس اقلام", 1244, discounts[1]]])
    rates = inspect_catalog(path).dataframe["discount_rate"].tolist()
    assert [None if pd.isna(r) else r for r in rates] == expected


def test_high_prices_load_up_to_the_approved_limit(tmp_path):
    from src.pipeline import _build_consolidated_inventory, excel_catalog_problem
    path = str(tmp_path / "list.xlsx")
    _write_xlsx_rows(path, [
        HEADER,
        ["Mounjaro 5mg Vial", 12250, 15],
        ["مونجارو 5 مجم فيال", "١٢٬٢٥٠", 15],
        ["Mounjaro 10mg Vial", 150000, 15],
    ])
    df = parse_excel_catalog(path, warehouse_name="w")
    assert df["base_price"].tolist() == [12250.0, 12250.0, 150000.0]
    assert excel_catalog_problem(df) == (None, None)
    assert excel_catalog_problem(df.iloc[:2]) == (None, None)
    assert excel_catalog_problem(df.iloc[2:]) == (EXCEL_CATALOG_NO_PRICES, None)
    assert _build_consolidated_inventory([df])["base_price"].tolist() == [12250.0, 12250.0]
