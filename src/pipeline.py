# -*- coding: utf-8 -*-
"""
Core Procurement Execution Pipeline.
Decoupled headless pipeline for ingesting catalogs, combining purchase orders,
running deterministic clinical allocation, and generating multi-sheet RTL Excel reports.
"""
import os
import re
import sys
import logging
import datetime
import traceback
import tempfile
import time
import threading
from dataclasses import asdict
from typing import Any, Callable, Optional, Union
import pandas as pd

try:
    from .pdf_parser import PDFCatalogParser
    from .excel_parser import load_purchase_order
    from .order_parser import is_old_price_item, ExcludedItem
    from .allocator import MedicineAllocator, evaluate_above_average_discounts
    from .report_generator import ArabicExcelReportGenerator
    from .catalog_text import parse_catalog_discount
    from .normalizer import normalize_vendor_name, parse_dosage_and_pack, normalize_arabic_text
    from .average_discounts import load_average_discounts_file, resolve_default_avg_discounts_path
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
    from pdf_parser import PDFCatalogParser
    from excel_parser import load_purchase_order
    from order_parser import is_old_price_item, ExcludedItem
    from allocator import MedicineAllocator, evaluate_above_average_discounts
    from report_generator import ArabicExcelReportGenerator
    from catalog_text import parse_catalog_discount
    from normalizer import normalize_vendor_name, parse_dosage_and_pack, normalize_arabic_text
    from average_discounts import load_average_discounts_file, resolve_default_avg_discounts_path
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
    from .catalog_corrections import get_corrections_revision
except ImportError:
    try:
        from catalog_corrections import get_corrections_revision
    except ImportError:
        def get_corrections_revision(path: str, corrections_dir: Optional[str] = None) -> int:
            return 0

try:
    from .catalog_reader import MAX_APPROVED_CATALOG_PRICE
except ImportError:
    try:
        from catalog_reader import MAX_APPROVED_CATALOG_PRICE
    except ImportError:
        MAX_APPROVED_CATALOG_PRICE = 100000.0

logger = logging.getLogger("ProcurementPipeline")


def is_in_installation_dir(dir_path: str) -> bool:
    """
    Checks if a path is located inside the application installation directory,
    such as Program Files, _internal, /Applications, macOS .app bundle, or frozen executable folder.
    Guarantees cross-platform protection across Windows, macOS, and Linux, including symlink resolution.
    """
    if not dir_path or not isinstance(dir_path, str):
        return False

    norm_target = os.path.normpath(os.path.abspath(dir_path))
    try:
        real_target = os.path.realpath(norm_target)
    except Exception:
        real_target = norm_target

    targets_to_check = [norm_target, real_target, str(dir_path)]

    # 1. PyInstaller frozen environment
    if getattr(sys, "frozen", False):
        exe_dir = os.path.normpath(os.path.dirname(sys.executable)).lower()
        try:
            real_exe = os.path.realpath(exe_dir).lower()
        except Exception:
            real_exe = exe_dir

        for t in [norm_target.lower(), real_target.lower()]:
            if t == exe_dir or t.startswith(exe_dir + os.sep.lower()) or t == real_exe or t.startswith(real_exe + os.sep.lower()):
                return True

        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            norm_mei = os.path.normpath(os.path.abspath(meipass)).lower()
            try:
                real_mei = os.path.realpath(norm_mei).lower()
            except Exception:
                real_mei = norm_mei
            for t in [norm_target.lower(), real_target.lower()]:
                if t == norm_mei or t.startswith(norm_mei + os.sep.lower()) or t == real_mei or t.startswith(real_mei + os.sep.lower()):
                    return True

    # 2. Path components containing _internal, Program Files, or .app bundle
    protected_parts = {
        "_internal",
        "program files",
        "program files (x86)",
        "commonprogramfiles",
        "commonprogramfiles(x86)",
    }
    for t in targets_to_check:
        parts = set(p.lower() for p in re.split(r"[\\/]", t) if p)
        if any(p in protected_parts for p in parts):
            return True
        if any(part.endswith(".app") for part in parts):
            return True

    # 3. macOS / Unix system & installation directories
    protected_unix_prefixes = (
        "/applications",
        "/system",
        "/library",
        "/usr",
        "/opt",
        "/etc",
        "/bin",
        "/sbin",
        "/private/etc",
        "/private/var/root",
    )
    unix_targets = []
    for t in [norm_target.lower(), real_target.lower(), str(dir_path).lower()]:
        unix_targets.append(t.replace("\\", "/"))
        stripped = re.sub(r"^[a-zA-Z]:", "", t).replace("\\", "/")
        unix_targets.append(stripped)

    for t in unix_targets:
        for prefix in protected_unix_prefixes:
            if t == prefix or t.startswith(prefix + "/"):
                return True

    # 4. Standard Windows system/installation directories & environment variables
    sys_env_vars = [
        "ProgramFiles",
        "ProgramFiles(x86)",
        "ProgramW6432",
        "CommonProgramFiles",
        "CommonProgramFiles(x86)",
        "SystemRoot",
        "ProgramData",
    ]
    for env_var in sys_env_vars:
        env_val = os.environ.get(env_var)
        if env_val:
            norm_env = os.path.normpath(os.path.abspath(env_val)).lower()
            try:
                real_env = os.path.realpath(norm_env).lower()
            except Exception:
                real_env = norm_env
            for t in [norm_target.lower(), real_target.lower()]:
                if (
                    t == norm_env
                    or t.startswith(norm_env + os.sep.lower())
                    or t == real_env
                    or t.startswith(real_env + os.sep.lower())
                ):
                    return True

    # 5. Fallback checks for well-known Program Files / Windows substrings
    for pf in [
        r":\program files",
        r":/program files",
        r":\windows",
        r":/windows",
        r":\programdata",
        r":/programdata",
        r"c:\program files",
        r"c:/program files",
    ]:
        for t in [norm_target.lower(), real_target.lower(), str(dir_path).lower()]:
            if pf in t:
                return True

    return False


def validate_directory_writable(dir_path: str) -> bool:
    """
    Validates write permissions by creating dir_path (if needed) and performing
    a test file creation/deletion probe.
    Returns True if writable; raises PermissionError or OSError otherwise.
    """
    if not dir_path or not isinstance(dir_path, str):
        raise ValueError(f"Invalid directory path: {dir_path}")

    # Explicitly reject existing regular files
    if os.path.isfile(dir_path):
        raise PermissionError(f"Target path '{dir_path}' is an existing regular file, not a directory.")

    try:
        os.makedirs(dir_path, exist_ok=True)
    except (PermissionError, OSError) as exc:
        raise PermissionError(
            f"Output directory '{dir_path}' cannot be created or accessed ([WinError 5] or permission denied): {exc}"
        ) from exc

    test_file = os.path.join(
        dir_path,
        f".write_test_{os.getpid()}_{threading.get_ident()}_{time.time_ns()}.tmp"
    )
    try:
        with open(test_file, "w", encoding="utf-8") as f:
            f.write("write_perm_check")
    except (PermissionError, OSError) as exc:
        raise PermissionError(
            f"Output directory '{dir_path}' is not writable ([WinError 5] or permission denied): {exc}"
        ) from exc
    finally:
        try:
            if os.path.exists(test_file):
                os.remove(test_file)
        except Exception:
            pass
    return True


