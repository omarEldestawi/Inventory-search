# -*- coding: utf-8 -*-
"""
Modern desktop window (WebView2 through pywebview) for the procurement optimizer.

The page in web_ui/ only displays state and sends requests. Classification, inspection, validation and
the partial-import gate use the same model, controller and pipeline as app_gui.py. Review & Fix is in
web_review.py.
"""
from __future__ import annotations

import json
import logging
import math
import multiprocessing
import os
import sys
import threading
import time
import webbrowser
from typing import Any, Callable, Dict, List, Optional

import pandas as pd

from src.controller import (
    ProcurementEngineBridge,
    global_catalog_cache,
    inspect_catalog,
    inspect_catalog_batch_in_process,
)
from src.manual_search_adapter import ManualSearchAdapter
from src.normalizer import normalize_vendor_name
from src.pipeline import (
    get_default_output_dir,
    is_in_installation_dir,
    validate_cached_catalog,
    validate_directory_writable,
)
from src import updater as updater_module
from src.updater import AutoUpdateManager, _shutdown_child_workers, acquire_app_mutex
from web_review import ReviewSession

logger = logging.getLogger("WebApp")

APP_VERSION = "2.7.5"
RELEASES_URL = "https://github.com/omarEldestawi/Inventory-search/releases"
# The separately installed test build must not update itself into the released classic app
TEST_BUILD_NAME = "EgyptianPharmaOptimizerModernTest"
IS_TEST_BUILD = os.path.splitext(os.path.basename(sys.executable))[0] == TEST_BUILD_NAME
SUPPORTED_EXTENSIONS = {".pdf", ".xlsx", ".xls", ".csv"}
TO_MODEL_CATEGORY = {"order": "Order", "catalog": "Catalog", "avg_discounts": "AvgDiscounts"}
TO_UI_CATEGORY = {value: key for key, value in TO_MODEL_CATEGORY.items()}
PDF_READER_TIMEOUT = 180
PAGE_PORT = 42001


def _norm(path: str) -> str:
    return os.path.normpath(os.path.abspath(path))


