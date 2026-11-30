"use strict";

const qtyFmt = new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 });
const fmtQty = (value) => qtyFmt.format(value);
const fmtPrice = (cents) => `${qtyFmt.format(cents)} 分`;
const fmtSigned = (value) => (value > 0 ? `+${fmtQty(value)}` : fmtQty(value));

const state = {
  scenarios: [],
  current: null,
  lastPayload: null,
  receipt: null,
  replay: false,
  funding: null,
  fundingReplay: false,
  lastFundingPayload: null,
};

const $ = (selector) => document.querySelector(selector);

async function api(path, options = {}) {
  const response = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const contentType = response.headers.get("Content-Type") || "";
  const data = contentType.includes("application/json")
    ? await response.json()
    : null;
  if (!response.ok) {
    const error = new Error(
      (data && (data.message || data.error)) || `请求失败（${response.status}）`
    );
    error.status = response.status;
    error.data = data;
    error.replayed = response.headers.get("X-Idempotent-Replay") === "true";
    throw error;
  }
  return { data, replayed: response.headers.get("X-Idempotent-Replay") === "true" };
}

/* ---------- 演练列表 ---------- */

async function refreshScenarios() {
  const { data } = await api("/api/scenarios");
  state.scenarios = data.scenarios;
  renderScenarioList();
}

function renderScenarioList() {
  const list = $("#scenario-list");
  list.textContent = "";
  if (!state.scenarios.length) {
    const li = document.createElement("li");
    li.className = "empty";
    li.textContent = "暂无演练";
    list.append(li);
    return;
  }
  for (const scenario of state.scenarios) {
    const li = document.createElement("li");
    if (state.current && state.current.scenario.id === scenario.id) {
      li.classList.add("active");
    }
    li.addEventListener("click", () => loadScenario(scenario.id));

    const main = document.createElement("div");
    const name = document.createElement("div");
    name.className = "name";
    name.textContent = scenario.symbol;
    const meta = document.createElement("div");
    meta.className = "meta";
    meta.textContent = `#${scenario.id} · ${scenario.account_count} 户 · ${scenario.receipt_count} 张回执` +
      (scenario.funding_count ? ` · ${scenario.funding_count} 期资金费` : "");
    main.append(name, meta);

    const time = document.createElement("div");
    time.className = "meta";
    time.textContent = scenario.created_at.replace("T", " ").replace("+00:00", "Z");

    li.append(main, time);
    list.append(li);
  }
}

async function loadScenario(id) {
  try {
    const { data } = await api(`/api/scenarios/${id}`);
    state.current = data;
    state.receipt = data.receipts.length
      ? data.receipts[data.receipts.length - 1]
      : null;
    state.replay = false;
    state.lastPayload = null;
    state.funding = data.funding_periods.length
      ? data.funding_periods[data.funding_periods.length - 1]
      : null;
    state.fundingReplay = false;
    state.lastFundingPayload = null;
    renderScenarioList();
    renderScenario();
    $("#replay-last").disabled = true;
    $("#replay-funding").disabled = true;
  } catch (error) {
    alert(error.message);
  }
}

/* ---------- 新建演练表单 ---------- */

function addAccountRow(values = {}) {
  const row = document.createElement("div");
  row.className = "row accounts-grid";
  row.dataset.role = "account";

  const no = document.createElement("input");
  no.dataset.field = "account_no";
  no.placeholder = "1001";
  no.inputMode = "numeric";

  const side = document.createElement("select");
  side.dataset.field = "side";
  for (const [value, label] of [["short", "空"], ["long", "多"]]) {
    const option = document.createElement("option");
    option.value = value;
    option.textContent = label;
    side.append(option);
  }

  const qty = document.createElement("input");
  qty.dataset.field = "qty";
  qty.placeholder = "手数";
  qty.inputMode = "numeric";

  const price = document.createElement("input");
  price.dataset.field = "open_price";
  price.placeholder = "开仓价(分)";
  price.inputMode = "numeric";

  if (values.account_no !== undefined) no.value = values.account_no;
  if (values.side) side.value = values.side;
  if (values.qty !== undefined) qty.value = values.qty;
  if (values.open_price !== undefined) price.value = values.open_price;

  const remove = document.createElement("button");
  remove.type = "button";
  remove.className = "remove";
  remove.title = "删除账户";
  remove.textContent = "×";
  remove.addEventListener("click", () => {
    row.remove();
    syncOrderAccountOptions();
  });

  no.addEventListener("input", syncOrderAccountOptions);
  row.append(no, side, qty, price, remove);
  $("#account-rows").append(row);
  syncOrderAccountOptions();
  return row;
}

