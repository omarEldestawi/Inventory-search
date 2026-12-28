# سجل التغييرات والإصدارات (Changelog)
All notable changes to the **Egyptian Pharma Procurement Optimizer** project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [2.7.5] - 2026-12-28

### Added & Improved

- New modern window with light and dark themes. It needs Microsoft WebView2, which Windows 11 includes; on a PC without it the classic window opens instead, as it does with `--classic`.
- Review & Fix is part of the main window. Column mapping suggests the columns, fills only rows that still need review and never changes accepted items.
- Choosing a damaged or unsupported file as the clearer copy keeps the current catalog.
- Excel and CSV price lists load with title or blank rows above the headers, item code columns, stock quantity columns, any column order, several sheets, and Eastern Arabic digits.
- Old-format `.xls` price lists load (adds the `xlrd` dependency).
- A list with no header row, no valid prices, or that cannot be opened is reported as failed with a reason, instead of loading with prices of 0.
- A message names every Excel or CSV list with no usable items, including lists where every discount is missing.
- PDF lists whose discount column is titled `خصم C` (any single letter) or only `نقدى` load in full.
- PDF medicine names and numbers that were stored backwards read correctly, based on the direction of the whole name column.
- A printed discount of `1` is read as 1%, and Arabic decimals such as `٢٩٫٥` keep their fraction.
- Company letterhead boxes no longer mark a complete PDF list as partially recovered.
- A printed price above 10,000 is never replaced with a guessed lower price; the row stays in Review.
- PDF lists made with Arial, Tahoma, Times or Calibri keep their text; font repair changed healthy fonts before.
- Backwards Arabic words in mostly English PDF names, and in tables of two or three items, read correctly.
- In an Excel column of fractions such as `0.24`, a `1.00` or `١` stored as text is left blank instead of read as 1%.
- The Arabic percent sign (`٪`) is read, and CSV lists separated by semicolons load.
- Saving a correction with a discount below 1% asks whether a whole percentage was meant.
- Pharmacist-confirmed Review corrections and Excel/CSV price lists now support high-price medications up to 100,000 EGP (while automatic PDF extraction still routes prices >= 10,000 EGP to Review).
- Auto-updater cleanly shuts down persistent child OCR workers and releases `EgyptianPharmaOptimizer_AppMutex` before launching Inno Setup.
- Fixed `MedicineAllocator` to preserve unknown (`NaN`) discounts without coercing them to 0%, and guarded `lru_cache` text normalizers against non-string inputs.

## [2.7.4] - 2026-12-25

### Added & Improved

- Hardened auto-updater security with an HTTPS host allowlist, redirect validation, mandatory SHA-256 checksum and pre-launch TOCTOU verification, and direct Inno Setup execution.
- Added 2-letter interactive manual search with Arabic/English keyboard `Ctrl+V/C/X/A` clipboard support.
- Pinned `pymupdf>=1.24.0,<2.0.0`.

## [2.7.3] - 2026-11-28

### Added & Improved

- Added Tier 1 & Tier 2 canonical brand and token-index matching optimizations with `lru_cache` memoization.
- Unified procurement output into a single Arabic RTL Excel report.

## [2.7.2] - 2026-11-14

### Added & Improved

- PDF imports use digital extraction by default. Scanned pages and unresolved rows open in Review with their source locations.
- Optimization waits for the selected catalog inspections and reuses their verified results.
- Review reads a highlighted box on request with up to three rows of surrounding context, powered by persistent off-Tk `--review-worker` and `_PersistentRapidWorker` background workers so UI interactions stay within the accepted `<= 100 ms` cold startup and `<= 50 ms` settled limits. OCR suggestions require pharmacist confirmation before saving.
- The native Windows OCR worker uses bounded requests, an in-memory image payload, and process ownership on exit. The `EPO_DISABLE_NATIVE_OCR` option uses the local RapidOCR fallback for Review. Native OCR depends on installed Windows recognition languages.
- The bundle ships one copy of the required resources and initializes the medication database only when the user has no existing copy.
- The verified installer (`EgyptianPharmaOptimizer_Setup_v2.7.2.exe`) is `125.70 MiB` (`131,801,668` bytes, SHA-256 `4AF0CA7FB8604B7AF2D42285FFFFEB4C028648960E1AACA4C13D38443AF94C46`) and the portable bundle is `405.47 MiB` (`425,170,456` bytes).
- In the pre-Review-UI four-PDF benchmark, the packaged run took 29.73 seconds to inspect and 153.31 seconds to save Excel, down from 178.30 and 336.42 seconds in the WIP baseline, with each PDF parsed once and zero import OCR calls.

## [2.7.1] - 2026-11-08

