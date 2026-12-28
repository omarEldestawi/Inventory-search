/* Review & Fix: shows one catalog's flagged rows next to its pages, and sends corrections to web_review.py. */
window.createReview = function (app) {
  "use strict";

  const { $, call, ask, escapeHtml, fileName, showToast, openModal, closeModal } = app;

  const STATUS = {
    open: ["warn", "Needs review • للمراجعة"],
    recovered: ["ready", "Recovered • مسترد تلقائياً"],
    corrected: ["ready", "Corrected • مصحح"],
    excluded: ["muted", "Excluded • مستبعد"],
    fixed: ["ready", "Resolved • محلول"]
  };
  const COLUMNS = [
    ["item_name", "Name • الاسم"], ["base_price", "Price • السعر"],
    ["discount_rate", "Discount • الخصم"], ["stock_status", "Stock • الحالة"]
  ];
  const ZOOMS = [1, 1.35, 1.75, 2.25, 3];

  let isOpen = false;
  let view = null;       // the catalog, as sent by Python
  let row = null;        // the selected row
  let page = 1;
  let rowBox = null;     // boxes are fractions of the page: [left, top, right, bottom]
  let drawnBox = null;
  let dirty = false;
  let busy = false;
  let zoom = 0;
  let suggestion = null;
  let rowTicket = 0;     // a reply to an older request is ignored
  let pageTicket = 0;
  let boxTicket = 0;
  let checkTimer = null;

  const fields = () => ({
    name: $("review-name").value, price: $("review-price").value,
    discount: $("review-discount").value, inStock: $("review-stock").value === "1"
  });

  /** Shows "Arabic / English" text with each language in its own direction. */
  function bilingual(element, text, separator) {
    const at = text.indexOf(" / ");
    const parts = at < 0 ? [text] : [text.slice(0, at), text.slice(at + 3)];
    element.innerHTML = parts.map((part) => `<bdi>${escapeHtml(part)}</bdi>`).join(separator);
  }

  // ---- Open and close --------------------------------------------------------
  async function open(path) {
    if (isOpen) return;
    isOpen = true;
    showLoading("Reading catalog… • جاري قراءة الكتالوج");
    $("review-view").hidden = false;
    document.querySelector(".app-shell").inert = true;
    $("review-done-btn").focus();
    load(await call("review_catalog", path));
  }

  function load(next) {
    if (!isOpen) return;
    if (!next) return hide(); // Python has already explained why
    $("review-body").hidden = false;
    $("review-loading").hidden = true;
    page = 1;
    drawnBox = null;
    setView(next);
    $("review-filter").value = next.unresolved ? "open" : "all";
    renderList();
    const first = next.issues.find((i) => i.status === "open") || next.issues[0];
    if (first) select(first.id);
    else clearRow();
  }

  function showLoading(text) {
    view = row = null;
    page = 1;
    dirty = false;
    $("review-title").textContent = "Review & Fix • مراجعة وتصحيح";
    $("review-chips").innerHTML = "";
    $("review-image").removeAttribute("src");
    $("review-body").hidden = true;
    $("review-loading").hidden = false;
    $("review-loading-text").textContent = text;
    setBusy(false);
  }

  function hide() {
    isOpen = false;
    view = row = null;
    rowTicket++; pageTicket++; boxTicket++;
    $("review-view").hidden = true;
    document.querySelector(".app-shell").inert = false;
  }

  async function done() {
    if (!isOpen || busy || !(await mayDiscard())) return;
    hide();
    call("close_review");
  }

  async function mayDiscard() {
    if (!dirty) return true;
    const answer = await ask({
      title: "Unsaved changes • تغييرات غير محفوظة",
      text: "لم تحفظ ما كتبته لهذا الصف. هل تريد تجاهله؟\nWhat you typed for this row is not saved. Discard it?",
      yes: "Discard • تجاهل", no: "Keep editing • متابعة التعديل", style: "btn--warning"
    });
    if (answer) dirty = false;
    return answer === true;
  }

  // ---- Catalog and list --------------------------------------------------------
  function setView(next) {
    view = next;
    $("review-title").innerHTML = `<span>Review &amp; Fix •&nbsp;</span>${fileName(view.name)}`;
    const chip = (kind, value, label) => `<span class="review-chip review-chip--${kind}"><strong class="mono">${value}</strong> ${label}</span>`;
    $("review-chips").innerHTML =
      chip("ready", view.accepted, "accepted • معتمد") +
      (view.recovered ? chip("muted", view.recovered, "recovered • مسترد") : "") +
      (view.corrected ? chip("ready", view.corrected, "corrected • مصحح") : "") +
      (view.excluded ? chip("muted", view.excluded, "excluded • مستبعد") : "") +
      chip(view.unresolved ? "warn" : "ready", view.unresolved, "need review • للمراجعة");
    $("review-filter").options[0].textContent = `Needs review • للمراجعة (${view.unresolved})`;
    $("review-filter").options[1].textContent = `All rows • كل الصفوف (${view.issues.length})`;
    renderList();
  }

  function renderList() {
    const all = $("review-filter").value === "all";
    const rows = view.issues.filter((i) => all || i.status === "open");
    const place = (i) => `p${i.page} · t${i.table} · ${i.row === null ? "area" : `r${i.row.slice(0, 5)}`}`;
    $("review-list").innerHTML = rows.map((i) => `
      <button type="button" class="review-row" data-id="${escapeHtml(i.id)}"${row && row.id === i.id ? ' aria-current="true"' : ""}>
        <span class="review-dot review-dot--${STATUS[i.status][0]}" title="${STATUS[i.status][1]}"></span>
        <span class="review-place mono">${place(i)}</span>
        <span class="review-text" dir="auto">${escapeHtml(i.text || "-")}</span>
        <span class="review-reason" dir="auto" title="${escapeHtml(view.reasons[i.reason])}">${escapeHtml(i.status === "open" ? view.reasons[i.reason] : STATUS[i.status][1])}</span>
      </button>`).join("") ||
      `<p class="review-empty" dir="auto">${view.issues.length ? "✓ تمت مراجعة كل الصفوف / Every row is reviewed" : "لا توجد صفوف مرفوضة. قارن الصفحات بقائمة الأصناف عند الحاجة.<br>No rejected rows. Compare the pages with the item list if needed."}</p>`;
  }

  function markCurrent() {
    for (const el of $("review-list").querySelectorAll('[aria-current]')) el.removeAttribute("aria-current");
    const el = row && $("review-list").querySelector(`[data-id="${CSS.escape(row.id)}"]`);
    if (el) {
      el.setAttribute("aria-current", "true");
      el.scrollIntoView({ block: "nearest" });
    }
  }

  function nextOpen(id, issues) {
    const at = issues.findIndex((i) => i.id === id);
    return issues.slice(at + 1).find((i) => i.status === "open") || issues.find((i) => i.status === "open" && i.id !== id);
  }

  // ---- Selected row ----------------------------------------------------------------
  async function select(id) {
    const ticket = ++rowTicket;
    const next = await call("review_issue", id);
    if (!next || ticket !== rowTicket || !isOpen) return;
    row = next;
    page = row.page;
    dirty = false;
    drawnBox = null;
    $("review-form").hidden = false;
    $("review-name").value = row.name;
    $("review-price").value = row.price;
    $("review-discount").value = row.discount;
    $("review-stock").value = row.inStock ? "1" : "0";
    bilingual($("review-explanation"), row.explanation, "<br>");
    $("review-cells").textContent = row.cells.filter(Boolean).join("  |  ") || "-";
    $("review-region-hint").hidden = !row.isRegion;
    $("review-revert-btn").disabled = busy || statusOf(row.id) === "open";
    clearSuggestion();
    markCurrent();
    check();
    showPage();
  }

  function clearRow() {
    row = null;
    $("review-form").hidden = true;
    showPage();
  }

  const statusOf = (id) => (view.issues.find((i) => i.id === id) || { status: "open" }).status;

  function check() {
    clearTimeout(checkTimer);
    checkTimer = setTimeout(async () => {
      const id = row && row.id;
      const typed = JSON.stringify(fields());
      const error = await call("review_validate", fields());
      if (error === null || !row || row.id !== id || typed !== JSON.stringify(fields())) return;
      showCheck(error);
    }, 150);
  }

  function showCheck(error) {
    bilingual($("review-check"), error || "✓ البيانات صالحة للحفظ / Ready to save", " / ");
    $("review-check").className = `review-check ${error ? "text-error" : "text-success"}`;
  }

  // ---- Page image --------------------------------------------------------------------
  async function showPage() {
    const ticket = ++pageTicket;
    $("review-page-number").textContent = `${page} / ${view.pages}`;
    $("review-prev-btn").disabled = page <= 1;
    $("review-next-btn").disabled = page >= view.pages;
    $("review-page").hidden = !view.isPdf;
    $("review-no-page").hidden = view.isPdf;
    $("review-crop").hidden = true;
    if (!view.isPdf) return;
    rowBox = null;
    drawBoxes();
    const result = await call("review_page", page, row ? row.id : "");
    if (!result || ticket !== pageTicket || !isOpen) return;
    const image = $("review-image");
    if (image.src !== result.image) {
      image.src = result.image;
      try { await image.decode(); } catch { /* a newer page replaced it */ }
      if (ticket !== pageTicket) return;
    }
    rowBox = result.box;
    drawBoxes();
    scrollToBox();
  }

  function place(element, box) {
    element.hidden = !box;
    if (!box) return;
    element.style.left = `${box[0] * 100}%`;
    element.style.top = `${box[1] * 100}%`;
    element.style.width = `${(box[2] - box[0]) * 100}%`;
    element.style.height = `${(box[3] - box[1]) * 100}%`;
  }

  function drawBoxes() {
    place($("review-row-box"), rowBox);
    place($("review-drawn-box"), drawnBox);
    const box = drawnBox || rowBox;
    const image = $("review-image");
    const canvas = $("review-crop");
    canvas.hidden = !box || !image.naturalWidth;
    if (canvas.hidden) return;
    const pad = 8;
    const x = Math.max(0, box[0] * image.naturalWidth - pad);
    const y = Math.max(0, box[1] * image.naturalHeight - pad);
    const width = Math.min(image.naturalWidth - x, (box[2] - box[0]) * image.naturalWidth + 2 * pad);
    const height = Math.min(image.naturalHeight - y, (box[3] - box[1]) * image.naturalHeight + 2 * pad);
    canvas.width = Math.max(1, Math.round(width));
    canvas.height = Math.max(1, Math.round(height));
    canvas.getContext("2d").drawImage(image, x, y, width, height, 0, 0, canvas.width, canvas.height);
  }

  function scrollToBox() {
    const box = drawnBox || rowBox;
    const area = $("review-scroll");
    const height = $("review-page").offsetHeight;
    const width = $("review-page").offsetWidth;
    area.scrollTop = box ? ((box[1] + box[3]) / 2) * height - area.clientHeight / 2 : 0;
    area.scrollLeft = box ? ((box[0] + box[2]) / 2) * width - area.clientWidth / 2 : 0;
  }

  function setZoom(step) {
    zoom = Math.max(0, Math.min(ZOOMS.length - 1, zoom + step));
    $("review-page").style.width = `${ZOOMS[zoom] * 100}%`;
    $("review-zoom-out-btn").disabled = zoom === 0;
    $("review-zoom-in-btn").disabled = zoom === ZOOMS.length - 1;
    scrollToBox();
  }

  function turnPage(step) {
    if (busy || page + step < 1 || page + step > view.pages) return;
    page += step;
    drawnBox = null;
    clearSuggestion();
    showPage();
  }

  function startDrawing(event) {
    if (event.button !== 0 || busy) return;
    const target = $("review-page");
    const bounds = target.getBoundingClientRect();
    const at = (e) => [
      Math.min(1, Math.max(0, (e.clientX - bounds.left) / bounds.width)),
      Math.min(1, Math.max(0, (e.clientY - bounds.top) / bounds.height))
    ];
    const start = at(event);
    target.setPointerCapture(event.pointerId);
    const move = (e) => {
      const end = at(e);
      const box = [Math.min(start[0], end[0]), Math.min(start[1], end[1]), Math.max(start[0], end[0]), Math.max(start[1], end[1])];
      // Smaller than this is a click, which removes the drawn box
      drawnBox = (box[2] - box[0]) * bounds.width >= 15 && (box[3] - box[1]) * bounds.height >= 8 ? box : null;
      place($("review-drawn-box"), drawnBox);
    };
    const end = (e) => {
      move(e);
      target.removeEventListener("pointermove", move);
      target.removeEventListener("pointerup", end);
      target.removeEventListener("pointercancel", end);
      clearSuggestion();
      drawBoxes();
    };
    target.addEventListener("pointermove", move);
    target.addEventListener("pointerup", end);
    target.addEventListener("pointercancel", end);
  }

  // ---- Actions ---------------------------------------------------------------------------
  function setBusy(value) {
    busy = value;
    for (const button of $("review-view").querySelectorAll("[data-review-action]")) button.disabled = value;
    if (!value && row && view) $("review-revert-btn").disabled = statusOf(row.id) === "open";
  }

  async function change(method, ...args) {
    if (busy) return null;
    setBusy(true);
    const result = await call(method, ...args);
    setBusy(false);
    if (!result || !isOpen) return null;
    if (result.error) {
      showCheck(result.error);
      return null;
    }
    if (result.state) {
      dirty = false;
      setView(result.state);
    }
    return result;
  }

  function goOn(id) {
    const next = nextOpen(id, view.issues);
    if (next) return select(next.id);
    if (view.unresolved === 0) showToast("✓ تمت مراجعة كل الصفوف / Every row is reviewed");
    if (view.issues.some((i) => i.id === id)) select(id);
    else clearRow();
  }

  async function save() {
    if (!row || busy) return;
    const { id, isRegion } = row;
    const typed = fields();
    const box = drawnBox;
    const answers = {};
    for (;;) {
      const result = await change("review_save", id, page, typed, box, answers);
      if (!result) return;
      if (result.ask === "discount") {
        const answer = await ask({
          title: "Check discount • تأكيد الخصم",
          text: `كتبت خصم ${result.typed}%. هل تقصد ${result.meant}%؟\nYou typed a ${result.typed}% discount. Did you mean ${result.meant}%?`,
          yes: `Save ${result.meant}%`, no: `Save ${result.typed}%`
        });
        if (answer === null) return;
        answers.discount = answer ? result.meant : result.typed;
      } else if (result.ask === "price") {
        const price = result.price.toLocaleString("en-US", { minimumFractionDigits: 2 });
        const answer = await ask({
          title: "Confirm high price • تأكيد السعر المرتفع",
          text: `هل ${price} ج.م سعر حقيقي لهذا الدواء، وليس كوداً أو تركيزاً مدمجاً مع السعر؟\nIs ${price} EGP the real price of this medicine, not a code or dosage merged with the price?`,
          yes: "Yes, save it • نعم، احفظ", no: "No, go back • لا، رجوع"
        });
        if (!answer) return;
        answers.price = result.price;
      } else {
        showToast("✓ تم حفظ التصحيح / Correction saved");
        // A region can hold several rows, so it stays selected for the next one
        return isRegion ? select(id) : goOn(id);
      }
    }
  }

  async function exclude() {
    if (!row) return;
    const id = row.id;
    if (await change("review_exclude", id)) goOn(id);
  }

  async function revert() {
    if (!row) return;
    const id = row.id;
    if (!(await change("review_revert", id))) return;
    if (view.issues.some((i) => i.id === id)) select(id);
    else goOn(id);
  }

  async function skip() {
    if (!row || !(await mayDiscard())) return;
    const next = nextOpen(row.id, view.issues);
    if (next) select(next.id);
  }

  async function reset() {
    const answer = await ask({
      title: "Undo all corrections • إلغاء كل التصحيحات",
      text: "سيتم حذف كل التصحيحات والاستبعادات المحفوظة لهذا الكتالوج.\nThis deletes every saved correction and exclusion for this catalog.",
      yes: "Undo all • إلغاء الكل", no: "Cancel • رجوع", style: "btn--warning"
    });
    if (!answer) return;
    const result = await change("review_reset");
    if (result) load(result.state);
  }

  async function replace() {
    if (busy || !(await mayDiscard())) return;
    const path = view.path;
    setBusy(true);
    const next = await call("replace_reviewed");
    setBusy(false);
    if (next) load(next);
    else if (isOpen && view && view.path === path && !window.PharmaUI.isReviewing()) hide();
  }

  // ---- OCR suggestions -----------------------------------------------------------------------
  function clearSuggestion() {
    boxTicket++;
    suggestion = null;
    $("review-suggestion").hidden = true;
  }

  async function readBox() {
    clearSuggestion();
    const ticket = boxTicket;
    $("review-suggestion").hidden = false;
    $("review-suggestion-text").textContent = "⏳ جاري القراءة… / Reading…";
    $("review-use-btn").hidden = true;
    const result = await call("review_read_box", row ? row.id : "", page, drawnBox);
    if (ticket !== boxTicket) return;
    if (!result) return clearSuggestion();
    if (result.error) {
      $("review-suggestion-text").textContent = `⚠️ ${result.error}`;
      return;
    }
    const found = [["Name", result.name], ["Price", result.price], ["Discount %", result.discount]].filter(([, value]) => value);
    $("review-suggestion-text").textContent = [...found.map(([label, value]) => `${label}: ${value}`), ...result.notes].join(" | ") || "No text found";
    suggestion = result;
    $("review-use-btn").hidden = !found.length || !result.usable;
  }

  function useSuggestion() {
    // Only empty fields are filled; text that is already there is never replaced
    for (const key of ["name", "price", "discount"]) {
      const input = $(`review-${key}`);
      if (suggestion[key] && !input.value.trim()) input.value = suggestion[key];
    }
    clearSuggestion();
    dirty = true;
    check();
  }

  // ---- Column mapping ----------------------------------------------------------------------------
  async function openMapping() {
    if (busy || !(await mayDiscard())) return;
    const table = row ? row.table : 0;
    const known = (await call("review_suggest_mapping", table)) || {};
    if (!isOpen) return;
    openModal("mapping", `Column mapping, table ${table} • خريطة الأعمدة`, `
      <p class="modal-hint"><bdi>حدد رقم العمود لكل حقل (الأول هو 0). تُملأ فقط الصفوف التي تحتاج مراجعة في هذا الجدول، ولا تتغير الأصناف المعتمدة.</bdi><br>Enter each field's column number (the first is 0). Only rows of this table that need review are filled. Accepted items never change.</p>
      <div class="review-columns">${COLUMNS.map(([key, label]) => `
        <label>${label}<input class="text-input mono" type="number" min="0" data-column="${key}" value="${known[key] ?? ""}"></label>`).join("")}
      </div>
      <span id="mapping-summary" class="modal-hint" role="status"></span>
      <table class="data-table">
        <thead><tr><th>Row</th><th>Medicine • الصنف</th><th>Price • السعر</th><th>Discount • الخصم</th><th>Valid • صالح</th></tr></thead>
        <tbody id="mapping-rows"></tbody>
      </table>`,
      `<button type="button" class="btn btn--secondary" data-close-modal>Cancel • إلغاء</button>
       <button type="button" class="btn btn--primary" id="mapping-apply-btn" disabled>Fill rows • ملء الصفوف</button>`);
    const inputs = [...$("modal-body").querySelectorAll("[data-column]")];
    const apply = $("mapping-apply-btn");
    let latest = 0;
    let shown = null; // only the mapping that is on screen can be applied
    const preview = async () => {
      const request = ++latest;
      const columns = Object.fromEntries(inputs.map((input) => [input.dataset.column, input.value]));
      shown = null;
      apply.disabled = true;
      const result = await call("review_preview_mapping", table, columns);
      if (!result || request !== latest || !apply.isConnected) return;
      shown = { columns, result };
      apply.disabled = result.valid === 0;
      const summary = $("mapping-summary");
      summary.className = result.error ? "review-check text-error" : "modal-hint";
      if (result.error) bilingual(summary, result.error, " / ");
      else {
        summary.innerHTML = `${result.valid} of ${result.total} rows can be filled` +
          (result.total > result.rows.length ? ` (first ${result.rows.length} shown)` : "") +
          ` • <bdi>يمكن ملء ${result.valid} من ${result.total}</bdi>`;
      }
      $("mapping-rows").innerHTML = result.rows.map((r) => `
        <tr><td class="mono">${escapeHtml(r.id)}</td><td dir="auto">${escapeHtml(r.name)}</td>
        <td class="mono">${r.price === null ? "-" : r.price}</td><td class="mono">${r.discount === null ? "-" : `${r.discount}%`}</td>
        <td class="mapping-check ${r.error ? "text-error" : "text-success"}"></td></tr>`).join("");
      const checks = $("mapping-rows").querySelectorAll(".mapping-check");
      result.rows.forEach((r, index) => bilingual(checks[index], r.error || "✓", "<br>"));
    };
    let timer = null;
    for (const input of inputs) {
      input.addEventListener("input", () => {
        latest++;
        shown = null;
        apply.disabled = true;
        clearTimeout(timer);
        timer = setTimeout(preview, 300);
      });
    }
    apply.addEventListener("click", async () => {
      if (!shown) return;
      const { columns, result } = shown;
      const answer = await ask({
        title: "Fill rows from columns • ملء الصفوف من الأعمدة",
        text: `سيتم ملء ${result.valid} صف يحتاج مراجعة. لن تتغير الأصناف المعتمدة.\nThis fills ${result.valid} rows that need review. Accepted items do not change.`,
        yes: "Fill • ملء", no: "Cancel • إلغاء"
      });
      if (!answer) return;
      const changed = await change("review_apply_mapping", table, columns);
      if (changed) load(changed.state);
    });
    preview();
  }

  // ---- Events ------------------------------------------------------------------------------------
  const onClick = (id, handler) => $(id).addEventListener("click", handler);
  onClick("review-done-btn", done);
  onClick("review-reset-btn", reset);
  onClick("review-replace-btn", replace);
  onClick("review-mapping-btn", openMapping);
  onClick("review-prev-btn", () => turnPage(-1));
  onClick("review-next-btn", () => turnPage(1));
  onClick("review-zoom-in-btn", () => setZoom(1));
  onClick("review-zoom-out-btn", () => setZoom(-1));
  onClick("review-exclude-btn", exclude);
  onClick("review-revert-btn", revert);
  onClick("review-skip-btn", skip);
  onClick("review-read-btn", readBox);
  onClick("review-use-btn", useSuggestion);
  $("review-form").addEventListener("submit", (e) => { e.preventDefault(); save(); });
  $("review-form").addEventListener("input", () => { dirty = true; clearSuggestion(); check(); });
  $("review-filter").addEventListener("change", () => { renderList(); markCurrent(); });
  $("review-list").addEventListener("click", async (e) => {
    const button = e.target.closest("[data-id]");
    if (button && !busy && (!row || button.dataset.id !== row.id) && (await mayDiscard())) select(button.dataset.id);
  });
  $("review-page").addEventListener("pointerdown", startDrawing);
  setZoom(0);

  return { open, done };
};
