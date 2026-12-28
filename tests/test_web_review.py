# -*- coding: utf-8 -*-
"""Review & Fix in the modern window: the correction rules, on a small PDF with known rejected rows."""
import json
import os
import time

import pandas as pd
import pymupdf
import pytest

import web_app
import web_review
from src.catalog_diagnostics import CatalogResult, FileFingerprint, ImportDiagnostics, ReviewIssue, SourceIdentity
from src.controller import global_catalog_cache
from web_review import ReviewSession

ROW, AREA = "p1_t0_g0_r5", "p2_t1_g0_region"
GOOD = {"name": "بانادول اكسترا 24 قرص", "price": "75", "discount": "20", "inStock": True}


@pytest.fixture
def pdf(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "profile"))
    path = tmp_path / "مخزن الاختبار.pdf"
    with pymupdf.open() as document:
        document.new_page(width=400, height=600)
        document.new_page(width=400, height=600).set_rotation(90)
        document.save(path)
    yield os.path.normpath(str(path))
    global_catalog_cache.clear()


def base_result(path):
    def issue(source_id, page, table, row, bbox, reason, **values):
        identity = SourceIdentity(page=page, table=table, row=row, group=0, bbox=bbox, source_id=source_id)
        return ReviewIssue(source_id=source_id, identity=identity, bbox=bbox, rejection_reason=reason, **values)

    frame = pd.DataFrame([{
        "warehouse_name": "مخزن", "item_name": "كونجستال اقراص", "normalized_name": "كونجستال اقراص", "dosage": "",
        "unit_size": "", "base_price": 30.0, "discount_rate": 0.15, "stock_status": True,
    }])
    return CatalogResult(
        dataframe=frame, diagnostics=ImportDiagnostics(accepted_rows=1, unique_records=1),
        fingerprint=FileFingerprint.from_path(path),
        review_issues=[
            issue(ROW, 1, 0, 5, [40, 60, 360, 90], "invalid_price_12250.0", raw_cells=["10", None, "12250", "مونجارو 5 مجم"],
                  item={"item_name": "مونجارو 5 مجم", "base_price": 12250.0, "discount_rate": 0.1}),
            issue(AREA, 2, 1, None, [50, 100, 250, 400], "unmapped_table_layout", raw_cells=[["", None, "نص"]],
                  is_region_level=True),
        ],
    )


@pytest.fixture
def session(pdf):
    return ReviewSession(pdf, base_result(pdf))


def reopened(path):
    return ReviewSession(path, base_result(path)).state()


def test_shows_rejected_rows_without_filling_in_the_rejected_price(session):
    state = session.state()
    json.dumps(state, allow_nan=False)
    assert (state["pages"], state["accepted"], state["unresolved"]) == (2, 1, 2)
    row = session.issue(ROW)
    assert row["name"] == "مونجارو 5 مجم" and row["price"] == "" and row["discount"] == "10"
    assert "None" not in json.dumps([row, session.issue(AREA), state["issues"]])


def test_high_price_is_saved_only_after_confirming_that_price(session, pdf):
    fields = {**GOOD, "price": "12,250"}
    assert session.save(ROW, 1, fields) == {"ask": "price", "price": 12250.0}
    assert session.save(ROW, 1, fields, None, {"price": 75.0})["ask"] == "price"
    assert not session.changed and reopened(pdf)["corrected"] == 0
    assert session.save(ROW, 1, fields, None, {"price": 12250.0})["state"]["accepted"] == 2
    assert reopened(pdf)["corrected"] == 1, "the correction must survive a restart"


@pytest.mark.parametrize("answer, saved", [(25, 0.25), (0.25, 0.0025)])
def test_fraction_discount_is_questioned(session, answer, saved):
    fields = {**GOOD, "discount": "0.25"}
    asked = session.save(ROW, 1, fields)
    assert (asked["ask"], asked["typed"], asked["meant"]) == ("discount", 0.25, 25)
    session.save(ROW, 1, fields, None, {"discount": answer})
    assert session.result.dataframe["discount_rate"].iloc[-1] == pytest.approx(saved)