### 🚀 Added & Improved
- **Responsive Manual Medication-Search Window (`src/manual_search_window.py`, `src/manual_search_adapter.py`, `app_gui.py`)**:
  - Added a dedicated, non-blocking `CTkToplevel` manual search window launched from the toolbar and sidebar (`🔍 بحث يدوي في الكتالوجات / Manual Search`).
  - Uses a thin adapter over existing matching and candidate-generation logic with **zero modifications** to core search, normalization, scoring, or clinical allocation algorithms (`src/allocator.py`, `src/pharma_matcher.py`, `src/normalizer.py`).
  - Queries strictly against active selected catalog files (`file_model.get_catalog_files()`) resolved via validated cache access, automatically invalidating snapshots when catalogs are added, removed, refreshed, or edited.
  - Implements a 60 ms GUI-thread input debounce, bounded background worker queue (at most 1 active job and 1 replaceable pending query) tagged with query/filter/catalog-generation IDs, warehouse scope filtering, Best Match vs. Highest Discount display sorting, a 100-row display cap, and separated reference weighted-discount display.
  - Optimized Treeview updates via in-place Tcl item recycling, scrollbar decoupling, and layout detachment (`~7–11 ms` consecutive 100-row render latency).
- **Old-Price Spreadsheet Ingestion Exclusion Policy (`src/order_parser.py`, `src/excel_parser.py`, `src/pipeline.py`, `src/average_discounts.py`)**:
  - Excludes spreadsheet rows ending in old-price markers (`س ق` or `ق س`, regex `(?:^|\s)(?:س[\s.]*ق|ق[\s.]*س)\s*$`) across Excel and CSV purchase orders, supplier catalogs, and average-discount reference files while preserving legitimate medicine names (`س ج`, `اقراص`, `لاسيكس`, `زوفيراكس`) and all new-price rows.
  - Records excluded rows with `ExcludedItem(reason="old_price_suffix")` including source file, sheet/row, raw name, and excluded quantity, keeping intentionally excluded order items out of procurement allocations and out-of-stock sheets.
  - Replaced filename-dependent minimum row-count assertions in `load_average_discounts_file()` with schema and `[0.0, 1.0]` discount rate validation, and bumped `PARSER_REVISION = "2026.11.07.3"`.
- **OCR Strength Source-Fidelity Safeguards & Coordinate Token Assignment (`src/catalog_recovery.py`, `src/ocr_engine.py`, `src/pipeline.py`)**:
  - Removed speculative strength alterations and ratio reversals; quarantines uncertain combinations and spaced decimals as explicit `ReviewIssue` records outside automatic procurement.
  - Enforces horizontal cell/column coordinate boundaries ($X_{\min}, X_{\max}$) during OCR numeric assignment and preserves unknown/unverified discounts as `None` rather than defaulting to `0.0`.
  - Added a persistent background OCR worker process with bounding-box caching.

---

## [2.6] - 2026-11-04

### 🚀 Added & Improved
- **ArwaSoft 2026 Custom 8-bit Font Glyph Decoding (`src/normalizer.py`)**:
  - Implemented `ARWASOFT_2026_CHAR_MAP` mapping all control byte characters (`0x01`–`0x1F`) and ASCII symbols used by ArwaSoft print drivers back to valid Arabic characters.
  - Crucially resolved byte `0x0A` (`\n`) as the Arabic letter **ق** (preventing split words like `ا\nراص` $\rightarrow$ `اقراص`).
  - Updated `strip_illegal_characters()` to decode custom catalog glyphs before stripping non-printable characters.
  - Contextual decoding of digits so pure numbers (e.g. `10`, `20`, `100`, `13`) retain their digits without turning into letters.
  - Added packaging phrase normalizations (`تكت`/`تك` $\rightarrow$ `باكت`, `ةلبسوك` $\rightarrow$ `كبسولة`, `راصاب` $\rightarrow$ `اقراص باكت`).
  - Automatic vendor detection resolving `"طباعه مزدوجه"` / `"طباعة مزدوجة"` and company tax card headers to `"مخزن الهضبة فارم"`.
- **Side-by-Side Dual-Table Extraction (`src/pdf_parser.py`)**:
  - Implemented `_is_arwasoft_dual_column_catalog` and `_extract_arwasoft_dual_column_items`.
  - Seamlessly extracts both Left ($X < 305\text{ pt}$) and Right ($X \ge 305\text{ pt}$) tables across all pages, extracting 1,250+ valid items from ArwaSoft dual-column PDFs without requiring explicit headers on continuation pages.

---

## [2.5] - 2026-10-28

### 🚀 Added & Improved
- **Shared Diagnostics & Unified Correction Service (`src/catalog_diagnostics.py`, `src/catalog_service.py`)**:
  - Extended diagnostics with `SourceIdentity` and `ReviewIssue` retaining page, table/group, row or region coordinates, raw text/cells, rejection reasons, recovery attempts, and final provenance (`original_extraction`, `automatic_recovery`, `manual_correction`).
  - Added `CatalogCorrectionService` shared identically between GUI inspection and direct procurement while preserving the 8-column DataFrame contract.
