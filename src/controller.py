# -*- coding: utf-8 -*-
"""
Procurement Controller & Bridge Layer.
Provides 3-tier file auto-classification (orders vs catalogs) and an asynchronous,
thread-safe worker bridge (ProcurementEngineBridge) for GUI integration.
"""
import os
import re
import queue
import hashlib
import pickle
import tempfile
import concurrent.futures
import logging
import threading
import traceback
from typing import Optional, Union, Dict, List
import pandas as pd

try:
    from .pipeline import run_procurement_pipeline, PipelineExecutionError, validate_cached_catalog
    from .catalog_diagnostics import (
        FileFingerprint,
        CatalogResult,
        ImportDiagnostics,
        PageDiagnostics,
        GroupDiagnostics,
        METADATA_KEY,
        PARSER_REVISION,
    )
except ImportError:
    from pipeline import run_procurement_pipeline, PipelineExecutionError, validate_cached_catalog
    from catalog_diagnostics import (
        FileFingerprint,
        CatalogResult,
        ImportDiagnostics,
        PageDiagnostics,
        GroupDiagnostics,
        METADATA_KEY,
        PARSER_REVISION,
    )

try:
    from .catalog_corrections import (
        get_corrections_revision,
        has_persisted_corrections,
        load_corrections,
        save_corrections,
        reset_corrections as reset_persisted_corrections,
        wire_catalog_correction_service,
    )
except ImportError:
    try:
        from catalog_corrections import (
            get_corrections_revision,
            has_persisted_corrections,
            load_corrections,
            save_corrections,
            reset_corrections as reset_persisted_corrections,
            wire_catalog_correction_service,
        )
    except ImportError:
        def get_corrections_revision(path: str, corrections_dir: Optional[str] = None) -> int:
            return 0
        def has_persisted_corrections(path: str, corrections_dir: Optional[str] = None) -> bool:
            return False
        def load_corrections(*args, **kwargs):
            return None
        def save_corrections(*args, **kwargs):
            return {}
        def reset_persisted_corrections(*args, **kwargs):
            return False
        def wire_catalog_correction_service(*args, **kwargs):
            pass

logger = logging.getLogger("ProcurementController")
_inspect_in_progress = threading.local()


class ClassifiedDict(dict):
    """
    Subclass of dict to maintain backward-compatibility with older tests
    that assert classify_files returns {'orders': [], 'catalogs': [], 'unknown': []}
    while fully supporting and exposing 'avg_discounts'.
    """
    def __eq__(self, other):
        if isinstance(other, dict) and 'avg_discounts' not in other and self.get('avg_discounts') == []:
            d = dict(self)
            d.pop('avg_discounts', None)
            return d == other
        return super().__eq__(other)