def get_default_output_dir() -> str:
    """
    Returns a safe, user-writable default output directory.
    Never defaults inside Program Files, _internal, or /Applications.
    Checks Desktop first, then Documents, then user home, then temp.
    """
    home = os.path.expanduser("~")
    candidates = [
        os.path.join(home, "Desktop", "Pharma_Output"),
        os.path.join(home, "OneDrive", "Desktop", "Pharma_Output"),
        os.path.join(home, "Documents", "Pharma_Output"),
        os.path.join(home, "OneDrive", "Documents", "Pharma_Output"),
        os.path.join(home, "Downloads", "Pharma_Output"),
        os.path.join(home, "Pharma_Output"),
        os.path.join(tempfile.gettempdir(), "Pharma_Output"),
    ]
    for candidate in candidates:
        try:
            if not is_in_installation_dir(candidate):
                validate_directory_writable(candidate)
                return os.path.normpath(os.path.abspath(candidate))
        except (PermissionError, OSError):
            continue

    # Fallback to guaranteed temp directory
    fallback = os.path.join(tempfile.gettempdir(), "Pharma_Output")
    try:
        if not is_in_installation_dir(fallback):
            validate_directory_writable(fallback)
            return os.path.normpath(os.path.abspath(fallback))
    except (PermissionError, OSError):
        pass

    td = tempfile.mkdtemp(prefix="Pharma_Output_")
    return os.path.normpath(os.path.abspath(td))


def resolve_safe_output_dir(configured_dir: Optional[str] = None) -> str:
    """
    Resolves a guaranteed user-writable output directory.
    - If configured_dir is None, empty, in installation dir, or not writable,
      automatically falls back to safe user directory.
    - Validates write permissions with probe before returning.
    """
    if not configured_dir or not str(configured_dir).strip():
        logger.info("No output directory specified; using safe default user directory.")
        return get_default_output_dir()

    norm_dir = os.path.normpath(os.path.abspath(configured_dir))

    # Reject installation paths immediately (including symlinks and UNC shares)
    if is_in_installation_dir(norm_dir):
        logger.warning(
            f"Configured output directory '{configured_dir}' is inside protected installation path. "
            f"Falling back to user-writable directory."
        )
        return get_default_output_dir()

    # Check write permission with probe
    try:
        validate_directory_writable(norm_dir)
        return norm_dir
    except (PermissionError, OSError) as perm_err:
        err_str = str(perm_err).lower()
        is_permission_or_space_issue = (
            isinstance(perm_err, PermissionError) or
            "permission" in err_str or
            "access is denied" in err_str or
            "winerror 5" in err_str or
            "read-only" in err_str or
            "no space left" in err_str or
            "enospc" in err_str or
            getattr(perm_err, "errno", None) in (13, 1, 30, 28)  # EACCES, EPERM, EROFS, ENOSPC
        )
        if is_permission_or_space_issue:
            logger.warning(
                f"Configured output directory '{configured_dir}' is not writable ({perm_err}). "
                f"Falling back to safe user directory."
            )
            fallback = get_default_output_dir()
            logger.info(f"Using safe fallback output directory: {fallback}")
            return fallback
        # Re-raise non-permission filesystem errors (e.g. invalid syntax) for diagnostics
        raise


class PipelineExecutionError(RuntimeError):
    """Raised when the procurement pipeline encounters a fatal error, containing diagnostic details."""
    def __init__(self, message: str, diagnostics: Optional[dict] = None):
        super().__init__(message)
        self.diagnostics = diagnostics or {}


def validate_cached_catalog(
    candidate: Any,
    expected_file_path: str,
) -> Optional[CatalogResult]:
    """
    Validates that a cached catalog candidate matches the current file and parser.
    Reuse cached results only when identity is verifiable and matches the current file and parser.
    Requires:
      - File exists on disk.
      - Matching canonical file identity.
      - Fingerprint is present, uses an absolute path, and matches canonical file path.
      - Matching content SHA-256 hash against the file on disk.
      - Matching parser revision and extraction library version.
      - Valid non-empty dataframe and diagnostics metadata.
    Treats absent, malformed, relative-path, or mismatched fingerprints as cache misses.
    Returns the verified CatalogResult if valid; otherwise returns None.
    """
    if not expected_file_path or not isinstance(expected_file_path, str):
        return None

    norm_expected = os.path.normpath(os.path.abspath(expected_file_path))
    if not os.path.isfile(norm_expected):
        return None

    try:
        canonical_expected = os.path.normcase(os.path.realpath(norm_expected))
    except Exception:
        canonical_expected = os.path.normcase(norm_expected)

    if candidate is None:
        return None

    if isinstance(candidate, CatalogResult):
        cached_res = candidate
    elif isinstance(candidate, pd.DataFrame):
        if candidate.empty:
            return None
        cached_res = CatalogResult.from_dataframe(candidate)
    else:
        return None

    if cached_res is None or cached_res.dataframe is None:
        return None

    fp = getattr(cached_res, "fingerprint", None)
    if fp is None or not isinstance(fp, FileFingerprint):
        return None

    fp_path = getattr(fp, "path", None)
    if not fp_path or not isinstance(fp_path, str) or not os.path.isabs(fp_path):
        return None

    try:
        canonical_fp = os.path.normcase(os.path.realpath(os.path.abspath(fp_path)))
    except Exception:
        canonical_fp = os.path.normcase(os.path.abspath(fp_path))

    if canonical_fp != canonical_expected:
        return None

    fp_sha = getattr(fp, "sha256", None)
    if not fp_sha or not isinstance(fp_sha, str) or len(fp_sha) != 64:
        return None

    if not getattr(fp, "parser_revision", None) or not getattr(fp, "library_version", None):
        return None

    expected_ocr = "rapidocr_arabic_ppocrv3_v1"
    fp_ocr = getattr(fp, "ocr_model_version", None)
    if fp_ocr is not None and fp_ocr != expected_ocr:
        return None

    expected_rec = "v26_bounded_default"
    fp_rec = getattr(fp, "recovery_config_hash", None)
    if fp_rec is not None and fp_rec != expected_rec:
        return None

    try:
        if not fp.is_current(norm_expected):
            return None
    except Exception:
        return None

    # Verify corrections revision freshness
    try:
        disk_rev = get_corrections_revision(norm_expected)
        cached_rev = getattr(fp, "corrections_revision", None)
        if cached_rev is None:
            meta = getattr(cached_res.dataframe, "attrs", {}).get(METADATA_KEY, {})
            if isinstance(meta, dict):
                cached_rev = meta.get("corrections_revision", 0)
            elif hasattr(meta, "get"):
                cached_rev = meta.get("corrections_revision", 0)
            else:
                cached_rev = getattr(meta, "corrections_revision", 0)
        if cached_rev != disk_rev:
            logger.debug(
                f"Cached catalog '{norm_expected}' has stale corrections revision: "
                f"disk={disk_rev}, cached={cached_rev}. Cache invalidated."
            )
            return None
    except Exception as rev_err:
        logger.debug(f"Error checking corrections revision for '{norm_expected}': {rev_err}")

    if not hasattr(cached_res, "diagnostics") or cached_res.diagnostics is None:
        return None

    return cached_res