def _number(value: Any) -> float:
    """A finite float, or 0.0; JSON has no NaN."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) else 0.0


class WebAppController:
    """Application state behind the page. Has no pywebview dependency, so tests can drive it directly."""

    def __init__(self, emit: Callable[[str, Any], None], output_dir: Optional[str] = None):
        from app_gui import FileListModel

        self.emit = emit
        self.model = FileListModel()
        self.output_dir = output_dir or get_default_output_dir()
        self.updater = AutoUpdateManager(current_version=APP_VERSION)
        self.bridge: Optional[ProcurementEngineBridge] = None
        self.report_path: Optional[str] = None
        self.kpis: Optional[dict] = None
        self.gate: Optional[List[dict]] = None
        self.running = False
        self.waiting = False
        self.progress = 0.0
        self.status = ""
        self.reviewing: Optional[str] = None
        self.session: Optional[ReviewSession] = None
        self._review_token: Optional[object] = None
        self.revision = 0
        self.generation = 0
        self._requests: Dict[str, tuple] = {}
        self._sequence = 0
        self._lock = threading.RLock()
        self._inspect_lock = threading.Lock()
        self._search_lock = threading.Lock()
        self._search_key = None
        self._search_adapter: Optional[ManualSearchAdapter] = None

    # ---- State ---------------------------------------------------------------------------------
    def snapshot(self) -> dict:
        with self._lock:
            self.revision += 1
            valid, reason = self.model.validate(self.output_dir)
            busy = self.running or self.waiting or self.reviewing is not None
            return {
                "revision": self.revision,
                "version": APP_VERSION,
                "files": [self._describe(item) for item in self.model.files],
                "outputDir": self.output_dir,
                "canRun": valid and not busy,
                "reason": reason,
                "running": self.running,
                "waiting": self.waiting,
                "reviewing": self.reviewing is not None,
                "progress": round(self.progress * 100),
                "status": self.status,
                "gate": self.gate,
                "kpis": self.kpis,
                "hasReport": bool(self.report_path and os.path.isfile(self.report_path)),
                "generation": self.generation,
                "update": self._describe_update(),
            }

    def changed(self) -> None:
        self.emit("state", self.snapshot())

    def notify(self, message: str, title: str = "", details: str = "") -> None:
        self.emit("notice", {"message": message, "title": title, "details": details})

    def _describe(self, item) -> dict:
        result = item.catalog_result
        issues = 0
        if item.category != "Catalog":
            state = "ready"
        else:
            if result is not None:
                issues = sum(not issue.resolved for issue in result.review_issues)
                issues = max(issues, result.diagnostics.unresolved_region_count)
            state = {"ready": "ready", "partially_recovered": "partial", "could_not_verify": "error"}.get(
                item.determine_lifecycle_state().value, "inspecting"
            )
        return {
            "id": item.path,
            "name": item.filename,
            "path": item.path,
            "ext": item.ext.lstrip("."),
            "sizeBytes": item.size_bytes,
            "category": TO_UI_CATEGORY[item.category],
            "state": state,
            "itemCount": item.item_count or 0,
            "issues": issues,
            "note": item.diagnostic_summary,
            "acknowledged": bool(item.acknowledged_token),
        }

    def _describe_update(self) -> dict:
        check = self.updater.check_result
        return {
            "status": "TEST_BUILD" if IS_TEST_BUILD else self.updater.status,
            "progress": round(_number(self.updater.download_progress) * 100),
            "latest": (check.latest_version or "") if check else "",
            "error": self.updater.error_message or "",
        }

    def _find(self, path: str):
        return next((item for item in self.model.files if item.path == path), None)

    def _editable(self) -> bool:
        """File changes would invalidate a run or review that is in progress."""
        if self.running or self.reviewing is not None:
            self.notify("انتظر حتى تنتهي العملية الحالية / Wait for the current operation to finish")
            return False
        return True

    def _files_changed(self) -> None:
        self.generation += 1
        self.gate = None

    # ---- Files ---------------------------------------------------------------------------------
    def add_paths(self, paths: List[str]) -> None:
        paths = [p for p in paths if p and os.path.splitext(p)[1].lower() in SUPPORTED_EXTENSIONS]
        with self._lock:
            if not paths or not self._editable():
                return
            added, duplicates = self.model.add_paths(paths)
            if added:
                self._files_changed()
                self._inspect(self.model.get_catalog_files())
        self.changed()
        skipped = len(paths) - added
        if skipped:
            self.notify(f"تم تخطي {skipped} ملف مكرر أو غير معروف / Skipped {skipped} duplicate or unrecognized file(s)")

    def add_folder(self, folder: str) -> None:
        found = [
            os.path.join(root, name)
            for root, _, names in os.walk(folder)
            for name in names
            if not name.startswith(("~$", "Procurement_Order_", "أفضل_اسعار"))
        ]
        self.add_paths(found)

    def remove(self, path: str) -> None:
        with self._lock:
            if self._find(path) is None or not self._editable():
                return
            global_catalog_cache.remove(path)
            self._requests.pop(path, None)
            self.model.remove_path(path)
            self._files_changed()
            self._stop_waiting_if_invalid()
        self.changed()

    def clear(self) -> None:
        with self._lock:
            if not self._editable():
                return
            global_catalog_cache.clear()
            self._requests.clear()
            self.model.clear()
            self.waiting = False
            self.status = ""
            self.progress = 0.0
            self._files_changed()
        self.changed()

    def set_category(self, path: str, category: str) -> None:
        with self._lock:
            if self._find(path) is not None and category in TO_MODEL_CATEGORY and self._editable():
                self.model.set_override(path, TO_MODEL_CATEGORY[category])
                self._requests.pop(path, None)
                self._files_changed()
                self._stop_waiting_if_invalid()
                self._inspect(self.model.get_catalog_files())
        self.changed()

    def set_output_dir(self, folder: str, check: bool = False) -> None:
        with self._lock:
            if self.running:
                return
            folder = (folder or "").strip()
            if check and folder:
                folder = _norm(folder)
                if is_in_installation_dir(folder):
                    self.notify("لا يمكن الحفظ داخل مجلد تثبيت البرنامج / Choose a folder outside the installation folder")
                    folder = self.output_dir
                else:
                    try:
                        validate_directory_writable(folder)
                    except OSError as exc:
                        self.notify("المجلد المحدد غير قابل للكتابة / Selected folder is not writable", details=str(exc))
                        folder = self.output_dir
            self.output_dir = folder
        self.changed()

    # ---- Inspection ----------------------------------------------------------------------------
    def refresh(self, path: str) -> None:
        with self._lock:
            item = self._find(path)
            if item is None or item.category != "Catalog" or path in self._requests or not self._editable():
                return
            self._reset(item)
            self._files_changed()
            self._inspect([path], refresh=True)
        self.changed()

    def _reset(self, item) -> None:
        global_catalog_cache.remove(item.path)
        item.item_count = None
        item.catalog_result = None
        item.diagnostic_status = ""
        item.diagnostic_summary = ""
        item.acknowledged_token = None

    def _inspect(self, paths: List[str], refresh: bool = False) -> None:
        """Reads catalogs in the background. Call with the lock held."""
        self._sequence += 1
        sequence = self._sequence
        batch = []
        for path in paths:
            item = self._find(path)
            if (
                item is not None and item.category == "Catalog" and path not in self._requests
                and (refresh or item.catalog_result is None)
            ):
                item.item_count = None
                item.diagnostic_status = ""
                self._requests[path] = (sequence, item)
                batch.append(path)
        if batch:
            threading.Thread(
                target=self._inspect_batch, args=(batch, refresh, sequence), name="CatalogInspect", daemon=True
            ).start()

    def _inspect_batch(self, paths: List[str], refresh: bool, sequence: int) -> None:
        with self._inspect_lock:
            if not any(path.lower().endswith(".pdf") for path in paths):
                for path in paths:
                    try:
                        self._inspected(path, sequence, inspect_catalog(path, refresh=refresh), None)
                    except Exception as exc:
                        logger.exception("Could not read %s", path)
                        self._inspected(path, sequence, None, str(exc))
                return

            # PyMuPDF and OCR can hold the interpreter lock, so PDFs are read in another process.
            pending = list(paths)
            context = multiprocessing.get_context("spawn")
            incoming, outgoing = context.Pipe(duplex=False)
            try:
                with incoming, outgoing:
                    process = context.Process(
                        target=inspect_catalog_batch_in_process, args=(paths, refresh, outgoing),
                        name="CatalogPDFReader", daemon=True,
                    )
                    process.start()
                    outgoing.close()
                    try:
                        while pending:
                            if not incoming.poll(PDF_READER_TIMEOUT):
                                raise TimeoutError("PDF reader stopped responding")
                            path, result, error = incoming.recv()
                            pending.remove(path)
                            self._inspected(path, sequence, result, error)
                    finally:
                        process.join(timeout=1)
                        if process.is_alive():
                            process.terminate()
                            process.join()
            except (OSError, RuntimeError, EOFError) as exc:
                logger.warning("PDF process inspection failed: %s", exc)
                for path in pending:
                    self._inspected(path, sequence, None, str(exc) or "PDF reader stopped")

    def _inspected(self, path: str, sequence: int, result, error: Optional[str]) -> None:
        warning, details = None, ""
        current = result is not None and (
            result.fingerprint is None or validate_cached_catalog(result, path) is not None
        )
        with self._lock:
            request = self._requests.get(path)
            if request is None or request[0] != sequence:
                return
            del self._requests[path]
            item = request[1]
            if item is not self._find(path) or item.category != "Catalog":
                return
            if result is not None and not current and not result.dataframe.empty:
                self._inspect([path])  # the file changed while it was being read
            elif result is None or result.fingerprint is None or (
                result.dataframe.empty and result.diagnostics.errors and not result.review_issues
            ):
                reason = "; ".join(result.diagnostics.errors) if result and result.diagnostics.errors else error
                item.catalog_result = None
                item.item_count = 0
                item.diagnostic_status = "failed"
                item.diagnostic_summary = reason = _readable(reason or "No catalog result")
                if any("\u0621" <= letter <= "\u064a" for letter in reason):
                    warning = reason  # already explained in Arabic
                else:
                    warning, details = (
                        "تعذرت قراءة هذا الملف. قد يكون تالفاً أو من نوع آخر.\n"
                        "This file could not be read. It may be damaged or of another type."
                    ), reason
                self.waiting = False
            else:
                item.acknowledged_token = None
                item.catalog_result = result
                item.item_count = len(result.dataframe)
                item.diagnostic_status = result.status
                item.diagnostic_summary = result.diagnostics.summary()
                if not path.lower().endswith(".pdf") and result.diagnostics.warnings:
                    warning = "; ".join(result.diagnostics.warnings)
                if not result.dataframe.empty:
                    global_catalog_cache.set(path, result.to_dataframe())
            self.generation += 1
            resume = self.waiting and not any(p in self._requests for p in self.model.get_catalog_files())
            if resume:
                self.waiting = False
        self.changed()
        if warning:
            self.notify(warning, title=os.path.basename(path), details=details)
        if resume:
            self.run()

    def _stop_waiting_if_invalid(self) -> None:
        if self.waiting and not self.model.validate(self.output_dir)[0]:
            self.waiting = False
            self.status = ""

    # ---- Catalog contents and search -------------------------------------------------------------
    def items(self, path: str) -> dict:
        with self._lock:
            item = self._find(path)
            result = item.catalog_result if item else None
        if result is None:
            return {"rows": [], "summary": "", "error": "الكتالوج لم يُقرأ بعد / Catalog is not read yet"}
        rows = []
        for record in pd.DataFrame(result.dataframe, copy=False).to_dict("records"):
            name = str(record.get("item_name") or "").strip()
            if not name:
                continue
            discount = record.get("discount_rate")
            rows.append({
                "name": name,
                "price": _number(record.get("base_price")),
                # An unknown discount is not a 0% discount
                "discount": None if discount is None or pd.isna(discount) else round(float(discount) * 100, 2),
                "inStock": bool(record.get("stock_status", True)),
            })
        return {"rows": rows, "summary": result.diagnostics.summary(), "error": ""}

    def search(self, query: str, warehouse: str = "", sort: str = "best_match") -> dict:
        with self._lock:
            catalogs = self.model.get_catalog_files()
            generation = self.generation
        stats = []
        for path in catalogs:
            try:
                info = os.stat(path)
                stats.append((path, info.st_size, info.st_mtime_ns))
            except OSError:
                stats.append((path, None, None))
        key = (generation, tuple(stats))
        try:
            with self._search_lock:
                if self._search_adapter is None or self._search_key != key:
                    self._search_adapter = ManualSearchAdapter(catalog_files=catalogs, catalog_gen_id=generation)
                    self._search_key = key
                found = self._search_adapter.search(query, warehouse_filter=warehouse or None, sort_mode=sort)
        except Exception as exc:
            logger.exception("Manual search failed")
            return {"rows": [], "total": 0, "warehouses": [], "benchmark": "", "unread": 0, "error": str(exc)}
        benchmark = found.reference_benchmark or {}
        return {
            "rows": [{
                "name": row.medicine_name,
                "warehouse": row.warehouse_name,
                "price": _number(row.base_price),
                "discount": _number(row.discount_pct),
                "net": None if row.net_price is None else _number(row.net_price),
            } for row in found.candidates[:100]],
            "total": found.total_matches,
            "warehouses": sorted({
                normalize_vendor_name(os.path.splitext(os.path.basename(path))[0]) for path in catalogs
            }),
            "benchmark": str(benchmark.get("formatted_pct") or benchmark.get("ref_discount_str") or ""),
            "unread": len(found.catalog_errors),
            "error": "",
        }

    # ---- Review & Fix ----------------------------------------------------------------------------
    def review(self, path: str, changed: bool = False) -> Optional[dict]:
        """Opens a catalog for review and returns what the page shows, or None. Blocks while the catalog is read."""
        with self._lock:
            item = self._find(path)
            if item is None or item.category != "Catalog" or path in self._requests or self.waiting:
                return None
            if not self._editable():
                return None
            token = self._review_token = object()
            self.reviewing = path
            self.gate = None
            self.status = f"المراجعة مفتوحة / Reviewing: {item.filename}"
        self.changed()
        session, error = None, ""
        try:
            session = ReviewSession.open(path, None if changed else item.catalog_result)
            session.changed = changed
            view = session.state()
        except Exception as exc:
            logger.exception("Could not open the review")
            error = str(exc)
        with self._lock:
            if self._review_token is not token:
                return None  # closed while it was loading
            if not error:
                self.session = session
                return view
        self.close_review(changed)
        self.notify("تعذر فتح المراجعة / Could not open the review", details=error)
        return None

    def close_review(self, changed: bool = False) -> None:
        with self._lock:
            path, session = self.reviewing, self.session
            self.reviewing = self.session = self._review_token = None
            if path is None:
                return
            self.status = ""
            item = self._find(path)
            if item is not None and (changed or item.catalog_result is None or (session is not None and session.changed)):
                self._reset(item)
                self._files_changed()
                # Corrections are already saved on disk; reading the file again applies them
                self._inspect([path])
        self.changed()

    def replace_reviewed(self, new_path: str) -> Optional[dict]:
        """Continues the review with a clearer copy of the same catalog. The old one stays if the new one is unusable."""
        with self._lock:
            old_path, new_path, token = self.reviewing, _norm(new_path), self._review_token
            if old_path is None or new_path == old_path:
                return None
        error = "" if self._is_catalog_file(new_path) else "Not a PDF, Excel or CSV file"
        if not error:
            try:
                session = ReviewSession.open(new_path)
                if session.result.dataframe.empty and not session.result.review_issues:
                    error = "; ".join(session.result.diagnostics.errors) or "No medicines were found in it"
            except Exception as exc:
                logger.exception("Could not read the replacement catalog")
                error = str(exc)
        if error:
            self.notify(
                "لا يمكن استخدام هذا الملف، وبقي الكتالوج الحالي كما هو.\n"
                "This file cannot be used. The current catalog was kept.",
                title=os.path.basename(new_path), details=_readable(error),
            )
            return None
        session.changed = True
        with self._lock:
            if self._review_token is not token:
                return None  # closed while the file was being read
            global_catalog_cache.remove(old_path)
            item = self._find(old_path)
            if item is not None:
                self._point_to(item, new_path)
            self._requests.pop(new_path, None)
            self.reviewing, self.session = new_path, session
            self.status = f"المراجعة مفتوحة / Reviewing: {os.path.basename(new_path)}"
            self._files_changed()
        self.changed()
        return session.state()

    @staticmethod
    def _is_catalog_file(path: str) -> bool:
        return os.path.splitext(path)[1].lower() in SUPPORTED_EXTENSIONS

    def _point_to(self, item, path: str) -> None:
        from app_gui import FileItem

        new_path = _norm(path)
        if self._find(new_path) not in (None, item):
            self.model.files.remove(item)  # the clearer file is already in the list
            return
        self.model.files[self.model.files.index(item)] = replacement = FileItem(new_path, "Catalog")
        item.path = replacement.path

    def replace_source(self, old_path: str, new_path: str) -> None:
        with self._lock:
            item = self._find(old_path)
            if item is None or not self._editable() or _norm(new_path) == old_path:
                return
            if not self._is_catalog_file(new_path):
                self.notify("اختر ملف PDF أو Excel أو CSV / Choose a PDF, Excel or CSV file", title=os.path.basename(new_path))
                return
            global_catalog_cache.remove(old_path)
            self._requests.pop(old_path, None)
            self._point_to(item, new_path)
            self._files_changed()
            self._inspect([_norm(new_path)])
        self.changed()

    # ---- Optimization ------------------------------------------------------------------------------
    def run(self) -> None:
        with self._lock:
            if self.running or self.waiting or self.reviewing is not None:
                return
            valid, reason = self.model.validate(self.output_dir)
            if not valid:
                self.notify(reason)
                return
            catalogs = [item for item in self.model.files if item.category == "Catalog"]
            pending = []
            for item in catalogs:
                if item.path in self._requests:
                    pending.append(item.path)
                elif item.diagnostic_status == "failed" and item.catalog_result is None:
                    continue  # shown in the gate as a catalog without valid items
                elif item.catalog_result is not None and item.catalog_result.dataframe.empty:
                    continue  # nothing to validate; also blocked by the gate
                elif validate_cached_catalog(item.catalog_result, item.path) is None:
                    item.catalog_result = None
                    item.acknowledged_token = None
                    pending.append(item.path)
            if pending:
                self.waiting = True
                self.status = "⏳ جاري انتظار قراءة الكتالوجات... / Waiting for catalog inspection..."
                self._inspect(pending)
            else:
                rows = [self._gate_row(item) for item in catalogs]
                if any(row["needsConfirmation"] for row in rows):
                    self.gate = rows
                    self.status = ""
                else:
                    self._start({row["token"] for row in rows})
        self.changed()

    def _gate_row(self, item) -> dict:
        result = item.catalog_result
        if result is None:
            return {
                "path": item.path, "name": item.filename, "accepted": 0, "issues": 0, "unmapped": 0,
                "status": "failed", "summary": item.diagnostic_summary, "token": "", "needsConfirmation": True,
            }
        issues = sum(not issue.resolved for issue in result.review_issues)
        unmapped = result.diagnostics.unresolved_region_count
        token = result.acknowledgment_token
        return {
            "path": item.path, "name": item.filename, "accepted": len(result.dataframe), "issues": issues,
            "unmapped": unmapped, "status": result.diagnostics.status, "summary": result.diagnostics.summary(),
            "token": token,
            # Same rule as app_gui: a list is confirmed once, and again whenever its contents change
            "needsConfirmation": item.acknowledged_token != token or result.dataframe.empty,
        }

    def cancel_gate(self) -> None:
        with self._lock:
            self.gate = None
        self.changed()

    def proceed(self, tokens: List[str]) -> None:
        """Starts the run once the user accepts exactly the catalog contents that the gate displayed."""
        with self._lock:
            if self.gate is None or self.running or self.waiting or self.reviewing is not None:
                return
            catalogs = [item for item in self.model.files if item.category == "Catalog"]
            rows = [self._gate_row(item) for item in catalogs]
            if any(row["accepted"] == 0 for row in rows):
                self.notify("لا يمكن المتابعة: يوجد كتالوج بدون أصناف صالحة / Blocked: a catalog has 0 valid items")
                return
            shown = set(tokens or [])
            self.gate = None
            if shown != {row["token"] for row in rows} or any(
                validate_cached_catalog(item.catalog_result, item.path) is None for item in catalogs
            ):
                self.notify("تغيرت الكتالوجات؛ راجع الملخص مرة أخرى / Catalogs changed; run again and review the summary")
            else:
                for item, row in zip(catalogs, rows):
                    item.acknowledged_token = row["token"]
                self._start(shown)
        self.changed()

    def _start(self, tokens: set) -> None:
        catalogs = [item for item in self.model.files if item.category == "Catalog"]
        averages = self.model.get_avg_discounts_files()
        self.running = True
        self.progress = 0.0
        self.report_path = None
        self.kpis = None
        self.status = "جاري بدء محرك التوزيع... / Initializing engine..."
        self.bridge = ProcurementEngineBridge()
        self.bridge.start(
            order_files=self.model.get_order_files(),
            catalog_files=[item.path for item in catalogs],
            output_dir=self.output_dir,
            avg_discounts_file=averages[0] if averages else None,
            catalog_cache={item.path: item.catalog_result for item in catalogs},
            accepted_partial_tokens=tokens,
        )
        threading.Thread(target=self._follow_run, args=(self.bridge,), name="RunFollower", daemon=True).start()

    def _follow_run(self, bridge: ProcurementEngineBridge) -> None:
        while True:
            message = bridge.get_message(block=True, timeout=0.5)
            if message is None:
                if bridge.is_running:
                    continue
                message = bridge.get_message() or ("ERROR", "The engine stopped without a result", "")
            tag = message[0]
            if tag == "PROGRESS":
                with self._lock:
                    self.progress = max(0.0, min(1.0, _number(message[1])))
                    self.status = str(message[2])
                self.changed()
                continue
            details = str(message[2]) if tag == "ERROR" and len(message) > 2 else ""
            with self._lock:
                self.running = False
                if tag == "DONE":
                    self._finish(message[1] if isinstance(message[1], dict) else {})
                else:
                    self.progress = 0.0
                    self.status = f"✕ فشلت العملية / Optimization failed: {message[1]}"
            self.changed()
            if tag != "DONE":
                self.notify(str(message[1]), title="خطأ في المعالجة / Optimization Error", details=details)
            return

    def _finish(self, results: dict) -> None:
        self.progress = 1.0
        self.status = "✓ اكتملت العملية بنجاح / Completed successfully"
        self.report_path = results.get("report_path") or results.get("arabic_report_path")
        if self.report_path:
            # The pipeline falls back to another folder when the chosen one is not writable
            self.output_dir = os.path.dirname(os.path.abspath(self.report_path))
        kpis = results.get("kpis") or {}
        counts = kpis.get("allocation_counts") or {}
        values = kpis.get("allocation_values") or {}
        average = _number(kpis.get("avg_discount"))
        self.kpis = {
            "total": int(_number(kpis.get("total_items"))),
            "allocated": int(_number(kpis.get("matched_items"))),
            "outOfStock": int(_number(kpis.get("out_of_stock"))),
            "avgDiscount": average * 100 if 0 < average <= 1 else average,
            "totalSavings": _number(kpis.get("total_savings")),
            "warehouses": [
                {"name": name, "count": int(count), "value": _number(values.get(name))}
                for name, count in sorted(counts.items(), key=lambda entry: entry[1], reverse=True)
            ],
        }

    # ---- Updates -------------------------------------------------------------------------------------
    def watch_updates(self) -> None:
        """Checks for a new version, and reports to the page while the updater's status changes."""
        if IS_TEST_BUILD:
            return

        def _watch():
            time.sleep(2)
            self.updater.start_background_check_and_download()
            last = None
            while True:
                current = self._describe_update()
                if current != last:
                    last = current
                    self.changed()
                if current["status"] in ("READY", "ERROR", "NO_UPDATE"):
                    return
                time.sleep(2)

        threading.Thread(target=_watch, name="UpdateWatcher", daemon=True).start()

    def apply_update(self) -> None:
        if self.running or self.reviewing is not None:
            self._editable()
            return
        try:
            self.updater.apply_update()
        except Exception as exc:
            self.notify("تعذر تشغيل المثبت / Could not start the installer", details=str(exc))