- **Accountable Extraction & 3-Stage Deterministic Automatic Recovery (`src/pdf_parser.py`, `src/catalog_recovery.py`, `src/catalog_reader.py`)**:
  - Records reviewable failures across structural, legacy, and coordinate paths, capturing bounding boxes before early validation returns and recording region-level issues for unmappable tables without hallucinating candidate counts.
  - Runs idempotent bounded automatic recovery in strict order: (1) cell/row coordinate re-extraction, (2) intra-row wrapped Arabic/Latin text reconstruction, and (3) unambiguous column role resolution.
  - Unified validation pipeline (`validate_catalog_item`) enforcing pharmaceutical safeguards, `0 < price < 10000`, and explicit `0 <= discount <= 85%` (blank distinct from zero).
- **Interactive Visual Review & Column Mapping GUI (`app_gui.py`)**:
  - Added **Review and fix** to catalog cards and viewer, and replaced warning-only dialogs with `ConsolidatedImportSummaryDialog` (**Review and fix**, **Continue with available items**, **Cancel**).
  - Implemented `CatalogReviewWindow` with 150-DPI PyMuPDF visual page preview and highlighted bounding boxes, inline field editing, `ColumnMappingPreviewModal` (previewing all affected accepted and rejected rows before atomic confirmation), and background worker sequence guards.
- **Atomic Fingerprinted Persistence (`src/catalog_corrections.py`, `src/pipeline.py`, `src/controller.py`)**:
  - Persists versioned corrections under `%LOCALAPPDATA%/EgyptianPharmaOptimizer/data/catalog_corrections` keyed by canonical path and SHA-256 digest using atomic writes.
  - Integrates correction revision into cache freshness checks, invalidates stale cached results and acknowledgment tokens upon edit or reset, and blocks procurement when zero valid items exist.

---

## [2.4] - 2026-10-28

### 🚀 Added & Improved
- **Multi-Table Extraction on Single Pages (`src/pdf_parser.py`)**:
  - Removed premature extraction loop break, parsing all structural and legacy tables on a page.
  - Reconciles candidate, accepted, rejected, and unprocessed rows with aggregate page-level completeness diagnostics.
- **Headerless Continuation and First-Page Recovery (`src/catalog_reader.py`)**:
  - Automatically identifies whether row 0 contains product data or headers; retains row 0 on headerless continuation pages and standalone single-row tables.
- **Transposed Column Protection (`TableGeometry.is_compatible`, `src/catalog_reader.py`)**:
  - Enforces position-by-position column role compatibility checking to prevent swapped headers (`Discount | Price | Name` vs `Price | Discount | Name`) from corrupting pricing and discount fields.
- **Mixed-Header Repeated Group Inference (`detect_product_groups`)**:
  - Resolves plain numeric discounts (`20` vs `20%`) in headerless repeated groups by inferring missing roles from neighboring explicit header groups across Left, Middle, and Right table configurations.
- **Strict Cache Integrity & Rejection of Unvalidated Entries (`src/pipeline.py`, `src/controller.py`)**:
  - Validates cached catalogs against canonical path, SHA-256 digest, parser revision, and extraction library version; rejects unvalidated or relative-path cache records.
- **Standalone Windows Executable & Installer v2.4 (`EgyptianPharmaOptimizer_Setup_v2.4.exe`)**:
  - Bundled and compiled with PyInstaller and Inno Setup 6, featuring `--self-test` headless GUI verification and `--test-catalog` JSON extraction.

---

## [2.3] - 2026-10-27

### 🚀 Added & Improved
- **Structural Multi-Group PDF Table Recognition (`src/catalog_reader.py`, `src/pdf_parser.py`)**:
  - Retains extracted PyMuPDF cell bounding boxes (`table.rows[r].cells`) alongside text before reducing tables to plain lists.
  - Merges split header fragments belonging to the same body column (`'مص' + 'خلا'` -> `'مصخلا'`) and prunes confirmed header-only structural slots (`[8, 10]`) that have zero occupied body cells.
  - Dynamically discovers repeated `(price, discount, name[, code])` product groups without requiring table width to be divisible by `3` or `4`, and carries the established layout across continuation and partial final pages.
  - Recovers all **571 unique items** (`141 / 141 / 141 / 141 / 7` per page; `47 / 47 / 47` on pages 1–4 and `7 / 0 / 0` on page 5) from `tests/fixtures/hayah_shibin.pdf` (`م الحياه شبين المنوفيه.pdf`).