function addOrderRow(values = {}) {
  const row = document.createElement("div");
  row.className = "row orders-grid";
  row.dataset.role = "order";

  const account = document.createElement("select");
  account.dataset.field = "account_no";

  const qty = document.createElement("input");
  qty.dataset.field = "qty";
  qty.placeholder = "手数";
  qty.inputMode = "numeric";
  if (values.qty !== undefined) qty.value = values.qty;

  const remove = document.createElement("button");
  remove.type = "button";
  remove.className = "remove";
  remove.title = "删除挂单";
  remove.textContent = "×";
  remove.addEventListener("click", () => row.remove());

  row.append(account, qty, remove);
  $("#order-rows").append(row);
  syncOrderAccountOptions();

  if (values.account_no !== undefined) {
    const wanted = String(values.account_no);
    account.value = wanted;
    if (account.value !== wanted) {
      for (const option of account.options) {
        if (option.textContent.startsWith(`#${wanted} `)) {
          account.value = option.value;
          break;
        }
      }
    }
  }
  return row;
}

function accountRowValues() {
  return [...document.querySelectorAll('[data-role="account"]')].map((row) => {
    const value = (field) => row.querySelector(`[data-field="${field}"]`).value.trim();
    return {
      account_no: value("account_no"),
      side: value("side"),
      qty: value("qty"),
      open_price: value("open_price"),
    };
  });
}

function syncOrderAccountOptions() {
  const accounts = accountRowValues().filter((item) => item.account_no);
  for (const row of document.querySelectorAll('[data-role="order"]')) {
    const select = row.querySelector('[data-field="account_no"]');
    const previous = select.value;
    select.textContent = "";
    for (const account of accounts) {
      const option = document.createElement("option");
      option.value = account.account_no;
      option.textContent = `#${account.account_no} ${account.side === "long" ? "多" : "空"} ${account.qty || "?"}手`;
      select.append(option);
    }
    if ([...select.options].some((option) => option.value === previous)) {
      select.value = previous;
    }
  }
}

function clearFormRows() {
  $("#account-rows").textContent = "";
  $("#order-rows").textContent = "";
  syncOrderAccountOptions();
}

async function loadSampleIntoForm() {
  const { data } = await api("/api/samples");
  const sample = data.sample;
  $("#symbol").value = sample.symbol;
  clearFormRows();
  sample.accounts.forEach(addAccountRow);
  sample.orders.forEach(addOrderRow);
  $("#create-error").hidden = true;
}