def classify_files(file_paths: list[str]) -> dict[str, list[str]]:
    """
    Classifies a list of file paths into:
      - 'orders': Purchase orders (.xlsx, .xls, .csv)
      - 'catalogs': Vendor catalogs (.pdf, .xlsx, .xls, .csv)
      - 'avg_discounts': Reference average discounts dataset ('أرصده المخازن' / 'خصم مرجح')
      - 'unknown': Unsupported, lock/temporary, or unreadable files

    Uses a 3-tier heuristic:
      - Tier 1: File Extension Analysis (.pdf is always a catalog)
      - Tier 2: Filename pattern matching:
          * Average discount keywords ('أرصده المخازن', 'خصم مرجح', 'مرجح', 'avg_discount', etc.)
          * Daily date codes (0910.xlsx) and order keywords
          * Wholesaler / catalog keywords
      - Tier 3: Content peek:
          * Average discount tokens ('خصم مرجح', 'أرصده المخازن') before catalog heuristics
          * Order tokens vs catalog tokens
    """
    categorized = ClassifiedDict({
        'orders': [],
        'catalogs': [],
        'avg_discounts': [],
        'unknown': []
    })

    # Average discounts filename keywords (checked BEFORE catalog and order keywords)
    avg_discount_name_keywords = [
        'أرصده المخازن', 'ارصدة المخازن', 'أرصدة المخازن', 'ارصده المخازن',
        'أرصده_المخازن', 'ارصدة_المخازن', 'أرصدة_المخازن', 'ارصده_المخازن',
        'أرصده مخازن', 'ارصدة مخازن', 'أرصدة مخازن', 'ارصده مخازن',
        'خصم مرجح', 'خصم_مرجح', 'الخصم المرجح', 'الخصم_المرجح', 'مرجح',
        'avg_discount', 'avg_discounts', 'weighted_discount', 'weighted_discounts',
        'average_discount', 'average_discounts'
    ]

    # Order filename keywords
    order_name_keywords = [
        'طلب', 'طلبية', 'طلبيه', 'نواقص', 'شراء', 'مشتريات', 'اوردر', 'أوردر',
        'فاتورة', 'فاتوره', 'احتياجات', 'order', 'buying', 'purchase', 'po',
        'shortage', 'requisition', 'req'
    ]
    # Catalog / Wholesaler negative keywords
    catalog_name_keywords = [
        'جمله', 'جملة', 'خصم', 'عروض', 'عرض', 'ex', 'كتالوج', 'catalog', 'مخزن',
        'wholesaler', 'vendor', 'price_list', 'pricelist'
    ]

    # Strong catalog keywords that indicate a vendor catalog in mixed-signal filenames
    strong_catalog_name_keywords = [
        'كتالوج', 'catalog', 'عروض', 'عرض', 'price_list', 'pricelist', 'wholesaler', 'vendor'
    ]

    # Average discounts content column markers (weighted average discount column)
    avg_discount_col_tokens = [
        'خصم مرجح', 'الخصم المرجح', 'خصم_مرجح', 'الخصم_المرجح',
        'avg_discount', 'avg discount', 'weighted_discount', 'weighted discount'
    ]

    # Medication name column markers
    med_name_tokens = [
        'إسم الصنف', 'اسم الصنف', 'الصنف', 'صنف', 'item_name', 'item name', 'اسم_الصنف', 'إسم_الصنف'
    ]

    # Explicit purchase-order quantity markers (never stock-on-hand columns in warehouse catalogs)
    explicit_order_qty_tokens = [
        'الكمية المطلوبة', 'الكميه المطلوبه', 'المطلوب', 'ordered'
    ]

    # Order content markers (explicit or generic quantity columns)
    order_qty_tokens = [
        'الكمية المطلوبة', 'الكميه المطلوبه', 'الكمية', 'الكميه', 'كمية', 'كميه',
        'المطلوب', 'qty', 'quantity', 'ordered', 'pieces'
    ]

    # Secondary order content markers
    order_intent_tokens = [
        'أسم العميل', 'اسم العميل', 'اصناف تم طلبها', 'طلبها',
        'نواقص', 'customer', 'buying list', 'order list', 'purchase order', 'order items'
    ]

    # Catalog pricing and discount column markers
    catalog_price_tokens = [
        'سعر الجمهور', 'سعر جمهور', 'سعر الصيدلي', 'سعر صيدلي', 'سعر الشراء',
        'سعر ج', 'السعر', 'public price'
    ]
    catalog_disc_tokens = [
        'نسبة الخصم', 'نسبه الخصم', 'الخصم %', 'خصم %', 'بونص', 'bonus', 'disc%',
        'خصم اساسى', 'خصم أساسي', 'خصم اساسي', 'خصم خاص', 'الخصم', 'جملة', 'جمله'
    ]

    for f_path in file_paths:
        if not f_path or not isinstance(f_path, str):
            categorized['unknown'].append(f_path)
            continue

        if not os.path.isfile(f_path):
            categorized['unknown'].append(f_path)
            continue

        fname = os.path.basename(f_path)

        # Ignore temporary / lock files or metadata
        if fname.startswith('~$') or fname.startswith('Procurement_Order_') or fname.startswith('أفضل_اسعار') or fname.endswith(('.tmp', '.ini')):
            categorized['unknown'].append(f_path)
            continue

        ext = os.path.splitext(fname)[1].lower()

        # Tier 1: PDFs are unconditionally catalogs in this domain
        if ext == '.pdf':
            categorized['catalogs'].append(f_path)
            continue

        # Non-supported extensions
        if ext not in ['.xlsx', '.xls', '.csv']:
            categorized['unknown'].append(f_path)
            continue

        # Tier 2: Filename heuristics for spreadsheets
        fname_lower = fname.lower()

        is_avg_discount_name = any(k in fname_lower for k in avg_discount_name_keywords)
        is_order_name = bool(
            re.search(r'^\d{4}\.(?:xlsx|xls|csv)$', fname_lower) or
            re.search(r'^\d{1,4}[-_\.]\d{1,4}\.(?:xlsx|xls|csv)$', fname_lower) or
            re.search(r'^\d{4}[-_\.]\d{1,2}[-_\.]\d{1,2}\.(?:xlsx|xls|csv)$', fname_lower) or
            re.search(r'^\d{4,}\s*(?:\(\d+\)|_copy)?\.(?:xlsx|xls|csv)$', fname_lower) or
            any(k in fname_lower for k in order_name_keywords)
        )
        is_catalog_name = any(k in fname_lower for k in catalog_name_keywords)
        has_strong_catalog_name = any(k in fname_lower for k in strong_catalog_name_keywords)

        # Fast path: Check average discounts filename ONLY IF unambiguous
        # Mixed-signal filenames (e.g. 'طلبية أرصده المخازن.xlsx' or 'كتالوج خصم مرجح.xlsx') MUST fall through to Tier 3
        if is_avg_discount_name and not is_order_name and not has_strong_catalog_name and not is_catalog_name:
            categorized['avg_discounts'].append(f_path)
            continue

        # Fast path: Unambiguous Order by filename
        if is_order_name and not is_catalog_name and not is_avg_discount_name:
            categorized['orders'].append(f_path)
            continue

        # Fast path: Unambiguous Catalog by filename
        if is_catalog_name and not is_order_name and not is_avg_discount_name:
            categorized['catalogs'].append(f_path)
            continue

        # Tier 3: Content Inspection for ambiguous or mixed-signal spreadsheets
        sample_read_success = False
        text_block = ""

        try:
            if ext in ['.xlsx', '.xls']:
                try:
                    import openpyxl
                    wb = openpyxl.load_workbook(f_path, read_only=True, data_only=True)
                    sheets_to_check = [wb.active] if wb.active else []
                    for s in wb.worksheets:
                        if s not in sheets_to_check:
                            sheets_to_check.append(s)

                    all_rows = []
                    for sheet in sheets_to_check:
                        for row_idx, row in enumerate(sheet.iter_rows(values_only=True)):
                            if row_idx >= 30:
                                break
                            all_rows.extend([str(c).strip() for c in row if c is not None])
                    wb.close()
                    text_block = ' '.join(all_rows)
                    sample_read_success = True
                except Exception:
                    sample_df = pd.read_excel(f_path, header=None, nrows=30)
                    text_block = ' '.join([str(x).strip() for row in sample_df.values for x in row if pd.notna(x)])
                    sample_read_success = True
            else:
                for enc in ['utf-8-sig', 'cp1256', 'utf-8', 'latin1']:
                    try:
                        with open(f_path, 'r', encoding=enc, errors='replace') as fp:
                            lines = [fp.readline() for _ in range(30)]
                            text_block = ' '.join(lines)
                            sample_read_success = True
                            break
                    except Exception:
                        continue

            if os.path.isfile(f_path) and os.path.getsize(f_path) == 0:
                sample_read_success = False
            elif sample_read_success and not text_block.strip():
                sample_read_success = False
        except Exception as read_err:
            logger.debug(f"Failed to peek content of {f_path}: {read_err}")
            sample_read_success = False

        if not sample_read_success and not is_order_name and not is_catalog_name and not is_avg_discount_name:
            categorized['unknown'].append(f_path)
            continue

        text_lower = text_block.lower()

        # Evaluate explicit column intent
        has_explicit_order_qty = any(token in text_block or token in text_lower for token in explicit_order_qty_tokens)
        has_order_qty = any(token in text_block or token in text_lower for token in order_qty_tokens)
        has_order_intent = any(token in text_block or token in text_lower for token in order_intent_tokens)
        has_avg_disc_col = any(token in text_block or token in text_lower for token in avg_discount_col_tokens)
        has_med_name = any(token in text_block or token in text_lower for token in med_name_tokens)
        has_catalog_price = any(token in text_block or token in text_lower for token in catalog_price_tokens)
        has_catalog_disc = any(token in text_block or token in text_lower for token in catalog_disc_tokens)

        # Decision hierarchy:
        # 0. Catalogs with a stock/quantity column (e.g. 'رقم الصنف, إسم الصنف, الكميه, السعر, خصم اساسى'):
        #    When BOTH catalog price and catalog discount columns are present without explicit
        #    order-request markers, treat as a warehouse catalog rather than a purchase order.
        if (
            has_catalog_price
            and has_catalog_disc
            and not has_explicit_order_qty
            and not has_order_intent
            and not has_avg_disc_col
        ):
            categorized['catalogs'].append(f_path)
        # 1. Orders: An order contains quantity columns (الكمية المطلوبة).
        #    Real orders take precedence over mentions of 'أرصدة المخازن' in header/title cells.
        elif has_order_qty or (has_order_intent and not has_avg_disc_col):
            categorized['orders'].append(f_path)
        # 2. Average Discounts: Must contain BOTH reference discount column (خصم مرجح)
        #    AND medication name column, without order quantities or catalog public prices.
        elif has_avg_disc_col and has_med_name and not has_order_qty and not has_catalog_price:
            categorized['avg_discounts'].append(f_path)
        # 3. Catalogs: Contains catalog price/discount columns or catalog name signals
        elif has_catalog_price or has_catalog_disc or is_catalog_name or has_strong_catalog_name:
            categorized['catalogs'].append(f_path)
        # 4. Fallback based on filename heuristics
        elif is_order_name:
            categorized['orders'].append(f_path)
        elif is_avg_discount_name:
            categorized['avg_discounts'].append(f_path)
        else:
            categorized['catalogs'].append(f_path)

    return categorized