class Api:
    """Methods the page can call. pywebview exposes every public name, so state stays underscored."""

    def __init__(self):
        self._window = None
        self._page_ready = False
        self._dialog_open = threading.Lock()
        self._app = WebAppController(self._emit)

    def _emit(self, event: str, payload: Any) -> None:
        if self._window is None or not self._page_ready:
            return
        try:
            self._window.evaluate_js(
                f"window.PharmaUI.receive({json.dumps(event)}, {json.dumps(payload, ensure_ascii=True, default=str)})"
            )
        except Exception as exc:  # the window can close while a worker is reporting
            logger.debug("Page update dropped: %s", exc)

    def _dialog(self, kind: str, multiple: bool = False) -> List[str]:
        """Shows a file or folder dialog on the window's own thread.

        pywebview would show it on the calling thread, which ends right after. WinForms then crashes the
        whole app a few seconds later (NullReferenceException) when dialogs are opened in quick succession.
        """
        import webview
        from System import Action

        if not self._dialog_open.acquire(blocking=False):
            return []
        chosen: List[str] = []

        def show():
            if kind == "folder":
                result = self._window.create_file_dialog(webview.FileDialog.FOLDER)
            else:
                result = self._window.create_file_dialog(
                    webview.FileDialog.OPEN, allow_multiple=multiple,
                    file_types=("Supported files (*.pdf;*.xlsx;*.xls;*.csv)", "All files (*.*)"),
                )
            chosen.extend(str(path) for path in result or ())

        try:
            self._window.native.Invoke(Action(show))
        finally:
            self._dialog_open.release()
        return chosen

    def _on_drop(self, event: dict) -> None:
        paths = [f.get("pywebviewFullPath") for f in event.get("dataTransfer", {}).get("files", [])]
        for path in filter(None, paths):
            if os.path.isdir(path):
                self._app.add_folder(path)
        self._app.add_paths([p for p in paths if p and os.path.isfile(p)])

    def get_state(self):
        self._page_ready = True
        return self._app.snapshot()

    def pick_files(self):
        self._app.add_paths(self._dialog("open", multiple=True))

    def pick_folder(self):
        for folder in self._dialog("folder"):
            self._app.add_folder(folder)

    def choose_output_dir(self):
        for folder in self._dialog("folder"):
            self._app.set_output_dir(folder, check=True)

    def set_output_dir(self, folder):
        self._app.set_output_dir(str(folder), check=True)

    def remove_file(self, path):
        self._app.remove(path)

    def clear_files(self):
        self._app.clear()

    def set_category(self, path, category):
        self._app.set_category(path, category)

    def refresh_catalog(self, path):
        self._app.refresh(path)

    def review_catalog(self, path):
        return self._app.review(path)

    def close_review(self):
        self._app.close_review()

    def replace_reviewed(self):
        for new_path in self._dialog("open"):
            return self._app.replace_reviewed(new_path)

    def _session(self) -> ReviewSession:
        session = self._app.session
        if session is None:
            raise RuntimeError("المراجعة مغلقة / The review is closed")
        return session

    def review_issue(self, source_id):
        return self._session().issue(source_id)

    def review_page(self, page, source_id=""):
        return self._session().page(page, source_id)

    def review_validate(self, fields):
        return self._session().validate(fields)

    def review_save(self, source_id, page, fields, box=None, answers=None):
        return self._session().save(source_id, page, fields, box, answers)

    def review_exclude(self, source_id):
        return self._session().exclude(source_id)

    def review_revert(self, source_id):
        return self._session().revert(source_id)

    def review_reset(self):
        return self._session().reset()

    def review_preview_mapping(self, table, columns):
        return self._session().preview_mapping(table, columns)

    def review_suggest_mapping(self, table):
        return self._session().suggest_mapping(table)

    def review_apply_mapping(self, table, columns):
        return self._session().apply_mapping(table, columns)

    def review_read_box(self, source_id, page, box=None):
        return self._session().read_box(source_id, page, box)

    def replace_catalog(self, path):
        for new_path in self._dialog("open"):
            self._app.replace_source(path, new_path)

    def get_items(self, path):
        return self._app.items(path)

    def search(self, query, warehouse="", sort="best_match"):
        return self._app.search(str(query), str(warehouse), str(sort))

    def run_optimization(self):
        self._app.run()

    def proceed(self, tokens):
        self._app.proceed(tokens)

    def cancel_gate(self):
        self._app.cancel_gate()

    def open_report(self):
        from app_gui import open_file_externally

        if not open_file_externally(self._app.report_path or ""):
            self._app.notify("تعذر فتح ملف التقرير / Could not open the report")

    def open_folder(self):
        from app_gui import open_folder_externally

        if not open_folder_externally(self._app.report_path or self._app.output_dir):
            self._app.notify("تعذر فتح المجلد / Could not open the folder")

    def open_releases(self):
        webbrowser.open(RELEASES_URL)

    def restart_and_update(self):
        self._app.apply_update()


