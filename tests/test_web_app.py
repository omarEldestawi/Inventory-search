# -*- coding: utf-8 -*-
"""The modern window's controller: real files and pipeline, with a recorded page instead of WebView2."""
import json
import os
import re
import time
from pathlib import Path

import pandas as pd
import pytest

import web_app
from src.controller import global_catalog_cache

ROOT = Path(__file__).resolve().parents[1]


class Page:
    def __init__(self):
        self.states, self.notices = [], []

    def __call__(self, event, payload):
        json.dumps(payload, allow_nan=False)  # everything sent must be valid JSON for the page
        (self.states if event == "state" else self.notices).append(payload)


def wait_for(condition, timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if condition():
            return
        time.sleep(0.05)
    raise AssertionError("Timed out")


def write_catalog(path, rows):
    pd.DataFrame(rows, columns=["اسم الصنف", "سعر الجمهور", "نسبة الخصم"]).to_excel(path, index=False)
    return os.path.normpath(str(path))


@pytest.fixture
def page():
    return Page()


@pytest.fixture
def app(page, tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "profile"))
    monkeypatch.setenv("GEMINI_API_KEY", "")
    out = tmp_path / "out"
    out.mkdir()
    yield web_app.WebAppController(page, output_dir=str(out))
    global_catalog_cache.clear()


@pytest.fixture
def files(tmp_path):
    order = tmp_path / "1234.xlsx"
    pd.DataFrame({"اسم الصنف": ["بانادول اكسترا 500 مجم اقراص", "كونجستال اقراص"], "الكمية": [5, 3]}).to_excel(order, index=False)
    catalog = write_catalog(tmp_path / "مخزن الاختبار.xlsx", [
        ["بانادول اكسترا 500 مجم اقراص", 50.0, 20.0],
        ["كونجستال اقراص", 30.0, 15.0],
        ["كتافلام 50 مجم اقراص", 40.0, 10.0],
    ])
    return os.path.normpath(str(order)), catalog


def load(app, order, catalog):
    app.add_paths([order, catalog])
    app.set_category(order, "order")
    app.set_category(catalog, "catalog")
    wait_for(lambda: not app._requests)


def test_run_needs_confirmation_then_writes_a_report(app, page, files):
    load(app, *files)
    app.run()
    assert app.gate and not app.running, "the first run must show the catalog summary"
    app.proceed([row["token"] for row in app.gate])
    wait_for(lambda: app.kpis is not None or page.notices)
    assert not page.notices
    state = app.snapshot()
    assert state["hasReport"] and state["progress"] == 100 and not state["running"]
    assert state["kpis"]["total"] == 2 and state["kpis"]["allocated"] == 2


def test_proceed_rejects_contents_the_user_did_not_see(app, page, files):
    load(app, *files)
    app.run()
    app.proceed(["another token"])
    assert not app.running and app.gate is None and page.notices


def test_proceed_rejects_a_catalog_changed_after_the_summary(app, page, files):
    load(app, *files)
    app.run()
    tokens = [row["token"] for row in app.gate]
    write_catalog(files[1], [["بانادول اكسترا 500 مجم اقراص", 99.0, 50.0]])
    app.proceed(tokens)
    assert not app.running and page.notices


def test_catalog_without_valid_items_blocks_the_run(app, page, files, tmp_path):
    load(app, *files)
    empty = tmp_path / "مخزن فارغ.xlsx"
    pd.DataFrame({"ملاحظات": ["لا يوجد"]}).to_excel(empty, index=False)
    path = os.path.normpath(str(empty))
    app.add_paths([path])
    if app._find(path) is None:
        pytest.skip("classified as neither order nor catalog")
    app.set_category(path, "catalog")
    wait_for(lambda: not app._requests)
    app.run()
    assert any(row["accepted"] == 0 for row in app.gate)
    app.proceed([row["token"] for row in app.gate])
    assert not app.running


def test_run_waits_for_catalogs_that_are_still_being_read(app, files, monkeypatch):
    real = web_app.inspect_catalog
    monkeypatch.setattr(web_app, "inspect_catalog", lambda *a, **k: (time.sleep(0.5), real(*a, **k))[1])
    app.add_paths(list(files))
    app.set_category(files[0], "order")
    app.set_category(files[1], "catalog")
    app.run()
    assert app.waiting and app.gate is None
    wait_for(lambda: app.gate is not None)
    assert not app.waiting