- **Group-Level Arabic Direction Voting (`resolve_group_arabic_direction`, `src/normalizer.py`)**:
  - Establishes reading direction from clear multi-row examples within each product group and applies it consistently to ambiguous Arabic rows (resolving all 96 ambiguous rows in `hayah_shibin.pdf`, e.g., `'٣٠ك مجم٥٠/١٠٠٠ ستبيلج'` -> `'جليبتس 50/1000 مجم ك 30'`) while preserving forward Arabic and Latin text runs, decimal strengths (`12.5`, `642.9`), and ratios (`50/1000`, `160/12.5`).
- **Completeness Diagnostics & Coordinate Recovery (`src/catalog_diagnostics.py`, `src/pdf_parser.py`)**:
  - Replaced the legacy `< 2 items` recovery trigger with structural bounding-box coverage analysis (`_find_uncovered_blocks`) and enforced strict count reconciliation (`candidate_rows == accepted_rows + rejected_rows + unprocessed_rows` and `accepted_rows == unique_records + duplicate_records`).
  - Attaches typed `CatalogImportMetadata` (`CatalogResult`, `ImportDiagnostics`, `FileFingerprint`) to `df.attrs["catalog_import"]` while preserving the 8-column DataFrame contract.
- **Fingerprint-Validated Caching & Partial-Import Acknowledgment (`src/controller.py`, `src/pipeline.py`, `app_gui.py`, `main.py`)**:
  - Upgraded `CatalogCache` to validate cached entries against canonical path, SHA-256 content hash, `PARSER_REVISION` (`"2026.10.27.1"`), and PyMuPDF library version (`1.28.2`).
  - Added `inspect_catalog(file_path, refresh=False) -> CatalogResult`, `refresh_catalog()`, a `🔄 تحديث / Refresh` button on GUI catalog cards, diagnostic status badges (`complete`, `partial`, `unverified`, `failed`), and explicit user acknowledgment bound to `CatalogResult.acknowledgment_token` for partial imports (`--allow-partial-imports` in CLI mode).
- **Documentation & Packaging (`docs/current/TROUBLESHOOTING.md`, `installer.iss`, `build_exe.py`)**:
  - Added [`docs/current/TROUBLESHOOTING.md`](docs/current/TROUBLESHOOTING.md) documenting the verified root cause, before/after counts, diagnostic badge meanings, and refresh/acknowledgment workflows.
  - Updated version strings across all project files to `2.3` and compiled standalone executable and `dist_installer/EgyptianPharmaOptimizer_Setup_v2.3.exe`.

---

## [2.2] - 2026-10-26

### 🛡️ Fixed & Improved
- **Auto-Updater Reliability & Seamless Process Relaunch (`src/updater.py`, `installer.iss`)**:
  - Fixed the critical bug where updating users experienced the app closing without reopening. Inno Setup's `skipifsilent` flag was removed from the `[Run]` directive, allowing silent and semi-silent updates to launch the updated app upon completion.
  - Implemented a detached update supervisor script (`run_pharma_update.bat`) that introduces a safe 2-second buffer for the running process to release all DLLs and file locks, executes Inno Setup with `/SILENT /SUPPRESSMSGBOXES /FORCECLOSEAPPLICATIONS` (providing clear visual progress to the user), and guarantees immediate restart into the updated `EgyptianPharmaOptimizer.exe`.
  - Added strict download size verification in `download_installer`: verifies that the downloaded byte count strictly equals `content-length` before declaring readiness, eliminating errors from truncated or corrupted downloads on intermittent network connections.
- **Release Synchronization**:
  - Ensured all git commits, 6-column PO restructuring, and updater fixes are synchronized into release `2.2` and pushed to remote `main` and tag `v2.2`.
- **Compiled v2.2 Standalone Executable & Inno Setup Installer**:
  - Rebuilt `dist/EgyptianPharmaOptimizer/EgyptianPharmaOptimizer.exe` and compiled standalone Windows 11 installer `dist_installer/EgyptianPharmaOptimizer_Setup_v2.2.exe`.

---

## [2.1] - 2026-10-25

### 🚀 Added & Improved
- **Restructured Primary PO Table on Warehouse Sheets (`طلب شراء - [اسم المخزن]`)**:
  - Streamlined primary table to 6 essential columns:
    1. `م` (Serial Number)
    2. `اسم الصنف في فارما` (Requested Item Name in Pharma Order)
    3. `اسم الصنف في كتالوج المخزن` (Catalog Item Name in Wholesaler Offer)
    4. `نسبة الخصم %` (Discount Rate of this Wholesaler, formatted as `0.0%`)
    5. `سعر الجمهور للوحدة` (Unit Public Price, formatted as `#,##0.00`)
    6. `المخزن صاحب أعلى خصم` (Winning Wholesaler with merged competitor discount rate and visual status styling).
  - Merged highest available discount and winning warehouse into column 6:
    - **Soft Green (`#E2EFDA` / text `#375623`)**: Rendered when this warehouse offers the market-wide highest discount.
    - **Soft Yellow (`#FFF2CC` / text `#7F6000`)**: Rendered when another warehouse offers a higher discount, showing competitor name and discount (e.g. `شركة رواد الدواء (43.0%)`).
  - Expanded warehouse sheets to display **all requested items available in that warehouse's catalog**, enabling comprehensive competitive side-by-side evaluation.