def page_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "web_ui", "index.html")


def fits_screen(width: int, height: int) -> bool:
    """Whether a window of this size, in scaled units, fits above the taskbar of the main screen."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except (AttributeError, OSError):
        pass  # already set
    area = wintypes.RECT()
    user32.SystemParametersInfoW(0x30, 0, ctypes.byref(area), 0)  # SPI_GETWORKAREA
    scale = user32.GetDpiForSystem() / 96
    return area.right - area.left >= width * scale and area.bottom - area.top >= height * scale


def _readable(error: str) -> str:
    return error.replace("\\\\", "\\")  # paths quoted by a library show every backslash twice


def _exit_now(app: "WebAppController") -> None:
    """Ends the process. Unloading Python takes 5 to 30 s, in which the installer finds the app still running."""
    bridge, session = app.bridge, app.session
    if app.running and bridge is not None and bridge.worker_thread is not None:
        bridge.worker_thread.join(timeout=10)  # it may be writing the report
    if session is not None:
        session._lock.acquire(timeout=5)  # a correction may be on its way to the disk
    for child in multiprocessing.active_children():
        child.terminate()
    logging.shutdown()
    os._exit(0)


def page_port() -> int:
    """The local port for the page: always the same one, so that the saved theme is found again, if it is free.

    When another program or a second copy of this one holds it, the window would load that program's page.
    """
    import socket

    for port in (PAGE_PORT, 0):  # 0: any free port
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                probe.bind(("127.0.0.1", port))
                return probe.getsockname()[1]
            except OSError:
                continue
    raise OSError("No free local port")


def create_window(api: Api, **options):
    import webview
    from webview.dom import DOMEventHandler

    window = webview.create_window(
        f"نظام المشتريات الصيدلانية v{APP_VERSION} / Egyptian Pharma Procurement Optimizer",
        url=page_path(), js_api=api, width=1280, height=820, min_size=(980, 600), text_select=True, **options,
    )
    api._window = window

    def _accept_drops():
        window.dom.document.events.drop += DOMEventHandler(api._on_drop, prevent_default=True)

    window.events.loaded += _accept_drops
    if not options.get("hidden") and not fits_screen(1280, 820):
        window.events.shown += lambda: window.maximize()  # maximized=True is ignored at creation
    return window


def run_self_test() -> int:
    """Loads the page in a hidden window and reads the bundled PDF through it. Returns an exit code."""
    import tempfile

    import webview

    outcome = {"code": 1, "message": "The page did not load"}
    fixture = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tests", "fixtures", "hayah_shibin.pdf")
    api = Api()
    api._app.set_output_dir(tempfile.gettempdir())
    window = create_window(api, hidden=True)

    def _wait(condition, seconds):
        deadline = time.time() + seconds
        while not condition():
            if time.time() > deadline:
                return False
            time.sleep(0.2)
        return True

    def _check():
        try:
            if not _wait(lambda: api._page_ready, 30):
                return
            api._app.add_paths([fixture])
            _wait(lambda: not api._app._requests, 120)
            item = api._app._find(_norm(fixture))
            count = item.item_count if item else None
            shown = _wait(lambda: str(count) in (window.evaluate_js(
                "document.querySelector('.file-status') ? document.querySelector('.file-status').textContent : ''"
            ) or ""), 10)
            outcome.update(code=0 if count == 571 and shown else 1, message=f"items={count} shown={shown}")
        except Exception as exc:
            outcome["message"] = repr(exc)
        finally:
            window.destroy()

    webview.start(_check, gui="edgechromium", private_mode=True)
    _shutdown_child_workers()
    print(f"[SELF-TEST] {outcome['message']}")
    return outcome["code"]


def _can_show_page() -> bool:
    """False where WebView2 or .NET is missing; pywebview would then use Internet Explorer, which cannot show the page."""
    try:
        from webview.platforms import winforms
        return bool(winforms.is_chromium)
    except Exception:
        logger.exception("The modern window is not available")
        return False


def main() -> None:
    if any(arg.startswith("--") for arg in sys.argv[1:]) or not _can_show_page():
        import app_gui  # --classic, its command-line options, or a PC without WebView2
        app_gui.main()
        return
    import webview

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    if IS_TEST_BUILD:
        updater_module.APP_MUTEX_NAME = f"{TEST_BUILD_NAME}_AppMutex"
    acquire_app_mutex()
    api = Api()
    create_window(api)
    api._app.watch_updates()
    profile = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "EgyptianPharmaOptimizer", "webview")
    try:
        webview.start(gui="edgechromium", private_mode=False, storage_path=profile, http_port=page_port())
    finally:
        _shutdown_child_workers()
    _exit_now(api._app)


if __name__ == "__main__":
    multiprocessing.freeze_support()
    if "--review-worker" in sys.argv:  # started by src.box_ocr_service in the packaged app
        from src.box_ocr_service import run_review_worker_stdio
        run_review_worker_stdio()
        sys.exit(0)
    if "--self-test" in sys.argv:
        sys.exit(run_self_test())
    main()
