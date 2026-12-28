# -*- coding: utf-8 -*-
"""Review & Fix for the modern window: one open catalog, its flagged rows, and the user's corrections.

Follows the rules of app_gui.CatalogReviewWindow. CatalogCorrectionService saves every action to disk at once.
Boxes cross to the page as fractions of the displayed page: [left, top, right, bottom], each 0 to 1.
"""
from __future__ import annotations

import base64
import io
import math
import multiprocessing
import os
import re
import threading
from collections import OrderedDict
from typing import Any, Dict, List, Optional

import pymupdf

from src.catalog_corrections import has_persisted_corrections, reset_corrections, wire_catalog_correction_service
from src.catalog_diagnostics import explain_rejection_reason
from src.catalog_reader import MAX_APPROVED_CATALOG_PRICE, MAX_AUTO_PDF_PRICE, validate_catalog_item
from src.catalog_service import (
    ONLY_OPEN_ROWS, SKIPPED_ROWS, CatalogCorrectionService, extract_numeric, is_header_text, re_is_pure_num, read_cell_text,
)
from src.catalog_text import is_name_column_reversed
from src.controller import global_catalog_cache
from src.pipeline import validate_cached_catalog

wire_catalog_correction_service()

FIELDS = ("item_name", "base_price", "discount_rate", "stock_status")
PAGE_SCALE = 2.4  # of the preview worker's 520 px: about the 150 DPI it renders at
MAX_CACHED_PAGES = 6
MAX_PREVIEW_ROWS = 300
STATUS = {
    "automatic_recovery": "recovered", "manual_correction": "corrected", "manual_exclusion": "excluded",
}


def read_base_result(path: str, connection) -> None:
    """Child process: parses the catalog without corrections; parsing would freeze the page in the app process."""
    with connection:
        try:
            service = CatalogCorrectionService(path)
            service.get_refreshed_catalog_result()  # also keeps the corrected list in the disk cache
            connection.send((service._base_catalog_result, None))
        except Exception as exc:
            connection.send((None, str(exc)))