_EXCEL_CAT_CODE_EXACT = {
    'م', 'م.', '#', 'no', 'no.', 'id', 'sn', 'seq',
    'كود', 'الكود', 'code', 'barcode', 'باركود', 'مسلسل',
}
_EXCEL_CAT_CODE_KEYWORDS = [
    'رقم الصنف', 'كود الصنف', 'item code', 'product code',
    'كود', 'باركود', 'barcode', 'مسلسل',
]
_EXCEL_CAT_EXCLUDE_NAME_KEYWORDS = [
    'عميل', 'زبون', 'مورد', 'مندوب', 'مخزن', 'فرع',
    'warehouse', 'customer', 'client', 'vendor', 'supplier', 'branch',
    'تاريخ', 'date', 'ملاحظات', 'note', 'notes',
    'سعر', 'price', 'خصم', 'discount', 'كمية', 'كميه', 'qty', 'quantity',
    'رصيد', 'قيمة', 'value', 'اجمالي', 'إجمالي', 'total',
]
_EXCEL_CAT_NAME_EXPLICIT_KEYWORDS = [
    'إسم الصنف', 'اسم الصنف', 'أسم الصنف',
    'اسم الدواء', 'إسم الدواء', 'أسم الدواء',
    'اسم المستحضر', 'إسم المستحضر', 'أسم المستحضر',
    'اسم المنتج', 'إسم المنتج', 'أسم المنتج',
    'item name', 'product name', 'medicine name', 'drug name',
    'material description', 'description', 'البيان', 'الصنف',
]
_EXCEL_CAT_NAME_GENERAL_KEYWORDS = [
    'صنف', 'اسم', 'إسم', 'أسم', 'دواء', 'مستحضر', 'منتج',
    'item', 'name', 'medicine', 'product', 'drug',
]
_EXCEL_CAT_DISC_KEYWORDS = [
    'خصم اساسى', 'خصم أساسي', 'خصم اساسي', 'خصم خاص',
    'نسبة الخصم', 'نسبه الخصم', 'الخصم', 'خصم',
    'جملة', 'جمله', 'discount', 'disc', 'نسبة', 'نسبه', 'rate', '%',
]
_EXCEL_CAT_PRICE_PRIMARY_KEYWORDS = [
    'سعر الجمهور', 'سعر جمهور', 'سعر ج', 'السعر', 'جمهور',
    'public price', 'public', 'base price', 'price', 'رسمي', 'رسمى',
]
_EXCEL_CAT_PRICE_FALLBACK_KEYWORDS = [
    'سعر', 'cost',
]
_EXCEL_CAT_QTY_KEYWORDS = [
    'الكمية', 'الكميه', 'كمية', 'كميه', 'رصيد', 'الرصيد',
    'متاح', 'qty', 'quantity', 'stock',
]
_EXCEL_EASTERN_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


def _classify_excel_catalog_header_cell(cell_val: Any) -> str:
    """Classifies a single Excel/CSV catalog header cell into code, name, price, discount, qty, or unknown."""
    if cell_val is None or pd.isna(cell_val):
        return "unknown"
    c_str = re.sub(r'\s+', ' ', str(cell_val).replace('\ufeff', '')).strip().lower()
    if not c_str or c_str.startswith('unnamed:'):
        return "unknown"

    # 1. Code/serial columns first so 'رقم الصنف' / 'كود الصنف' never hijack 'name'
    if c_str in _EXCEL_CAT_CODE_EXACT or any(k in c_str for k in _EXCEL_CAT_CODE_KEYWORDS):
        return "code"

    # 2. Wholesale price ('سعر الجملة' / 'سعر جملة') is a price, NOT a discount
    if 'سعر' in c_str and ('جمل' in c_str):
        return "price_secondary"

    # 3. Discount column (checked before general price so 'خصم اساسى' / 'خصم خاص %' / 'جملة' match cleanly)
    if any(k in c_str for k in _EXCEL_CAT_DISC_KEYWORDS):
        return "discount"

    # 4. Price column
    if any(k in c_str for k in _EXCEL_CAT_PRICE_PRIMARY_KEYWORDS):
        return "price"
    if any(k in c_str for k in _EXCEL_CAT_PRICE_FALLBACK_KEYWORDS):
        return "price_secondary"

    # 5. Stock / quantity column
    if any(k in c_str for k in _EXCEL_CAT_QTY_KEYWORDS):
        return "qty"

    # 6. Item name column (excluding metadata/customer/warehouse columns)
    if not any(k in c_str for k in _EXCEL_CAT_EXCLUDE_NAME_KEYWORDS):
        if any(k in c_str for k in _EXCEL_CAT_NAME_EXPLICIT_KEYWORDS):
            return "name_explicit"
        if any(k in c_str for k in _EXCEL_CAT_NAME_GENERAL_KEYWORDS):
            return "name"

    return "unknown"


def _find_excel_catalog_header_row(raw_df: pd.DataFrame, max_scan: int = 50) -> Optional[int]:
    """
    Scans up to max_scan rows of a headerless sheet DataFrame to locate the true
    catalog table header row (skipping warehouse banners, dates, and blank rows).
    """
    if raw_df is None or raw_df.empty:
        return None

    best_idx: Optional[int] = None
    best_score = -1

    for r_idx in range(min(max_scan, len(raw_df))):
        row_vals = raw_df.iloc[r_idx].values
        non_empty = [v for v in row_vals if pd.notna(v) and str(v).strip() != '']
        if len(non_empty) < 2:
            continue

        roles = [_classify_excel_catalog_header_cell(v) for v in row_vals]
        has_name_explicit = "name_explicit" in roles
        has_name = has_name_explicit or ("name" in roles)
        has_price = ("price" in roles) or ("price_secondary" in roles)
        has_disc = "discount" in roles
        has_code = "code" in roles
        has_qty = "qty" in roles

        qualifies = (has_name and (has_price or has_disc)) or (has_price and has_disc and len(non_empty) >= 3)
        if not qualifies:
            continue

        score = 0
        if has_name_explicit:
            score += 35
        elif has_name:
            score += 20
        if "price" in roles:
            score += 25
        elif has_price:
            score += 15
        if has_disc:
            score += 25
        if has_code:
            score += 10
        if has_qty:
            score += 5

        if score > best_score:
            best_score = score
            best_idx = r_idx

    return best_idx


def _map_excel_catalog_columns(header_values: list[Any]) -> tuple[Optional[int], Optional[int], Optional[int]]:
    """Maps catalog header cells to positional column indices: (item_idx, disc_idx, price_idx)."""
    item_idx: Optional[int] = None
    disc_idx: Optional[int] = None
    price_idx: Optional[int] = None
    price_secondary_idx: Optional[int] = None

    roles = [_classify_excel_catalog_header_cell(v) for v in header_values]

    # Prefer explicit item name header first, then general name header
    for i, role in enumerate(roles):
        if role == "name_explicit":
            item_idx = i
            break
    if item_idx is None:
        for i, role in enumerate(roles):
            if role == "name":
                item_idx = i
                break

    for i, role in enumerate(roles):
        if role == "discount" and disc_idx is None:
            disc_idx = i
        elif role == "price" and price_idx is None:
            price_idx = i
        elif role == "price_secondary" and price_secondary_idx is None:
            price_secondary_idx = i

    if price_idx is None:
        price_idx = price_secondary_idx

    return item_idx, disc_idx, price_idx