- **Compiled v2.1 Standalone Executable & Inno Setup Installer**:
  - Rebuilt `dist/EgyptianPharmaOptimizer/EgyptianPharmaOptimizer.exe` and compiled standalone Windows 11 installer `dist_installer/EgyptianPharmaOptimizer_Setup_v2.1.exe` (124 MB).

### 🛡️ Fixed, Improved & Archived
- **3-Column ArwaSoft Row-Rectangle Extractor (`_extract_arwasoft_3col_rects` in `src/pdf_parser.py`)**:
  - Fixed the root cause where 3-column ArwaSoft wholesaler catalogs with drawn row rectangles (`width ≈ 181.6 pt`, `height ≈ 14.2 pt`) lacking internal vertical grid dividers (such as **Zahra Pharm / `تحديث زهره.pdf`**) returned `0` tables from PyMuPDF's `page.find_tables()` and fell into the 2-column `_extract_dar_fouad_columns()` fallback—slicing through Column 2 names and extracting only 5 corrupted items instead of **1,167 items**.
  - Added `_extract_arwasoft_3col_rects()` to inspect vector rectangles in `page.get_drawings()`, slice each cell into local horizontal offsets (`Discount: [x0, x0+32)`, `Price: [x0+32, x0+67)`, `Item Name: [x0+67, x1]`), reconstruct 2-line wrapped drug names, unreverse ArwaSoft Eastern Arabic numerals (`fix_arwasoft_arabic_numbers`), and extract all **1,167 items** across all 9 pages of `تحديث زهره.pdf`.
  - Added a 3-column header guard in `_extract_dar_fouad_columns()` and a multi-line ArwaSoft block fallback in `_process_page_blocks()`.
- **Archived Failed OCR Feature (`archive/failed_ocr_feature/`)**:
  - Formally archived the `RapidOCR` + `RapidTable` feature (`archive/failed_ocr_feature/README_FAILED_OCR.md`, `legacy_ocr_parser.py`, `test_ocr_parser.py`) and marked it as **FAILED / ARCHIVED**.
  - Root cause documented: `rapidocr_onnxruntime` bundles PaddleOCR's Chinese/English recognition model (`ch_PP-OCRv4_rec_infer.onnx`), which has no Arabic character dictionary or RTL shaping support, always yielding 0 valid Arabic items before falling back to digital parsing.
  - Removed the non-functional `🔄 إعادة قراءة بـ OCR / Re-read with OCR` button from catalog cards in `app_gui.py` and removed `rapidocr_onnxruntime`, `rapid_table`, and `onnxruntime` bundling from `build_exe.py` and `EgyptianPharmaOptimizer.spec`.
- **Expanded Medication Knowledge Base (`data/medications.db`)**:
  - Added `تحديث زهره.pdf` (`زهرة فارم`, 1,167 items) to `input/catalogs/` and ingested all standards and reversed/normalized aliases into `data/medications.db` (**6,842 standard references**, **117,753 aliases**), with automatic sync to `%LOCALAPPDATA%\EgyptianPharmaOptimizer\data\medications.db`.
- **Version Bump to Release 2.1**:
  - Updated all version strings and identifiers across GUI (`app_gui.py`), installer (`installer.iss`), documentation, and application metadata to `2.1`.

---

## [2.0] - 2026-10-20

### 🛡️ Fixed & Improved
- **Price / Discount Column Inversion Sanity Check (`src/pdf_parser.py`)**:
  - Implemented multi-signal batch/column-level (`_should_swap_price_and_discount`) and per-item row-level (`_sanity_check_item_price_and_discount`) sanity checks across merged single-cell rows, standard multi-column tables, and 2-column ArwaSoft coordinate layouts.
  - Automatically detects and corrects PDF catalogs where `السعر` (Price) and `الخصم` (Discount) positions are switched using header coordinate/text order (`_detect_page_header_price_first`, `_detect_table_header_price_first`), pharmaceutical discount upper bounds (`> 85%`), inline public price mentions (`extract_inline_price_hint`, e.g. `سعر 76`, `41.5ج`, `س 81 س ج`), and numeric distribution heuristics.
  - Fixed headerless continuation page detection in `_process_table()` and `_find_column_indices()` so rows starting with numeric data or containing dosage percentages (e.g. `%2`) are not misclassified as headers.