def test_removed_file_ignores_its_late_result(app, files, monkeypatch):
    real = web_app.inspect_catalog
    monkeypatch.setattr(web_app, "inspect_catalog", lambda *a, **k: (time.sleep(0.4), real(*a, **k))[1])
    app.add_paths(list(files))
    app.set_category(files[1], "catalog")
    app.remove(files[1])
    time.sleep(0.8)
    assert app._find(files[1]) is None and not app._requests


def test_items_show_unknown_discount_as_unknown(app, files):
    load(app, *files)
    result = app._find(files[1]).catalog_result
    result.dataframe.loc[0, "discount_rate"] = float("nan")
    rows = app.items(files[1])["rows"]
    json.dumps(rows, allow_nan=False)
    assert rows[0]["discount"] is None and rows[1]["discount"] == 15.0


def test_search_finds_items_and_follows_catalog_changes(app, files):
    load(app, *files)
    found = app.search("بانادول")
    assert found["total"] == 1 and found["rows"][0]["discount"] == 20.0 and not found["error"]
    app.remove(files[1])
    assert app.search("بانادول")["total"] == 0


def test_files_are_locked_while_reviewing(app, page, files):
    load(app, *files)
    app.reviewing = files[1]
    app.remove(files[1])
    app.clear()
    app.run()
    assert app._find(files[1]) and app.gate is None and page.notices
    assert not app.snapshot()["canRun"]


def test_replacing_a_source_reads_the_new_file(app, files, tmp_path):
    load(app, *files)
    clearer = write_catalog(tmp_path / "نسخة اوضح.xlsx", [["بانادول اكسترا 500 مجم اقراص", 55.0, 25.0]])
    app.replace_source(files[1], clearer)
    wait_for(lambda: not app._requests)
    assert app._find(files[1]) is None and app._find(clearer).item_count == 1


def test_output_folder_must_be_writable(app, page):
    before = app.output_dir
    app.set_output_dir("Z:\\missing<>\\folder", check=True)
    assert app.output_dir == before and page.notices


def test_page_does_not_share_a_port_with_another_program(monkeypatch):
    import socket

    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        monkeypatch.setattr(web_app, "PAGE_PORT", other.getsockname()[1])
        assert web_app.page_port() != web_app.PAGE_PORT
    assert web_app.page_port() == web_app.PAGE_PORT


def test_page_calls_only_existing_api_methods():
    script = "".join((ROOT / "web_ui" / name).read_text(encoding="utf-8") for name in ("app.js", "review.js"))
    called = set(re.findall(r'(?:call|change)\("(\w+)"', script))
    assert called and all(callable(getattr(web_app.Api, name, None)) for name in called)


def test_page_is_offline_and_has_no_sample_data():
    page_files = [(ROOT / "web_ui" / name).read_text(encoding="utf-8") for name in ("index.html", "app.js", "styles.css", "review.js")]
    assert not any(re.search(r"https?://|@import", text) for text in page_files)
    assert not any(word in page_files[1] for word in ("SAMPLE_ITEMS", "simulate", "INITIAL_FILES"))


def test_unreadable_file_is_explained_in_both_languages(tmp_path):
    notices = []
    app = web_app.WebAppController(lambda event, payload: event == "notice" and notices.append(payload), output_dir=str(tmp_path))
    path = tmp_path / "broken.pdf"
    path.write_text("not a pdf")
    app.add_paths([str(path)])
    wait_for(lambda: notices)
    assert "تعذرت" in notices[0]["message"] and "could not be read" in notices[0]["message"]
    assert "\\\\" not in notices[0]["details"]


def test_closing_ends_the_process_at_once(tmp_path):
    import subprocess
    import sys

    code = (
        "import atexit, types, web_app\n"
        "atexit.register(lambda: print('slow unloading'))\n"
        "web_app._exit_now(types.SimpleNamespace(bridge=None, session=None, running=False))\n"
    )
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 and "slow unloading" not in done.stdout


@pytest.mark.parametrize("argv, webview2", [(["app"], False), (["app", "--classic"], True)])
def test_classic_window_opens_where_the_modern_one_cannot(monkeypatch, argv, webview2):
    import types

    opened = []
    monkeypatch.setitem(web_app.sys.modules, "app_gui", types.SimpleNamespace(main=lambda: opened.append(True)))
    monkeypatch.setattr(web_app, "_can_show_page", lambda: webview2)
    monkeypatch.setattr(web_app.sys, "argv", argv)
    web_app.main()
    assert opened == [True]