def _safe_excel_price(val: Any) -> float:
    """Parses numeric prices including Eastern Arabic digits, commas, and currency suffixes."""
    if val is None or pd.isna(val):
        return 0.0
    if isinstance(val, (int, float)):
        v = float(val)
        return v if v > 0.0 else 0.0
    try:
        from .catalog_text import normalize_number_marks
    except ImportError:
        from catalog_text import normalize_number_marks
    s = normalize_number_marks(str(val).strip().translate(_EXCEL_EASTERN_DIGITS))
    if not s:
        return 0.0
    m = re.search(r'[-+]?\d+(?:\.\d+)?', s)
    if not m:
        return 0.0
    try:
        v = float(m.group())
        return v if v > 0.0 else 0.0
    except ValueError:
        return 0.0


EXCEL_CATALOG_NO_HEADER = (
    "لا يوجد صف عناوين. أضف صفاً أعلى الأصناف مثل: الصنف | سعر الجمهور | نسبة الخصم / "
    "No header row found. Add one above the items, for example: الصنف | سعر الجمهور | نسبة الخصم"
)
EXCEL_CATALOG_NO_PRICES = (
    "لم يتم العثور على أسعار صالحة. تأكد من وجود عمود السعر وعنوانه / "
    "No valid prices found. Check that the price column exists and has a header"
)
EXCEL_CATALOG_NO_DISCOUNTS = (
    "لم يتم العثور على خصومات صالحة، لذلك لن تدخل أصناف هذا الكتالوج في الطلبية / "
    "No valid discounts found, so this list's items will be left out of orders"
)
EXCEL_CATALOG_NO_ITEMS = "لم يتم العثور على أصناف صالحة / No usable items found"


class ExcelCatalogHeaderError(ValueError):
    """A sheet holds data, but no row names its columns."""


def excel_catalog_problem(df: pd.DataFrame) -> tuple[Optional[str], Optional[str]]:
    """
    Returns (error, warning) for a parsed Excel/CSV catalog. An error means the list cannot be used;
    a warning means it can be viewed and searched, but procurement will exclude all its items.
    """
    if df is None or df.empty:
        return (df.attrs.get("excel_catalog_error") if df is not None else None) or EXCEL_CATALOG_NO_ITEMS, None
    prices = pd.to_numeric(df["base_price"], errors="coerce")
    priced = (prices > 0.0) & (prices <= MAX_APPROVED_CATALOG_PRICE)
    if not priced.any():
        return EXCEL_CATALOG_NO_PRICES, None
    discounts = pd.to_numeric(df["discount_rate"], errors="coerce")
    if not (priced & (discounts >= 0.0) & (discounts <= 0.85)).any():
        return None, EXCEL_CATALOG_NO_DISCOUNTS
    return None, None


def _parse_single_excel_catalog_sheet(
    sheet_raw: pd.DataFrame,
    clean_warehouse: str,
) -> Optional[pd.DataFrame]:
    """Parses a single headerless catalog sheet into the standardized 8-column catalog schema."""
    if sheet_raw is None or sheet_raw.empty or sheet_raw.shape[1] < 2:
        return None

    header_row_idx = _find_excel_catalog_header_row(sheet_raw)
    if header_row_idx is not None:
        header_vals = list(sheet_raw.iloc[header_row_idx].values)
        data_df = sheet_raw.iloc[header_row_idx + 1:].reset_index(drop=True)
    else:
        # Backward-compatible fallback: treat row 0 as header row, but only if it names a column.
        # Guessing without any header would swallow the first item and mistake prices for discounts.
        header_vals = list(sheet_raw.iloc[0].values)
        if all(idx is None for idx in _map_excel_catalog_columns(header_vals)):
            raise ExcelCatalogHeaderError(EXCEL_CATALOG_NO_HEADER)
        data_df = sheet_raw.iloc[1:].reset_index(drop=True)

    if data_df.empty:
        return None

    item_idx, disc_idx, price_idx = _map_excel_catalog_columns(header_vals)

    # Positional fallback only if keywords were not found
    if item_idx is None and data_df.shape[1] > 0:
        item_idx = 0
    if disc_idx is None and data_df.shape[1] > 1:
        for cand in range(data_df.shape[1]):
            if cand != item_idx and cand != price_idx:
                disc_idx = cand
                break

    if item_idx is None:
        return None

    # Filter out old-price catalog rows early before standard schema construction
    data_df = data_df[~data_df.iloc[:, item_idx].apply(is_old_price_item)].reset_index(drop=True)
    if data_df.empty:
        return None

    clean_df = pd.DataFrame()
    clean_df['warehouse_name'] = [clean_warehouse] * len(data_df)
    clean_df['item_name'] = (
        data_df.iloc[:, item_idx]
        .astype(str)
        .str.replace(r'[\x00-\x08\x0b-\x0c\x0e-\x1f]', '', regex=True)
        .str.strip()
    )
    clean_df['normalized_name'] = clean_df['item_name'].apply(
        lambda x: normalize_arabic_text(x) or str(x).strip().lower()
    )

    entities = clean_df['item_name'].apply(parse_dosage_and_pack)
    clean_df['dosage'] = [e[0] for e in entities]
    clean_df['unit_size'] = [e[1] for e in entities]

    try:
        from .catalog_reader import is_explicit_zero_discount
    except ImportError:
        from catalog_reader import is_explicit_zero_discount

    # Percent-formatted cells arrive as fractions (0.24); there a 1 means 100%, not a printed 1%
    def _plain_number(val):
        return str(val).strip().translate(_EXCEL_EASTERN_DIGITS).replace('٫', '.')

    disc_numbers = (
        pd.to_numeric(data_df.iloc[:, disc_idx].map(_plain_number), errors='coerce').dropna()
        if disc_idx is not None else []
    )
    disc_is_fraction = len(disc_numbers) > 0 and max(disc_numbers) <= 1.0 and any(0.0 < v < 1.0 for v in disc_numbers)

    def _safe_excel_discount(val):
        if pd.isna(val) or val is None or not str(val).strip():
            return None
        s = str(val).strip()
        if is_explicit_zero_discount(s):
            return 0.0
        if disc_is_fraction and re.fullmatch(r"1(?:\.0*)?", _plain_number(s)):
            return None
        d = parse_catalog_discount(s)
        if d == 0.0 and not is_explicit_zero_discount(s):
            return None
        return d

    clean_df['base_price'] = (
        data_df.iloc[:, price_idx].apply(_safe_excel_price) if price_idx is not None else 0.0
    )
    clean_df['discount_rate'] = (
        data_df.iloc[:, disc_idx].apply(_safe_excel_discount) if disc_idx is not None else None
    )
    clean_df['stock_status'] = True

    # Filter out empty, header, or noise rows
    clean_df = clean_df[clean_df['item_name'].str.len() > 1]
    noise_values = {
        'nan', 'none', '', 'null', 'ae', 'na', 'n/a',
        'صنف', 'الصنف', 'اسم الصنف', 'إسم الصنف', 'أسم الصنف',
        'البيان', 'item', 'name', 'item name', 'product name',
    }
    clean_df = clean_df[~clean_df['item_name'].str.lower().isin(noise_values)]

    if clean_df.empty:
        return None
    return clean_df.reset_index(drop=True)


