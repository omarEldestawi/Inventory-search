/* Egyptian Pharma Procurement Optimizer: page logic for the modern window.
   Displays the state sent by web_app.py and forwards user actions to it. */
(function () {
  "use strict";

  const THEME_KEY = "eppo_theme_mode";

  const ICONS = {
    check: '<svg class="svg-icon svg-icon--sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/></svg>',
    warn: '<svg class="svg-icon svg-icon--sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>',
    error: '<svg class="svg-icon svg-icon--sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="15" y1="9" x2="9" y2="15"/><line x1="9" y1="9" x2="15" y2="15"/></svg>',
    cart: '<svg class="svg-icon svg-icon--sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="9" cy="21" r="1"/><circle cx="20" cy="21" r="1"/><path d="M1 1h4l2.68 13.39a2 2 0 0 0 2 1.61h9.72a2 2 0 0 0 2-1.61L23 6H6"/></svg>',
    percent: '<svg class="svg-icon svg-icon--sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="19" y1="5" x2="5" y2="19"/><circle cx="6.5" cy="6.5" r="2.5"/><circle cx="17.5" cy="17.5" r="2.5"/></svg>',
    eye: '<svg class="svg-icon svg-icon--sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>',
    refresh: '<svg class="svg-icon svg-icon--sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>',
    wrench: '<svg class="svg-icon svg-icon--sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z"/></svg>',
    close: '<svg class="svg-icon svg-icon--sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>',
    upload: '<svg class="svg-icon svg-icon--lg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/></svg>'
  };

  const CATEGORY_LABELS = {
    order: "أمر شراء (Order)",
    catalog: "كتالوج مخزن (Catalog)",
    avg_discounts: "متوسط الخصومات (Avg Disc)"
  };
  const STATUS_LABELS = {
    complete: "مكتمل (Complete)",
    partial: "استيراد جزئي (Partial)",
    unverified: "غير متحقق (Unverified)",
    failed: "فشل (Failed)"
  };
  const MAX_ITEM_ROWS = 300;
  const CLOSE_BUTTON = '<button type="button" class="btn btn--secondary" data-close-modal>Close • إغلاق</button>';

  // The Python side (web_app.py) owns this state; the page only displays it.
  let state = null;
  let filterQuery = "";
  let themeMode = "system";
  let openView = null; // "gate", "search", "items", "update", "notice", "confirm", "ask" or "mapping"
  let refreshSearch = null;
  let toastTimer = null;
  let answerQuestion = null; // resolves the open question, if any

  const $ = (id) => document.getElementById(id);
  const systemDark = window.matchMedia("(prefers-color-scheme: dark)");

  function call(method, ...args) {
    const api = window.pywebview && window.pywebview.api;
    if (!api) {
      showToast("Not connected to the application • غير متصل بالبرنامج");
      return Promise.resolve(null);
    }
    return api[method](...args).catch((error) => {
      openNotice({ title: "خطأ / Error", message: String((error && error.message) || error), details: "" });
      return null;
    });
  }

  // ---- Helpers -------------------------------------------------------------
  function escapeHtml(value) {
    return String(value)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  /** A file name whose extension stays on the right, also after an Arabic name. */
  function fileName(name) {
    const at = name.lastIndexOf(".");
    const [stem, extension] = at > 0 ? [name.slice(0, at), name.slice(at)] : [name, ""];
    return `<span class="file-stem" dir="auto">${escapeHtml(stem)}</span><span>${escapeHtml(extension)}</span>`;
  }

  /** The same for places that take plain text. */
  function plainFileName(name) {
    const at = name.lastIndexOf(".");
    return at > 0 ? `\u2068${name.slice(0, at)}\u2069\u200e${name.slice(at)}` : `\u2068${name}\u2069`;
  }

  function formatBytes(bytes) {
    if (!bytes) return "";
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
  }

  const money = (value) =>
    `${value.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ج.م`;
  const priceText = (value) => (value > 0 ? money(value) : "غير محدد");
  const percentText = (value) => (value === null ? "غير معروف" : `${value.toFixed(1)}%`);

  function showToast(message) {
    $("toast").textContent = message;
    $("toast").hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { $("toast").hidden = true; }, 4500);
  }

  // ---- Theme ---------------------------------------------------------------
  function applyTheme(mode) {
    themeMode = ["system", "dark", "light"].includes(mode) ? mode : "system";
    localStorage.setItem(THEME_KEY, themeMode);
    $("theme-select").value = themeMode;
    const effective = themeMode === "system" ? (systemDark.matches ? "dark" : "light") : themeMode;
    document.documentElement.setAttribute("data-theme", effective);
  }
  systemDark.addEventListener("change", () => { if (themeMode === "system") applyTheme("system"); });

  // ---- Rendering -----------------------------------------------------------
  function render(next) {
    if (state && next.revision <= state.revision) return; // an older update that arrived late
    const previous = state;
    state = next;
    renderControls();
    renderFiles();
    renderKpis();
    if (state.gate) {
      if (openView !== "gate" || !previous || JSON.stringify(previous.gate) !== JSON.stringify(state.gate)) openGate();
    } else if (openView === "gate") {
      closeModal();
    }
    if (openView === "update") openUpdateWizard();
    if (openView === "search" && previous && previous.generation !== state.generation) refreshSearch();
  }

  function renderControls() {
    const locked = state.running || state.reviewing;
    const count = (category) => state.files.filter((f) => f.category === category).length;
    const averages = count("avg_discounts");
    $("total-count-badge").textContent = state.files.length;
    $("count-breakdown").textContent =
      `ملفات (${count("order")} طلبية | ${count("catalog")} كتالوج${averages ? ` | ${averages} متوسط خصم` : ""})`;

    for (const id of ["add-files-btn", "add-folder-btn", "browse-output-btn", "output-dir-input"]) $(id).disabled = locked;
    $("clear-all-btn").disabled = locked || state.files.length === 0;
    $("run-optimization-btn").disabled = !state.canRun;
    $("restart-update-btn").hidden = state.update.status !== "READY";
    $("restart-update-btn").disabled = locked;
    if (document.activeElement !== $("output-dir-input")) $("output-dir-input").value = state.outputDir;
    $("output-dir-input").title = state.outputDir;
    $("version-tag").textContent = `v${state.version}`;

    const partial = state.files.filter((f) => f.state === "partial" || f.state === "error").length;
    let kind = "ready";
    let text = state.reason;
    if (state.running) [kind, text] = ["busy", "Optimizing… • جاري التحسين والتوزيع"];
    else if (state.waiting) [kind, text] = ["busy", "Reading catalogs… • جاري قراءة الكتالوجات"];
    else if (state.reviewing) [kind, text] = ["busy", "Reviewing • المراجعة مفتوحة"];
    else if (!state.canRun) kind = "warn";
    else if (partial) [kind, text] = ["warn", `Ready (${partial} need review) • جاهز مع ملاحظات`];
    $("sidebar-status-dot").className = "status-dot" + (kind === "ready" ? "" : ` status-dot--${kind}`);
    $("sidebar-status-text").textContent = text;

    $("progress-fill").style.width = `${state.progress}%`;
    $("progress-bar-track").setAttribute("aria-valuenow", state.progress);
    $("progress-percent").textContent = `${state.progress}%`;
    $("progress-label").textContent = state.status || "Ready • جاهز للتشغيل";
  }

  function fileStatus(f) {
    if (f.category === "order") return ["order", `${ICONS.cart} Order • أمر شراء`];
    if (f.category === "avg_discounts") return ["avg", `${ICONS.percent} Avg Discounts • متوسط الخصومات`];
    if (f.state === "inspecting") return ["busy", '<span class="spinner" aria-hidden="true"></span>Reading… • قيد القراءة'];
    if (f.state === "error") return ["error", `${ICONS.error} Could not verify • تعذر التحقق`];
    if (f.state === "partial") {
      const accepted = f.acknowledged ? " (معتمد)" : "";
      return ["warn", `${ICONS.warn} Partially recovered: ${f.itemCount} items • مسترد جزئياً${f.issues ? ` (${f.issues} للمراجعة)` : ""}${accepted}`];
    }
    return ["ready", `${ICONS.check} Ready (${f.itemCount} items) • جاهز (${f.itemCount} صنف)`];
  }

  function renderFileCard(f) {
    const isAvg = f.category === "avg_discounts";
    const badge = isAvg ? "avg" : f.ext === "pdf" ? "pdf" : f.ext === "csv" ? "csv" : "xlsx";
    const modifier = { inspecting: " file-card--inspecting", error: " file-card--error", partial: " file-card--warning" }[f.state] || "";
    const [kind, status] = fileStatus(f);
    const locked = state.running || state.reviewing ? " disabled" : "";
    const button = (action, style, icon, label, title) =>
      `<button type="button" class="btn ${style} btn--sm" data-action="${action}" title="${escapeHtml(title)}"${action === "view-items" ? "" : locked}>${icon}<span>${label}</span></button>`;

    const actions = [];
    if (f.category === "catalog" && f.state !== "inspecting") {
      if (f.state !== "ready") {
        actions.push(button("review", "btn--warning", ICONS.wrench, "Review &amp; Fix • مراجعة", "مراجعة الصفوف وتصحيحها"));
      }
      if (f.itemCount) {
        actions.push(button("view-items", "btn--tint", ICONS.eye, "Items &amp; Discounts", "عرض الأصناف والخصومات"));
      }
      actions.push(button("refresh", "btn--secondary", ICONS.refresh, "Refresh", "إعادة قراءة الملف"));
    }
    const options = Object.entries(CATEGORY_LABELS)
      .map(([value, label]) => `<option value="${value}"${f.category === value ? " selected" : ""}>${label}</option>`).join("");
    return `
      <article class="file-card${modifier}" role="listitem" data-id="${escapeHtml(f.id)}">
        <div class="file-main">
          <span class="badge badge--${badge}">${isAvg ? "AVG" : escapeHtml(f.ext.toUpperCase())}</span>
          <div class="file-info">
            <div class="file-name-row">
              <h3 class="file-name" dir="ltr" title="${escapeHtml(f.path)}">${fileName(f.name)}</h3>
              <span class="file-size mono">${formatBytes(f.sizeBytes)}</span>
            </div>
            <span class="file-status file-status--${kind}" title="${escapeHtml(f.note)}">${status}</span>
          </div>
        </div>
        <div class="file-actions">
          ${actions.join("")}
          <select class="select-pill" data-action="role" aria-label="Document role for ${escapeHtml(f.name)}"${locked}>${options}</select>
          <button type="button" class="btn btn--icon" data-action="remove" aria-label="Remove ${escapeHtml(f.name)}" title="Remove file"${locked}>${ICONS.close}</button>
        </div>
      </article>`;
  }

  let renderedList = "";
  function renderFiles() {
    const query = filterQuery.trim().toLowerCase();
    const visible = state.files.filter((f) => f.name.toLowerCase().includes(query));
    $("queue-showing-meta").textContent = `Showing ${visible.length} of ${state.files.length} files`;
    let html;
    if (!state.files.length) {
      html = `
        <div class="empty-state">
          <div class="empty-icon">${ICONS.upload}</div>
          <h3>اسحب أو أضف ملفات الكتالوجات وأوامر الشراء للبدء</h3>
          <p>Drag &amp; drop catalogs (<strong>.pdf</strong>, <strong>.xlsx</strong>), purchase orders (<strong>.xlsx</strong>, <strong>.csv</strong>), or average discount sheets here.</p>
        </div>`;
    } else if (!visible.length) {
      html = '<div class="empty-state"><h3>No matching files • لا توجد ملفات مطابقة</h3></div>';
    } else {
      html = visible.map(renderFileCard).join("");
    }
    // Progress updates arrive often; rebuilding an unchanged list would close an open role menu
    if (html !== renderedList) {
      $("file-list-scroll").innerHTML = html;
      renderedList = html;
    }
  }

  function renderKpis() {
    const k = state.kpis || { total: 0, allocated: 0, outOfStock: 0, avgDiscount: 0, totalSavings: 0, warehouses: [] };
    $("kpi-total").textContent = k.total.toLocaleString("en-US");
    $("kpi-allocated").textContent = k.allocated.toLocaleString("en-US");
    $("kpi-outofstock").textContent = k.outOfStock.toLocaleString("en-US");
    $("kpi-discount").textContent = `${k.avgDiscount.toFixed(1)}%`;
    $("kpi-savings").textContent = money(k.totalSavings);
    $("warehouses-btn").hidden = !k.warehouses.length;
    $("warehouses-btn").textContent = `Suppliers (${k.warehouses.length}) • المخازن الموزع عليها`;
    $("open-report-btn").disabled = !state.hasReport;
    $("open-folder-btn").disabled = !state.hasReport;
  }

  // ---- Dialogs -------------------------------------------------------------
  function settleQuestion(answer) {
    const answered = answerQuestion;
    answerQuestion = null;
    if (answered) answered(answer);
  }

  /** Asks a yes/no question. Resolves to true, false, or null when the dialog is dismissed. */
  function ask({ title, text, yes, no, style = "btn--primary" }) {
    openModal("ask", title,
      `<p class="modal-text modal-text--lines" dir="auto">${escapeHtml(text)}</p>`,
      `<button type="button" class="btn btn--secondary" id="ask-no-btn">${escapeHtml(no)}</button>
       <button type="button" class="btn ${style}" id="ask-yes-btn">${escapeHtml(yes)}</button>`);
    const answer = new Promise((resolve) => { answerQuestion = resolve; });
    const reply = (value) => () => { settleQuestion(value); closeModal(); };
    $("ask-no-btn").addEventListener("click", reply(false));
    $("ask-yes-btn").addEventListener("click", reply(true));
    $("ask-no-btn").focus();
    return answer;
  }

  function openModal(view, title, body, footer) {
    settleQuestion(null);
    openView = view;
    $("modal-title").textContent = title;
    $("modal-body").innerHTML = body;
    $("modal-footer").innerHTML = footer || CLOSE_BUTTON;
    $("modal-backdrop").hidden = false;
  }

  function closeModal() {
    settleQuestion(null);
    openView = null;
    $("modal-backdrop").hidden = true;
  }

  function dismissModal() {
    const wasGate = openView === "gate";
    closeModal();
    if (wasGate) call("cancel_gate");
  }

  function openNotice(notice) {
    const details = notice.details ? `<pre class="error-details" dir="ltr">${escapeHtml(notice.details)}</pre>` : "";
    openModal("notice", notice.title || "تنبيه / Notice", `<p class="modal-text modal-text--lines">${escapeHtml(notice.message)}</p>${details}`);
  }

  function openWarehouses() {
    const rows = [...state.kpis.warehouses].sort((a, b) => b.value - a.value);
    openModal("warehouses", "Suppliers in this order • المخازن الموزع عليها", `
      <table class="data-table">
        <thead><tr><th>المخزن / Supplier</th><th>الأصناف / Items</th><th>القيمة / Value</th></tr></thead>
        <tbody>${rows.map((w) => `
          <tr><td dir="auto">${escapeHtml(w.name)}</td><td class="mono">${w.count}</td><td class="mono">${money(w.value)}</td></tr>`).join("")}
        </tbody>
      </table>`);
  }

  function openGate() {
    const rows = state.gate;
    const blocked = rows.some((r) => r.accepted === 0);
    const body = rows.map((r) => `
      <tr>
        <td dir="ltr" title="${escapeHtml(r.summary)}">${escapeHtml(plainFileName(r.name))}</td>
        <td class="mono${r.accepted ? "" : " text-error"}">${r.accepted}</td>
        <td class="mono">${r.issues}</td>
        <td class="mono">${r.unmapped}</td>
        <td>${escapeHtml(STATUS_LABELS[r.status] || r.status)}</td>
        <td class="gate-actions" data-id="${escapeHtml(r.path)}">
          <button type="button" class="btn btn--warning btn--sm" data-gate="review">Review • مراجعة</button>
          <button type="button" class="btn btn--secondary btn--sm" data-gate="replace">Replace • استبدال</button>
        </td>
      </tr>`).join("");
    openModal("gate", "ملخص الكتالوجات قبل التوزيع / Catalog summary",
      `${blocked ? '<p class="modal-alert" dir="auto">❌ يوجد كتالوج بدون أصناف صالحة. راجعه أو احذفه للمتابعة.<br>Blocked: a catalog has 0 valid items. Review, replace or remove it.</p>' : ""}
       <table class="data-table">
         <thead><tr><th>الكتالوج / Catalog</th><th>صالح / Valid</th><th>مشاكل / Issues</th><th>غير محدد / Unmapped</th><th>الحالة / Status</th><th></th></tr></thead>
         <tbody>${body}</tbody>
       </table>
       <p class="modal-hint" dir="auto">الصفوف غير المؤكدة تبقى مستبعدة من التوزيع. / Unverified rows stay excluded from the order.</p>`,
      `<button type="button" class="btn btn--secondary" data-close-modal>Cancel • إلغاء</button>
       <button type="button" class="btn btn--primary" id="gate-proceed-btn"${blocked ? " disabled" : ""}>Proceed (verified only) • المتابعة بالمعتمد</button>`);
    $("gate-proceed-btn").addEventListener("click", () => {
      closeModal();
      call("proceed", rows.map((r) => r.token));
    });
  }

  function openSearch() {
    openModal("search", "Manual Search • بحث يدوي للأدوية", `
      <input id="search-query" class="modal-search-input" type="search" dir="auto" placeholder="اكتب حرفين على الأقل… / Type at least 2 letters">
      <div class="search-options">
        <select id="search-warehouse" class="select-pill" aria-label="Warehouse"><option value="">الكل / All</option></select>
        <select id="search-sort" class="select-pill" aria-label="Sort">
          <option value="best_match">أفضل تطابق / Best match</option>
          <option value="highest_discount">أعلى خصم / Highest discount</option>
        </select>
        <span id="search-status" class="modal-hint" role="status"></span>
      </div>
      <table class="data-table">
        <thead><tr><th>الصنف / Medicine</th><th>المخزن / Warehouse</th><th>السعر / Price</th><th>الخصم / Discount</th><th>الصافي / Net</th></tr></thead>
        <tbody id="search-rows"></tbody>
      </table>`);
    const query = $("search-query");
    const warehouse = $("search-warehouse");
    let latest = 0;
    let timer = null;

    refreshSearch = async () => {
      const request = ++latest;
      $("search-status").textContent = "⏳ جاري البحث… / Searching…";
      const result = await call("search", query.value, warehouse.value, $("search-sort").value);
      if (!result || request !== latest || !query.isConnected) return;
      const chosen = warehouse.value;
      warehouse.innerHTML = '<option value="">الكل / All</option>' +
        result.warehouses.map((w) => `<option value="${escapeHtml(w)}">${escapeHtml(w)}</option>`).join("");
      warehouse.value = result.warehouses.includes(chosen) ? chosen : "";
      if (warehouse.value !== chosen) return refreshSearch();
      $("search-rows").innerHTML = result.rows.map((r) => `
        <tr><td dir="auto">${escapeHtml(r.name)}</td><td dir="auto">${escapeHtml(r.warehouse)}</td>
        <td class="mono">${priceText(r.price)}</td><td class="mono text-success">${percentText(r.discount)}</td>
        <td class="mono">${r.net === null ? "-" : money(r.net)}</td></tr>`).join("");
      const typed = query.value.trim();
      let text = `${result.total} نتيجة / results${result.total > result.rows.length ? ` (أول ${result.rows.length})` : ""}`;
      if (result.error) text = `❌ ${result.error}`;
      else if (typed.length === 1) text = "اكتب حرفين على الأقل / Type at least 2 letters";
      if (result.benchmark) text += ` • متوسط الخصم المرجعي: ${result.benchmark}`;
      if (result.unread) text += ` • ⚠️ تعذرت قراءة ${result.unread} ملف`;
      $("search-status").textContent = text;
    };
    query.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(refreshSearch, 180); });
    warehouse.addEventListener("change", refreshSearch);
    $("search-sort").addEventListener("change", refreshSearch);
    query.focus();
    refreshSearch();
  }

  async function openItems(file) {
    const title = `Items & Discounts • ${plainFileName(file.name)}`;
    openModal("items", title, '<p class="modal-text">⏳ Loading… • جاري التحميل</p>');
    const result = await call("get_items", file.id);
    if (!result || openView !== "items" || $("modal-title").textContent !== title) return;
    if (result.error) return openNotice({ title, message: result.error });
    openModal("items", title, `
      <p class="modal-hint" dir="auto">${escapeHtml(result.summary)}</p>
      <input id="items-query" class="modal-search-input" type="search" dir="auto" placeholder="ابحث في الأصناف… / Filter items">
      <span id="items-status" class="modal-hint" role="status"></span>
      <table class="data-table">
        <thead><tr><th>#</th><th>الصنف / Medicine</th><th>السعر / Price</th><th>الخصم / Discount</th><th>الحالة / Status</th></tr></thead>
        <tbody id="items-rows"></tbody>
      </table>`);
    const show = () => {
      const query = $("items-query").value.trim().toLowerCase();
      const found = result.rows.filter((r) => `${r.name} ${r.price} ${percentText(r.discount)}`.toLowerCase().includes(query));
      $("items-status").textContent = `معروض ${Math.min(found.length, MAX_ITEM_ROWS)} من ${found.length} / Showing ${Math.min(found.length, MAX_ITEM_ROWS)} of ${found.length}`;
      $("items-rows").innerHTML = found.slice(0, MAX_ITEM_ROWS).map((r, i) => `
        <tr><td class="mono">${i + 1}</td><td dir="auto">${escapeHtml(r.name)}</td><td class="mono">${priceText(r.price)}</td>
        <td class="mono text-success">${percentText(r.discount)}</td><td>${r.inStock ? "متوفر ✓" : "غير متوفر ✕"}</td></tr>`).join("");
    };
    $("items-query").addEventListener("input", show);
    show();
  }

  function openUpdateWizard() {
    const u = state.update;
    const text = {
      READY: `🎉 الإصدار ${u.latest} جاهز للتثبيت / Version ${u.latest} is ready to install`,
      DOWNLOADING: `⏳ جاري تحميل التحديث (${u.progress}%) / Downloading update`,
      CHECKING: "🔍 جاري البحث عن تحديثات / Checking for updates",
      TEST_BUILD: "نسخة تجريبية: التحديث التلقائي متوقف / Test build: automatic updates are off",
      NO_UPDATE: "✓ لديك أحدث إصدار / You have the latest version",
      ERROR: `⚠️ تعذر التحديث التلقائي / Automatic update failed: ${u.error}`
    }[u.status] || "سيتم البحث عن تحديثات تلقائياً / Updates are checked automatically";
    openModal("update", "Update Wizard • معالج التحديثات", `
      <p class="modal-text">الإصدار الحالي / Current version: <strong class="mono">v${escapeHtml(state.version)}</strong></p>
      <p class="modal-text" dir="auto">${escapeHtml(text)}</p>`,
      `<button type="button" class="btn btn--secondary" id="releases-btn">Manual download • تحميل يدوي</button>
       ${u.status === "READY" ? '<button type="button" class="btn btn--success" id="install-btn">Restart &amp; Update • تحديث</button>' : ""}
       ${CLOSE_BUTTON}`);
    $("releases-btn").addEventListener("click", () => call("open_releases"));
    if ($("install-btn")) $("install-btn").addEventListener("click", confirmUpdate);
  }

  function confirmUpdate() {
    openModal("confirm", "تأكيد التحديث / Confirm Update",
      '<p class="modal-text" dir="auto">سيُغلق البرنامج ويُثبَّت التحديث الآن. لن تُفقد بياناتك المحفوظة.<br>The app will close and install the update. Saved data is kept.</p>',
      `<button type="button" class="btn btn--secondary" data-close-modal>Cancel • إلغاء</button>
       <button type="button" class="btn btn--success" id="confirm-update-btn">Update now • تحديث الآن</button>`);
    $("confirm-update-btn").addEventListener("click", () => { closeModal(); call("restart_and_update"); });
  }

  // ---- Messages from Python ------------------------------------------------
  window.PharmaUI = {
    isReviewing: () => Boolean(state && state.reviewing),
    receive(event, payload) {
      if (event === "state") render(payload);
      // A toast would hide the technical details, and must not replace an open dialog
      else if ((payload.details || payload.title) && !openView) openNotice(payload);
      else showToast(payload.title ? `${payload.title}: ${payload.message}` : payload.message);
    }
  };

  const review = window.createReview({ $, call, ask, escapeHtml, fileName, showToast, openModal, closeModal });

  // ---- Events --------------------------------------------------------------
  const onClick = (id, handler) => $(id).addEventListener("click", handler);
  onClick("add-files-btn", () => call("pick_files"));
  onClick("add-folder-btn", () => call("pick_folder"));
  onClick("browse-output-btn", () => call("choose_output_dir"));
  onClick("clear-all-btn", () => call("clear_files"));
  onClick("run-optimization-btn", () => call("run_optimization"));
  onClick("open-report-btn", () => call("open_report"));
  onClick("open-folder-btn", () => call("open_folder"));
  onClick("warehouses-btn", openWarehouses);
  onClick("sidebar-search-btn", openSearch);
  onClick("toolbar-search-btn", openSearch);
  onClick("sidebar-update-btn", () => state && openUpdateWizard());
  onClick("restart-update-btn", confirmUpdate);
  onClick("modal-close-btn", dismissModal);
  $("theme-select").addEventListener("change", (e) => applyTheme(e.target.value));
  $("output-dir-input").addEventListener("change", (e) => call("set_output_dir", e.target.value));
  $("queue-filter-input").addEventListener("input", (e) => {
    filterQuery = e.target.value;
    if (state) renderFiles();
  });

  $("file-list-scroll").addEventListener("click", (e) => {
    const button = e.target.closest("button[data-action]");
    const file = button && state.files.find((f) => f.id === button.closest("[data-id]").dataset.id);
    if (!file) return;
    if (button.dataset.action === "remove") call("remove_file", file.id);
    if (button.dataset.action === "refresh") call("refresh_catalog", file.id);
    if (button.dataset.action === "review") review.open(file.id);
    if (button.dataset.action === "view-items") openItems(file);
  });
  $("file-list-scroll").addEventListener("change", (e) => {
    const select = e.target.closest('select[data-action="role"]');
    if (select) call("set_category", select.closest("[data-id]").dataset.id, select.value);
  });

  $("modal-backdrop").addEventListener("click", (e) => {
    if (e.target === $("modal-backdrop") || e.target.closest("[data-close-modal]")) return dismissModal();
    const button = e.target.closest("[data-gate]");
    if (!button) return;
    const path = button.closest("[data-id]").dataset.id;
    if (button.dataset.gate === "review") review.open(path);
    else call("replace_catalog", path);
  });
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || e.repeat) return;
    if (openView) dismissModal();
    else if (!e.target.closest("select")) review.done();
  });

  // Python receives the dropped files with their full paths; the page only shows the target
  let dragDepth = 0;
  const showDrop = (visible) => {
    $("queue-panel").classList.toggle("is-dragover", visible);
    $("drop-overlay").hidden = !visible;
  };
  document.addEventListener("dragenter", (e) => { e.preventDefault(); dragDepth++; showDrop(true); });
  document.addEventListener("dragover", (e) => e.preventDefault());
  document.addEventListener("dragleave", () => { dragDepth = Math.max(0, dragDepth - 1); if (!dragDepth) showDrop(false); });
  document.addEventListener("drop", (e) => { e.preventDefault(); dragDepth = 0; showDrop(false); });

  // ---- Start ---------------------------------------------------------------
  applyTheme(localStorage.getItem(THEME_KEY) || "system");
  const start = async () => {
    const first = await call("get_state");
    if (first) render(first);
    if (first && first.reviewing) call("close_review"); // the page was reloaded during a review
  };
  if (window.pywebview && window.pywebview.api) start();
  else window.addEventListener("pywebviewready", start);
})();