async function submitScenario(event) {
  event.preventDefault();
  const errorBox = $("#create-error");
  errorBox.hidden = true;
  const payload = {
    symbol: $("#symbol").value.trim(),
    accounts: accountRowValues(),
    orders: [...document.querySelectorAll('[data-role="order"]')].map((row) => ({
      account_no: row.querySelector('[data-field="account_no"]').value,
      qty: row.querySelector('[data-field="qty"]').value.trim(),
    })),
  };
  try {
    const { data } = await api("/api/scenarios", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    await refreshScenarios();
    await loadScenario(data.scenario.id);
  } catch (error) {
    errorBox.textContent = error.message;
    errorBox.hidden = false;
  }
}

/* ---------- 演练渲染 ---------- */

function renderScenario() {
  if (!state.current) {
    $("#scenario-view").hidden = true;
    $("#empty-state").hidden = false;
    return;
  }
  $("#empty-state").hidden = true;
  $("#scenario-view").hidden = false;

  const { scenario, accounts, orders, receipts } = state.current;
  const fundingPeriods = state.current.funding_periods || [];
  $("#scenario-title").textContent = scenario.symbol;
  $("#scenario-meta").textContent =
    `演练 #${scenario.id} · 创建于 ${scenario.created_at.replace("T", " ").replace("+00:00", "Z")}`;
  syncCutoffOptions(receipts);

  const pill = $("#status-pill");
  const last = receipts.length ? receipts[receipts.length - 1] : null;
  if (!last) {
    pill.className = "pill";
    pill.textContent = "未办理";
  } else if (last.status === "filled") {
    pill.className = "pill filled";
    pill.textContent = `最近办理：足额（#${last.receipt_no}）`;
  } else {
    pill.className = "pill shortage";
    pill.textContent = `最近办理：缺口（#${last.receipt_no}）`;
  }

  const accountsBody = $("#accounts-body");
  accountsBody.textContent = "";
  $("#account-count").textContent = `${accounts.length} 户`;
  for (const account of accounts) {
    const tr = document.createElement("tr");
    tr.append(
      cell(account.account_no),
      sideCell(account.side),
      numCell(fmtQty(account.qty)),
      numCell(fmtPrice(account.open_price))
    );
    accountsBody.append(tr);
  }

  const ordersBody = $("#orders-body");
  ordersBody.textContent = "";
  $("#order-count").textContent = `${orders.length} 张`;
  if (!orders.length) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 4;
    td.className = "muted";
    td.textContent = "无挂单";
    tr.append(td);
    ordersBody.append(tr);
  }
  for (const order of orders) {
    const tr = document.createElement("tr");
    tr.append(
      cell(`#${order.seq}`),
      cell(`#${order.account_no}`),
      sideCell(order.side),
      numCell(fmtQty(order.qty))
    );
    ordersBody.append(tr);
  }

  renderHistory(receipts);
  renderFundingHistory(fundingPeriods);
  if (state.receipt) {
    renderReceipt(state.receipt, state.replay);
  } else {
    $("#receipt-panel").hidden = true;
  }
  if (state.funding) {
    renderFunding(state.funding, state.fundingReplay);
  } else {
    $("#funding-panel").hidden = true;
  }
}

/* ---------- 资金费补记 ---------- */

function syncCutoffOptions(receipts) {
  const select = $("#funding-form select[name='cutoff']");
  const previous = select.value;
  select.textContent = "";
  const opening = document.createElement("option");
  opening.value = "opening";
  opening.textContent = "开场仓位";
  select.append(opening);
  for (const receipt of receipts) {
    const option = document.createElement("option");
    option.value = `receipt:${receipt.receipt_no}`;
    option.textContent =
      `回执 #${receipt.receipt_no}（${receipt.status === "filled" ? "足额" : "缺口"}）之后`;
    select.append(option);
  }
  if ([...select.options].some((option) => option.value === previous)) {
    select.value = previous;
  }
}

function fundingPayloadFromForm(form) {
  const formData = new FormData(form);
  const cutoff = String(formData.get("cutoff") || "opening");
  const payload = {
    period_no: String(formData.get("period_no") || "").trim(),
    settle_price: String(formData.get("settle_price") || "").trim(),
    rate_bps: String(formData.get("rate_bps") || "").trim(),
    cutoff_type: cutoff === "opening" ? "opening" : "receipt",
  };
  if (payload.cutoff_type === "receipt") {
    payload.cutoff_receipt_no = Number(cutoff.split(":")[1]);
  }
  return payload;
}

async function submitFunding(event) {
  event.preventDefault();
  const errorBox = $("#funding-error");
  errorBox.hidden = true;
  if (!state.current) return;
  const payload = fundingPayloadFromForm(event.currentTarget);
  try {
    const { data, replayed } = await api(
      `/api/scenarios/${state.current.scenario.id}/funding`,
      { method: "POST", body: JSON.stringify(payload) }
    );
    state.lastFundingPayload = payload;
    $("#replay-funding").disabled = false;
    await afterFunding(data, replayed);
  } catch (error) {
    errorBox.textContent = error.message;
    errorBox.hidden = false;
  }
}

async function replayFunding() {
  if (!state.lastFundingPayload || !state.current) return;
  const errorBox = $("#funding-error");
  errorBox.hidden = true;
  try {
    const { data, replayed } = await api(
      `/api/scenarios/${state.current.scenario.id}/funding`,
      { method: "POST", body: JSON.stringify(state.lastFundingPayload) }
    );
    await afterFunding(data, replayed);
  } catch (error) {
    errorBox.textContent = error.message;
    errorBox.hidden = false;
  }
}