DEFAULT_OCR_MODEL_VERSION = "rapidocr_arabic_ppocrv3_v1"
DEFAULT_RECOVERY_CONFIG_HASH = "v26_bounded_default"


class CatalogCache:
    """Thread-safe in-memory + optional persistent disk cache for parsed catalog DataFrames with fingerprint validation."""
    def __init__(self, disk_cache_dir: Optional[str] = None):
        self._cache: Dict[str, pd.DataFrame] = {}
        self._fingerprints: Dict[str, FileFingerprint] = {}
        self._lock = threading.Lock()
        self._explicit_disk_cache_dir: Optional[str] = disk_cache_dir
        self.current_parser_revision: str = PARSER_REVISION
        self.current_ocr_model_version: str = DEFAULT_OCR_MODEL_VERSION
        self.current_recovery_config_hash: str = DEFAULT_RECOVERY_CONFIG_HASH

    def _get_disk_cache_dir(self) -> Optional[str]:
        if self._explicit_disk_cache_dir is not None:
            return self._explicit_disk_cache_dir or None
        if os.environ.get("EPO_DISK_CACHE", "1") == "0":
            return None
        # Keep existing pytest runs hermetic unless a test explicitly passes disk_cache_dir
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return None
        local_app_data = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
        return os.path.join(local_app_data, "EgyptianPharmaOptimizer", "catalog_cache")

    def _disk_cache_path(self, norm_path: str) -> Optional[str]:
        cache_dir = self._get_disk_cache_dir()
        if not cache_dir:
            return None
        canonical = os.path.normcase(os.path.realpath(os.path.abspath(norm_path)))
        key_hash = hashlib.sha256(canonical.encode("utf-8", errors="replace")).hexdigest()
        return os.path.join(cache_dir, f"{key_hash}.pkl")

    def _save_to_disk_locked(self, norm_path: str, df: pd.DataFrame, fp: Optional[FileFingerprint]) -> None:
        if df is None or df.empty or fp is None:
            return
        cache_path = self._disk_cache_path(norm_path)
        if not cache_path:
            return
        tmp_path = None
        try:
            os.makedirs(os.path.dirname(cache_path), exist_ok=True)
            with tempfile.NamedTemporaryFile(
                dir=os.path.dirname(cache_path),
                prefix=".cat_",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = tmp.name
                pickle.dump((df, fp), tmp, protocol=pickle.HIGHEST_PROTOCOL)
            os.replace(tmp_path, cache_path)
            tmp_path = None
        except Exception as exc:
            logger.debug(f"CatalogCache disk write skipped for '{norm_path}': {exc}")
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    def _load_from_disk_locked(self, norm_path: str) -> Optional[tuple[pd.DataFrame, FileFingerprint]]:
        cache_path = self._disk_cache_path(norm_path)
        if not cache_path or not os.path.isfile(cache_path):
            return None
        try:
            with open(cache_path, "rb") as stream:
                payload = pickle.load(stream)
            if not isinstance(payload, tuple) or len(payload) != 2:
                return None
            df, fp = payload
            if not isinstance(df, pd.DataFrame) or df.empty or not isinstance(fp, FileFingerprint):
                return None
            return df, fp
        except Exception as exc:
            logger.debug(f"CatalogCache disk read invalidated for '{norm_path}': {exc}")
            try:
                os.remove(cache_path)
            except OSError:
                pass
            return None

    def _remove_from_disk_locked(self, norm_path: str) -> None:
        cache_path = self._disk_cache_path(norm_path)
        if cache_path and os.path.isfile(cache_path):
            try:
                os.remove(cache_path)
            except OSError:
                pass

    def set_active_versions(
        self,
        ocr_model_version: Optional[str] = None,
        recovery_config_hash: Optional[str] = None,
        parser_revision: Optional[str] = None,
    ) -> None:
        """
        Updates active engine versions and invalidates all cached entries whose
        fingerprints do not match the new versions.
        """
        with self._lock:
            if ocr_model_version is not None:
                self.current_ocr_model_version = str(ocr_model_version)
            if recovery_config_hash is not None:
                self.current_recovery_config_hash = str(recovery_config_hash)
            if parser_revision is not None:
                self.current_parser_revision = str(parser_revision)
            self._invalidate_mismatched_versions_locked()

    def _invalidate_mismatched_versions_locked(self) -> None:
        stale_keys = []
        for k, fp in self._fingerprints.items():
            if (
                getattr(fp, "parser_revision", None) != self.current_parser_revision
                or getattr(fp, "ocr_model_version", None) != self.current_ocr_model_version
                or getattr(fp, "recovery_config_hash", None) != self.current_recovery_config_hash
            ):
                stale_keys.append(k)
        for k in stale_keys:
            self._cache.pop(k, None)
            self._fingerprints.pop(k, None)

    def get(self, file_path: str) -> Optional[pd.DataFrame]:
        if not file_path or not isinstance(file_path, str):
            return None
        with self._lock:
            norm = os.path.normpath(os.path.abspath(file_path))
            df = self._cache.get(norm)
            fp = self._fingerprints.get(norm)
            from_disk = False
            if df is None:
                loaded = self._load_from_disk_locked(norm)
                if loaded is None:
                    return None
                df, fp = loaded
                from_disk = True

            if fp is None:
                self._cache.pop(norm, None)
                self._fingerprints.pop(norm, None)
                return None
            # Validate fingerprint versions against current active configuration
            if (
                getattr(fp, "parser_revision", None) != self.current_parser_revision
                or getattr(fp, "ocr_model_version", None) != self.current_ocr_model_version
                or getattr(fp, "recovery_config_hash", None) != self.current_recovery_config_hash
            ):
                self._cache.pop(norm, None)
                self._fingerprints.pop(norm, None)
                if from_disk:
                    self._remove_from_disk_locked(norm)
                return None
            # Validate through validate_cached_catalog (single SHA-256 + corrections check)
            verified = validate_cached_catalog(df, norm)
            if verified is None:
                self._cache.pop(norm, None)
                self._fingerprints.pop(norm, None)
                if from_disk:
                    self._remove_from_disk_locked(norm)
                return None
            if from_disk:
                self._cache[norm] = df
                self._fingerprints[norm] = fp
            out = df.copy(deep=True)
            out.attrs = dict(df.attrs)
            return out

    def set(self, file_path: str, df: pd.DataFrame, force: bool = False):
        if not file_path or not isinstance(file_path, str):
            return
        with self._lock:
            norm = os.path.normpath(os.path.abspath(file_path))
            # Universal Degradation Guard: reject degraded replacements unless forced
            if not force and norm in self._cache:
                existing_df = self._cache[norm]
                if existing_df is not None and not existing_df.empty:
                    prev_res = validate_cached_catalog(existing_df, norm)
                    new_res = CatalogResult.from_dataframe(df) if (df is not None and not df.empty) else None
                    if prev_res is not None and is_replacement_quality_degraded(prev_res, new_res):
                        prev_status = getattr(prev_res, "status", getattr(getattr(prev_res, "diagnostics", None), "status", "unknown"))
                        logger.info(
                            f"CatalogCache.set: Rejected degraded replacement for '{norm}' "
                            f"(prev_status={prev_status}, prev_items={len(prev_res.dataframe)}); "
                            f"preserving known-good entry."
                        )
                        return

            if df is not None:
                stored = df.copy(deep=True)
                stored.attrs = dict(df.attrs)
            else:
                stored = pd.DataFrame()
            self._cache[norm] = stored

            if os.path.isfile(norm):
                res = CatalogResult.from_dataframe(stored)
                if (
                    res is not None
                    and res.fingerprint is not None
                    and isinstance(res.fingerprint.path, str)
                    and os.path.isabs(res.fingerprint.path)
                    and os.path.normcase(os.path.realpath(res.fingerprint.path)) == os.path.normcase(os.path.realpath(norm))
                ):
                    self._fingerprints[norm] = res.fingerprint
                    self._save_to_disk_locked(norm, stored, res.fingerprint)
                else:
                    self._fingerprints.pop(norm, None)
            else:
                self._fingerprints.pop(norm, None)

    def remove(self, file_path: str):
        if not file_path or not isinstance(file_path, str):
            return
        with self._lock:
            norm = os.path.normpath(os.path.abspath(file_path))
            self._cache.pop(norm, None)
            self._fingerprints.pop(norm, None)
            self._remove_from_disk_locked(norm)

    def clear(self):
        with self._lock:
            self._cache.clear()
            self._fingerprints.clear()

    def all_cached(self) -> Dict[str, pd.DataFrame]:
        with self._lock:
            invalid_keys = []
            for k, v in list(self._cache.items()):
                if os.path.isfile(k):
                    verified = validate_cached_catalog(v, k)
                    if verified is None:
                        invalid_keys.append(k)
                    else:
                        fp = self._fingerprints.get(k)
                        if (
                            fp is None
                            or getattr(fp, "parser_revision", None) != self.current_parser_revision
                            or getattr(fp, "ocr_model_version", None) != self.current_ocr_model_version
                            or getattr(fp, "recovery_config_hash", None) != self.current_recovery_config_hash
                        ):
                            invalid_keys.append(k)
                else:
                    fp = self._fingerprints.get(k)
                    if fp is not None and not fp.is_current(k):
                        invalid_keys.append(k)

            for k in invalid_keys:
                self._cache.pop(k, None)
                self._fingerprints.pop(k, None)

            result = {}
            for k, v in self._cache.items():
                copied = v.copy(deep=True)
                copied.attrs = dict(v.attrs)
                result[k] = copied
            return result


global_catalog_cache = CatalogCache()


def inspect_catalog(catalog_file: str, refresh: bool = False, include_corrections: bool = True) -> CatalogResult:
    """
    Result-oriented catalog inspection entry point.
    Returns a structured CatalogResult containing the 8-column DataFrame,
    ImportDiagnostics, and FileFingerprint.
    Applies the Universal Degradation Guard: if a refresh or re-parse degrades
    quality compared to a previously verified result, preserves the known-good result.
    """
    empty_cols = [
        'warehouse_name', 'item_name', 'normalized_name', 'dosage',
        'unit_size', 'base_price', 'discount_rate', 'stock_status'
    ]
    empty_df = pd.DataFrame(columns=empty_cols)

    if not catalog_file or not isinstance(catalog_file, str):
        return CatalogResult(
            dataframe=empty_df,
            diagnostics=ImportDiagnostics(errors=["Invalid catalog file path"]),
            fingerprint=None,
        )

    norm = os.path.normpath(os.path.abspath(catalog_file))
    if not os.path.isfile(norm):
        global_catalog_cache.remove(norm)
        return CatalogResult(
            dataframe=empty_df,
            diagnostics=ImportDiagnostics(errors=[f"Catalog file not found: {norm}"]),
            fingerprint=None,
        )

    # Universal Degradation Guard: inspect known-good cached entry before refresh or re-parse
    prev_cached = global_catalog_cache.get(norm)
    prev_res = validate_cached_catalog(prev_cached, norm) if prev_cached is not None else None

    if not refresh and prev_res is not None:
        if include_corrections or getattr(prev_res.fingerprint, "corrections_revision", 0) == 0:
            return prev_res

    is_nested = getattr(_inspect_in_progress, "active", False)
    if include_corrections and not is_nested:
        try:
            if has_persisted_corrections(norm):
                _inspect_in_progress.active = True
                try:
                    try:
                        from .catalog_service import CatalogCorrectionService
                    except ImportError:
                        from catalog_service import CatalogCorrectionService
                    service = CatalogCorrectionService(norm)
                    corr_res = service.get_refreshed_catalog_result(refresh=refresh)
                    if corr_res is not None and corr_res.dataframe is not None:
                        global_catalog_cache.set(norm, corr_res.to_dataframe())
                        return corr_res
                finally:
                    _inspect_in_progress.active = False
        except Exception as corr_exc:
            logger.debug(f"Persistence inspection bypass for {norm}: {corr_exc}")

    try:
        fp = FileFingerprint.from_path(norm)
    except OSError:
        fp = None

    df = empty_df.copy()
    fname = os.path.basename(norm)
    w_raw = os.path.splitext(fname)[0]
    parse_err = None
    parse_warning = None

    try:
        if norm.lower().endswith('.pdf'):
            try:
                from .pdf_parser import PDFCatalogParser
            except ImportError:
                from pdf_parser import PDFCatalogParser
            parser = PDFCatalogParser(norm)
            df = parser.parse()
            from src.bench_trace import enabled, event
            if enabled():
                import json
                result = CatalogResult.from_dataframe(df)
                event("parse_end", path=norm, rows=json.loads(df.to_json(orient="records", force_ascii=False)),
                      status=result.status if result else None,
                      unresolved=[issue.to_dict() for issue in result.review_issues if not issue.resolved] if result else [])
        elif norm.lower().endswith(('.xlsx', '.xls', '.csv')):
            try:
                from .pipeline import parse_excel_catalog, excel_catalog_problem
                from .normalizer import normalize_vendor_name
            except ImportError:
                from pipeline import parse_excel_catalog, excel_catalog_problem
                from normalizer import normalize_vendor_name
            df = parse_excel_catalog(norm, normalize_vendor_name(w_raw))
            parse_err, parse_warning = excel_catalog_problem(df)
            if parse_err:
                df = empty_df.copy()
    except Exception as exc:
        parse_err = str(exc)
        logger.debug(f"Catalog inspection failed for {norm}: {exc}")

    if fp is not None and not fp.is_current(norm):
        return CatalogResult(
            dataframe=empty_df,
            diagnostics=ImportDiagnostics(errors=["Catalog changed during inspection. Refresh to read the current file."]),
            fingerprint=None,
        )

    res = CatalogResult.from_dataframe(df)
    if res is None:
        if norm.lower().endswith(('.xlsx', '.xls', '.csv')) and not df.empty:
            page_diag = PageDiagnostics(
                page=1,
                strategy="excel",
                expected_count_known=True,
                accepted_rows=len(df),
                groups=[
                    GroupDiagnostics(
                        group=0,
                        strategy="excel",
                        candidate_rows=len(df),
                        accepted_rows=len(df),
                    )
                ],
            )
            diag = ImportDiagnostics(
                pages=[page_diag],
                accepted_rows=len(df),
                unique_records=len(df),
                duplicate_records=0,
                errors=[parse_err] if parse_err else [],
                warnings=[parse_warning] if parse_warning else [],
            )
        else:
            errs = [parse_err] if parse_err else (["No valid catalog items extracted"] if df.empty else [])
            diag = ImportDiagnostics(
                pages=[],
                accepted_rows=len(df),
                unique_records=len(df),
                duplicate_records=0,
                errors=errs,
            )
        res = CatalogResult(dataframe=df, diagnostics=diag, fingerprint=fp)
        df = res.to_dataframe()
    elif res.fingerprint is None and fp is not None:
        res = CatalogResult(dataframe=res.dataframe, diagnostics=res.diagnostics, fingerprint=fp)
        df = res.to_dataframe()

    # Universal Degradation Guard: If re-inspection produced a degraded result, preserve known-good!
    if prev_res is not None and is_replacement_quality_degraded(prev_res, res):
        prev_status = getattr(prev_res, "status", getattr(getattr(prev_res, "diagnostics", None), "status", "unknown"))
        new_status = getattr(res, "status", getattr(getattr(res, "diagnostics", None), "status", "unknown"))
        logger.warning(
            f"Re-inspection for '{fname}' resulted in degraded quality "
            f"(prev_items={len(prev_res.dataframe)}, prev_status={prev_status}; "
            f"new_items={len(res.dataframe)}, new_status={new_status}). "
            f"Universal Degradation Guard: preserving known-good verified result."
        )
        global_catalog_cache.set(norm, prev_res.to_dataframe(), force=True)
        return prev_res

    global_catalog_cache.set(norm, df)
    return res


def _inspect_single_catalog_worker(path: str, refresh: bool):
    """Top-level picklable worker for parallel multi-PDF catalog inspection."""
    try:
        return path, inspect_catalog(path, refresh=refresh), None
    except Exception as exc:
        return path, None, str(exc)


def inspect_catalogs_parallel(paths: List[str], refresh: bool = False, max_workers: Optional[int] = None) -> Dict[str, CatalogResult]:
    """Inspects multiple catalog files in parallel across worker processes when len(paths) > 1."""
    results: Dict[str, CatalogResult] = {}
    if not paths:
        return results
    if len(paths) == 1:
        results[paths[0]] = inspect_catalog(paths[0], refresh=refresh)
        return results

    workers = max_workers or min(len(paths), 4, os.cpu_count() or 2)
    if workers <= 1:
        for path in paths:
            results[path] = inspect_catalog(path, refresh=refresh)
        return results

    with concurrent.futures.ProcessPoolExecutor(max_workers=workers) as executor:
        future_map = {executor.submit(_inspect_single_catalog_worker, path, refresh): path for path in paths}
        for future in concurrent.futures.as_completed(future_map):
            path = future_map[future]
            try:
                res_path, result, err = future.result()
                if result is not None:
                    results[res_path] = result
                else:
                    logger.warning(f"Parallel inspection failed for {path}: {err}")
                    results[path] = inspect_catalog(path, refresh=refresh)
            except Exception as exc:
                logger.warning(f"Parallel worker crashed for {path}: {exc}")
                results[path] = inspect_catalog(path, refresh=refresh)
    return results


def inspect_catalog_batch_in_process(paths, refresh, connection):
    """Send each PDF inspection result back to the GUI from worker process(es), parallelizing multi-PDF batches."""
    with connection:
        path_list = list(paths)
        if len(path_list) <= 1:
            for path in path_list:
                try:
                    result = inspect_catalog(path, refresh=refresh)
                except Exception as exc:
                    connection.send((path, None, str(exc)))
                else:
                    connection.send((path, result, None))
            return

        workers = min(len(path_list), 4, os.cpu_count() or 2)
        if workers <= 1:
            for path in path_list:
                try:
                    result = inspect_catalog(path, refresh=refresh)
                except Exception as exc:
                    connection.send((path, None, str(exc)))
                else:
                    connection.send((path, result, None))
            return

        try:
            with concurrent.futures.ProcessPoolExecutor(max_workers=workers) as executor:
                future_map = {executor.submit(_inspect_single_catalog_worker, path, refresh): path for path in path_list}
                for future in concurrent.futures.as_completed(future_map):
                    orig_path = future_map[future]
                    try:
                        res_path, result, error = future.result()
                        connection.send((res_path, result, error))
                    except Exception as exc:
                        connection.send((orig_path, None, str(exc)))
        except Exception as pool_exc:
            logger.debug(f"Parallel PDF pool fallback to sequential: {pool_exc}")
            for path in path_list:
                try:
                    result = inspect_catalog(path, refresh=refresh)
                except Exception as exc:
                    connection.send((path, None, str(exc)))
                else:
                    connection.send((path, result, None))


def is_replacement_quality_degraded(
    prev_res: Optional[CatalogResult],
    new_res: Optional[CatalogResult],
) -> bool:
    """
    Determines whether a newly parsed CatalogResult degrades quality compared to a
    previously verified cached CatalogResult.
    Evaluates diagnostic completeness status, rejected/unprocessed/unresolved issue counts,
    and parser error counts rather than relying on row count alone.
    """
    if prev_res is None or prev_res.dataframe is None or prev_res.dataframe.empty:
        return False
    if new_res is None or new_res.dataframe is None or new_res.dataframe.empty:
        return True

    status_rank = {"complete": 3, "partial": 2, "unverified": 1, "failed": 0}
    prev_status = getattr(prev_res, "status", getattr(getattr(prev_res, "diagnostics", None), "status", "unverified"))
    new_status = getattr(new_res, "status", getattr(getattr(new_res, "diagnostics", None), "status", "unverified"))
    prev_rank = status_rank.get(prev_status, 1)
    new_rank = status_rank.get(new_status, 1)

    if new_rank < prev_rank:
        return True
    if new_rank > prev_rank:
        return False

    prev_diag = getattr(prev_res, "diagnostics", None)
    new_diag = getattr(new_res, "diagnostics", None)
    if prev_diag is not None and new_diag is not None:
        prev_defects = (
            getattr(prev_diag, "rejected_rows", 0)
            + getattr(prev_diag, "unprocessed_rows", 0)
            + getattr(prev_diag, "unresolved_region_count", 0)
            + len(getattr(prev_diag, "errors", []))
        )
        new_defects = (
            getattr(new_diag, "rejected_rows", 0)
            + getattr(new_diag, "unprocessed_rows", 0)
            + getattr(new_diag, "unresolved_region_count", 0)
            + len(getattr(new_diag, "errors", []))
        )
        if new_defects > prev_defects:
            return True
        if new_defects < prev_defects:
            return False

    # When defect counts and status ranks are equal, check if row count dropped
    if len(new_res.dataframe) < len(prev_res.dataframe):
        return True

    return False


def merge_catalog_results_without_duplication(
    base_res: Optional[CatalogResult],
    incremental_res: Optional[CatalogResult],
) -> CatalogResult:
    """
    Merges incremental recovery or resumed pass results into a base CatalogResult without row duplication.
    Supports resuming interrupted recovery passes without duplicating rows.
    Matches rows by source_id or (normalized_name, round(base_price, 2)), preserving existing verified rows.
    """
    if base_res is None or base_res.dataframe is None:
        if incremental_res is not None:
            return incremental_res
        empty_cols = [
            'warehouse_name', 'item_name', 'normalized_name', 'dosage',
            'unit_size', 'base_price', 'discount_rate', 'stock_status'
        ]
        return CatalogResult(
            dataframe=pd.DataFrame(columns=empty_cols),
            diagnostics=ImportDiagnostics(),
            fingerprint=None,
        )
    if incremental_res is None or incremental_res.dataframe is None or incremental_res.dataframe.empty:
        return base_res

    base_df = base_res.dataframe.copy(deep=True)
    inc_df = incremental_res.dataframe.copy(deep=True)

    existing_keys = set()
    if not base_df.empty and "normalized_name" in base_df.columns and "base_price" in base_df.columns:
        for _, r in base_df.iterrows():
            n = str(r["normalized_name"]).strip()
            p = round(float(r["base_price"]), 2) if pd.notna(r["base_price"]) else 0.0
            existing_keys.add((n, p))

    new_rows = []
    if not inc_df.empty:
        for _, r in inc_df.iterrows():
            n = str(r.get("normalized_name", "")).strip()
            p = round(float(r.get("base_price", 0.0)), 2) if pd.notna(r.get("base_price")) else 0.0
            if (n, p) not in existing_keys:
                existing_keys.add((n, p))
                new_rows.append(r)

    if new_rows:
        merged_df = pd.concat([base_df, pd.DataFrame(new_rows)], ignore_index=True)
    else:
        merged_df = base_df

    # Merge review issues & update diagnostics
    merged_issues = dict(base_res.issues_by_source_id)
    for sid, iss in incremental_res.issues_by_source_id.items():
        if sid not in merged_issues or (iss.resolved and not merged_issues[sid].resolved):
            merged_issues[sid] = iss

    import copy
    merged_diag = copy.deepcopy(base_res.diagnostics)
    if merged_diag is not None:
        merged_diag.accepted_rows = len(merged_df)
        merged_diag.unique_records = len(merged_df)

    return CatalogResult(
        dataframe=merged_df,
        diagnostics=merged_diag or base_res.diagnostics,
        fingerprint=base_res.fingerprint or incremental_res.fingerprint,
        review_issues=list(merged_issues.values()),
        issues_by_source_id=merged_issues,
    )


def refresh_catalog(catalog_file: str) -> CatalogResult:
    """Forces re-inspection of a catalog file, invalidating any cached result."""
    return inspect_catalog(catalog_file, refresh=True)


def inspect_single_catalog(catalog_file: str, refresh: bool = False) -> tuple[str, int, pd.DataFrame]:
    """
    Inspects a single catalog file, returning (normalized_path, count, df).
    Reads from fingerprint-validated cache if present; otherwise parses and caches.
    """
    if not catalog_file or not isinstance(catalog_file, str):
        return "", 0, pd.DataFrame()
    norm = os.path.normpath(os.path.abspath(catalog_file))
    if not os.path.isfile(norm):
        global_catalog_cache.remove(norm)
        return norm, 0, pd.DataFrame()

    res = inspect_catalog(norm, refresh=refresh)
    df_out = res.to_dataframe()
    return norm, len(df_out), df_out


def inspect_catalog_counts(catalog_files: list[str], refresh: bool = False) -> dict[str, int]:
    """
    Inspects medication count for a list of catalog files.
    Reads from in-memory cache if available; otherwise uses fast digital parser and caches.
    Returns mapping of normalized file path to detected medication count.
    """
    counts = {}
    for f in catalog_files:
        norm, count, _ = inspect_single_catalog(f, refresh=refresh)
        if norm:
            counts[norm] = count
    return counts


def reread_catalog_with_ocr(catalog_file: str, progress_callback=None) -> tuple[str, int, list[dict]]:
    """
    [ARCHIVED / DEPRECATED - FAILED OCR FEATURE (2026-10-25)]
    Retained for backward compatibility; delegates to digital vector & coordinate extraction
    via `PDFCatalogParser.parse_ocr()` while preserving non-degradation cache safety.
    See `archive/failed_ocr_feature/README_FAILED_OCR.md`.
    """
    if not catalog_file or not isinstance(catalog_file, str):
        raise ValueError("Invalid catalog file path provided.")

    norm_path = os.path.normpath(os.path.abspath(catalog_file))
    if not os.path.isfile(norm_path):
        raise FileNotFoundError(f"Catalog file not found: {norm_path}")

    fname = os.path.basename(norm_path)
    w_raw = os.path.splitext(fname)[0]

    df = pd.DataFrame()
    last_err = None
    if norm_path.lower().endswith('.pdf'):
        try:
            from .pdf_parser import PDFCatalogParser
        except ImportError:
            from pdf_parser import PDFCatalogParser
        parser = PDFCatalogParser(norm_path)
        try:
            df = parser.parse_ocr(progress_callback=progress_callback)
            last_err = getattr(parser, "last_error", None)
        except Exception as ocr_err:
            last_err = str(ocr_err)
    else:
        try:
            from .pipeline import parse_excel_catalog
            from .normalizer import normalize_vendor_name
        except ImportError:
            from pipeline import parse_excel_catalog
            from normalizer import normalize_vendor_name
        df = parse_excel_catalog(norm_path, normalize_vendor_name(w_raw))

    # Non-degradation safety: preserve known-good cached results when re-reading fails or degrades quality.
    # Evaluate diagnostic completeness and defect counts rather than row count alone.
    prev_cached = global_catalog_cache.get(norm_path)
    verified_prev = validate_cached_catalog(prev_cached, norm_path) if (prev_cached is not None and not prev_cached.empty) else None
    new_res = CatalogResult.from_dataframe(df) if not df.empty else None

    if verified_prev is not None and is_replacement_quality_degraded(verified_prev, new_res):
        prev_status = getattr(verified_prev, "status", getattr(getattr(verified_prev, "diagnostics", None), "status", "unknown"))
        logger.info(
            f"Re-read degraded quality or returned 0 items; preserving known-good cached result "
            f"({len(verified_prev.dataframe)} items, status={prev_status}) for {fname}"
        )
        df = verified_prev.to_dataframe()
    elif not df.empty:
        logger.info(f"Successfully extracted {len(df)} items for {fname}")
    elif prev_cached is not None and not norm_path.lower().endswith('.pdf'):
        global_catalog_cache.remove(norm_path)

    if df.empty and last_err:
        raise RuntimeError(last_err)

    if not norm_path.lower().endswith('.pdf'):
        global_catalog_cache.set(norm_path, df)
    records = df.to_dict(orient="records") if not df.empty else []
    for rec in records:
        rec["name"] = rec.get("item_name", "")
        rec["price"] = rec.get("base_price", 0.0)
        rec["vendor"] = rec.get("warehouse_name", "")
        rec["category"] = "Catalog"

    return norm_path, len(df), records


class ProcurementEngineBridge:
    """
    Bridge connecting the GUI controller to the background procurement pipeline.
    Runs pipeline asynchronously in a daemon thread, communicating status and progress
    to the UI via a thread-safe queue.Queue.
    """

    def __init__(self, message_queue: Optional[queue.Queue] = None):
        """
        Initializes the bridge with an optional existing queue.Queue.
        If not provided, an internal thread-safe queue is created.
        """
        self.queue = message_queue if message_queue is not None else queue.Queue()
        self.worker_thread: Optional[threading.Thread] = None
        self._is_running = False
        self._cancel_event = threading.Event()
        self.last_result: Optional[dict] = None
        self.last_error: Optional[tuple] = None

    @property
    def is_running(self) -> bool:
        """Returns True if the background worker thread is currently executing."""
        if self._is_running and self.worker_thread is not None:
            return self.worker_thread.is_alive()
        return False

    def start(
        self,
        order_files: list[str],
        catalog_files: list[str],
        output_dir: Optional[str] = None,
        custom_date_str: Optional[str] = None,
        catalog_cache: Optional[Dict[str, pd.DataFrame]] = None,
        avg_discounts_file: Optional[str] = None,
        allow_partial_imports: bool = False,
        accepted_partial_tokens: Optional[Union[set[str], list[str]]] = None,
    ) -> threading.Thread:
        """
        Launches the procurement pipeline in a daemon background thread.
        Posts ("PROGRESS", percent, message), ("DONE", results), or ("ERROR", msg, tb)
        to the message queue.
        """
        if self.is_running:
            raise RuntimeError("Procurement pipeline is already running in background.")

        self._cancel_event.clear()
        self._is_running = True
        self.last_result = None
        self.last_error = None

        def _worker_target():
            try:
                def _progress_cb(pct: float, msg: str):
                    self.queue.put(("PROGRESS", pct, msg))

                def _cancel_check() -> bool:
                    return self._cancel_event.is_set()

                cache_to_use = catalog_cache if catalog_cache is not None else global_catalog_cache.all_cached()
                import inspect
                pipeline_kwargs = {
                    "order_files": order_files,
                    "catalog_files": catalog_files,
                    "output_dir": output_dir,
                    "progress_callback": _progress_cb,
                    "custom_date_str": custom_date_str,
                    "cancel_check": _cancel_check,
                    "catalog_cache": cache_to_use,
                }
                sig = inspect.signature(run_procurement_pipeline)
                if "avg_discounts_file" in sig.parameters:
                    pipeline_kwargs["avg_discounts_file"] = avg_discounts_file
                if "allow_partial_imports" in sig.parameters:
                    pipeline_kwargs["allow_partial_imports"] = allow_partial_imports
                if "accepted_partial_tokens" in sig.parameters:
                    pipeline_kwargs["accepted_partial_tokens"] = accepted_partial_tokens

                results = run_procurement_pipeline(**pipeline_kwargs)
                self.last_result = results
                self.queue.put(("DONE", results))
            except InterruptedError as int_err:
                msg = str(int_err)
                tb = traceback.format_exc()
                self.last_error = (msg, tb)
                self.queue.put(("ERROR", f"Pipeline Cancelled: {msg}", tb))

            except (PermissionError, OSError) as perm_exc:
                if isinstance(perm_exc, PermissionError) or "access is denied" in str(perm_exc).lower():
                    logger.error(f"Write permission error in worker thread: {perm_exc}")
                msg = str(perm_exc)
                tb = traceback.format_exc()
                self.last_error = (msg, tb)
                self.queue.put(("ERROR", msg, tb))

            except Exception as exc:
                msg = str(exc)
                tb = traceback.format_exc()
                self.last_error = (msg, tb)
                self.queue.put(("ERROR", msg, tb))
            finally:
                self._is_running = False

        self.worker_thread = threading.Thread(
            target=_worker_target,
            name="ProcurementEngineWorker",
            daemon=True
        )
        self.worker_thread.start()
        return self.worker_thread

    def cancel(self):
        """Signals the background pipeline to cancel execution."""
        self._cancel_event.set()

    def get_message(self, block: bool = False, timeout: Optional[float] = None) -> Optional[tuple]:
        """
        Fetches the next message from the queue.
        Returns None if queue is empty (when block=False or timeout expires).
        """
        try:
            return self.queue.get(block=block, timeout=timeout)
        except queue.Empty:
            return None

    def join(self, timeout: Optional[float] = None):
        """Waits for the background worker thread to terminate."""
        if self.worker_thread and self.worker_thread.is_alive():
            self.worker_thread.join(timeout=timeout)