def parse_excel_catalog(file_path: str, warehouse_name: str) -> pd.DataFrame:
    """
    Extracts catalog items, discounts, and prices from warehouse Excel or CSV files.
    Supports multi-sheet workbooks, banner/blank leading rows via header-row detection,
    code-column exclusion, Eastern Arabic numeric prices, and Arabic text normalization.
    Standardizes schema to match PDFCatalogParser output:
    ['warehouse_name', 'item_name', 'normalized_name', 'dosage', 'unit_size', 'base_price', 'discount_rate', 'stock_status']
    """
    empty_schema = pd.DataFrame(columns=[
        'warehouse_name', 'item_name', 'normalized_name', 'dosage',
        'unit_size', 'base_price', 'discount_rate', 'stock_status'
    ])

    if not os.path.isfile(file_path):
        logger.warning(f"Catalog file not found: {file_path}")
        return empty_schema

    clean_warehouse = re.sub(r'[\x00-\x08\x0b-\x0c\x0e-\x1f]', '', str(warehouse_name))
    parsed_sheets: list[pd.DataFrame] = []

    def _empty(reason: Optional[str] = None) -> pd.DataFrame:
        if reason:
            empty_schema.attrs["excel_catalog_error"] = reason
        return empty_schema

    header_error: Optional[str] = None

    if file_path.lower().endswith(('.xlsx', '.xls')):
        try:
            with pd.ExcelFile(file_path) as excel_file:
                for sname in excel_file.sheet_names:
                    try:
                        sheet_raw = pd.read_excel(excel_file, sheet_name=sname, header=None)
                        parsed = _parse_single_excel_catalog_sheet(sheet_raw, clean_warehouse)
                        if parsed is not None and not parsed.empty:
                            parsed_sheets.append(parsed)
                    except ExcelCatalogHeaderError as sheet_err:
                        header_error = str(sheet_err)
                        logger.warning(f"Sheet '{sname}' in catalog '{file_path}' has no header row")
                    except Exception as sheet_err:
                        logger.debug(f"Skipping sheet '{sname}' in catalog '{file_path}': {sheet_err}")
        except Exception as e:
            logger.warning(f"Failed to read Excel catalog {file_path}: {e}")
            return _empty(
                "تعذر فتح ملف الإكسل. افتحه واحفظه بصيغة xlsx ثم أعد المحاولة / "
                f"Could not open this Excel file. Open it, save it as .xlsx, and try again ({e})"
            )
    else:
        raw_df = None
        # Excel saves CSV with semicolons on PCs whose list separator is ";"
        with open(file_path, 'rb') as csv_file:
            lines = [ln for ln in csv_file.read(65536).splitlines() if ln.strip()]
        semicolons = sum(ln.count(b';') >= 2 and ln.count(b';') >= ln.count(b',') for ln in lines)
        sep = ';' if semicolons > len(lines) / 2 else ','
        for enc in ['utf-8-sig', 'cp1256', 'utf-8', 'latin1']:
            try:
                raw_df = pd.read_csv(file_path, encoding=enc, header=None, sep=sep)
                break
            except Exception:
                continue
        if raw_df is None:
            logger.warning(f"Failed to read CSV catalog with standard encodings: {file_path}")
            return _empty("تعذر قراءة ملف CSV / Could not read this CSV file")
        try:
            parsed = _parse_single_excel_catalog_sheet(raw_df, clean_warehouse)
        except ExcelCatalogHeaderError as sheet_err:
            header_error, parsed = str(sheet_err), None
        if parsed is not None and not parsed.empty:
            parsed_sheets.append(parsed)

    if not parsed_sheets:
        return _empty(header_error)

    return pd.concat(parsed_sheets, ignore_index=True)


def _build_consolidated_inventory(
    all_catalogs: list[pd.DataFrame],
    allow_partial_imports: bool = False,
    accepted_tokens: Optional[set[str]] = None,
) -> pd.DataFrame:
    """
    Consolidates parsed catalog DataFrames into a single inventory DataFrame fed to MedicineAllocator.

    STRICT PROCUREMENT EXCLUSION INVARIANT:
    - Every unverified, uncertain, or unresolved row is strictly excluded from procurement:
      * Rows marked with RowDiagnostic(outcome in ('rejected', 'unprocessed'))
      * Rows marked with ReviewIssue where resolved is False
      * Regions in unresolved_region_count
    - Strict validation filters:
      * Clinical price limits: base_price in (0.0, MAX_APPROVED_CATALOG_PRICE]. PDF prices from
        MAX_AUTO_PDF_PRICE up only reach this point once confirmed in Review & Fix.
      * Discount limits: discount_rate in [0.0, 0.85]
      * Medicine name: non-empty, non-noise
      * Stock status: in-stock
    - If any catalog produces 0 valid items, or if the consolidated inventory is empty,
      blocks procurement execution cleanly with PipelineExecutionError.
    """
    if not all_catalogs:
        raise PipelineExecutionError(
            "Failed to extract valid catalog items from any of the provided catalog file(s)."
        )

    accepted_tokens_set = accepted_tokens or set()
    verified_catalogs: list[pd.DataFrame] = []
    noise_values = {'nan', 'none', '', 'null', 'صنف', 'الصنف', 'اسم الصنف', 'البيان', 'item', 'name'}

    for cat_df in all_catalogs:
        if cat_df is None or cat_df.empty:
            continue

        clean = cat_df.copy(deep=True)
        res = CatalogResult.from_dataframe(cat_df)

        if res is not None:
            # Check partial import acknowledgment
            if res.diagnostics is not None and res.diagnostics.requires_acknowledgment:
                tok = res.acknowledgment_token
                if not allow_partial_imports and tok not in accepted_tokens_set:
                    summary_str = res.diagnostics.summary()
                    raise PipelineExecutionError(
                        f"Partial catalog import detected ({summary_str}). "
                        f"Explicit acknowledgment is required before procurement (token: {tok}).",
                        diagnostics={"acknowledgment_token": tok, **res.diagnostics.to_dict()},
                    )

            # Strictly exclude any rejected or unresolved source_ids
            excluded_sids = set()
            if res.diagnostics is not None:
                for p in res.diagnostics.pages:
                    for g in p.groups:
                        for r in g.rows:
                            if r.outcome in ("rejected", "unprocessed") and r.source_id:
                                excluded_sids.add(r.source_id)
            for iss in getattr(res, "review_issues", []):
                if not getattr(iss, "resolved", False) and getattr(iss, "source_id", None):
                    excluded_sids.add(iss.source_id)

            if excluded_sids and "source_id" in clean.columns:
                clean = clean[~clean["source_id"].isin(excluded_sids)]

        # Strict field validation
        if "item_name" in clean.columns:
            clean = clean[clean["item_name"].astype(str).str.strip().str.len() > 1]
            clean = clean[~clean["item_name"].astype(str).str.strip().str.lower().isin(noise_values)]

        if "base_price" in clean.columns:
            clean["base_price"] = pd.to_numeric(clean["base_price"], errors="coerce")
            clean = clean[(clean["base_price"] > 0.0) & (clean["base_price"] <= MAX_APPROVED_CATALOG_PRICE)]

        if "discount_rate" in clean.columns:
            clean["discount_rate"] = pd.to_numeric(clean["discount_rate"], errors="coerce")
            # Strict procurement safeguard (outside search algorithm):
            # Unknown discounts (NaN/None) cannot be safely procured when evaluating purchase orders,
            # as determining net purchase price would require assuming an unsupported discount or silently defaulting to 0.0.
            # Such items are safely excluded from consolidated procurement inventory, causing allocator to route them to out-of-stock.
            clean = clean[clean["discount_rate"].notna() & (clean["discount_rate"] >= 0.0) & (clean["discount_rate"] <= 0.85)]

        if "stock_status" in clean.columns:
            clean = clean[clean["stock_status"].fillna(True).astype(bool)]

        if not clean.empty:
            verified_catalogs.append(clean)

    if not verified_catalogs:
        raise PipelineExecutionError(
            "Consolidated catalog inventory contains 0 valid items. Procurement execution blocked."
        )

    consolidated = pd.concat(verified_catalogs, ignore_index=True)
    if consolidated.empty:
        raise PipelineExecutionError(
            "Consolidated catalog inventory contains 0 valid items. Procurement execution blocked."
        )

    return consolidated