async function afterFunding(period, replayed) {
  state.funding = period;
  state.fundingReplay = replayed;
  const { data } = await api(`/api/scenarios/${state.current.scenario.id}`);
  state.current = data;
  await refreshScenarios();
  renderScenario();
  $("#funding-panel").scrollIntoView({ behavior: "smooth", block: "start" });
}

function renderFundingHistory(periods) {
  const box = $("#funding-history");
  box.textContent = "";
  $("#funding-count").textContent = `${periods.length} 期`;
  if (!periods.length) {
    const empty = document.createElement("p");
    empty.className = "muted";
    empty.textContent = "尚未补记资金费。";
    box.append(empty);
    return;
  }
  for (const period of [...periods].reverse()) {
    const item = document.createElement("div");
    item.className = "history-item";
    item.addEventListener("click", () => {
      state.funding = period;
      state.fundingReplay = false;
      renderFunding(period, false);
      $("#funding-panel").scrollIntoView({ behavior: "smooth", block: "start" });
    });

    const left = document.createElement("div");
    const no = document.createElement("div");
    no.className = "no";
    no.textContent = `期 ${period.period_no} · #${period.period_id}`;
    const meta = document.createElement("div");
    meta.className = "meta";
    meta.textContent =
      `${period.account_count} 户 · 计费价 ${fmtPrice(period.settle_price)} · 费率 ${fmtBps(period.rate_bps)} · ` +
      (period.cutoff_type === "opening" ? "开场截点" : `回执 #${period.cutoff_receipt_no} 截点`);
    left.append(no, meta);

    const right = document.createElement("div");
    right.className = "right";
    const net = document.createElement("span");
    net.className = period.net_amount >= 0 ? "delta-up" : "delta-down";
    net.textContent = `逐户净额 ${fmtSigned(period.net_amount)} 分`;
    right.append(net);
    item.append(left, right);
    box.append(item);
  }
}

function fmtBps(value) {
  return `${value > 0 ? "+" : ""}${qtyFmt.format(value)} bp`;
}

function renderFunding(period, replayed) {
  const panel = $("#funding-panel");
  panel.hidden = false;
  $("#funding-title").textContent = `资金费期 ${period.period_no} · #${period.period_id}`;

  const badges = $("#funding-badges");
  badges.textContent = "";
  badges.append(
    badge(
      period.cutoff_type === "opening"
        ? "开场仓位截点"
        : `回执 #${period.cutoff_receipt_no} 之后截点`,
      ""
    )
  );
  if (replayed) badges.append(badge("原样重送 · 首份分录", "replay"));

  const summary = $("#funding-summary");
  summary.textContent = "";
  summary.append(
    summaryCell("计费价", fmtPrice(period.settle_price)),
    summaryCell("费率", fmtBps(period.rate_bps)),
    summaryCell("计费户数", `${fmtQty(period.account_count)} 户`),
    summaryCell("逐户费额合计", `${fmtQty(period.total_fee)} 分`),
    summaryCell("逐户净额", `${fmtSigned(period.net_amount)} 分`, period.net_amount >= 0 ? "pos" : "neg"),
    summaryCell("清算账户差额", `${fmtSigned(period.clearing_amount)} 分`, period.clearing_amount >= 0 ? "pos" : "neg")
  );

  const body = $("#funding-body");
  body.textContent = "";
  const section = document.createElement("div");
  section.className = "receipt-section";
  const h3 = document.createElement("h3");
  h3.textContent = "逐户分录与清算差额";
  const count = document.createElement("span");
  count.className = "muted";
  count.textContent = `${period.entries.length} 行 · 收付相抵`;
  h3.append(count);
  section.append(h3, buildFundingTable(period.entries));
  body.append(section);
}