@pytest.mark.parametrize("change", [{"name": ""}, {"price": "0"}, {"price": "abc"}, {"price": "100001"},
                                    {"discount": "99"}, {"discount": "abc"}, {"discount": "nan"}])
def test_invalid_fields_are_not_saved(session, change):
    fields = {**GOOD, **change}
    assert session.validate(fields)
    assert session.save(ROW, 1, fields)["error"] and not session.changed


def test_row_is_not_saved_from_another_page(session):
    assert session.save(ROW, 2, GOOD)["error"] and not session.changed


def test_exclude_undo_and_reset(session, pdf):
    assert session.exclude(ROW)["state"]["excluded"] == 1 and reopened(pdf)["excluded"] == 1
    assert session.revert(ROW)["state"]["unresolved"] == 2
    session.save(ROW, 1, GOOD)
    assert session.reset()["state"]["accepted"] == 1 and reopened(pdf)["corrected"] == 0


def test_boxes_match_the_displayed_page_even_when_it_is_rotated(session, monkeypatch):
    from src.box_ocr_service import render_pdf_page_with_highlight

    def render(number):
        info = render_pdf_page_with_highlight(session.path, number).info
        return "image", pymupdf.Rect(info["pdf_page_rect"]), pymupdf.Matrix(*info["pdf_inverse_rotation"])

    monkeypatch.setattr(session, "_render", render)
    assert session.page(1, ROW)["box"] == pytest.approx([0.1, 0.1, 0.9, 0.15])
    assert session.page(2, ROW)["box"] is None
    box = session.page(2, AREA)["box"]
    assert all(0 <= value <= 1 for value in box)
    assert sorted(session._to_pdf(2, box)) == pytest.approx(sorted([50, 100, 250, 400]), abs=0.01)

    assert session.save(AREA, 2, GOOD)["error"], "an area needs a box around one row"
    assert session.save(AREA, 2, GOOD, [0, 0, 1, 1])["error"], "the box must be inside the area"
    left, top, right, bottom = box
    inside = [left + 0.01, top + 0.01, left + 0.05, bottom - 0.01]
    assert session.save(AREA, 2, GOOD, inside)["state"]["accepted"] == 2


def wait_for(condition):
    deadline = time.time() + 40
    while not condition():
        assert time.time() < deadline, "Timed out"
        time.sleep(0.05)


@pytest.fixture
def app(pdf, tmp_path, monkeypatch):
    monkeypatch.setattr(web_app.ReviewSession, "open", classmethod(lambda cls, path, known=None: cls(path, base_result(path))))
    app = web_app.WebAppController(lambda *_: None, output_dir=str(tmp_path))
    monkeypatch.setattr(app, "_inspect", lambda paths, refresh=False: app.read.append(paths))
    app.read = []
    app.add_paths([pdf])
    app.set_category(pdf, "catalog")
    app.read.clear()
    app._find(pdf).catalog_result = base_result(pdf)
    return app


def test_catalog_is_read_again_only_after_a_change(app, pdf):
    assert app.review(pdf)["unresolved"] == 2 and not app.snapshot()["canRun"]
    app.close_review()
    assert app.reviewing is None and not app.read
    app.review(pdf)
    app.session.exclude(ROW)
    app.close_review()
    assert app.read == [[pdf]] and app._find(pdf).catalog_result is None


def test_review_closed_while_loading_stays_closed(app, pdf, monkeypatch):
    def slow_open(cls, path, known=None):
        app.close_review()
        return cls(path, base_result(path))

    monkeypatch.setattr(web_app.ReviewSession, "open", classmethod(slow_open))
    assert app.review(pdf) is None and app.session is None and app.reviewing is None


def test_failed_review_unlocks_the_files(app, pdf, monkeypatch):
    def broken(cls, path, known=None):
        raise RuntimeError("unreadable")

    monkeypatch.setattr(web_app.ReviewSession, "open", classmethod(broken))
    assert app.review(pdf) is None and app.reviewing is None