def run_procurement_pipeline(
    order_files: list[str],
    catalog_files: list[str],
    output_dir: Optional[str] = None,
    progress_callback: Optional[Callable[[float, str], None]] = None,
    custom_date_str: Optional[str] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    catalog_cache: Optional[dict] = None,
    avg_discounts_file: Optional[str] = None,
    allow_partial_imports: bool = False,
    accepted_partial_tokens: Optional[Union[set[str], list[str], tuple[str, ...]]] = None,
) -> dict:
    """
    Executes catalog ingestion, purchase order loading & combining, clinical safety allocation,
    and multi-sheet RTL Excel report generation.


    Args:
        order_files: List of paths to purchase order files (.xlsx, .xls, .csv).
        catalog_files: List of paths to vendor catalog files (.pdf, .xlsx, .xls, .csv).
        output_dir: Destination directory for the generated Excel workbook.
        progress_callback: Optional callable(percent: float, message: str) reporting 0.0 to 1.0.
        custom_date_str: Optional date string ('YYYY-MM-DD') for report naming.
        cancel_check: Optional callable() returning True if operation should be aborted.
        catalog_cache: Optional cache dictionary for parsed catalog DataFrames.
        avg_discounts_file: Optional path to reference average discounts dataset ('أرصده المخازن' / 'خصم مرجح').
        allow_partial_imports: If True, allows partial catalog imports without explicit acknowledgment token.
        accepted_partial_tokens: Set or list of acknowledgment tokens explicitly approved by user.

    Returns:
        dict:
            'results': dict (full allocation output dict with 'kpis', 'master_comparison', 'above_average_discounts', etc.)
            'report_path': str (absolute path to primary generated Excel workbook)
            'arabic_report_path': str (absolute path to Arabic alias workbook)
            'kpis': dict (summary procurement metrics)
            'above_average_discounts': pd.DataFrame (medications with discounts > reference average)
            'per_warehouse_above_average_discounts': dict (per-warehouse discount breakdowns)
            'catalog_diagnostics': dict (per-catalog import diagnostics)
            'diagnostics': dict (overall pipeline execution diagnostics, order exclusions, and accounting)

    Raises:
        PipelineExecutionError: If any pipeline stage fails, wrapping diagnostics.
        ValueError: If inputs are invalid or empty.
        InterruptedError: If cancelled by cancel_check.
    """
    current_stage = "initialization"
    accepted_tokens = set(accepted_partial_tokens) if accepted_partial_tokens else set()
    diagnostics = {
        "stage": current_stage,
        "order_files": list(order_files) if order_files else [],
        "catalog_files": list(catalog_files) if catalog_files else [],
        "output_dir": output_dir,
        "custom_date_str": custom_date_str,
        "avg_discounts_file": avg_discounts_file,
        "catalogs_processed": 0,
        "orders_processed": 0,
        "total_catalog_items": 0,
        "total_order_items": 0,
        "catalog_diagnostics": {},
        "catalog_warnings": {},
    }

    def _notify(pct: float, msg: str):
        if progress_callback:
            try:
                progress_callback(pct, msg)
            except Exception as cb_err:
                logger.warning(f"Error in progress callback: {cb_err}")

    def _check_cancellation():
        if cancel_check and cancel_check():
            raise InterruptedError("Procurement pipeline was cancelled by user.")

    try:
        # 1. Validation Stage
        current_stage = "input_validation"
        diagnostics["stage"] = current_stage
        _check_cancellation()

        if not order_files:
            raise ValueError("No purchase order files provided. At least one order file (.xlsx/.csv) is required.")
        if not catalog_files:
            raise ValueError("No catalog files provided. At least one vendor catalog (.pdf/.xlsx/.csv) is required.")
        if output_dir is not None and not str(output_dir).strip():
            raise ValueError("Output directory cannot be empty.")

        # Safe User-Writable Output Directory Resolution and Write Permission Validation
        output_dir = resolve_safe_output_dir(output_dir)
        validate_directory_writable(output_dir)
        diagnostics["output_dir"] = output_dir

        _notify(0.05, "التحقق من صحة الملفات المدخلة... / Validating input files...")


        # 2. Ingest Catalogs
        current_stage = "catalog_ingestion"
        diagnostics["stage"] = current_stage
        _notify(0.10, "بدء قراءة وتجهيز كتالوجات الموردين... / Ingesting vendor catalogs...")
        
        all_catalogs = []
        catalog_count = len(catalog_files)

        for idx, cat_file in enumerate(catalog_files):
            _check_cancellation()
            if not os.path.isfile(cat_file):
                logger.warning(f"Catalog file does not exist: {cat_file}")
                continue

            base_name = os.path.basename(cat_file)
            w_raw = os.path.splitext(base_name)[0]
            w_name = normalize_vendor_name(w_raw)

            pct = 0.10 + ((idx + 1) / max(catalog_count, 1)) * 0.40
            _notify(pct, f"قراءة كتالوج ({idx+1}/{catalog_count}): {w_name}...")

            df_cat = pd.DataFrame()
            norm_cat = os.path.normpath(os.path.abspath(cat_file))
            cached_candidate = None
            if catalog_cache is not None:
                if hasattr(catalog_cache, "get") and not isinstance(catalog_cache, dict):
                    cand = catalog_cache.get(norm_cat)
                    if cand is None or (isinstance(cand, pd.DataFrame) and cand.empty):
                        cand = catalog_cache.get(cat_file)
                    if cand is not None and not (isinstance(cand, pd.DataFrame) and cand.empty):
                        cached_candidate = cand
                elif isinstance(catalog_cache, dict):
                    cand = catalog_cache.get(norm_cat)
                    if cand is None or (isinstance(cand, pd.DataFrame) and cand.empty):
                        cand = catalog_cache.get(cat_file)
                    if cand is not None and not (isinstance(cand, pd.DataFrame) and cand.empty):
                        cached_candidate = cand

            if cached_candidate is not None and not (isinstance(cached_candidate, pd.DataFrame) and cached_candidate.empty):
                verified_res = validate_cached_catalog(cached_candidate, norm_cat)
                if verified_res is not None:
                    df_cat = verified_res.to_dataframe()
                    logger.info(f"Using verified cached catalog for '{base_name}'.")
                elif isinstance(cached_candidate, CatalogResult):
                    # An explicit reviewed snapshot must never be replaced by a
                    # fresh extraction behind the user's acknowledgment.
                    raise PipelineExecutionError(
                        f"Catalog '{base_name}' changed after inspection. "
                        "Refresh the catalog, review the updated results, and run again.",
                        diagnostics={"catalog_to_refresh": norm_cat},
                    )
                else:
                    logger.info(
                        f"Cached catalog '{base_name}' is unverified, malformed, or stale on disk; re-parsing fresh copy."
                    )
            if df_cat.empty:
                # Consult CatalogCorrectionService so persisted corrections enter procurement automatically
                try:
                    try:
                        from .catalog_service import CatalogCorrectionService
                    except ImportError:
                        from catalog_service import CatalogCorrectionService
                    service = CatalogCorrectionService(cat_file)
                    service_res = service.get_refreshed_catalog_result()
                    if service_res is not None and service_res.dataframe is not None and not service_res.dataframe.empty:
                        df_cat = service_res.to_dataframe()
                        logger.info(
                            f"Loaded {len(df_cat)} catalog items with corrections via CatalogCorrectionService for '{base_name}'."
                        )
                except Exception as cat_svc_err:
                    logger.debug(f"CatalogCorrectionService consultation fallback for '{base_name}': {cat_svc_err}")

            if df_cat.empty and cat_file.lower().endswith('.pdf'):
                try:
                    parser_inst = PDFCatalogParser(cat_file, warehouse_name=w_name)
                    df_cat = parser_inst.parse()
                except Exception as cat_err:
                    logger.warning(f"Error parsing PDF catalog '{base_name}': {cat_err}")
            elif df_cat.empty and cat_file.lower().endswith(('.xlsx', '.xls', '.csv')):
                try:
                    df_cat = parse_excel_catalog(cat_file, warehouse_name=w_name)
                    if not df_cat.empty:
                        try:
                            fp = FileFingerprint.from_path(norm_cat)
                        except OSError:
                            fp = None
                        page_diag = PageDiagnostics(
                            page=1,
                            strategy="excel",
                            expected_count_known=True,
                            accepted_rows=len(df_cat),
                            groups=[
                                GroupDiagnostics(
                                    group=0,
                                    strategy="excel",
                                    candidate_rows=len(df_cat),
                                    accepted_rows=len(df_cat),
                                )
                            ],
                        )
                        diag = ImportDiagnostics(
                            pages=[page_diag],
                            accepted_rows=len(df_cat),
                            unique_records=len(df_cat),
                            duplicate_records=0,
                        )
                        res = CatalogResult(dataframe=df_cat, diagnostics=diag, fingerprint=fp)
                        df_cat = res.to_dataframe()
                except Exception as cat_err:
                    logger.warning(f"Error parsing Excel/CSV catalog '{base_name}': {cat_err}")

            cat_res = CatalogResult.from_dataframe(df_cat) if df_cat is not None else None
            if cat_res is not None:
                diagnostics["catalog_diagnostics"][norm_cat] = cat_res.diagnostics.to_dict()
                if cat_res.diagnostics.requires_acknowledgment:
                    token = cat_res.acknowledgment_token
                    if not allow_partial_imports and token not in accepted_tokens:
                        summary_str = cat_res.diagnostics.summary()
                        raise PipelineExecutionError(
                            f"Partial catalog import detected for '{base_name}' ({summary_str}). "
                            f"Explicit acknowledgment is required before procurement (token: {token}).",
                            diagnostics={
                                **diagnostics,
                                **cat_res.diagnostics.to_dict(),
                                "partial_catalog": norm_cat,
                                "acknowledgment_token": token,
                            },
                        )

            if cat_file.lower().endswith(('.xlsx', '.xls', '.csv')):
                problem = next((p for p in excel_catalog_problem(df_cat) if p), None)
                if problem:
                    diagnostics["catalog_warnings"][norm_cat] = problem
                    logger.warning(f"Catalog '{base_name}' has no usable items: {problem}")
                    _notify(pct, f"⚠️ {base_name}: {problem}")

            if df_cat is not None and not df_cat.empty:
                all_catalogs.append(df_cat)
                diagnostics["catalogs_processed"] += 1

        if not all_catalogs:
            raise ValueError(
                "Failed to extract valid catalog items from any of the provided catalog files. "
                "Consolidated catalog inventory contains 0 valid items. Procurement execution blocked."
            )

        consolidated_inventory = _build_consolidated_inventory(
            all_catalogs,
            allow_partial_imports=allow_partial_imports,
            accepted_tokens=accepted_tokens,
        )
        diagnostics["total_catalog_items"] = len(consolidated_inventory)
        unique_wh = len(consolidated_inventory['warehouse_name'].unique())
        
        _notify(0.55, f"تم تجميع {len(consolidated_inventory)} صنف عبر {unique_wh} مخزن مورد.")
        _check_cancellation()

        # 3. Ingest Purchase Orders
        current_stage = "order_ingestion"
        diagnostics["stage"] = current_stage
        _notify(0.60, "قراءة وتجميع طلبات الشراء... / Ingesting purchase orders...")

        all_orders = []
        all_order_exclusions = []
        order_count = len(order_files)

        for idx, ord_file in enumerate(order_files):
            _check_cancellation()
            if not os.path.isfile(ord_file):
                logger.warning(f"Order file does not exist: {ord_file}")
                continue

            base_name = os.path.basename(ord_file)
            pct = 0.60 + ((idx + 1) / max(order_count, 1)) * 0.12
            _notify(pct, f"قراءة ملف الطلبيات ({idx+1}/{order_count}): {base_name}...")

            try:
                df_order, exclusions = load_purchase_order(ord_file, return_exclusions=True)
                if exclusions:
                    all_order_exclusions.extend(exclusions)
                if df_order is not None and not df_order.empty:
                    all_orders.append(df_order)
                    diagnostics["orders_processed"] += 1
            except Exception as ord_err:
                logger.warning(f"Error parsing purchase order '{base_name}': {ord_err}")

        diagnostics["order_exclusions_count"] = len(all_order_exclusions)
        diagnostics["order_exclusions"] = [
            asdict(e) if hasattr(e, "__dataclass_fields__") else (e.__dict__ if hasattr(e, "__dict__") else str(e))
            for e in all_order_exclusions
        ]

        if not all_orders:
            if all_order_exclusions:
                diagnostics["outcome"] = "all_items_excluded"
                msg = (
                    f"All {len(all_order_exclusions)} item(s) across {order_count} purchase order file(s) "
                    "were intentionally excluded by old-price policy ('س ق' / 'ق س'). No procurement allocation performed."
                )
                logger.info(msg)
                raise PipelineExecutionError(msg, diagnostics=diagnostics)
            raise RuntimeError(
                f"Failed to load valid purchase order items from any of the {order_count} provided order file(s)."
            )

        # Deduplicate and combine multiple purchase orders if more than one
        if len(all_orders) == 1:
            buying_list = all_orders[0]
        else:
            combined_orders = pd.concat(all_orders, ignore_index=True)
            buying_list = combined_orders.groupby('requested_item', as_index=False).agg({
                'quantity': 'sum',
                'normalized_name': 'first',
                'dosage': 'first',
                'unit_size': 'first'
            })[['requested_item', 'normalized_name', 'dosage', 'unit_size', 'quantity']]

        diagnostics["total_order_items"] = len(buying_list)
        if buying_list.empty:
            raise ValueError("Consolidated purchase order contains zero valid requested items.")

        _notify(0.72, f"تم تجهيز {len(buying_list)} صنف فريد للشراء والتوزيع.")
        _check_cancellation()

        # 4. Resolve Reference Average Discounts Dataset & Run Allocation
        current_stage = "reference_discounts_loading"
        diagnostics["stage"] = current_stage
        target_avg_path = avg_discounts_file
        if not target_avg_path:
            target_avg_path = resolve_default_avg_discounts_path()

        avg_discounts_df = None
        if target_avg_path and os.path.isfile(target_avg_path):
            try:
                avg_discounts_df = load_average_discounts_file(target_avg_path)
                logger.info(f"Loaded {len(avg_discounts_df)} reference average discount items from {target_avg_path}")
            except Exception as ad_err:
                logger.warning(f"Failed to load average discounts file '{target_avg_path}': {ad_err}")
                avg_discounts_df = None

        from src.bench_trace import event
        event("allocation_start")
        current_stage = "allocation"
        diagnostics["stage"] = current_stage
        _notify(0.75, "جاري مطابقة الأصناف وتوزيعها على أعلى الخصومات... / Running allocation engine...")

        allocator = MedicineAllocator(consolidated_inventory, avg_discounts_df=avg_discounts_df)
        results = allocator.allocate_order(buying_list)

        # Reporting layer distinction: distinguish "offer found, discount unverified" from "out of stock"
        # Rows with unknown discounts were safely excluded from consolidated_inventory to protect procurement.
        # Annotate out_of_stock items that had catalog offers with unverified discounts.
        unverified_discount_names = set()
        for cat_df in all_catalogs:
            if "item_name" in cat_df.columns and "discount_rate" in cat_df.columns:
                unverified_mask = cat_df["discount_rate"].isna()
                for nm in cat_df.loc[unverified_mask, "item_name"].dropna().astype(str):
                    clean_nm = nm.strip().lower()
                    if clean_nm:
                        unverified_discount_names.add(clean_nm)
                        norm_nm = normalize_arabic_text(clean_nm)
                        if norm_nm:
                            unverified_discount_names.add(norm_nm)

        unverified_offer_count = 0
        oos_df = results.get("out_of_stock")
        if isinstance(oos_df, pd.DataFrame) and not oos_df.empty:
            for idx in oos_df.index:
                req = str(oos_df.loc[idx, "اسم الصنف المطلوب"]).strip().lower()
                norm_req = normalize_arabic_text(req)
                if req in unverified_discount_names or norm_req in unverified_discount_names:
                    oos_df.loc[idx, "حالة التوفر"] = "عرض متاح ولكن الخصم غير مؤكد (مستبعد للأمان)"
                    oos_df.loc[idx, "ملاحظات المتابعة والبحث"] = "تم العثور على الصنف في الكتالوج ولكن نسبة الخصم غير مؤكدة، تم استبعاده لضمان الأمان المالي."
                    unverified_offer_count += 1

        kpis = results.get('kpis', {})
        kpis['unverified_discount_items'] = unverified_offer_count
        diagnostics['unverified_discount_items'] = unverified_offer_count
        matched = kpis.get('matched_items', 0)
        total_req = kpis.get('total_items', len(buying_list))
        _notify(0.85, f"اكتمل التوزيع: تم تخصيص {matched} من {total_req} صنف بنجاح.")
        _check_cancellation()

        event("allocation_end")
        event("discounts_start")
        # Above-average discounts evaluation across reference dataset
        above_avg_df = pd.DataFrame()
        if avg_discounts_df is not None and not avg_discounts_df.empty:
            _notify(0.85, "تقييم الأصناف ذات الخصومات الأعلى من المرجح... / Evaluating above-average discounts...")
            try:
                above_avg_df = evaluate_above_average_discounts(avg_discounts_df, allocator, progress_callback=_notify)
                logger.info(f"Evaluated {len(above_avg_df)} medications with catalog discounts exceeding reference average")
            except Exception as eval_err:
                logger.warning(f"Error evaluating above-average discounts: {eval_err}")
                above_avg_df = pd.DataFrame()

        results['above_average_discounts'] = above_avg_df
        per_wh_above_avg = getattr(above_avg_df, 'attrs', {}).get('per_warehouse', {})
        results['per_warehouse_above_average_discounts'] = per_wh_above_avg

        event("discounts_end")
        event("excel_start")
        # 5. Generate Arabic Excel Report
        current_stage = "report_generation"
        diagnostics["stage"] = current_stage
        _notify(0.90, "جاري إنشاء تقرير المشتريات المجمع (RTL)... / Generating Excel report...")

        report_gen = ArabicExcelReportGenerator(results, output_dir=output_dir)
        primary_report_path = report_gen.generate(custom_date_str=custom_date_str)
        primary_report_path = os.path.abspath(primary_report_path)
        arabic_report_path = primary_report_path

        event("excel_end")
        current_stage = "completed"
        diagnostics["stage"] = current_stage
        _notify(1.0, "اكتملت العملية بنجاح! / Procurement pipeline completed successfully!")

        return {
            'results': results,
            'report_path': primary_report_path,
            'arabic_report_path': arabic_report_path,
            'output_dir': output_dir,
            'kpis': kpis,
            'above_average_discounts': above_avg_df,
            'per_warehouse_above_average_discounts': per_wh_above_avg,
            'catalog_diagnostics': diagnostics.get("catalog_diagnostics", {}),
            'diagnostics': diagnostics,
        }

    except PipelineExecutionError as p_exc:
        if not p_exc.diagnostics:
            diagnostics["error_type"] = type(p_exc).__name__
            diagnostics["error_message"] = str(p_exc)
            p_exc.diagnostics = diagnostics
        elif "stage" not in p_exc.diagnostics:
            p_exc.diagnostics.setdefault("stage", current_stage)
            p_exc.diagnostics.setdefault("error_message", str(p_exc))
        raise
    except InterruptedError:
        logger.info("Procurement pipeline was cancelled by caller.")
        raise
    except Exception as exc:
        diagnostics["error_type"] = type(exc).__name__
        diagnostics["error_message"] = str(exc)
        diagnostics["traceback"] = traceback.format_exc()
        logger.error(f"Pipeline failure at stage '{current_stage}': {exc}\n{diagnostics['traceback']}")
        raise PipelineExecutionError(
            f"Procurement pipeline failed at stage '{current_stage}': {exc}",
            diagnostics=diagnostics
        ) from exc