function buildFundingTable(rows) {
  const wrap = document.createElement("div");
  wrap.className = "table-wrap";
  const table = document.createElement("table");
  table.className = "data-table";
  const thead = document.createElement("thead");
  const headRow = document.createElement("tr");
  for (const [label, numeric] of [
    ["行号", false],
    ["账户/科目", false],
    ["方向", false],
    ["手数", true],
    ["费额", true],
    ["收付（+收 −付）", true],
  ]) {
    const th = document.createElement("th");
    if (numeric) th.className = "num";
    th.textContent = label;
    headRow.append(th);
  }
  thead.append(headRow);
  table.append(thead);

  const tbody = document.createElement("tbody");
  for (const row of rows) {
    const tr = document.createElement("tr");
    const isClearing = row.kind === "clearing";
    tr.append(
      cell(`#${row.line_no}`),
      cell(isClearing ? "演练清算账户" : `#${row.account_no}`),
      isClearing ? cell("—") : sideCell(row.side),
      isClearing ? numCell("—") : numCell(fmtQty(row.qty)),
      numCell(fmtQty(row.fee))
    );
    const amount = numCell(fmtSigned(row.amount));
    amount.classList.add(row.amount >= 0 ? "delta-up" : "delta-down");
    tr.append(amount);
    tbody.append(tr);
  }
  table.append(tbody);
  wrap.append(table);
  return wrap;
}

function cell(text) {
  const td = document.createElement("td");
  td.textContent = text;
  return td;
}

function numCell(text) {
  const td = document.createElement("td");
  td.className = "num";
  td.textContent = text;
  return td;
}

function sideCell(side) {
  const td = document.createElement("td");
  const tag = document.createElement("span");
  tag.className = `tag ${side}`;
  tag.textContent = side === "long" ? "多" : "空";
  td.append(tag);
  return td;
}

function renderHistory(receipts) {
  const box = $("#receipt-history");
  box.textContent = "";
  $("#receipt-count").textContent = `${receipts.length} 张`;
  if (!receipts.length) {
    const empty = document.createElement("p");
    empty.className = "muted";
    empty.textContent = "尚未办理穿仓单。";
    box.append(empty);
    return;
  }
  for (const receipt of [...receipts].reverse()) {
    const item = document.createElement("div");
    item.className = "history-item";
    item.addEventListener("click", () => {
      state.receipt = receipt;
      state.replay = false;
      renderReceipt(receipt, false);
      $("#receipt-panel").scrollIntoView({ behavior: "smooth", block: "start" });
    });

    const left = document.createElement("div");
    const no = document.createElement("div");
    no.className = "no";
    no.textContent = `#${receipt.receipt_no} · ${receipt.order_no}`;
    const meta = document.createElement("div");
    meta.className = "meta";
    meta.textContent =
      `${receipt.status === "filled" ? "足额" : "缺口"} · 待减 ${fmtQty(receipt.lots)} 手 · ` +
      `标记 ${fmtPrice(receipt.mark_price)} · ${receipt.created_at.replace("T", " ").replace("+00:00", "Z")}`;
    left.append(no, meta);

    const right = document.createElement("div");
    right.className = "right";
    const pnl = document.createElement("span");
    pnl.className = receipt.total_pnl >= 0 ? "delta-up" : "delta-down";
    pnl.textContent = receipt.status === "filled" ? `${fmtSigned(receipt.total_pnl)} 分` : `缺口 ${fmtQty(receipt.gap)} 手`;
    right.append(pnl);
    item.append(left, right);
    box.append(item);
  }
}

function summaryCell(label, value, className = "") {
  const cellEl = document.createElement("div");
  cellEl.className = "cell";
  const labelEl = document.createElement("div");
  labelEl.className = "label";
  labelEl.textContent = label;
  const valueEl = document.createElement("div");
  valueEl.className = `value ${className}`.trim();
  valueEl.textContent = value;
  cellEl.append(labelEl, valueEl);
  return cellEl;
}