def test_clearer_file_replaces_the_catalog_and_is_read(app, pdf, tmp_path):
    import shutil

    clearer = os.path.normpath(shutil.copy(pdf, tmp_path / "نسخة اوضح.pdf"))
    app.review(pdf)
    assert app.replace_reviewed(clearer)["path"] == clearer
    assert app._find(pdf) is None and app._find(clearer) and app.reviewing == clearer
    app.close_review()
    assert app.read == [[clearer]]


def mapped_table(pdf, rows):
    from src.catalog_diagnostics import GroupDiagnostics, PageDiagnostics, RowDiagnostic

    base = base_result(pdf)
    base.review_issues = []
    base.dataframe = base.dataframe.iloc[:0]
    base.diagnostics.pages = [PageDiagnostics(page=1, groups=[GroupDiagnostics(group=0, strategy="table", rows=[
        RowDiagnostic(page=1, table=1, group=0, row=n, outcome="rejected", raw_cells=cells) for n, cells in enumerate(rows)
    ])])]
    return ReviewSession(pdf, base)


COLUMNS = {"item_name": 2, "base_price": 1, "discount_rate": 0, "stock_status": 3}


def test_column_mapping_reads_backwards_names_and_arabic_numbers(pdf):
    session = mapped_table(pdf, [
        ["٢٩٫٥", "٢٠٢", "لﻮﺴﺒﻛ ﻢﺠﻣ ٤٠ ﻢﯿﻣوﺰﯾا"],
        ["٢٢", "٧٧", "ﺪﻳﺭﻭ ﻢﺟ٢ﻦﻴﻔﻴﺴﻴﺑﺍ"],
        ["١", "٢٦", "ﻦﻘﺣ ﻢﺟ١ ﺲﻛﻮﻣﻮﻠﻓ"],
        ["٢٠", "٥٠", "لﻮﺴﺒﻛ ﻢﺠﻣ ٢٠ ﻢﯿﻣوﺰﯾا"],  # two clear rows settle the direction of the column
    ])
    preview = session.preview_mapping(1, COLUMNS)
    assert preview["valid"] == 4
    assert [(row["price"], row["discount"]) for row in preview["rows"]] == [(202.0, 29.5), (77.0, 22.0), (26.0, 1.0), (50.0, 20.0)]
    session.apply_mapping(1, COLUMNS)
    frame = session.result.dataframe
    assert frame["item_name"].tolist() == ["ايزوميم 40 مجم كبسول", "ابيسيفين 2 جم وريد", "فلوموكس 1 جم حقن", "ايزوميم 20 مجم كبسول"]
    assert frame["discount_rate"].tolist() == pytest.approx([0.295, 0.22, 0.01, 0.2])
    assert frame["stock_status"].all(), "a table with no stock column holds available items"


def test_column_mapping_keeps_readable_names_and_rejects_a_price_as_discount(pdf):
    session = mapped_table(pdf, [["225", "24", "هاي بيوتك 1 جم"], ["20", "24", "هاي بيوتك 1 جم", "غير متوفر"]])
    rows = session.preview_mapping(1, COLUMNS)["rows"]
    assert [bool(row["error"]) for row in rows] == [True, False]
    session.apply_mapping(1, COLUMNS)
    frame = session.result.dataframe
    assert frame["item_name"].tolist() == ["هاي بيوتك 1 جم"] and not frame["stock_status"].iloc[0]


