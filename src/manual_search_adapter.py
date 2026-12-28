# -*- coding: utf-8 -*-
"""
Manual Search Adapter Module.
Provides a thin, non-altering adapter wrapping MedicineAllocator._find_safe_candidates
for interactive manual medication search without changing candidate generation,
scoring, thresholds, ranking, or procurement allocation logic.
"""
from __future__ import annotations

import os
import re
import logging
import threading
from dataclasses import dataclass, field
from typing import Optional, List, Dict, Any, Tuple
import pandas as pd
from rapidfuzz import fuzz

try:
    from .allocator import MedicineAllocator
    from .controller import global_catalog_cache, inspect_catalog
    from .catalog_diagnostics import CatalogResult
    from .normalizer import normalize_vendor_name
    from .average_discounts import load_average_discounts_file, resolve_default_avg_discounts_path
except ImportError:
    from allocator import MedicineAllocator
    from controller import global_catalog_cache, inspect_catalog
    from catalog_diagnostics import CatalogResult
    from normalizer import normalize_vendor_name
    from average_discounts import load_average_discounts_file, resolve_default_avg_discounts_path

try:
    from .catalog_reader import MAX_APPROVED_CATALOG_PRICE
except ImportError:
    try:
        from catalog_reader import MAX_APPROVED_CATALOG_PRICE
    except ImportError:
        MAX_APPROVED_CATALOG_PRICE = 100000.0

logger = logging.getLogger("ManualSearchAdapter")

_ARABIC_DIACRITICS_RE = re.compile(r"[\u064B-\u065F\u0670\u0640]")
_SEARCH_SEP_RE = re.compile(r"[^\w\u0600-\u06FF]+")
_ARABIC_NORM_TABLE = str.maketrans({
    "أ": "ا",
    "إ": "ا",
    "آ": "ا",
    "ٱ": "ا",
    "ة": "ه",
    "ى": "ي",
    "ؤ": "و",
    "ئ": "ي",
})


def _normalize_search_text(text: str) -> str:
    """Normalizes Arabic/English text for fast, forgiving interactive prefix & substring search."""
    if not text:
        return ""
    s = _ARABIC_DIACRITICS_RE.sub("", str(text)).translate(_ARABIC_NORM_TABLE).lower()
    s = _SEARCH_SEP_RE.sub(" ", s).strip()
    return s


@dataclass
class SearchResultItem:
    medicine_name: str
    warehouse_name: str
    base_price: float
    discount_pct: float          # 100 * discount_rate
    net_price: Optional[float]
    ref_discount_pct: Optional[float]


@dataclass
class ManualSearchResult:
    job_id: int
    catalog_gen_id: int
    query: str
    warehouse_filter: Optional[str]
    sort_mode: str               # "best_match" or "highest_discount"
    candidates: List[SearchResultItem]
    reference_benchmark: Optional[Dict[str, Any]]
    total_matches: int
    catalog_errors: List[str]


