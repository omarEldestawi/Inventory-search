# -*- coding: utf-8 -*-
"""
High-precision, clinically validated allocation engine.
Maximizes discount rate while enforcing zero cross-drug substitutions,
exact strength validation, and formulation consistency.
Features two-pass hybrid architecture:
  Pass 1: Ultra-fast local deterministic matching with canonical brand indexing (0ms, 0 API calls).
  Pass 2: Gemini Flash semantic assistant for Arabic transliterations & brand aliases,
          strictly guarded by Hard Clinical Safety Gates.
"""
import os
import re
import functools
import logging
from typing import Optional, Dict, Any, List, Set, Union, Callable, Tuple
import numpy as np
import pandas as pd
from rapidfuzz import fuzz
from .normalizer import extract_dosage_form, extract_canonical_brand, extract_sorted_brand_tokens
from .pharma_matcher import (
    is_safe_pharmaceutical_match,
    extract_core_brand_root,
    extract_form_category,
    check_strength_compatibility,
    check_modifier_compatibility,
    clean_arabic_string
)
from .gemini_matcher import GeminiMedicineMatcher

try:
    from .medication_db import MedicationDB, DEFAULT_DB_PATH
except ImportError:
    try:
        from medication_db import MedicationDB, DEFAULT_DB_PATH
    except ImportError:
        MedicationDB = None
        DEFAULT_DB_PATH = None

try:
    from .average_discounts import clean_medication_display_name, _normalize_discount_rate
except ImportError:
    try:
        from average_discounts import clean_medication_display_name, _normalize_discount_rate
    except ImportError:
        clean_medication_display_name = None
        _normalize_discount_rate = None

if clean_medication_display_name is None:
    def clean_medication_display_name(text: str) -> str:
        if not text:
            return ""
        cleaned = str(text).strip()
        cleaned = re.sub(r'(?i)^\s*x+\s*(?=[\u0600-\u06FF\s])', '', cleaned)
        cleaned = re.sub(r'(?i)(?<=[\u0600-\u06FF\s])\s*x+\s*$', '', cleaned)
        cleaned = re.sub(r'^[xX]{2,}(?=[A-Z][a-z])', '', cleaned)
        cleaned = re.sub(r'(?i)^\s*x{2,}\s*', '', cleaned)
        cleaned = re.sub(r'(?<=[a-zA-Z]x)[xX]{2,}\s*$', '', cleaned)
        cleaned = re.sub(r'(?i)\s*x{2,}\s*$', '', cleaned)
        return cleaned.strip()

if _normalize_discount_rate is None:
    def _normalize_discount_rate(val: Any) -> Optional[float]:
        if val is None or pd.isna(val):
            return None
        try:
            v_str = str(val).strip()
            is_pct = '%' in v_str
            v_clean = v_str.replace('%', '').strip()
            v_float = float(v_clean)
            if is_pct or v_float > 1.0:
                v_float = v_float / 100.0
            return max(0.0, min(1.0, v_float))
        except Exception:
            return None

logger = logging.getLogger("MedicineAllocator")

NOISE_TOKENS = {
    'مجم', 'قرص', 'كبسول', 'امبول', 'شراب', 'نقط', 'مل', 'جرام', 'جم', 'اكياس',
    'مرهم', 'كريم', 'شريط', 'تابلت', 'فيال', 'لبوس', 'بخاخ', 'غسول', 'دش',
    'سيرم', 'زيت', 'لوشن', 'معجون', 'اقراص', 'كبسولات', 'امبولات', 'شرايط',
    'فيالات', 'لوسيون', 'بودرة', 'محلول', 'جل', 'جيل', 'حبيبات', 'فوار',
    'قمع', 'اقماع', 'جديد', 'قديم', 'سعر', 'خاص', 'كبير', 'صغير', 'باكو', 'علبة',
    'علبه', 'كرتون', 'كرتونه', 'باكت', 'شيط', 'سريعة', 'فوري', 'معلق', 'س.ج', 'س.ق',
    'فورت', 'بلس', 'بلاس', 'اكسترا', 'كومبليكس', 'ادفانس', 'ريتارد', 'اطفال',
    'شريطين', 'كبار', 'مطهر', 'مساج', 'فطريات', 'للفطريات', 'مهبلي', 'حساسية',
    'شركة', 'مخزن', 'فارما', 'فارم', 'جروب', 'الدواء', 'توزيع', 'جملة', 'عرض',
    'ابيكو', 'فاركو', 'سيد', 'امون', 'سانوفي', 'سيديكو', 'ماش', 'ايبيكو', 'دلتا', 'مينا'
}

@functools.lru_cache(maxsize=32768)
def _extract_clean_brand_tokens_str_cached(text: str) -> frozenset:
    """Extracts distinctive brand tokens (length >= 3) excluding common dosage, unit, and commercial noise."""
    if not text:
        return frozenset()
    cleaned = clean_arabic_string(text)
    toks = set()
    for w in cleaned.split():
        if len(w) >= 3 and w not in NOISE_TOKENS and not w.isdigit():
            toks.add(w)
            if w.startswith('ال') and len(w) > 4:
                toks.add(w[2:])
    br = extract_core_brand_root(text)
    if br:
        for w in br.split():
            if len(w) >= 3 and w not in NOISE_TOKENS and not w.isdigit():
                toks.add(w)
                if w.startswith('ال') and len(w) > 4:
                    toks.add(w[2:])
    return frozenset(toks)


def _extract_clean_brand_tokens_cached(text: Any) -> frozenset:
    """Type-safe wrapper around string-only LRU cache for distinctive brand token extraction."""
    if not text:
        return frozenset()
    if not isinstance(text, str):
        text = str(text)
    return _extract_clean_brand_tokens_str_cached(text)


_extract_clean_brand_tokens_cached.cache_clear = _extract_clean_brand_tokens_str_cached.cache_clear
_extract_clean_brand_tokens_cached.cache_info = _extract_clean_brand_tokens_str_cached.cache_info


def _extract_clean_brand_tokens(text: str) -> Set[str]:
    """Extracts distinctive brand tokens (length >= 3) excluding common dosage, unit, and commercial noise."""
    return set(_extract_clean_brand_tokens_cached(text))