function renderReceipt(receipt, replayed) {
  const panel = $("#receipt-panel");
  panel.hidden = false;
  $("#receipt-title").textContent = `回执 #${receipt.receipt_no} · ${receipt.order_no}`;

  const badges = $("#receipt-badges");
  badges.textContent = "";
  if (receipt.status === "filled") {
    badges.append(badge("足额入账", "ok"));
  } else {
    badges.append(badge("对手不足 · 仅报缺口", "warn"));
  }
  badges.append(badge(receipt.direction === "long" ? "多头穿仓 → 减空头" : "空头穿仓 → 减多头", ""));
  if (replayed) badges.append(badge("幂等重放 · 首份回执", "replay"));

  const summary = $("#receipt-summary");
  summary.textContent = "";
  summary.append(
    summaryCell("待减手数", `${fmtQty(receipt.lots)} 手`),
    summaryCell("实际减仓", `${fmtQty(receipt.filled)} 手`),
    summaryCell("可减对手", `${fmtQty(receipt.available)} 手`),
    summaryCell("标记价", fmtPrice(receipt.mark_price)),
    summaryCell("破产价", fmtPrice(receipt.bankruptcy_price)),
    receipt.status === "filled"
      ? summaryCell("结算盈亏合计", `${fmtSigned(receipt.total_pnl)} 分`, receipt.total_pnl >= 0 ? "pos" : "neg")
      : summaryCell("缺口", `${fmtQty(receipt.gap)} 手`, "neg")
  );

  const body = $("#receipt-body");
  body.textContent = "";

  if (receipt.status === "shortage") {
    const p = document.createElement("p");
    p.className = "hint";
    p.textContent =
      `反向仓位中按标记价仍有正浮盈的仅 ${fmtQty(receipt.available)} 手（反向仓位合计 ${fmtQty(receipt.opposite_total)} 手），` +
      `不足 ${fmtQty(receipt.lots)} 手，差 ${fmtQty(receipt.gap)} 手。账面与挂单均未变动，未生成减仓分摊。`;
    body.append(p);
    return;
  }

  const reductions = document.createElement("div");
  reductions.className = "receipt-section";
  const h3 = document.createElement("h3");
  h3.textContent = "各户减仓明细";
  const count = document.createElement("span");
  count.className = "muted";
  count.textContent = `${receipt.reductions.length} 户`;
  h3.append(count);
  reductions.append(h3, buildReductionTable(receipt.reductions));
  body.append(reductions);

  const changes = document.createElement("div");
  changes.className = "receipt-section";
  const h4 = document.createElement("h3");
  h4.textContent = "只减仓挂单变动";
  const changeCount = document.createElement("span");
  changeCount.className = "muted";
  changeCount.textContent = `${receipt.order_changes.length} 张`;
  h4.append(changeCount);
  changes.append(h4, buildChangeTable(receipt.order_changes));
  body.append(changes);
}

function badge(text, kind) {
  const span = document.createElement("span");
  span.className = `badge ${kind}`.trim();
  span.textContent = text;
  return span;
}

function buildReductionTable(rows) {
  const wrap = document.createElement("div");
  wrap.className = "table-wrap";
  const table = document.createElement("table");
  table.className = "data-table";
  const thead = document.createElement("thead");
  const headRow = document.createElement("tr");
  for (const [label, numeric] of [
    ["账户", false],
    ["方向", false],
    ["减前", true],
    ["减仓量", true],
    ["减后", true],
    ["开仓价", true],
    ["每手浮盈", true],
    ["破产价", true],
    ["结算盈亏", true],
  ]) {
    const th = document.createElement("th");
    if (numeric) th.className = "num";
    th.textContent = label;
    headRow.append(th);
  }
  thead.append(headRow);
  table.append(thead);

  const tbody = document.createElement("tbody");
  for (const row of rows) {
    const tr = document.createElement("tr");
    tr.append(
      cell(`#${row.account_no}`),
      sideCell(row.side),
      numCell(fmtQty(row.qty_before)),
      numCell(fmtQty(row.reduced)),
      numCell(fmtQty(row.qty_after)),
      numCell(fmtPrice(row.open_price)),
      numCell(fmtPrice(row.mark_profit_per_lot)),
      numCell(fmtPrice(row.settle_price))
    );
    const pnl = numCell(fmtSigned(row.pnl));
    pnl.classList.add(row.pnl >= 0 ? "delta-up" : "delta-down");
    tr.append(pnl);
    tbody.append(tr);
  }
  table.append(tbody);
  wrap.append(table);
  if (!rows.length) {
    const p = document.createElement("p");
    p.className = "hint";
    p.textContent = "无减仓明细。";
    wrap.append(p);
  }
  return wrap;
}