class ManualSearchAdapter:
    """
    Thin adapter wrapping MedicineAllocator._find_safe_candidates.
    Enforces thread-safety, warehouse filtering, 100-row render cap,
    display field contracts, and reference benchmark isolation.
    """

    def __init__(
        self,
        catalog_files: List[str],
        catalog_gen_id: int = 0,
        avg_discounts_path: Optional[str] = None
    ) -> None:
        self.catalog_files = list(dict.fromkeys([os.path.normpath(os.path.abspath(f)) for f in catalog_files if f]))
        self.catalog_gen_id = catalog_gen_id
        self.avg_discounts_path = avg_discounts_path
        self._lock = threading.RLock()
        self.warehouses: List[str] = []
        self.catalog_errors: List[str] = []
        self._allocator: Optional[MedicineAllocator] = None
        self._search_index: List[Tuple[Any, str, List[str], float]] = []
        self._build_index()

    def _build_index(self) -> None:
        with self._lock:
            eligible_dfs: List[pd.DataFrame] = []
            noise_values = {'nan', 'none', '', 'null', 'صنف', 'الصنف', 'اسم الصنف', 'البيان', 'item', 'name'}

            for path in self.catalog_files:
                if not os.path.isfile(path):
                    self.catalog_errors.append(f"Catalog file not found: {os.path.basename(path)}")
                    continue

                cat_df = global_catalog_cache.get(path)
                if cat_df is None:
                    try:
                        cat_res = inspect_catalog(path, refresh=False)
                        if cat_res is not None and cat_res.dataframe is not None and not cat_res.dataframe.empty:
                            cat_df = cat_res.to_dataframe()
                        else:
                            if cat_res and cat_res.diagnostics and cat_res.diagnostics.errors:
                                self.catalog_errors.extend(cat_res.diagnostics.errors)
                            cat_df = None
                    except Exception as exc:
                        self.catalog_errors.append(f"Failed to inspect {os.path.basename(path)}: {exc}")
                        cat_df = None

                if cat_df is None or cat_df.empty:
                    continue

                clean = cat_df.copy(deep=True)

                # Filter out rejected rows and unresolved review issues per procurement rules
                res = CatalogResult.from_dataframe(cat_df)
                excluded_sids = set()
                if res is not None and res.diagnostics is not None:
                    for p in getattr(res.diagnostics, "pages", []):
                        for g in getattr(p, "groups", []):
                            for r in getattr(g, "rows", []):
                                if getattr(r, "outcome", None) in ("rejected", "unprocessed") and getattr(r, "source_id", None):
                                    excluded_sids.add(r.source_id)
                if res is not None:
                    for iss in getattr(res, "review_issues", []):
                        if not getattr(iss, "resolved", False) and getattr(iss, "source_id", None):
                            excluded_sids.add(iss.source_id)

                if excluded_sids and "source_id" in clean.columns:
                    clean = clean[~clean["source_id"].isin(excluded_sids)]

                # Field validation safeguards
                if "item_name" in clean.columns:
                    clean = clean[clean["item_name"].astype(str).str.strip().str.len() > 1]
                    clean = clean[~clean["item_name"].astype(str).str.strip().str.lower().isin(noise_values)]

                if "base_price" in clean.columns:
                    clean["base_price"] = pd.to_numeric(clean["base_price"], errors="coerce")
                    clean = clean[(clean["base_price"] > 0.0) & (clean["base_price"] <= MAX_APPROVED_CATALOG_PRICE)]

                if "discount_rate" in clean.columns:
                    clean["discount_rate"] = pd.to_numeric(clean["discount_rate"], errors="coerce")
                    clean = clean[clean["discount_rate"].notna() & (clean["discount_rate"] >= 0.0) & (clean["discount_rate"] <= 0.85)]

                if "stock_status" in clean.columns:
                    clean = clean[clean["stock_status"].fillna(True).astype(bool)]

                if not clean.empty:
                    if "warehouse_name" not in clean.columns:
                        raw_wh = os.path.splitext(os.path.basename(path))[0]
                        clean["warehouse_name"] = normalize_vendor_name(raw_wh)
                    eligible_dfs.append(clean)

            if eligible_dfs:
                consolidated = pd.concat(eligible_dfs, ignore_index=True)
            else:
                consolidated = pd.DataFrame(columns=[
                    'warehouse_name', 'item_name', 'base_price', 'discount_rate', 'stock_status'
                ])

            # Isolated reference loading
            avg_df = None
            try:
                target_ref = self.avg_discounts_path or resolve_default_avg_discounts_path()
                if target_ref and os.path.isfile(target_ref):
                    avg_df = load_average_discounts_file(target_ref)
            except Exception as exc:
                logger.warning(f"Manual search: reference discount loading skipped or failed: {exc}")
                avg_df = None

            self._allocator = MedicineAllocator(
                warehouse_inventory=consolidated,
                enable_ai=False,
                avg_discounts_df=avg_df
            )
            self.warehouses = sorted(list(consolidated['warehouse_name'].dropna().unique())) if not consolidated.empty else []

            # Build lightweight normalized search index for instant 2+ letter interactive search
            self._search_index = []
            if self._allocator is not None and hasattr(self._allocator, "valid_inv") and not self._allocator.valid_inv.empty:
                for row_idx, row in self._allocator.valid_inv.iterrows():
                    raw_name = str(row.get("item_name", "") or "")
                    norm_name = _normalize_search_text(raw_name)
                    if not norm_name:
                        continue
                    tokens = norm_name.split()
                    try:
                        disc = float(row.get("discount_rate", 0.0) or 0.0)
                    except (ValueError, TypeError):
                        disc = 0.0
                    self._search_index.append((row_idx, norm_name, tokens, disc))

    def _interactive_search_indices(self, clean_q: str, exclude_indices: set) -> List[Any]:
        """
        Matches catalog items interactively starting from 2 letters:
          Tier 1 (100): Full normalized name starts with query
          Tier 2 (90):  Every query token is a prefix of a word in the item name
          Tier 3 (80):  Every query token appears as a substring in the item name
          Tier 4 (60+): Fuzzy token match for typos (queries >= 3 chars when direct hits < 30)
        """
        norm_q = _normalize_search_text(clean_q)
        compact_q = norm_q.replace(" ", "")
        if len(compact_q) < 2:
            return []

        q_tokens = norm_q.split()
        scored: List[Tuple[int, int, int, float, Any]] = []
        fuzzy_candidates: List[Tuple[Any, str, List[str], float]] = []

        for row_idx, norm_name, tokens, disc in self._search_index:
            if row_idx in exclude_indices:
                continue

            # Tier 1: Exact prefix of full normalized name
            if norm_name.startswith(norm_q):
                scored.append((-100, 0, len(norm_name), -disc, row_idx))
                continue

            # Tier 2: Every query token matches the start of at least one word
            if all(any(tok.startswith(qt) for tok in tokens) for qt in q_tokens):
                first_pos = norm_name.find(q_tokens[0])
                scored.append((-90, first_pos if first_pos >= 0 else 999, len(norm_name), -disc, row_idx))
                continue

            # Tier 3: Every query token appears anywhere as a substring
            if all(qt in norm_name for qt in q_tokens):
                first_pos = norm_name.find(q_tokens[0])
                scored.append((-80, first_pos if first_pos >= 0 else 999, len(norm_name), -disc, row_idx))
                continue

            # Collect for optional fuzzy typo pass (only for >= 3-char queries)
            if len(compact_q) >= 3:
                fuzzy_candidates.append((row_idx, norm_name, tokens, disc))

        # Tier 4: Fuzzy typo fallback when direct prefix/substring matches are scarce
        if len(compact_q) >= 3 and len(scored) < 30 and fuzzy_candidates:
            min_fuzzy = 84 if len(compact_q) >= 4 else 88
            first_char = q_tokens[0][0]
            for row_idx, norm_name, tokens, disc in fuzzy_candidates:
                # Require first-character match on at least one token for speed & precision
                if not any(tok and tok[0] == first_char for tok in tokens):
                    continue
                if len(q_tokens) == 1:
                    qt = q_tokens[0]
                    best_tok_score = max(
                        (
                            fuzz.ratio(qt, tok[:max(len(qt), len(tok))])
                            if abs(len(tok) - len(qt)) <= 3
                            else fuzz.ratio(qt, tok[:len(qt) + 1])
                            for tok in tokens
                            if tok and tok[0] == first_char
                        ),
                        default=0,
                    )
                    if best_tok_score >= min_fuzzy:
                        scored.append((-int(best_tok_score * 0.75), 0, len(norm_name), -disc, row_idx))
                else:
                    # Multi-token query: every token must closely match some word in the item
                    all_close = True
                    total_s = 0.0
                    for qt in q_tokens:
                        best_t = max((fuzz.ratio(qt, tok) for tok in tokens), default=0.0)
                        if best_t < min_fuzzy:
                            all_close = False
                            break
                        total_s += best_t
                    if all_close:
                        avg_s = total_s / len(q_tokens)
                        scored.append((-int(avg_s * 0.75), 0, len(norm_name), -disc, row_idx))

        scored.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
        return [item[4] for item in scored]

    def search(
        self,
        query: str,
        warehouse_filter: Optional[str] = None,
        sort_mode: str = "best_match",
        job_id: int = 0
    ) -> ManualSearchResult:
        with self._lock:
            clean_q = query.strip() if query else ""
            norm_wh = None if warehouse_filter in [None, "", "All", "الكل", "جميع المخازن", "الكل / All"] else warehouse_filter
            norm_sort = "highest_discount" if sort_mode == "highest_discount" else "best_match"

            if not self._allocator or not hasattr(self._allocator, 'valid_inv') or self._allocator.valid_inv.empty:
                return ManualSearchResult(
                    job_id=job_id,
                    catalog_gen_id=self.catalog_gen_id,
                    query=query,
                    warehouse_filter=warehouse_filter,
                    sort_mode=sort_mode,
                    candidates=[],
                    reference_benchmark=None,
                    total_matches=0,
                    catalog_errors=list(self.catalog_errors),
                )

            # Blank query browsing vs. 2+ letter interactive + safe matching
            if not clean_q:
                pool = self._allocator.valid_inv.copy()
                ref_benchmark = None
            elif len(_normalize_search_text(clean_q).replace(" ", "")) < 2:
                # Start matching strictly from 2 letters
                pool = self._allocator.valid_inv.iloc[0:0]
                ref_benchmark = None
            else:
                safe_pool = self._allocator._find_safe_candidates(clean_q)
                safe_idx_set = set(safe_pool.index.tolist()) if not safe_pool.empty else set()
                extra_idxs = self._interactive_search_indices(clean_q, exclude_indices=safe_idx_set)
                if extra_idxs:
                    extra_pool = self._allocator.valid_inv.loc[extra_idxs]
                    pool = pd.concat([safe_pool, extra_pool]) if not safe_pool.empty else extra_pool
                else:
                    pool = safe_pool
                ref_rate = self._allocator._lookup_ref_discount(clean_q)
                if ref_rate is not None and ref_rate > 0.0:
                    ref_benchmark = {
                        "query": clean_q,
                        "rate": float(ref_rate),
                        "discount_pct": round(float(ref_rate) * 100.0, 2),
                        "formatted_pct": f"{float(ref_rate) * 100.0:.1f}%",
                        "ref_discount_pct": round(float(ref_rate) * 100.0, 1),
                        "ref_discount_str": f"{float(ref_rate) * 100.0:.1f}%",
                    }
                else:
                    ref_benchmark = None

            # Warehouse filter
            if norm_wh and not pool.empty and "warehouse_name" in pool.columns:
                pool = pool[pool['warehouse_name'] == norm_wh]

            # Sorting
            if norm_sort == "highest_discount" and not pool.empty and "discount_rate" in pool.columns:
                pool = pool.sort_values(by='discount_rate', ascending=False, kind='mergesort')
            # "best_match" preserves pool order verbatim

            total_matches = len(pool)
            display_df = pool.iloc[:100]

            result_items: List[SearchResultItem] = []
            for _, row in display_df.iterrows():
                med_name = str(row.get('item_name', ''))
                wh_name = str(row.get('warehouse_name', ''))

                try:
                    bp = float(row.get('base_price', 0.0) or 0.0)
                except (ValueError, TypeError):
                    bp = 0.0

                try:
                    dr = float(row.get('discount_rate', 0.0) or 0.0)
                except (ValueError, TypeError):
                    dr = 0.0

                disc_pct = round(dr * 100.0, 2)
                net_price = round(bp * (1.0 - dr), 2) if (bp > 0.0 and 0.0 <= dr <= 1.0) else None

                ref_item_rate = self._allocator._lookup_ref_discount(clean_q, med_name) if clean_q else None
                ref_disc_pct = round(float(ref_item_rate) * 100.0, 2) if ref_item_rate is not None else (
                    ref_benchmark["discount_pct"] if ref_benchmark else None
                )

                result_items.append(SearchResultItem(
                    medicine_name=med_name,
                    warehouse_name=wh_name,
                    base_price=bp,
                    discount_pct=disc_pct,
                    net_price=net_price,
                    ref_discount_pct=ref_disc_pct,
                ))

            return ManualSearchResult(
                job_id=job_id,
                catalog_gen_id=self.catalog_gen_id,
                query=query,
                warehouse_filter=warehouse_filter,
                sort_mode=sort_mode,
                candidates=result_items,
                reference_benchmark=ref_benchmark,
                total_matches=total_matches,
                catalog_errors=list(self.catalog_errors),
            )