- **2-Column ArwaSoft Right-Column & Arabic Decimal Normalization (`src/pdf_parser.py`, `src/normalizer.py`)**:
  - Updated `_extract_arwasoft_right_column()` to reconstruct RTL word sequences with sub-word glyph stitching, expand vertical bounds (`88 < Y < 795`) to capture top-of-page rows, and dynamically detect 2-column ArwaSoft layouts (`is_page_arwasoft_2col`).
  - Normalized Arabic decimal separator `٫` (`U+066B`) between digits in `unreverse_arabic_text()` and added table-level reversal voting (`is_table_reversed`) for short 2-word Arabic items.
  - Refined `is_catalog_noise()` word boundaries so `'فاكس'` does not falsely filter legitimate medications like `برونكوفاكسوم` (`Broncho-Vaxom`).
- **Expanded Medication Knowledge Base (`data/medications.db`)**:
  - Added `شركة مخزن الدولية الحديثة للادوية.pdf` (`مخزن الدولية الحديثة`, 529 items) to `input/catalogs/` and ingested all standards and reversed/normalized aliases into `data/medications.db` (6,260 standard references, 108,094 aliases), with automatic sync to `%LOCALAPPDATA%\EgyptianPharmaOptimizer\data\medications.db`.
- **Version Bump to Release 2.0**:
  - Updated all version strings and identifiers across GUI (`app_gui.py`), installer (`installer.iss`), documentation, and application metadata to `2.0`.

---

## [1.9] - 2026-10-19

### 🚀 Added & Improved
- **Per-Warehouse Above-Average Discounts Secondary Table**:
  - Integrated per-supplier discount opportunity tables directly into each warehouse purchase order sheet (`طلب شراء - [اسم المخزن]`) below the primary PO items list.
  - Strictly filters for available products where `Unit Saving = Base Price * (Warehouse Discount - Reference Weighted Average Discount) >= 4.00 EGP` per pack. Items saving < 4.00 EGP are strictly excluded.
  - Secondary table columns: `[م, اسم الصنف في أرصدة المخازن, اسم الصنف في الكتالوج, سعر الجمهور للوحدة, الخصم المرجح %, خصم هذا المخزن %, أعلى خصم متاح %, المخزن صاحب أعلى خصم, فرق السعر (الوفر بالجنيه)]`.
  - Added clean notice row handling when a warehouse has 0 items meeting the >= 4.00 EGP threshold without errors.
- **Visual Price Status Highlighting**:
  - Styled Column 8 (`المخزن صاحب أعلى خصم`) in Soft Green (`#E2EFDA` / text `#375623`) if the warehouse offers the highest catalog discount across all warehouses.
  - Styled Column 8 in Soft Yellow (`#FFF2CC` / text `#7F6000`) if another warehouse offers a higher discount, clearly displaying the competing warehouse name and its higher discount.
- **Removed Standalone Discounts Sheet**:
  - Removed the dedicated worksheet `أصناف بخصم أعلى من المرجح` from generated workbooks in favor of per-warehouse integrated tables.
- **Version Bump to Release 1.9**:
  - Updated all version strings and identifiers across GUI (`app_gui.py`), installer (`installer.iss`), updater, and application metadata from 1.8 to 1.9.

---

## [1.8] - 2026-10-19

### 🚀 Added
- **Reference Weighted Average Discount (`خصم مرجح` / `أرصده المخازن`)**:
  - Bundled `data/average_discounts.xlsx` and `data/average_discounts.csv` (4,751 reference medication entries) and implemented `src/average_discounts.py` with `xx...xx` marker stripping, English drug name preservation, and decimal normalization.
  - Added auto-classification for `أرصده المخازن` / `خصم مرجح` files in `src/controller.py`, `--avg-discounts-file` CLI flag in `main.py`, and `AvgDiscounts` selector support in `app_gui.py`.
- **Above-Average Discount RTL Worksheet (`أصناف بخصم أعلى من المرجح`)**:
  - Implemented `evaluate_above_average_discounts()` in `src/allocator.py` to match all reference items against warehouse catalogs with full clinical safety gates (`is_safe_pharmaceutical_match`), filtering for `أعلى خصم متاح % > الخصم المرجح %` and sorting descending by `فرق الخصم %`.
  - Updated `src/report_generator.py` to generate the RTL sheet `أصناف بخصم أعلى من المرجح` and append `الخصم المرجح %` and `فرق الخصم %` to `المقارنة الشاملة وتوزيع الأصناف`.
- **Background WiFi Auto-Updater**:
  - Added `src/updater.py` with silent background querying of GitHub Releases and non-blocking download to `%TEMP%`.
  - Added dynamic "🚀 إعادة التشغيل والتحديث / Restart & Update" toolbar pill button and manual fallback in the Update Wizard modal.