class MedicineAllocator:
    def __init__(
        self,
        warehouse_inventory: Optional[pd.DataFrame] = None,
        enable_ai: Optional[bool] = None,
        medication_db: Optional[Any] = None,
        avg_discounts_df: Optional[pd.DataFrame] = None
    ):
        """
        warehouse_inventory DataFrame with columns:
        ['warehouse_name', 'item_name', 'normalized_name', 'dosage', 'unit_size', 'base_price', 'discount_rate', 'stock_status']
        """
        if warehouse_inventory is None:
            warehouse_inventory = pd.DataFrame()
        self.inventory = warehouse_inventory
        self.warehouses = sorted(list(self.inventory['warehouse_name'].unique())) if not self.inventory.empty else []
        self.gemini_matcher = GeminiMedicineMatcher()
        if enable_ai is not None:
            self.gemini_matcher.enabled = enable_ai

        if medication_db is not None:
            self.medication_db = medication_db if medication_db is not False else None
        elif MedicationDB is not None:
            try:
                self.medication_db = MedicationDB()
                logger.info(
                    f"MedicationDB initialized successfully from {self.medication_db.db_path} "
                    f"({self.medication_db.count_standards()} standards, {self.medication_db.count_aliases()} aliases, "
                    f"read_only={getattr(self.medication_db, '_is_read_only', False)})"
                )
            except Exception as e:
                logger.error(f"Failed to auto-load MedicationDB: {e}", exc_info=True)
                self.medication_db = None
        else:
            self.medication_db = None

        if self.medication_db:
            # Memoize MedicationDB.resolve to avoid redundant regex/unreverse passes on repeated strings
            _orig_resolve = self.medication_db.resolve
            _resolve_memo = {}

            def _memoized_resolve(query: str):
                if not query:
                    return None
                if query not in _resolve_memo:
                    _resolve_memo[query] = _orig_resolve(query)
                return _resolve_memo[query]

            self.medication_db.resolve = _memoized_resolve

        self.standard_id_index = {}
        
        # Pre-index inventory with canonical brand and brand tokens for ultra-fast matching
        if not self.inventory.empty:
            self.inventory = self.inventory.copy()
            self.inventory['brand_root'] = self.inventory['item_name'].apply(extract_core_brand_root)
            self.inventory['canonical_brand'] = self.inventory['item_name'].apply(extract_canonical_brand)
            self.inventory['sorted_brand'] = self.inventory['item_name'].apply(extract_sorted_brand_tokens)
            self.valid_inv = self.inventory[self.inventory['stock_status'] == True].copy().reset_index(drop=True)
            self._inv_names = self.valid_inv['item_name'].tolist()
            self._inv_warehouses = self.valid_inv['warehouse_name'].tolist()
            self._inv_discounts = [
                np.float64(x) if (x is not None and not pd.isna(x)) else np.float64(np.nan)
                for x in self.valid_inv['discount_rate'].tolist()
            ]
            self._inv_base_prices = [
                float(x) if (x is not None and not pd.isna(x)) else 0.0
                for x in (self.valid_inv['base_price'].tolist() if 'base_price' in self.valid_inv.columns else [0.0] * len(self.valid_inv))
            ]
            self.valid_inv_names = dict(enumerate(self._inv_names))
            self.valid_inv_discounts = dict(enumerate(self._inv_discounts))
            
            # Fast index mappings - Tier 1
            self.canonical_index = {}
            self.sorted_brand_index = {}
            self.brand_root_index = {}
            self.brand_root_ns_index = {}
            self.brand_root_no_al_index = {}
            self.valid_inv_brand_roots_no_al = {}
            
            # Fast index mappings - Tier 2 (Token-anchored inverted index)
            self.token_index = {}
            
            # Fast index mappings - Tier 3 (Form category and first-char sound index)
            self.form_category_index = {}
            self.first_char_index = {}
            
            c_brands = self.valid_inv['canonical_brand'].tolist()
            s_brands = self.valid_inv['sorted_brand'].tolist()
            b_roots = self.valid_inv['brand_root'].tolist()
            form_cats = self.valid_inv['item_name'].apply(extract_form_category).tolist()
            
            for idx in range(len(self.valid_inv)):
                name = self.valid_inv_names[idx]
                if self.medication_db:
                    std_rec = self.medication_db.resolve(name)
                    if std_rec and "id" in std_rec:
                        self.standard_id_index.setdefault(std_rec["id"], []).append(idx)

                cb = c_brands[idx]
                if cb:
                    self.canonical_index.setdefault(cb, []).append(idx)
                sb = s_brands[idx]
                if sb:
                    self.sorted_brand_index.setdefault(sb, []).append(idx)
                br = b_roots[idx]
                if br:
                    self.brand_root_index.setdefault(br, []).append(idx)
                    br_ns = br.replace(' ', '')
                    if br_ns:
                        self.brand_root_ns_index.setdefault(br_ns, []).append(idx)
                        br_no_al = br_ns[2:] if br_ns.startswith('ال') and len(br_ns) > 4 else br_ns
                        self.valid_inv_brand_roots_no_al[idx] = br_no_al
                        if br_no_al:
                            self.brand_root_no_al_index.setdefault(br_no_al, []).append(idx)
                            self.first_char_index.setdefault(br_no_al[0], []).append(idx)
                
                # Tier 2 Tokens
                for tok in _extract_clean_brand_tokens_cached(name):
                    self.token_index.setdefault(tok, []).append(idx)
                    
                # Tier 3 Form Category
                fc = form_cats[idx]
                self.form_category_index.setdefault(fc, []).append(idx)
                
            # Prune frequent tokens (stop-words) to ensure lightning-fast O(1) lookups
            self.token_index = {tok: idxs for tok, idxs in self.token_index.items() if len(idxs) <= 35}
            self._form_category_sets = {fc: frozenset(idxs) for fc, idxs in self.form_category_index.items()}
            self._first_char_sets = {ch: frozenset(idxs) for ch, idxs in self.first_char_index.items()}
        else:
            self.valid_inv = pd.DataFrame()
            self._inv_names = []
            self._inv_warehouses = []
            self._inv_discounts = []
            self._inv_base_prices = []
            self.valid_inv_names = {}
            self.valid_inv_discounts = {}
            self.canonical_index = {}
            self.sorted_brand_index = {}
            self.brand_root_index = {}
            self.brand_root_ns_index = {}
            self.brand_root_no_al_index = {}
            self.valid_inv_brand_roots_no_al = {}
            self.token_index = {}
            self.form_category_index = {}
            self.first_char_index = {}
            self._form_category_sets = {}
            self._first_char_sets = {}

        self.avg_discounts_df = avg_discounts_df
        self.ref_discount_map: Dict[str, float] = {}
        self.std_id_ref_map: Dict[int, float] = {}
        if avg_discounts_df is not None and not avg_discounts_df.empty:
            self._build_ref_discount_indexes(avg_discounts_df)

    def _build_ref_discount_indexes(self, df: pd.DataFrame):
        """Indexes reference average discounts for O(1) PO allocation enrichment."""
        name_col = 'clean_name' if 'clean_name' in df.columns else None
        disc_col = 'avg_discount_rate' if 'avg_discount_rate' in df.columns else None

        if not name_col:
            for c in df.columns:
                if any(k in str(c) for k in ['إسم الصنف', 'اسم الصنف', 'الصنف', 'صنف', 'item_name', 'name']):
                    name_col = c
                    break
        if not disc_col:
            for c in df.columns:
                if any(k in str(c) for k in ['خصم مرجح', 'الخصم المرجح', 'مرجح', 'avg_discount', 'discount']):
                    disc_col = c
                    break

        if not name_col or not disc_col:
            return

        names = df[name_col].tolist()
        discs = df[disc_col].tolist()

        for raw_val, disc_val in zip(names, discs):
            if raw_val is None or pd.isna(raw_val) or disc_val is None or pd.isna(disc_val):
                continue

            raw_s = str(raw_val).strip()
            if not raw_s or raw_s.lower() in ['none', 'nan']:
                continue
            clean_s = clean_medication_display_name(raw_s)

            norm_disc = _normalize_discount_rate(disc_val) if _normalize_discount_rate else None
            if norm_disc is None or norm_disc < 0.0:
                continue

            # Store in direct mapping
            if clean_s:
                self.ref_discount_map[clean_s] = norm_disc
                clean_ar = clean_arabic_string(clean_s)
                if clean_ar:
                    self.ref_discount_map[clean_ar] = norm_disc
            if raw_s:
                self.ref_discount_map[raw_s] = norm_disc
                if raw_s != clean_s:
                    raw_ar = clean_arabic_string(raw_s)
                    if raw_ar:
                        self.ref_discount_map[raw_ar] = norm_disc

            # Standard ID mapping via MedicationDB
            if self.medication_db:
                std_rec = self.medication_db.resolve(clean_s)
                if not std_rec and raw_s != clean_s:
                    std_rec = self.medication_db.resolve(raw_s)
                if std_rec and "id" in std_rec:
                    self.std_id_ref_map[std_rec["id"]] = norm_disc

    def _lookup_ref_discount(self, req_item: str, winning_catalog_item: Optional[str] = None) -> Optional[float]:
        """Looks up reference average discount for an order item."""
        if not self.ref_discount_map and not self.std_id_ref_map:
            return None

        clean_req = clean_medication_display_name(req_item)
        if clean_req in self.ref_discount_map:
            return self.ref_discount_map[clean_req]

        if req_item in self.ref_discount_map:
            return self.ref_discount_map[req_item]

        norm_ar = clean_arabic_string(clean_req)
        if norm_ar in self.ref_discount_map:
            return self.ref_discount_map[norm_ar]

        # Standard ID lookup
        if self.medication_db and self.std_id_ref_map:
            std_rec = self.medication_db.resolve(clean_req) or self.medication_db.resolve(req_item)
            if std_rec and "id" in std_rec and std_rec["id"] in self.std_id_ref_map:
                return self.std_id_ref_map[std_rec["id"]]

        # Winning catalog item lookup
        if winning_catalog_item:
            clean_win = clean_medication_display_name(winning_catalog_item)
            if clean_win in self.ref_discount_map:
                return self.ref_discount_map[clean_win]
            win_ar = clean_arabic_string(clean_win)
            if win_ar in self.ref_discount_map:
                return self.ref_discount_map[win_ar]
            if self.medication_db and self.std_id_ref_map:
                std_win = self.medication_db.resolve(clean_win) or self.medication_db.resolve(winning_catalog_item)
                if std_win and "id" in std_win and std_win["id"] in self.std_id_ref_map:
                    return self.std_id_ref_map[std_win["id"]]

        return None

    def optimize_procurement(
        self,
        order_df: pd.DataFrame,
        catalog_df: Optional[pd.DataFrame] = None,
        enable_ai: Optional[bool] = None,
        avg_discounts_df: Optional[pd.DataFrame] = None
    ) -> dict:
        """
        Executes deterministic clinical allocation.
        Supports both MedicineAllocator().optimize_procurement(order_df, catalog_df)
        and MedicineAllocator(catalog_df).optimize_procurement(order_df).
        """
        if catalog_df is not None:
            self.__init__(catalog_df, enable_ai=enable_ai, avg_discounts_df=avg_discounts_df)
        else:
            if enable_ai is not None:
                self.gemini_matcher.enabled = enable_ai
            if avg_discounts_df is not None:
                self.avg_discounts_df = avg_discounts_df
                self._build_ref_discount_indexes(avg_discounts_df)
        return self.allocate_order(order_df)

    def allocate_order(self, buying_list: pd.DataFrame) -> dict:
        """
        Allocate each unique item in buying_list to the best warehouse based on max(discount_rate).
        Returns dict containing:
        - 'master_comparison': pd.DataFrame (matched items with side-by-side comparison & financials)
        - 'allocated_orders': dict of {warehouse_name: pd.DataFrame}
        - 'out_of_stock': pd.DataFrame
        - 'kpis': dict
        """
        if self.valid_inv.empty:
            empty_df = pd.DataFrame()
            return {
                'master_comparison': empty_df,
                'allocated_orders': {},
                'out_of_stock': buying_list.copy(),
                'kpis': {
                    'total_items': len(buying_list),
                    'matched_items': 0,
                    'out_of_stock': len(buying_list),
                    'num_warehouses': 0,
                    'total_quantity': 0,
                    'total_public_value': 0.0,
                    'total_purchase_cost': 0.0,
                    'total_savings': 0.0,
                    'savings_pct': 0.0
                }
            }

        matched_records = []
        warehouse_allocation_counts = {w: 0 for w in self.warehouses}
        warehouse_order_items = {w: [] for w in self.warehouses}
        
        deterministic_matches = 0
        unmatched_items = []

        # =====================================================================
        # PASS 1: Ultra-Fast Local Deterministic Matching
        # =====================================================================
        req_items_list = buying_list['requested_item'].tolist()
        qtys_list = buying_list['quantity'].tolist() if 'quantity' in buying_list.columns else [1] * len(req_items_list)
        inv_wh = self._inv_warehouses
        inv_nm = self._inv_names
        inv_bp = self._inv_base_prices
        inv_disc = self._inv_discounts

        for raw_req, qty in zip(req_items_list, qtys_list):
            req_item = str(raw_req).strip()
            try:
                qty_int = int(qty)
            except (ValueError, TypeError):
                qty_int = 1
            dosage_form = extract_dosage_form(req_item)

            cand_idxs = self._find_safe_candidate_indices(req_item)
            
            if not cand_idxs:
                unmatched_items.append((req_item, qty_int, dosage_form))
                continue

            verifiable_idxs = [i for i in cand_idxs if not np.isnan(inv_disc[i])]
            if not verifiable_idxs:
                unmatched_items.append((req_item, qty_int, dosage_form))
                continue

            w_best_idx: Dict[str, int] = {}
            for i in cand_idxs:
                w = inv_wh[i]
                prev_i = w_best_idx.get(w)
                if (
                    prev_i is None
                    or (np.isnan(inv_disc[prev_i]) and not np.isnan(inv_disc[i]))
                    or (not np.isnan(inv_disc[i]) and inv_disc[i] > inv_disc[prev_i])
                ):
                    w_best_idx[w] = i

            deterministic_matches += 1
            max_disc = max(inv_disc[i] for i in verifiable_idxs)
            best_idxs = [i for i in verifiable_idxs if inv_disc[i] == max_disc]

            # Tie-breaking by supplier batch consolidation (stable order matching pandas sort_values)
            if len(best_idxs) > 1:
                win_idx = max(best_idxs, key=lambda i: warehouse_allocation_counts.get(inv_wh[i], 0))
            else:
                win_idx = best_idxs[0]

            winning_warehouse = inv_wh[win_idx]
            winning_name = inv_nm[win_idx]
            warehouse_allocation_counts[winning_warehouse] += 1
            base_price = inv_bp[win_idx]

            unit_purchase_price = round(base_price * (1.0 - max_disc), 2)
            total_public = round(base_price * qty_int, 2)
            total_purchase = round(unit_purchase_price * qty_int, 2)
            savings = round(total_public - total_purchase, 2)

            ref_disc = self._lookup_ref_discount(req_item, winning_name)
            if ref_disc is not None:
                diff_disc = round(max_disc - ref_disc, 4)
                ref_disc_val = ref_disc
                diff_disc_val = diff_disc
            else:
                ref_disc_val = '-'
                diff_disc_val = '-'

            remarks = 'أعلى نسبة خصم متاحة' if len(w_best_idx) > 1 else 'المورد الوحيد المتاح'

            master_row = {
                'م': len(matched_records) + 1,
                'اسم الصنف المطلوب (في طلب الشراء)': req_item,
                'اسم الصنف في كشف المخزن الفائز': winning_name,
                'الكمية': qty_int,
                'المخزن الفائز': winning_warehouse,
                'أعلى خصم %': max_disc,
                'سعر الجمهور': base_price,
                'سعر الشراء للوحدة': unit_purchase_price,
                'إجمالي سعر الجمهور': total_public,
                'إجمالي تكلفة الشراء': total_purchase,
                'قيمة الوفر': savings,
                'الخصم المرجح %': ref_disc_val,
                'فرق الخصم %': diff_disc_val,
                '_base_price': base_price,
                '_discount_rate_num': max_disc,
                '_remarks': remarks
            }

            for w in self.warehouses:
                bi = w_best_idx.get(w)
                master_row[f'خصم {w}'] = inv_disc[bi] if bi is not None else '-'

            matched_records.append(master_row)

            # Record per-warehouse available item with competitive status
            for w, bi in w_best_idx.items():
                w_disc = inv_disc[bi]
                if np.isnan(w_disc):
                    continue
                w_cat_name = str(inv_nm[bi])
                w_bp = inv_bp[bi] or base_price
                is_win = (w == winning_warehouse) or (abs(w_disc - max_disc) < 1e-6)
                if is_win:
                    win_status = w
                else:
                    win_status = f"{winning_warehouse} ({max_disc * 100:.1f}%)"
                warehouse_order_items[w].append({
                    'اسم الصنف في فارما': req_item,
                    'اسم الصنف في أمر الشراء': req_item,
                    'اسم الصنف في كتالوج المخزن': w_cat_name,
                    'الكمية المطلوبة': qty_int,
                    'نسبة الخصم %': w_disc,
                    'سعر الجمهور للوحدة': w_bp,
                    'أعلى خصم متاح %': max_disc,
                    'المخزن صاحب أعلى خصم': win_status,
                    '_is_winner': is_win,
                    '_winning_wh': winning_warehouse,
                    '_winning_disc': max_disc,
                })

        # =====================================================================
        # PASS 2: Hybrid AI Assistance (Gemini Flash) with Safety Gates
        # =====================================================================
        ai_matches = 0
        if unmatched_items and self.gemini_matcher.enabled:
            print(f"  [AI] Activating Gemini Flash for {len(unmatched_items)} unmatched / transliterated item(s)...")
            unmatched_names = [item[0] for item in unmatched_items]
            ai_resolved = self.gemini_matcher.batch_match(unmatched_names, self.valid_inv)
            
            remaining_unmatched = []
            for req_item, qty_int, dosage_form in unmatched_items:
                if req_item in ai_resolved:
                    match_info = ai_resolved[req_item]
                    cand_name = match_info['matched_candidate']
                    
                    # Look up candidate across all warehouses
                    cand_rows = self.valid_inv[self.valid_inv['item_name'] == cand_name]
                    valid_cand_rows = cand_rows[cand_rows['discount_rate'].notna()]
                    if not valid_cand_rows.empty:
                        ai_matches += 1
                        max_disc = valid_cand_rows['discount_rate'].max()
                        best_candidates = valid_cand_rows[valid_cand_rows['discount_rate'] == max_disc]
                        
                        if len(best_candidates) > 1:
                            best_candidates = best_candidates.copy()
                            best_candidates['w_count'] = best_candidates['warehouse_name'].map(warehouse_allocation_counts)
                            winning_row = best_candidates.sort_values(by='w_count', ascending=False).iloc[0]
                        else:
                            winning_row = best_candidates.iloc[0]
                            
                        winning_warehouse = winning_row['warehouse_name']
                        warehouse_allocation_counts[winning_warehouse] += 1
                        base_price = float(winning_row.get('base_price', 0.0) or 0.0)
                        
                        unit_purchase_price = round(base_price * (1.0 - max_disc), 2)
                        total_public = round(base_price * qty_int, 2)
                        total_purchase = round(unit_purchase_price * qty_int, 2)
                        savings = round(total_public - total_purchase, 2)
                        
                        reason = match_info.get('reason', 'مطابقة لغوية ذكية')
                        remarks = f"مطابقة ذكية معتمدة ({reason})"
                        
                        print(f"    ✓ AI Resolved: '{req_item}' -> '{cand_name}' (Supplier: {winning_warehouse}, Discount: {round(max_disc*100, 1)}%)")
                        
                        ref_disc = self._lookup_ref_discount(req_item, winning_row['item_name'])
                        if ref_disc is not None:
                            diff_disc = round(max_disc - ref_disc, 4)
                            ref_disc_val = ref_disc
                            diff_disc_val = diff_disc
                        else:
                            ref_disc_val = '-'
                            diff_disc_val = '-'

                        master_row = {
                            'م': len(matched_records) + 1,
                            'اسم الصنف المطلوب (في طلب الشراء)': req_item,
                            'اسم الصنف في كشف المخزن الفائز': winning_row['item_name'],
                            'الكمية': qty_int,
                            'المخزن الفائز': winning_warehouse,
                            'أعلى خصم %': max_disc,
                            'سعر الجمهور': base_price,
                            'سعر الشراء للوحدة': unit_purchase_price,
                            'إجمالي سعر الجمهور': total_public,
                            'إجمالي تكلفة الشراء': total_purchase,
                            'قيمة الوفر': savings,
                            'الخصم المرجح %': ref_disc_val,
                            'فرق الخصم %': diff_disc_val,
                            '_base_price': base_price,
                            '_discount_rate_num': max_disc,
                            '_remarks': remarks
                        }
                        
                        for w in self.warehouses:
                            w_match = cand_rows[cand_rows['warehouse_name'] == w]
                            if not w_match.empty:
                                top_w_disc = w_match['discount_rate'].max()
                                master_row[f'خصم {w}'] = top_w_disc
                            else:
                                master_row[f'خصم {w}'] = '-'
                                
                        matched_records.append(master_row)

                        for w in valid_cand_rows['warehouse_name'].unique():
                            w_match = valid_cand_rows[valid_cand_rows['warehouse_name'] == w]
                            w_best = w_match.sort_values(by='discount_rate', ascending=False).iloc[0]
                            w_disc = float(w_best['discount_rate'])
                            w_cat_name = str(w_best['item_name'])
                            w_bp = float(w_best.get('base_price', 0.0) or base_price)
                            is_win = (w == winning_warehouse) or (abs(w_disc - max_disc) < 1e-6)
                            if is_win:
                                win_status = w
                            else:
                                win_status = f"{winning_warehouse} ({max_disc * 100:.1f}%)"
                            warehouse_order_items[w].append({
                                'اسم الصنف في فارما': req_item,
                                'اسم الصنف في أمر الشراء': req_item,
                                'اسم الصنف في كتالوج المخزن': w_cat_name,
                                'الكمية المطلوبة': qty_int,
                                'نسبة الخصم %': w_disc,
                                'سعر الجمهور للوحدة': w_bp,
                                'أعلى خصم متاح %': max_disc,
                                'المخزن صاحب أعلى خصم': win_status,
                                '_is_winner': is_win,
                                '_winning_wh': winning_warehouse,
                                '_winning_disc': max_disc,
                            })
                        continue
                        
                remaining_unmatched.append((req_item, qty_int, dosage_form))
                
            unmatched_items = remaining_unmatched

        # =====================================================================
        # Build Out of Stock & Procurement Recommendations
        # =====================================================================
        out_of_stock_records = []
        recommendations_records = []

        substitute_idxs = [
            i for i, nm in enumerate(inv_nm)
            if ('بديل' in str(nm) or 'بدائل' in str(nm) or 'substitute' in str(nm))
        ]
        substitute_df = self.valid_inv.iloc[substitute_idxs] if substitute_idxs else pd.DataFrame()

        for req_item, qty_int, dosage_form in unmatched_items:
            out_of_stock_records.append({
                'م': len(out_of_stock_records) + 1,
                'اسم الصنف المطلوب': req_item,
                'الكمية المطلوبة': qty_int,
                'حالة التوفر': 'غير متوفر بجميع المخازن (نواقص)',
                'ملاحظات المتابعة والبحث': 'لم يتم العثور على الصنف في أي من عروض أسعار المخازن'
            })

            found_recs = []
            req_parts = [p.strip() for p in re.split(r'(?<!\d)/(?!\d)', req_item) if p.strip()] if '/' in req_item else [req_item]
            
            for r_part in req_parts:
                part_c_brand = extract_canonical_brand(r_part)
                part_b_root = extract_core_brand_root(r_part)
                part_form = extract_form_category(r_part)
                if part_form == 'UNKNOWN' and len(req_parts) > 1:
                    part_form = extract_form_category(req_item)

                if not substitute_df.empty:
                    for _, s_row in substitute_df.iterrows():
                        s_name = str(s_row['item_name'])
                        s_clean = re.sub(r'\b(?:بديل|بدائل|substitute)\b', ' ', s_name).strip()
                        if is_safe_pharmaceutical_match(r_part, s_clean):
                            found_recs.append(s_row)
                        elif part_c_brand and extract_canonical_brand(s_clean) == part_c_brand:
                            found_recs.append(s_row)
                        elif part_b_root and len(part_b_root) >= 3 and part_b_root in s_name:
                            found_recs.append(s_row)

                if not self.valid_inv.empty:
                    cand_idxs = []
                    if part_c_brand and part_c_brand in self.canonical_index:
                        cand_idxs.extend(self.canonical_index[part_c_brand])
                    elif part_b_root and part_b_root in self.brand_root_index:
                        cand_idxs.extend(self.brand_root_index[part_b_root])
                    
                    for c_idx in cand_idxs[:5]:
                        row_cand = self.valid_inv.iloc[c_idx]
                        c_name = str(row_cand['item_name'])
                        c_form = extract_form_category(c_name)
                        if part_form != 'UNKNOWN' and c_form != 'UNKNOWN' and part_form != c_form:
                            continue
                        found_recs.append(row_cand)

            if found_recs:
                seen_recs = set()
                for r_row in found_recs:
                    cand_name = str(r_row['item_name'])
                    if cand_name in seen_recs:
                        continue
                    seen_recs.add(cand_name)
                    raw_bp = r_row.get('base_price', 0.0)
                    base_p = 0.0 if (raw_bp is None or pd.isna(raw_bp)) else float(raw_bp)
                    raw_dr = r_row.get('discount_rate')
                    if raw_dr is None or pd.isna(raw_dr):
                        disc_pct_val = '-'
                        net_p = '-'
                    else:
                        disc_r = float(raw_dr)
                        disc_pct_val = round(disc_r * 100, 1)
                        net_p = round(base_p * (1.0 - disc_r), 2)
                    recommendations_records.append({
                        'م': len(recommendations_records) + 1,
                        'الصنف الأصلي المطلوب (الناقص)': req_item,
                        'الكمية المطلوبة': qty_int,
                        'البديل التجاري المقترح': cand_name,
                        'المخزن المتاح لديه': r_row.get('warehouse_name', '-'),
                        'سعر الجمهور': base_p,
                        'نسبة الخصم %': disc_pct_val,
                        'السعر بعد الخصم': net_p,
                        'ملاحظات الصيدلي والتوصيات': 'بديل تجاري معتمد مقترح للمراجعة المهنية'
                    })
            else:
                recommendations_records.append({
                    'م': len(recommendations_records) + 1,
                    'الصنف الأصلي المطلوب (الناقص)': req_item,
                    'الكمية المطلوبة': qty_int,
                    'البديل التجاري المقترح': 'لا يوجد بديل تجاري متوفر حالياً بالمخازن',
                    'المخزن المتاح لديه': '-',
                    'سعر الجمهور': '-',
                    'نسبة الخصم %': '-',
                    'السعر بعد الخصم': '-',
                    'ملاحظات الصيدلي والتوصيات': 'يتطلب المتابعة مع الوكلاء أو توفير صنف بديل معتمد'
                })

        master_df = pd.DataFrame(matched_records)
        oos_df = pd.DataFrame(out_of_stock_records)
        recommendations_df = pd.DataFrame(recommendations_records)

        # Step 2: Separate allocations per warehouse (All available items with competitive comparison)
        allocated_orders = {}
        for w in self.warehouses:
            w_list = warehouse_order_items.get(w, [])
            if w_list:
                for idx, itm in enumerate(w_list, 1):
                    itm['م'] = idx
                po_df = pd.DataFrame(w_list)
                if 'اسم الصنف في أمر الشراء' not in po_df.columns and 'اسم الصنف في فارما' in po_df.columns:
                    po_df['اسم الصنف في أمر الشراء'] = po_df['اسم الصنف في فارما']
                allocated_orders[w] = po_df
            elif not master_df.empty and 'المخزن الفائز' in master_df.columns:
                w_items = master_df[master_df['المخزن الفائز'] == w].copy()
                if not w_items.empty:
                    po_df = pd.DataFrame({
                        'م': range(1, len(w_items) + 1),
                        'اسم الصنف في فارما': w_items['اسم الصنف المطلوب (في طلب الشراء)'],
                        'اسم الصنف في أمر الشراء': w_items['اسم الصنف المطلوب (في طلب الشراء)'],
                        'اسم الصنف في كتالوج المخزن': w_items['اسم الصنف في كشف المخزن الفائز'],
                        'الكمية المطلوبة': w_items['الكمية'] if 'الكمية' in w_items.columns else w_items.get('الكمية المطلوبة', 1),
                        'نسبة الخصم %': w_items['أعلى خصم %'],
                        'سعر الجمهور للوحدة': w_items['سعر الجمهور'],
                        'أعلى خصم متاح %': w_items['أعلى خصم %'],
                        'المخزن صاحب أعلى خصم': w,
                        '_is_winner': True,
                        'سعر التوريد الصافي': w_items['سعر الشراء للوحدة'],
                        'إجمالي القيمة بسعر الجمهور': w_items['إجمالي سعر الجمهور'],
                        'إجمالي القيمة الصافية': w_items['إجمالي تكلفة الشراء'],
                        'ملاحظات التوريد': 'تأكيد التوريد الفوري'
                    })
                    allocated_orders[w] = po_df

        # KPI Summary
        total_items = len(buying_list)
        matched_count = len(matched_records)
        oos_count = max(0, total_items - matched_count)
        avg_discount = 0.0
        total_qty = 0
        total_public_val = 0.0
        total_purchase_val = 0.0
        total_savings_val = 0.0

        if matched_count > 0:
            avg_discount = round(master_df['_discount_rate_num'].mean() * 100, 1)
            total_qty = int(master_df['الكمية'].sum()) if 'الكمية' in master_df.columns else int(master_df.get('الكمية المطلوبة', pd.Series([0])).sum())
            total_public_val = round(float(master_df['إجمالي سعر الجمهور'].sum()), 2)
            total_purchase_val = round(float(master_df['إجمالي تكلفة الشراء'].sum()), 2)
            total_savings_val = round(float(master_df['قيمة الوفر'].sum()), 2)

        savings_pct = round((total_savings_val / total_public_val * 100), 1) if total_public_val > 0 else 0.0

        allocation_counts = {
            w: len(master_df[master_df['المخزن الفائز'] == w]) if not master_df.empty and 'المخزن الفائز' in master_df.columns else len(df)
            for w, df in allocated_orders.items()
        }
        allocation_values = {
            w: round(float(master_df[master_df['المخزن الفائز'] == w]['إجمالي تكلفة الشراء'].sum()), 2)
            if not master_df.empty and 'المخزن الفائز' in master_df.columns and 'إجمالي تكلفة الشراء' in master_df.columns
            else 0.0
            for w in allocated_orders.keys()
        }

        kpis = {
            'total_items': total_items,
            'matched_items': matched_count,
            'deterministic_matches': deterministic_matches,
            'ai_assisted_matches': ai_matches,
            'out_of_stock': oos_count,
            'avg_discount': avg_discount,
            'total_quantity': total_qty,
            'total_public_value': total_public_val,
            'total_purchase_cost': total_purchase_val,
            'total_savings': total_savings_val,
            'savings_pct': savings_pct,
            'num_warehouses': len(allocated_orders),
            'allocation_counts': allocation_counts,
            'allocation_values': allocation_values
        }

        # Drop internal helper columns from master_df
        cols_to_drop = ['_base_price', '_discount_rate_num', '_remarks']
        master_df_clean = master_df.drop(columns=[c for c in cols_to_drop if c in master_df.columns])
        if 'اسم الصنف المطلوب (في طلب الشراء)' in master_df_clean.columns:
            master_df_clean['اسم الصنف في أمر الشراء'] = master_df_clean['اسم الصنف المطلوب (في طلب الشراء)']

        return {
            'master_comparison': master_df_clean,
            'allocated_orders': allocated_orders,
            'out_of_stock': oos_df,
            'recommendations': recommendations_df,
            'kpis': kpis
        }

    def _find_safe_candidate_indices(self, req_item: str, min_discount: Optional[float] = None) -> List[int]:
        """Finds all valid_inv row indices that pass strict pharmaceutical validation."""
        req_parts = [p.strip() for p in re.split(r'(?<!\d)/(?!\d)', req_item) if p.strip()] if '/' in req_item else [req_item]
        
        matching_indices = set()
        
        for r_part in req_parts:
            part_matched = False

            # =========================================================
            # Tier 0: Standard ID Lookup via Medication Knowledge Base
            # =========================================================
            if self.medication_db and self.standard_id_index:
                req_std = self.medication_db.resolve(r_part) or self.medication_db.resolve(req_item)
                if req_std and "id" in req_std:
                    s_id = req_std["id"]
                    if s_id in self.standard_id_index:
                        for idx in self.standard_id_index[s_id]:
                            if min_discount is not None:
                                d_val = self.valid_inv_discounts.get(idx, np.nan)
                                if np.isnan(d_val) or d_val <= min_discount:
                                    continue
                            cand_name = self.valid_inv_names.get(idx)
                            if cand_name:
                                if is_safe_pharmaceutical_match(req_item, cand_name):
                                    matching_indices.add(idx)
                                    part_matched = True
                                else:
                                    # Fallback when alias is verified by MedicationDB: enforce strict clinical safety gates
                                    req_form = extract_form_category(req_item)
                                    cand_form = extract_form_category(cand_name)
                                    never_unknown = {
                                        'INJECTABLE', 'DOUCHE', 'INFANT_MILK', 'DROPS', 'ORAL_LIQUID',
                                        'SACHET', 'SUPPOSITORY', 'TOPICAL_GEL', 'TOPICAL_SOLUTION',
                                        'SPRAY', 'COSMETIC', 'TOPICAL_OINTMENT', 'TOPICAL_CREAM'
                                    }
                                    form_compat = (req_form == cand_form) or (
                                        (req_form == 'UNKNOWN' or cand_form == 'UNKNOWN') and
                                        req_form not in never_unknown and cand_form not in never_unknown
                                    )
                                    if form_compat and check_strength_compatibility(req_item, cand_name) and check_modifier_compatibility(req_item, cand_name):
                                        matching_indices.add(idx)
                                        part_matched = True

            if part_matched:
                continue

            # =========================================================
            # Tier 1: Canonical brand root lookup (exact dictionary)
            # =========================================================
            t1_cands = set()
            c_brand = extract_canonical_brand(r_part)
            if c_brand and c_brand in self.canonical_index:
                t1_cands.update(self.canonical_index[c_brand])
            
            s_brand = extract_sorted_brand_tokens(r_part)
            if s_brand and s_brand in self.sorted_brand_index:
                t1_cands.update(self.sorted_brand_index[s_brand])
                
            b_root = extract_core_brand_root(r_part)
            if b_root:
                if b_root in self.brand_root_index:
                    t1_cands.update(self.brand_root_index[b_root])
                b_root_ns = b_root.replace(' ', '')
                if b_root_ns:
                    if b_root_ns in self.brand_root_ns_index:
                        t1_cands.update(self.brand_root_ns_index[b_root_ns])
                    b_root_no_al = b_root_ns[2:] if b_root_ns.startswith('ال') and len(b_root_ns) > 4 else b_root_ns
                    if b_root_no_al in self.brand_root_no_al_index:
                        t1_cands.update(self.brand_root_no_al_index[b_root_no_al])
            
            for idx in t1_cands:
                cand_name = self.valid_inv_names.get(idx)
                if cand_name and is_safe_pharmaceutical_match(req_item, cand_name):
                    part_matched = True
                    if min_discount is None or self.valid_inv_discounts.get(idx, 0.0) > min_discount:
                        matching_indices.add(idx)
                    
            if part_matched:
                continue

            # =========================================================
            # Tier 2: Token-anchored inverted index lookup
            # =========================================================
            r_tokens = _extract_clean_brand_tokens_cached(r_part)
            t2_cands = set()
            for tok in r_tokens:
                if tok in self.token_index:
                    t2_cands.update(self.token_index[tok])
                    
            req_fc = extract_form_category(r_part)
            if req_fc == 'UNKNOWN' and len(req_parts) > 1:
                req_fc = extract_form_category(req_item)
            if t2_cands and req_fc != 'UNKNOWN':
                fc_set = self._form_category_sets.get(req_fc, frozenset())
                unk_set = self._form_category_sets.get('UNKNOWN', frozenset())
                t2_cands = {i for i in t2_cands if i in fc_set or i in unk_set}
                
            for idx in t2_cands:
                cand_name = self.valid_inv_names.get(idx)
                if cand_name and is_safe_pharmaceutical_match(req_item, cand_name):
                    part_matched = True
                    if min_discount is None or self.valid_inv_discounts.get(idx, 0.0) > min_discount:
                        matching_indices.add(idx)
                    
            if part_matched:
                continue

            # =========================================================
            # Tier 3: RapidFuzz / token similarity fallback
            # =========================================================
            if b_root:
                b_root_ns = b_root.replace(' ', '')
                b_root_no_al = b_root_ns[2:] if b_root_ns.startswith('ال') and len(b_root_ns) > 4 else b_root_ns
                first_c = b_root_no_al[0] if b_root_no_al else None
                
                # Pre-filtered candidate pool: strictly requires matching first letter
                if first_c and first_c in self._first_char_sets:
                    pool = self._first_char_sets[first_c]
                    if req_fc != 'UNKNOWN':
                        fc_set = self._form_category_sets.get(req_fc, frozenset())
                        unk_set = self._form_category_sets.get('UNKNOWN', frozenset())
                        pool = (pool & fc_set) | (pool & unk_set)
                        
                    len_req = len(b_root_no_al)
                    # Evaluate candidates in small pre-filtered pool
                    for idx in pool:
                        if min_discount is not None:
                            d_val = self.valid_inv_discounts.get(idx, np.nan)
                            if np.isnan(d_val) or d_val <= min_discount:
                                continue
                        cand_br_no_al = self.valid_inv_brand_roots_no_al.get(idx)
                        if not cand_br_no_al:
                            continue
                        if abs(len_req - len(cand_br_no_al)) > 3:
                            continue
                        
                        score = fuzz.token_sort_ratio(b_root_no_al, cand_br_no_al)
                        if score >= 80:
                            cand_name = self.valid_inv_names.get(idx)
                            if cand_name and is_safe_pharmaceutical_match(req_item, cand_name):
                                matching_indices.add(idx)
                                
        return list(matching_indices)

    def _find_safe_candidates(self, req_item: str, min_discount: Optional[float] = None) -> pd.DataFrame:
        """Finds all catalog items that pass strict pharmaceutical validation."""
        idxs = self._find_safe_candidate_indices(req_item, min_discount=min_discount)
        if not idxs:
            return self.valid_inv.iloc[0:0]
        return self.valid_inv.loc[idxs]