def _finite(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _has_arabic(text: str) -> bool:
    return bool(re.search(r"[\u0621-\u064a\ufb50-\ufdff\ufe70-\ufefc]", text))


def _cells(issue, column_reversed: bool = False) -> List[str]:
    cells = []
    for cell in issue.raw_cells or []:
        # A region holds whole rows
        parts = cell if isinstance(cell, (list, tuple)) else [cell]
        cells.append(" ".join(" ".join(str(part).split()) for part in parts if part is not None).strip())
    return [read_cell_text(cell, column_reversed) if _has_arabic(cell) else cell for cell in cells]


def _is_region(issue) -> bool:
    return bool(issue.is_region_level or (issue.identity and issue.identity.is_region_issue))


def _explain_error(error: str) -> str:
    if "price" in error:
        return f"السعر غير صالح: يجب أن يكون أكبر من 0 وحتى {MAX_APPROVED_CATALOG_PRICE:,.0f} / Enter a price above 0, up to {MAX_APPROVED_CATALOG_PRICE:,.0f}"
    if "discount" in error:
        return "الخصم غير صالح: من 0 إلى 85% / Enter a discount from 0 to 85%"
    if error in ("missing_item_name", "empty_item_name", "name_too_short"):
        return "اكتب اسم الصنف / Enter the medicine name"
    return f"اسم الصنف غير مقبول / The name was not accepted ({error})"


class ReviewSession:
    def __init__(self, path: str, base_result=None):
        self.path = path
        self.changed = False
        self.service = CatalogCorrectionService(path)
        if base_result is not None:
            self.service._base_catalog_result = base_result
        self.result = self.service.get_refreshed_catalog_result()
        self.is_pdf = path.lower().endswith(".pdf")
        self.pages = 1
        if self.is_pdf:
            try:
                with pymupdf.open(path) as document:
                    self.pages = max(1, len(document))
            except Exception:
                self.is_pdf = False
        self._lock = threading.RLock()
        self._pages: "OrderedDict[int, tuple]" = OrderedDict()
        self._reversed: Dict[int, bool] = {}
        self._texts: Dict[str, List[str]] = {}

    @classmethod
    def open(cls, path: str, known=None) -> "ReviewSession":
        """known: the app's current result, which saves reading the file again if no corrections are applied to it."""
        if known is not None and not has_persisted_corrections(path) and validate_cached_catalog(known, path) is not None:
            return cls(path, known)
        context = multiprocessing.get_context("spawn")
        incoming, outgoing = context.Pipe(duplex=False)
        with incoming, outgoing:
            process = context.Process(target=read_base_result, args=(path, outgoing), name="ReviewReader", daemon=True)
            process.start()
            outgoing.close()
            try:
                if not incoming.poll(180):
                    raise TimeoutError("PDF reader stopped responding")
                base, error = incoming.recv()
            except EOFError:
                raise RuntimeError("PDF reader stopped") from None
            finally:
                process.join(timeout=2)
                if process.is_alive():
                    process.terminate()
        if base is None:
            raise RuntimeError(error or "No catalog result")
        return cls(path, base)

    def _all_rows(self):
        diagnostics = self.result.diagnostics
        return [row for page in (diagnostics.pages if diagnostics else []) for group in page.groups for row in group.rows]

    def _read_cells(self, issue) -> List[str]:
        """The row's cells with Arabic in reading order; the whole table settles the direction of unclear words."""
        texts = self._texts.get(issue.source_id)
        if texts is None:
            table = issue.identity.table if issue.identity else 0
            if table not in self._reversed:
                sample = [str(cell) for row in self._all_rows() if row.table == table for cell in row.raw_cells
                          if isinstance(cell, str) and _has_arabic(cell)][:200]
                self._reversed[table] = is_name_column_reversed(sample)
            texts = self._texts[issue.source_id] = _cells(issue, self._reversed[table])
        return texts

    # ---- What the page shows -----------------------------------------------------------------------
    def state(self) -> dict:
        issues = self.result.review_issues
        reasons: Dict[str, str] = {}
        rows = []
        for issue in issues:
            code = issue.rejection_reason or ""
            reasons.setdefault(code, explain_rejection_reason(code))
            identity = issue.identity
            rows.append({
                "id": issue.source_id,
                "page": identity.page if identity else 1,
                "table": identity.table if identity else 0,
                "row": None if _is_region(issue) or not identity else str(identity.row),
                "status": STATUS.get(issue.provenance, "fixed") if issue.resolved else "open",
                "reason": code,
                "text": " | ".join(text for text in self._read_cells(issue) if text)[:120],
            })
        resolved = [issue.provenance for issue in issues if issue.resolved]
        return {
            "path": self.path,
            "name": os.path.basename(self.path),
            "isPdf": self.is_pdf,
            "pages": self.pages,
            "accepted": len(self.result.dataframe),
            "recovered": resolved.count("automatic_recovery"),
            "corrected": resolved.count("manual_correction"),
            "excluded": resolved.count("manual_exclusion"),
            "unresolved": len(issues) - len(resolved),
            "issues": rows,
            "reasons": reasons,
        }

    def _issue(self, source_id: str):
        issue = self.result.issues_by_source_id.get(source_id)
        return issue or next((i for i in self.result.review_issues if i.source_id == source_id), None)

    @staticmethod
    def _box(issue):
        return issue.bbox or (issue.identity.bbox if issue.identity else None)

    def issue(self, source_id: str) -> Optional[dict]:
        issue = self._issue(source_id)
        if issue is None:
            return None
        item = issue.item or {}
        reason = issue.rejection_reason or ""
        name = str(item.get("item_name") or "")
        if not name and issue.raw_cells and not _is_region(issue):
            for text in self._read_cells(issue):
                if len(text) >= 2 and not re_is_pure_num(text) and not is_header_text(text):
                    name = text
                    break
        # A rejected price or discount is left blank so that it is typed from the page, not just accepted
        price = None if "price" in reason else _finite(item.get("base_price"))
        rate = None if "discount" in reason else _finite(item.get("discount_rate"))
        return {
            "id": issue.source_id,
            "page": issue.identity.page if issue.identity else 1,
            "table": issue.identity.table if issue.identity else 0,
            "isRegion": _is_region(issue),
            "hasBox": bool(self._box(issue)),
            "cells": self._read_cells(issue),
            "explanation": issue.plain_explanation,
            "name": name,
            "price": "" if price is None else f"{price:.10g}",
            "discount": "" if rate is None else f"{rate * 100:g}",
            "inStock": bool(item.get("stock_status", True)),
        }

    def page(self, number: int, source_id: str = "") -> dict:
        """The page image, and where the selected row is on it."""
        number = max(1, min(int(number), self.pages))
        if not self.is_pdf:
            return {"page": number, "image": "", "box": None}
        with self._lock:
            shown = self._pages.get(number)
            if shown is None:
                shown = self._render(number)
                self._pages[number] = shown
                while len(self._pages) > MAX_CACHED_PAGES:
                    self._pages.popitem(last=False)
            else:
                self._pages.move_to_end(number)
        image, rect, inverse = shown
        issue = self._issue(source_id) if source_id else None
        box = self._box(issue) if issue is not None and issue.identity and issue.identity.page == number else None
        return {"page": number, "image": image, "box": self._to_page(box, rect, inverse) if box else None}

    def _render(self, number: int) -> tuple:
        from PIL import Image
        from src.box_ocr_service import get_review_process_worker

        status, payload = get_review_process_worker().call(
            ("preview", (self.path, number, None), None, "#DC2626", PAGE_SCALE, 1.0)
        )
        if status != "ok" or not payload[1]:
            raise RuntimeError(f"Could not show page {number}: {payload if status != 'ok' else 'no image'}")
        size, pixels, info = payload[:3]
        buffer = io.BytesIO()
        Image.frombytes("RGB", size, pixels).save(buffer, "JPEG", quality=88)
        image = "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
        return image, pymupdf.Rect(info["pdf_page_rect"]), pymupdf.Matrix(*info["pdf_inverse_rotation"])

    @staticmethod
    def _to_page(box, rect, inverse) -> List[float]:
        shown = (pymupdf.Rect(box[:4]).normalize() * ~inverse) & rect
        return [
            (shown.x0 - rect.x0) / rect.width, (shown.y0 - rect.y0) / rect.height,
            (shown.x1 - rect.x0) / rect.width, (shown.y1 - rect.y0) / rect.height,
        ]

    def _to_pdf(self, number: int, box: List[float]) -> Optional[List[float]]:
        """The source coordinates of a box that the user drew on a displayed page."""
        self.page(number)
        with self._lock:
            _, rect, inverse = self._pages[number]
        left, top, right, bottom = (min(1.0, max(0.0, float(value))) for value in box)
        drawn = pymupdf.Rect(
            rect.x0 + left * rect.width, rect.y0 + top * rect.height,
            rect.x0 + right * rect.width, rect.y0 + bottom * rect.height,
        )
        return None if drawn.is_empty else list(drawn * inverse)

    # ---- Corrections -------------------------------------------------------------------------------
    def _candidate(self, fields: dict) -> dict:
        from src.box_ocr_parser import normalize_numeric

        raw_price = str(fields.get("price") or "").strip()
        raw_discount = str(fields.get("discount") or "").strip()
        discount: Any = None
        if raw_discount:
            try:
                discount = float(normalize_numeric(raw_discount).removesuffix("%")) / 100.0
            except ValueError:
                discount = raw_discount
        price = extract_numeric(raw_price)  # "12,250" is 12250.0
        return {
            "warehouse_name": self.service.warehouse_name,
            "item_name": str(fields.get("name") or "").strip(),
            "base_price": price if price is not None else (raw_price or None),
            "discount_rate": discount,
            "stock_status": bool(fields.get("inStock", True)),
        }

    def validate(self, fields: dict) -> str:
        """Why the typed fields cannot be saved, or ''."""
        # High prices are valid here; save() asks the pharmacist to confirm them
        valid, error = validate_catalog_item(self._candidate(fields), allow_high_price=True)
        return "" if valid else _explain_error(str(error))

    def save(self, source_id: str, page: int, fields: dict, box=None, answers: Optional[dict] = None) -> dict:
        """Saves a correction. Returns {"state"}, {"error"}, or {"ask"} when the user must confirm a value first."""
        answers = answers or {}
        with self._lock:
            issue = self._issue(source_id)
            if issue is None:
                return {"error": "اختر صفاً من القائمة أولاً / Select a row first"}
            if issue.identity and issue.identity.page != page:
                return {"error": "ارجع إلى صفحة الصف المحدد قبل الحفظ / Return to the selected row's page before saving"}
            error = self.validate(fields)
            if error:
                return {"error": error}
            candidate = self._candidate(fields)

            rate = candidate["discount_rate"]
            if isinstance(rate, float) and 0.0 < rate < 0.01 and round(rate * 10000, 6) <= 85:
                typed, meant = round(rate * 100, 6), round(rate * 10000, 6)
                if answers.get("discount") not in (typed, meant):
                    return {"ask": "discount", "typed": typed, "meant": meant}
                candidate["discount_rate"] = round(answers["discount"] / 100, 8)

            price = float(candidate["base_price"])
            high_price = price >= MAX_AUTO_PDF_PRICE
            if high_price and answers.get("price") != price:
                return {"ask": "price", "price": price}

            try:
                if _is_region(issue):
                    drawn = self._to_pdf(page, box) if box else None
                    if not drawn:
                        return {"error": "ارسم مستطيلاً حول صف واحد داخل المنطقة أولاً / Draw a box around one row inside the region first"}
                    self.result = self.service.apply_region_row_correction(
                        issue, drawn, candidate, allow_high_price=high_price)
                else:
                    self.result = self.service.apply_field_correction(
                        source_id, candidate, allow_high_price=high_price)
            except ValueError as exc:
                return {"error": str(exc)}
            self.changed = True
            return {"state": self.state()}

    def exclude(self, source_id: str) -> dict:
        return self._change(self.service.exclude_row, source_id)

    def revert(self, source_id: str) -> dict:
        if source_id not in self.service._field_corrections and source_id not in self.service._excluded_rows:
            for mapping in self.service._table_mappings.values():  # the row was filled by a column mapping
                if mapping.get(ONLY_OPEN_ROWS):
                    mapping[SKIPPED_ROWS] = sorted({*mapping.get(SKIPPED_ROWS, ()), source_id})
        return self._change(self.service.revert_correction, source_id)

    def reset(self) -> dict:
        """Deletes the saved corrections. The service's own reset parses the file again, which freezes the page."""
        with self._lock:
            reset_corrections(self.path)
            if has_persisted_corrections(self.path):
                return {"error": "تعذر حذف التصحيحات المحفوظة / The saved corrections could not be deleted"}
            global_catalog_cache.remove(self.path)
            base = self.service._base_catalog_result
            self.service = CatalogCorrectionService(self.path)
            self.service._base_catalog_result = base
            return self._change(self.service.get_refreshed_catalog_result)

    def _change(self, action, *args) -> dict:
        with self._lock:
            self.result = action(*args)
            self.changed = True
            return {"state": self.state()}

    # ---- Column mapping ----------------------------------------------------------------------------
    @staticmethod
    def _mapping(columns: dict) -> Dict[str, int]:
        return {key: int(columns[key]) for key in FIELDS if str(columns.get(key, "")).strip().isdecimal()}

    @staticmethod
    def _mapping_error(mapping: Dict[str, int]) -> str:
        if "item_name" not in mapping or "base_price" not in mapping:
            return "حدد عمود الاسم وعمود السعر / Enter the name and price columns"
        if len(set(mapping.values())) < len(mapping):
            return "لا يمكن استخدام نفس العمود لحقلين / Two fields cannot use the same column"
        return ""

    def _fillable(self) -> set:
        """Rows a mapping may fill: those the import rejected and nobody has corrected or excluded by hand."""
        base = self.service._base_catalog_result
        if base.review_issues:
            rows = {i.source_id for i in base.review_issues if not i.resolved and not _is_region(i)}
        else:
            rows = {row.source_id for row in self._all_rows() if row.outcome != "accepted" and not row.is_region_issue}
        return rows - set(self.service._field_corrections) - set(self.service._excluded_rows)

    def preview_mapping(self, table: int, columns: dict) -> dict:
        mapping = self._mapping(columns)
        fillable = self._fillable()
        records = [r for r in self.service.preview_table_column_mapping(int(table), mapping) if r["source_id"] in fillable]
        error = self._mapping_error(mapping)
        if not records:
            error = "لا توجد صفوف للمراجعة في هذا الجدول / No rows need review in this table"
        rows = []
        for record in records[:MAX_PREVIEW_ROWS]:
            candidate = record["candidate"]
            rate = _finite(candidate.get("discount_rate"))
            price = extract_numeric(candidate.get("base_price"))
            problem = "" if record["valid"] else _explain_error(str(record["validation_error"] or ""))
            if problem and "price" in record["validation_error"] and MAX_AUTO_PDF_PRICE <= (price or 0) <= MAX_APPROVED_CATALOG_PRICE:
                problem = "سعر مرتفع: أكّده من الصف نفسه / High price: confirm it in the row itself"
            rows.append({
                "id": record["source_id"],
                "name": str(candidate.get("item_name") or ""),
                "price": price,
                "discount": None if rate is None else round(rate * 100, 2),
                "error": problem,
            })
        valid = 0 if error else sum(bool(record["valid"]) for record in records)
        return {"rows": rows, "total": len(records), "valid": valid, "error": error}

    def apply_mapping(self, table: int, columns: dict) -> dict:
        """Fills rows that still need review. Accepted items stay as they are, whatever the columns."""
        mapping = self._mapping(columns)
        error = self._mapping_error(mapping)
        if error:
            return {"error": error}
        return self._change(self.service.apply_table_column_mapping, int(table), {**mapping, ONLY_OPEN_ROWS: True})

    def suggest_mapping(self, table: int) -> dict:
        """The columns that give the prices and discounts already accepted from this table; blank when unclear."""
        frame = self.result.dataframe
        known = {
            (float(price), round(float(rate), 4))
            for price, rate in zip(frame["base_price"], frame["discount_rate"]) if rate is not None and rate == rate
        }
        rows = [row.raw_cells for row in self._all_rows() if row.table == int(table) and row.outcome == "accepted"][:40]
        width = min(max((len(row) for row in rows), default=0), 10)
        best, columns = 0, {}
        for price in range(width):
            for rate in range(width):
                if price == rate:
                    continue
                read = self.service._map_table_rows(rows, {"base_price": price, "discount_rate": rate})
                score = sum(
                    isinstance(c["discount_rate"], float)
                    and (extract_numeric(c["base_price"]), round(c["discount_rate"], 4)) in known for c in read
                )
                if score > best:
                    best, columns = score, {"base_price": price, "discount_rate": rate}
        if best < max(3, len(rows) * 0.6):
            return {}
        letters = {
            n: sum(len(re.findall(r"[^\W\d_]", str(row[n] or ""))) for row in rows if n < len(row))
            for n in range(width) if n not in columns.values()
        }
        if letters and max(letters.values()):
            columns["item_name"] = max(letters, key=letters.get)
        return columns

    # ---- Reading a box with OCR ----------------------------------------------------------------------
    def read_box(self, source_id: str, page: int, box=None) -> dict:
        """Suggests field values from the drawn box, or from the selected row. Nothing is saved."""
        from src.box_ocr_service import get_review_process_worker

        if not self.is_pdf:
            return {"error": "القراءة متاحة لملفات PDF فقط / Reading a box works for PDF files only"}
        issue = self._issue(source_id) if source_id else None
        on_page = issue is not None and issue.identity is not None and issue.identity.page == page
        row_box = self._box(issue) if on_page else None
        crop = self._to_pdf(page, box) if box else row_box
        if not crop:
            return {"error": "حدد صفاً أو ارسم مستطيلاً على الصفحة / Select a row, or draw a box on the page"}
        roles = {}
        if on_page and issue.validation_results.get("verified_column_roles") and issue.column_bounds:
            roles = {role: (x0, crop[1], x1, crop[3]) for role, (x0, x1) in issue.column_bounds.items()}
        status, payload = get_review_process_worker().call((
            "ocr", self.path, page - 1, tuple(crop), roles, self.result.fingerprint,
            os.environ.get("EPO_FORCE_RAPID_FALLBACK"),
        ))
        if status != "ok":
            return {"error": str(payload)}
        outcome, current = payload
        if not current:
            return {"error": "تغير الملف منذ فتحه. أغلق المراجعة وافتحها مرة أخرى / The file changed. Close and reopen the review"}
        if not outcome["ok"]:
            return {"error": outcome["error"]}
        parsed = outcome["parse"]
        return {
            "backend": outcome["backend"],
            "name": parsed.name or "",
            "price": "" if parsed.price is None else f"{parsed.price:.10g}",
            "discount": "" if parsed.discount_percent is None else f"{parsed.discount_percent:g}",
            "notes": list(parsed.notes),
            # Text from elsewhere on the page must not fill in the selected row
            "usable": bool(row_box and pymupdf.Rect(row_box).contains(pymupdf.Rect(crop))),
        }