- **Compiled Release Installer**: Generated `dist_installer/EgyptianPharmaOptimizer_Setup_v1.8.exe` via PyInstaller and Inno Setup 6.

---

## [1.1.5] - 2026-09-24

### 🛡️ Fixed & Improved
- **Order Parsing & Multi-Table Stacked Sheet Ingestion (`load_purchase_order`)**:
  - Eliminated single-character `'م'` from `code_keywords` which previously caused any Arabic column with the letter Meem (`إسم`, `المخزن`, `تم`, etc.) to be misidentified as a numeric code, resulting in order files (like `0924.xlsx` and `0912.xlsx`) reading dates as drug items.
  - Added exact code match boundaries and negative keyword filters (`عميل`, `زبون`, `مورد`, `مندوب`, `مخزن`, `تاريخ`, `customer`, `vendor`, `date`) ensuring customer names and warehouse columns in stacked daily sheets are never selected as requested items.
  - Added support for `أسم الصنف` / `أسم` variants and proper aggregation of quantities across stacked out-of-stock and sold-out tables (accurately extracting 551 distinct items from `0924.xlsx`).
- **Wholesaler Custom ERP Font Decoding & Multi-Ligature Map**:
  - Implemented complete custom font glyph mapping (`AL_HADABA_FONT_MAP`) and ERP font ligatures (`CUSTOM_CATALOG_LIGATURE_MAP`) for catalogs like `الهضبه الخميس نفدى.pdf`.
  - Accurately converts ERP Aboriginal/Runic symbols back into clean Arabic (`ﻟᣌᢔᡧ` -> `لبن`, `ᣃᡫ اب` -> `شراب`, `ᣌᢕᡧ` / `ᡧᢕᣌ` -> `ين`, `ᣌن` -> `ين`).
- **Smart Arabic Bi-Directional Reversal Detection**:
  - Enhanced `is_arabic_text_reversed()` with expanded pharmaceutical token vocabularies (`REVERSED_PHARMA_TOKENS`, `FORWARD_PHARMA_TOKENS`), Persian character unification (`ی`/`ک` -> `ي`/`ك`), structural letter checks (`ة`, `ى`, `لا`), and unit-number position heuristics (`مجم 90`, `ق 30`).
  - Guarantees natural forward text (e.g. `ابيدرم كريم`, `فاروفيجا 12 قرص`) is preserved without inversion, while backward-encoded items (e.g. `لوسغ ورت دلوج` -> `جولد ترو غسول`, `مج 25 میرك ىسوبیم` -> `ميبوسى كريم 25 جم`, `36 صرق 12 مجم 100 ارجادنا` -> `انداجرا 100 مجم 12 قرص 36`) are restored to natural Arabic reading order.
  - Multi-line table cell unzipping now inherits cell-level reversal context (`is_cell_reversed`) so sub-items lacking pharma tokens are correctly unreversed.
- **Bi-Directional Arabic/English Brand Matching**:
  - Enhanced `extract_canonical_brand` in `src/normalizer.py` to match both Arabic and English brand names bidirectionally (e.g. `اوجمنتين 1 جم` <-> `Augmentin 1 gm 14 Tab`).
- **OpenPyXL XML IllegalCharacterError Resolution**:
  - Eliminated corrupted ASCII control characters (`\x00-\x08`, `\x0b-\x0c`, `\x0e-\x1f`) across order parsing, catalog reading, and Excel report generation.
- **OCR Button Re-Read Reliability**:
  - `reread_catalog_with_ocr` directly runs RapidOCR on every page and updates the cache reliably.

---

## [1.1.4] - 2026-09-12

### 🚀 Added
- **Multi-Line Table Cell Unzipping (`_process_table`)**:
  - Implemented safe aligned multi-item unzipping for borderless PDF tables where PyMuPDF merges consecutive rows into a single table cell separated by `\n` (resolving item loss in catalogs like `الفرسان اسكندريه`).
  - Added line-wrap detection to prevent multi-line drug names from splitting into fake items or causing off-by-one price misattribution.
- **Explicit 0% Net Pricing Support ('صافي' / Net Items)**:
  - Enabled extraction of essential medicines sold at 0% discount / public price (`0`, `0.0`, `0%`, `صافي`, `net`).
  - Strict verification ensures empty, unparseable, or missing discount cells are never falsely admitted as 0%.
- **Shifted Column Inline Discount Recovery**:
  - Automatically recovers discounts that shifted into the product name column during PDF extraction (e.g. `سيدرال فورت ق \n 27`).
- **Packaging Deduplication by Base Price**:
  - Refined `drop_duplicates` to preserve different presentations (pack sizes/concentrations) that have distinct official public prices (`base_price`).