def evaluate_above_average_discounts(
    avg_discounts_df: Optional[Union[pd.DataFrame, List[Tuple[str, float]]]] = None,
    allocator: Optional[MedicineAllocator] = None,
    progress_callback: Optional[Callable[[float, str], None]] = None,
) -> pd.DataFrame:
    """
    Evaluates reference average discount medications against active warehouse catalogs.
    Filters strictly for highest available warehouse catalog discount > reference weighted average discount.
    Sorts strictly descending by discount gain (فرق الخصم %).

    Returns a DataFrame with columns:
    ['م', 'اسم الصنف في أرصده المخازن', 'اسم الصنف في كشف المخزن الفائز', 'المخزن الفائز',
     'الخصم المرجح %', 'أعلى خصم متاح %', 'فرق الخصم %', 'سعر الجمهور للوحدة', 'سعر التوريد الصافي',
     ... per-warehouse discount columns ...]
    """
    warehouses = allocator.warehouses if allocator is not None else []
    base_cols = [
        'م',
        'اسم الصنف في أرصده المخازن',
        'اسم الصنف في كشف المخزن الفائز',
        'المخزن الفائز',
        'الخصم المرجح %',
        'أعلى خصم متاح %',
        'فرق الخصم %',
        'سعر الجمهور للوحدة',
        'سعر التوريد الصافي'
    ]
    wh_cols = [f'خصم {w}' for w in warehouses]
    all_cols = base_cols + wh_cols

    if avg_discounts_df is None or allocator is None or allocator.valid_inv.empty:
        return pd.DataFrame(columns=all_cols)

    # Standardize input to DataFrame
    if isinstance(avg_discounts_df, list):
        records_in = []
        for item in avg_discounts_df:
            if isinstance(item, (tuple, list)) and len(item) >= 2:
                records_in.append({'clean_name': str(item[0]), 'avg_discount_rate': float(item[1])})
        df = pd.DataFrame(records_in)
    elif isinstance(avg_discounts_df, pd.DataFrame):
        df = avg_discounts_df.copy()
    else:
        return pd.DataFrame(columns=all_cols)

    if df.empty:
        return pd.DataFrame(columns=all_cols)

    # Resolve name and discount columns
    name_col = 'clean_name' if 'clean_name' in df.columns else None
    disc_col = 'avg_discount_rate' if 'avg_discount_rate' in df.columns else None

    if not name_col:
        for c in df.columns:
            if any(k in str(c) for k in ['إسم الصنف', 'اسم الصنف', 'الصنف', 'صنف', 'item_name', 'name']):
                name_col = c
                break
    if not disc_col:
        for c in df.columns:
            if any(k in str(c) for k in ['خصم مرجح', 'الخصم المرجح', 'مرجح', 'avg_discount', 'discount']):
                disc_col = c
                break

    if not name_col or not disc_col:
        logger.warning("Could not identify name or discount column in avg_discounts_df")
        return pd.DataFrame(columns=all_cols)

    records = []
    per_warehouse_records = {w: [] for w in warehouses}
    total_items = len(df)
    report_interval = max(50, total_items // 20)

    names = df[name_col].tolist()
    discs = df[disc_col].tolist()
    raw_max_catalog_disc = allocator.valid_inv['discount_rate'].max() if not allocator.valid_inv.empty else 0.0
    if pd.isna(raw_max_catalog_disc):
        empty_df = pd.DataFrame(columns=all_cols)
        empty_df.attrs['per_warehouse'] = {
            w: pd.DataFrame(columns=[
                'م', 'اسم الصنف في أرصدة المخازن', 'اسم الصنف في الكتالوج',
                'سعر الجمهور للوحدة', 'الخصم المرجح %', 'خصم هذا المخزن %',
                'أعلى خصم متاح %', 'المخزن صاحب أعلى خصم', 'فرق السعر (الوفر بالجنيه)'
            ]) for w in warehouses
        }
        return empty_df
    max_catalog_disc = float(raw_max_catalog_disc)

    for idx, (raw_item, raw_disc) in enumerate(zip(names, discs)):
        if progress_callback and (idx % report_interval == 0 or idx == total_items - 1):
            pct = min(0.89, round(0.85 + (idx / max(total_items, 1)) * 0.04, 4))
            progress_callback(pct, f"تقييم أصناف أرصدة المخازن ({idx+1}/{total_items})...")

        if raw_item is None or pd.isna(raw_item) or raw_disc is None or pd.isna(raw_disc):
            continue
        raw_str = str(raw_item).strip()
        if not raw_str or raw_str.lower() in ['none', 'nan']:
            continue

        norm_disc = _normalize_discount_rate(raw_disc) if _normalize_discount_rate else None
        if norm_disc is None or norm_disc < 0.0:
            continue

        # If reference discount is already >= maximum discount available anywhere in the catalogs, skip immediately
        if norm_disc >= max_catalog_disc:
            continue

        clean_name = clean_medication_display_name(raw_str)
        if not clean_name:
            continue

        # Deterministic Pass 1 local safe candidates (bypassing Gemini Flash)
        cand_idxs = allocator._find_safe_candidate_indices(clean_name, min_discount=norm_disc)
        if not cand_idxs:
            continue

        inv_wh = allocator._inv_warehouses
        inv_nm = allocator._inv_names
        inv_bp = allocator._inv_base_prices
        inv_disc = allocator._inv_discounts

        verifiable_cand_idxs = [i for i in cand_idxs if not np.isnan(inv_disc[i])]
        if not verifiable_cand_idxs:
            continue

        max_disc = max(inv_disc[i] for i in verifiable_cand_idxs)
        # Strict inequality check: max_disc must be STRICTLY greater than ref_disc
        if np.isnan(max_disc) or max_disc <= norm_disc:
            continue

        best_idxs = [i for i in verifiable_cand_idxs if inv_disc[i] == max_disc]
        if len(best_idxs) > 1:
            win_idx = max(best_idxs, key=lambda i: inv_bp[i])
        else:
            win_idx = best_idxs[0]

        catalog_item_name = str(inv_nm[win_idx]).strip()
        winning_wh = str(inv_wh[win_idx]).strip()

        # Hard clinical safety verification
        if not is_safe_pharmaceutical_match(clean_name, catalog_item_name):
            continue

        diff_disc = round(max_disc - norm_disc, 4)
        base_price = inv_bp[win_idx]
        net_price = round(base_price * (1.0 - max_disc), 2)

        w_disc_dict: Dict[str, float] = {}
        w_to_idxs: Dict[str, List[int]] = {}
        for i in verifiable_cand_idxs:
            w = inv_wh[i]
            d = inv_disc[i]
            if w not in w_disc_dict or d > w_disc_dict[w]:
                w_disc_dict[w] = d
            w_to_idxs.setdefault(w, []).append(i)

        # Pass 1: Collect best qualifying candidate per warehouse (discount diff >= 4.0% / 0.04)
        wh_best_cands = {}
        for w in warehouses:
            w_idxs = w_to_idxs.get(w)
            if w_idxs:
                valid_w_cands = []
                for ci in w_idxs:
                    c_disc = inv_disc[ci]
                    c_bp = inv_bp[ci] or base_price
                    c_diff_disc = round(c_disc - norm_disc, 4)
                    c_saving = round(c_bp * c_diff_disc, 2)
                    if c_diff_disc >= 0.04 - 1e-6:
                        valid_w_cands.append((c_diff_disc, c_disc, c_saving, c_bp, ci))

                if valid_w_cands:
                    # Pick candidate maximizing discount diff, tie-breaking by unit saving and base price
                    valid_w_cands.sort(key=lambda x: (x[0], x[2], x[3]), reverse=True)
                    wh_best_cands[w] = valid_w_cands[0]

        # Pass 2: Determine winning qualifying warehouse and build per-warehouse records
        if wh_best_cands:
            sec_max_disc = max(c[1] for c in wh_best_cands.values())
            sec_winners = [w for w, c in wh_best_cands.items() if c[1] >= sec_max_disc - 1e-6]
            if len(sec_winners) > 1:
                sec_winners.sort(key=lambda w: (wh_best_cands[w][0], wh_best_cands[w][2]), reverse=True)
            sec_win_wh = sec_winners[0]

            for w, (diff_disc, w_disc, unit_saving, w_bp, ci) in wh_best_cands.items():
                w_cat_name = str(inv_nm[ci]).strip()
                is_winner = (w_disc >= sec_max_disc - 1e-6)
                wh_status = w if is_winner else f"{sec_win_wh} ({sec_max_disc * 100:.1f}%)"
                per_warehouse_records[w].append({
                    'اسم الصنف في أرصدة المخازن': clean_name,
                    'اسم الصنف في الكتالوج': w_cat_name,
                    'سعر الجمهور للوحدة': w_bp,
                    'الخصم المرجح %': norm_disc,
                    'خصم هذا المخزن %': w_disc,
                    'أعلى خصم متاح %': sec_max_disc,
                    'المخزن صاحب أعلى خصم': wh_status,
                    'فرق الخصم %': diff_disc,
                    'فرق السعر (الوفر بالجنيه)': unit_saving,
                    '_is_winner': is_winner,
                    '_winning_wh': sec_win_wh,
                    '_winning_disc': sec_max_disc,
                })

        record = {
            'اسم الصنف في أرصده المخازن': clean_name,
            'اسم الصنف في كشف المخزن الفائز': catalog_item_name,
            'المخزن الفائز': winning_wh,
            'الخصم المرجح %': norm_disc,
            'أعلى خصم متاح %': max_disc,
            'فرق الخصم %': diff_disc,
            'سعر الجمهور للوحدة': base_price,
            'سعر التوريد الصافي': net_price,
        }
        for w in warehouses:
            record[f'خصم {w}'] = w_disc_dict.get(w, '-')

        records.append(record)

    per_wh_dfs = {}
    for w in warehouses:
        w_recs = per_warehouse_records.get(w, [])
        if w_recs:
            w_recs.sort(key=lambda r: (r.get('فرق الخصم %', 0.0), r['خصم هذا المخزن %']), reverse=True)
            for i, r in enumerate(w_recs, 1):
                r['م'] = i
            per_wh_dfs[w] = pd.DataFrame(w_recs)
        else:
            per_wh_dfs[w] = pd.DataFrame(columns=[
                'م', 'اسم الصنف في أرصدة المخازن', 'اسم الصنف في الكتالوج',
                'سعر الجمهور للوحدة', 'الخصم المرجح %', 'خصم هذا المخزن %',
                'أعلى خصم متاح %', 'المخزن صاحب أعلى خصم', 'فرق السعر (الوفر بالجنيه)'
            ])

    if not records:
        empty_df = pd.DataFrame(columns=all_cols)
        empty_df.attrs['per_warehouse'] = per_wh_dfs
        return empty_df

    # Sort strictly descending by فرق الخصم % (with highest discount as secondary tie-breaker)
    records.sort(key=lambda r: (r['فرق الخصم %'], r['أعلى خصم متاح %']), reverse=True)

    # Set 1-based serial number
    for i, r in enumerate(records, 1):
        r['م'] = i

    res_df = pd.DataFrame(records)
    # Ensure all columns exist
    for col in all_cols:
        if col not in res_df.columns:
            res_df[col] = '-'
    res_df.attrs['per_warehouse'] = per_wh_dfs
    return res_df[all_cols]