function buildChangeTable(rows) {
  const wrap = document.createElement("div");
  wrap.className = "table-wrap";
  if (!rows.length) {
    const p = document.createElement("p");
    p.className = "hint";
    p.textContent = "减后仓位仍可覆盖挂单，无需缩单或撤单。";
    wrap.append(p);
    return wrap;
  }
  const table = document.createElement("table");
  table.className = "data-table";
  const thead = document.createElement("thead");
  const headRow = document.createElement("tr");
  for (const [label, numeric] of [
    ["入簿序", false],
    ["账户", false],
    ["方向", false],
    ["变动前", true],
    ["变动后", true],
    ["处理", false],
  ]) {
    const th = document.createElement("th");
    if (numeric) th.className = "num";
    th.textContent = label;
    headRow.append(th);
  }
  thead.append(headRow);
  table.append(thead);

  const tbody = document.createElement("tbody");
  for (const row of rows) {
    const tr = document.createElement("tr");
    tr.append(
      cell(`#${row.seq}`),
      cell(`#${row.account_no}`),
      sideCell(row.side),
      numCell(fmtQty(row.qty_before)),
      numCell(fmtQty(row.qty_after))
    );
    const action = document.createElement("td");
    const span = document.createElement("span");
    span.className = row.action === "cancelled" ? "badge warn" : "badge";
    span.textContent = row.action === "cancelled" ? "归零撤单" : "缩减";
    action.append(span);
    tr.append(action);
    tbody.append(tr);
  }
  table.append(tbody);
  wrap.append(table);
  return wrap;
}

/* ---------- 办理穿仓单 ---------- */

async function submitLiquidation(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const errorBox = $("#liquidation-error");
  errorBox.hidden = true;
  if (!state.current) return;

  const formData = new FormData(form);
  const payload = {
    order_no: String(formData.get("order_no") || "").trim(),
    direction: String(formData.get("direction")),
    lots: String(formData.get("lots") || "").trim(),
    mark_price: String(formData.get("mark_price") || "").trim(),
    bankruptcy_price: String(formData.get("bankruptcy_price") || "").trim(),
  };

  try {
    const { data, replayed } = await api(
      `/api/scenarios/${state.current.scenario.id}/liquidations`,
      { method: "POST", body: JSON.stringify(payload) }
    );
    state.lastPayload = payload;
    $("#replay-last").disabled = false;
    await afterLiquidation(data, replayed);
  } catch (error) {
    errorBox.textContent = error.message;
    errorBox.hidden = false;
    if (error.status === 409) {
      state.receipt = null;
      renderHistory(state.current.receipts);
      $("#receipt-panel").hidden = true;
    }
  }
}

async function replayLast() {
  if (!state.lastPayload || !state.current) return;
  const errorBox = $("#liquidation-error");
  errorBox.hidden = true;
  try {
    const { data, replayed } = await api(
      `/api/scenarios/${state.current.scenario.id}/liquidations`,
      { method: "POST", body: JSON.stringify(state.lastPayload) }
    );
    await afterLiquidation(data, replayed);
  } catch (error) {
    errorBox.textContent = error.message;
    errorBox.hidden = false;
  }
}

async function afterLiquidation(receipt, replayed) {
  state.receipt = receipt;
  state.replay = replayed;
  const { data } = await api(`/api/scenarios/${state.current.scenario.id}`);
  state.current = data;
  await refreshScenarios();
  renderScenario();
  $("#receipt-panel").scrollIntoView({ behavior: "smooth", block: "start" });
}

/* ---------- 初始化 ---------- */

function init() {
  addAccountRow();
  addOrderRow();

  $("#add-account").addEventListener("click", () => addAccountRow());
  $("#add-order").addEventListener("click", () => addOrderRow());
  $("#load-sample").addEventListener("click", loadSampleIntoForm);
  $("#refresh-scenarios").addEventListener("click", refreshScenarios);
  $("#scenario-form").addEventListener("submit", submitScenario);
  $("#liquidation-form").addEventListener("submit", submitLiquidation);
  $("#replay-last").addEventListener("click", replayLast);
  $("#funding-form").addEventListener("submit", submitFunding);
  $("#replay-funding").addEventListener("click", replayFunding);

  refreshScenarios().catch((error) => console.error(error));
}

document.addEventListener("DOMContentLoaded", init);