- **Dedicated Verification Suite**: Added `tests/test_v114_fixes.py` validating multi-line unzipping, wrap detection, 0% net pricing, shifted column recovery, and base price deduplication.

---

## [1.1.3] - 2026-09-11

### 🚀 Added
- **Tier 0 Fast Path Vector Extraction**: Added automated digital vector detection in `src/pdf_parser.py` (`len(page.get_text("words")) >= 10`). Skips heavy rasterization and CPU OCR on digital PDF catalogs, parsing whole catalogs in `< 500ms`.
- **Smart Order Auto-Classification**: Broadened regex in `src/controller.py:classify_files` to automatically identify pharmacy purchase orders named with numeric codes (e.g. `9011.xlsx`), date stamps (`11-9.xlsx`), or Arabic terms (`طلب`, `طلبية`, `نواقص`, `شراء`, `order`).
- **Catalog Noise Suppression Filter**: Added `is_catalog_noise()` to strip wholesaler telephone numbers, contact footers, tax IDs, and disclaimer headers from being misidentified as medicines.
- **Dedicated Verification Suite**: Added `tests/test_v113_fixes.py` covering fast path extraction, order filename heuristics, cache protection, and version string consistency.
- **Compiled Release Installer**: Generated `dist_installer/EgyptianPharmaOptimizer_Setup_v1.1.3.exe` (118 MB) with automated shortcuts and uninstaller.

### 🛡️ Fixed
- **OCR Freezing & Event Loop Lockup**:
  - Replaced CustomTkinter full widget hierarchy recreation (`_render_file_list()`) on every OCR page progress callback with targeted, in-place badge label updates (`_poll_ocr_queue`).
  - Lowered rasterization DPI from 300 to 150 for true scanned pages, speeding up processing by 400% and reducing RAM usage by 75%.
- **Excel Production Button Inactivity**:
  - Fixed issue where pharmacy order files (e.g. `9011.xlsx`) were misclassified as catalogs or unknown, keeping the "بدء التحسين والتوزيع" button disabled.
  - Added missing `import traceback` to `app_gui.py` to prevent silent exception crashes from locking UI buttons in a disabled state.
- **Windows File Handle Locks (`[WinError 32]`)**:
  - Wrapped all `fitz.Document` operations in explicit `finally: doc.close()` blocks across `src/pdf_parser.py`.
- **Cache Degradation Bug**:
  - Added safeguard in `src/controller.py:reread_catalog_with_ocr` to prevent empty or partial OCR runs from overwriting previously parsed valid catalog data.
- **Output Re-ingestion Loop**:
  - `FileListModel.add_paths` in `app_gui.py` now filters out previously generated export reports (`Procurement_Order_...` / `أفضل_اسعار_...`), preventing circular catalog corruption.

---

## [1.1.2] - 2026-09-11

### 🛡️ Fixed
- **Installation Directory Write Permissions**: Prohibited direct output file writing inside protected paths (`Program Files`, `Program Files (x86)`, `_internal`, `sys._MEIPASS`, `/Applications`).
- **Safe Output Directory Fallback**: Added `validate_directory_writable` probe before pipeline runs with automatic fallback to user-space (`~/Desktop/Pharma_Output` or `~/Documents/Pharma_Output`).
- **Runtime Excel Save Protection**: Intercepted `PermissionError` and `ENOSPC` during Excel file saving in `src/report_generator.py`.
- **Frozen Environment Model Paths**: Dynamic discovery of RapidOCR and RapidTable ONNX model weights in PyInstaller unpacked bundles.

---

## [1.1.1] - 2026-09-10

### ⚡ Performance
- **Asynchronous Catalog Inspection**: Moved catalog item counting and header inspection to background worker threads, eliminating GUI freeze when dragging large files into the app.
- **Read-Only Excel Parsing**: Switched `openpyxl` inspection mode to `read_only=True` for large supplier price sheets.

---

## [1.1.0] - 2026-09-09

### 🚀 Added
- **Integrated RapidOCR & RapidTable**: Added local ONNX-based OCR engines for scanned PDF price sheets and faxed supplier lists.
- **Update Wizard Dialog**: Added `UpdateWizardDialog` in `app_gui.py` with version checking and release downloads.
- **Multi-Sheet Arabic Excel Reporting**: Enhanced `src/report_generator.py` with side-by-side wholesaler comparisons, winning supplier sheets, and out-of-stock tabs.

---

## [1.0.0] - 2026-09-02

### 🚀 Initial Release
- Two-pass deterministic procurement allocator maximizing discount rates per medicine item.
- Strict clinical safety gates for dosage forms, concentrations, and formulation modifiers.
- Support for top Egyptian pharmaceutical distributor catalogs (Al-Motahedon, Ibn Sina, Soficopharm, Al-Fares, etc.).