def test_column_mapping_fills_only_rows_that_need_review(pdf):
    from src.catalog_diagnostics import GroupDiagnostics, PageDiagnostics, RowDiagnostic

    cells = [["15", "30", "كونجستال اقراص"], ["20", "40", "بانادول اقراص"], ["25", "50", "بروفين اقراص"], ["10", "60", "اوجمنتين اقراص"]]

    def base():
        result = base_result(pdf)
        result.review_issues = []
        result.dataframe = pd.DataFrame([{
            **result.dataframe.iloc[0].to_dict(), "item_name": name, "normalized_name": name,
            "base_price": float(price), "discount_rate": float(rate) / 100,
        } for rate, price, name in cells[:3]])
        result.diagnostics.pages = [PageDiagnostics(page=1, groups=[GroupDiagnostics(group=0, strategy="table", rows=[
            RowDiagnostic(page=1, table=1, group=0, row=n, raw_cells=row, outcome="accepted" if n < 3 else "rejected")
            for n, row in enumerate(cells)
        ])])]
        return result

    session = ReviewSession(pdf, base())
    before = session.result.dataframe.copy()
    assert session.suggest_mapping(1) == {"base_price": 1, "discount_rate": 0, "item_name": 2}
    assert session.preview_mapping(1, {"item_name": 2, "base_price": 1, "discount_rate": 0})["total"] == 1

    # Two fields in one column, or no name column, is refused
    for columns in ({"item_name": 1, "base_price": 1, "discount_rate": 0}, {"base_price": 1}):
        assert session.preview_mapping(1, columns)["valid"] == 0
        assert session.apply_mapping(1, columns)["error"] and not session.changed

    # The price column chosen as the name: nothing is filled and nothing is lost
    session.apply_mapping(1, {"item_name": 1, "base_price": 0})
    pd.testing.assert_frame_equal(session.result.dataframe, before)

    session.apply_mapping(1, {"item_name": 2, "base_price": 1, "discount_rate": 0})
    for view in (session, ReviewSession(pdf, base())):  # also after a restart
        frame = view.result.dataframe
        pd.testing.assert_frame_equal(frame.iloc[:3], before)
        assert (frame["item_name"].iloc[3], frame["base_price"].iloc[3]) == ("اوجمنتين اقراص", 60.0)

    assert session.revert(session.state()["issues"][0]["id"])["state"]["unresolved"] == 1
    assert ReviewSession(pdf, base()).state()["accepted"] == 3


def test_extracted_text_is_shown_in_reading_order(pdf):
    session = mapped_table(pdf, [["٢٠", "٥٠", "لﻮﺴﺒﻛ ﻢﺠﻣ ٢٠ ﻢﯿﻣوﺰﯾا"], ["١٠", "٢٠", "لﻮﺴﺒﻛ ﻢﺠﻣ ٤٠ ﻢﯿﻣوﺰﯾا"], ["١٠", "١٢٢٥٠", "ﻢﺠﻣ ٥ ﻭﺭﺎﺠﻧﻮﻣ"]])
    shown = session.state()["issues"][2]["text"]
    assert "مونجارو 5 مجم" in shown and "١٢٢٥٠" in shown


@pytest.mark.parametrize("name", ["ملاحظات.txt", "تالف.pdf"])
def test_unusable_clearer_file_keeps_the_catalog(app, pdf, tmp_path, monkeypatch, name):
    notices = []
    monkeypatch.setattr(app, "emit", lambda event, payload: event == "notice" and notices.append(payload))
    app.review(pdf)
    session = app.session

    def unreadable(cls, path, known=None):
        result = base_result(path)
        result.review_issues, result.dataframe = [], result.dataframe.iloc[:0]
        return cls(path, result)

    monkeypatch.setattr(web_app.ReviewSession, "open", classmethod(unreadable))
    bad = tmp_path / name
    bad.write_text("not a catalog", encoding="utf-8")
    assert app.replace_reviewed(str(bad)) is None
    assert app.session is session and app.reviewing == pdf and app._find(pdf) and len(notices) == 1


def test_column_mapping_leaves_a_high_price_for_confirmation(pdf):
    session = mapped_table(pdf, [["10", "12250", "مونجارو 5 مجم"]])
    preview = session.preview_mapping(1, {"item_name": 2, "base_price": 1, "discount_rate": 0})
    assert preview["valid"] == 0 and "confirm" in preview["rows"][0]["error"]
