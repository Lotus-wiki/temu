/* 原生 JS,无框架、无 CDN。
 * 安全要点:所有来自平台/文件的文本一律 textContent 渲染,绝不拼 HTML 字符串。
 */
"use strict";

const PHASE_TEXT = {
  MOCKUP: "套图中",
  WAIT_PUBLISH: "待上架",
  PUBLISHING: "发布中",
  SUCCESS: "成功",
  FAILED: "失败",
  UNKNOWN: "未知",
};

// 跑一件货要经过的四个阶段(与后端事件 step 一一对应)。进度条按它画。
const RUN_STAGES = [
  { step: "upload", label: "上传" },
  { step: "title", label: "标题" },
  { step: "submit", label: "提交" },
  { step: "mockup", label: "套图" },
];

const state = {
  files: [],
  config: null,
  batchId: null,
  pollTimer: null,
  skuGoodsId: null,
  skuSelected: new Set(),
  skuOutside: new Set(),  // 平台有、预设里没有的 SKU:选了也发不出去
  templateGoodsId: null,
  templateSelected: new Set(),
  templateHasSystem: true,
};

// ---- 明暗主题 ----

const THEME_KEY = "temu-pod-theme";

function applyTheme(theme) {
  document.documentElement.setAttribute("data-theme", theme);
  const label = document.getElementById("theme");
  label.textContent = theme === "dark" ? "浅色模式" : "暗夜模式";
}

function initTheme() {
  let theme = localStorage.getItem(THEME_KEY);
  if (!theme) {
    theme = "light";
  }
  applyTheme(theme);
}

function toggleTheme() {
  const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
  localStorage.setItem(THEME_KEY, next);
  applyTheme(next);
}

// ---- 基础设施 ----

async function api(path, options = {}) {
  const response = await fetch(path, options);
  const text = await response.text();
  let body = null;
  if (text) {
    try {
      body = JSON.parse(text);
    } catch (err) {
      body = null;
    }
  }
  if (!response.ok) {
    const message = (body && body.error) || `HTTP ${response.status}`;
    throw new Error(message);
  }
  return body;
}

function setStatus(message, kind = "") {
  const node = document.getElementById("status");
  node.textContent = message;
  node.className = kind ? `status ${kind}` : "status";
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function phaseText(phase) {
  return PHASE_TEXT[phase] || phase || "未开始";
}

// ---- 标签页 ----

function showTab(name) {
  for (const button of document.querySelectorAll("nav button")) {
    button.classList.toggle("active", button.dataset.tab === name);
  }
  for (const id of ["run", "config", "history"]) {
    document.getElementById(`tab-${id}`).hidden = id !== name;
  }
  // 配置只在启动时读一次:切标签页不能把用户还没保存的改动冲掉
  if (name === "config" && state.config === null) loadConfig();
  if (name === "history") loadHistory();
}

// ---- 上架:选图 ----

const MAX_UPLOAD_BYTES = 10 * 1024 * 1024;

function addFiles(fileList) {
  const allowed = /\.(png|jpe?g)$/i;
  for (const file of fileList) {
    if (!allowed.test(file.name)) {
      setStatus(`跳过不支持的格式:${file.name}`, "error");
      continue;
    }
    if (file.size > MAX_UPLOAD_BYTES) {
      // 服务端也会拦,但先在前端说明,免得白传一遍
      setStatus(`跳过超过 10MB 的图:${file.name}`, "error");
      continue;
    }
    const duplicate = state.files.some(
      (item) => item.name === file.name && item.size === file.size
    );
    if (!duplicate) state.files.push(file);
  }
  renderPicked();
}

function renderPicked() {
  const list = document.getElementById("picked");
  list.replaceChildren(
    ...state.files.map((file) => {
      const row = el("li", "", `${file.name} · ${(file.size / 1024).toFixed(0)} KB`);
      const remove = el("button", "danger", "移除");
      remove.type = "button";
      remove.addEventListener("click", () => {
        state.files = state.files.filter((item) => item !== file);
        renderPicked();
      });
      row.append(" ", remove);
      return row;
    })
  );
}

// ---- 上架:提交与轮询 ----

function currentCategory() {
  if (!state.config) return null;
  const goodsId = document.getElementById("category").value;
  return state.config.categories.find((item) => String(item.goodsId) === goodsId) || null;
}

async function startRun() {
  const category = currentCategory();
  const baseTitle = document.getElementById("base-title").value.trim();

  if (!state.files.length) {
    setStatus("先选至少一张图案", "error");
    return;
  }
  if (!category) {
    setStatus("先到「配置」页添加品类", "error");
    return;
  }
  if (!baseTitle) {
    setStatus("基础标题不能为空", "error");
    return;
  }

  const button = document.getElementById("start");
  button.disabled = true;
  setStatus("正在上传图案…", "busy");
  try {
    const names = [];
    for (const file of state.files) {
      const result = await api(
        `/api/patterns?filename=${encodeURIComponent(file.name)}`,
        { method: "POST", body: file }
      );
      names.push(result.name);
    }
    const created = await api("/api/runs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        goodsId: category.goodsId,
        presetId: category.presetId,
        baseTitle,
        patterns: names,
      }),
    });
    state.batchId = created.batchId;
    // 已经提交过的文件不该留在选择区,免得手一滑重复发一遍
    state.files = [];
    document.getElementById("files").value = "";
    renderPicked();
    setStatus(`批次 ${created.batchId} 已提交,正在跑…`, "busy");
    startPolling();
  } catch (err) {
    setStatus(err.message, "error");
  } finally {
    button.disabled = false;
  }
}

function startPolling() {
  stopPolling();
  pollRun();
  state.pollTimer = setInterval(pollRun, 2000);
}

function stopPolling() {
  if (state.pollTimer !== null) {
    clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
}

async function pollRun() {
  if (state.batchId === null) return;
  try {
    const detail = await api(`/api/runs/${state.batchId}`);
    renderItems(detail);
    if (detail.batch.status === "DONE" || detail.batch.status === "FAILED") {
      stopPolling();
      const failed = Number(detail.batch.failed) || 0;
      setStatus(
        `批次 ${detail.batch.id} 结束:成功 ${detail.items.length - failed} 件,失败 ${failed} 件`,
        failed ? "error" : "ok"
      );
    } else {
      // 还在跑:状态条提示进度,让用户知道程序没卡住
      const finished = Number(detail.batch.finished) || 0;
      setStatus(
        `批次 ${detail.batch.id} 进行中:${finished}/${detail.batch.total} 件`,
        "busy"
      );
    }
  } catch (err) {
    // 断网/服务重启都不该白屏:在状态条上说明,并继续轮询
    setStatus(`查询批次失败:${err.message}`, "error");
  }
}

function renderItems(detail) {
  const list = document.getElementById("items");
  const total = detail.items.length || 1;
  list.replaceChildren(...detail.items.map((item, index) => renderItem(item, index, total)));
}

function renderItem(item, index, total) {
  const failed = Boolean(item.error);
  const done = item.phase === "SUCCESS";
  const row = el("li", failed ? "failed" : done ? "done" : "");

  const head = el("div", "item-head");
  head.append(el("span", "item-name", item.pattern || `job ${item.jobId}`));

  const phase = el(
    "span",
    failed ? "phase error" : done ? "phase ok" : "phase",
    failed ? "失败" : phaseText(item.phase)
  );
  head.append(phase);

  if (item.phase === "WAIT_PUBLISH" && !failed) {
    const button = el("button", "primary", "发布");
    button.type = "button";
    button.addEventListener("click", () => publishJob(item, button));
    head.append(button);

    // 上次发布可能发出去了但没等到结果:留一个只读的核对入口,避免用户盲目重发
    const check = el("button", "", "核对");
    check.type = "button";
    check.addEventListener("click", () => syncJob(item, check));
    head.append(" ", check);
  }
  row.append(head);

  const meta = [];
  meta.push(`job=${item.jobId}`);
  if (item.taskId) meta.push(`task=${item.taskId}`);
  if (item.pictureNo) meta.push(`图号=${item.pictureNo}`);
  if (item.spu) meta.push(`SPU=${item.spu}`);
  if (item.error) meta.push(`错误=${item.error}`);
  row.append(el("div", "item-meta", meta.join(" · ")));

  row.append(renderProgress(item));
  renderImages(row, item);
  return row;
}

// ---- 运行进度 ----

function renderProgress(item) {
  const stages = RUN_STAGES.map((stage) => ({
    ...stage,
    done: (item.steps || []).includes(stage.step),
  }));
  const doneCount = stages.filter((stage) => stage.done).length;

  // 这件货提交了 task 但还没到终态:最后一步之后画一个"进行中"的动画标记
  const active = Boolean(item.taskId) && !item.error && item.phase !== "SUCCESS";
  const box = el("div");

  const track = el("div", "progress-track");
  const fill = el("div", "progress-fill");
  const total = item.phase === "SUCCESS" ? stages.length : stages.length + 1;
  fill.style.width = `${Math.round((doneCount / total) * 100)}%`;
  track.append(fill);
  box.append(track);

  const chips = el("div", "progress-steps");
  stages.forEach((stage, index) => {
    const isCurrent = active && doneCount === index;
    const chip = el(
      "span",
      stage.done ? "step-chip done" : isCurrent ? "step-chip current" : "step-chip",
      stage.label
    );
    chips.append(chip);
  });
  if (active) {
    chips.append(el("span", "step-chip current", phaseText(item.phase)));
  }
  box.append(chips);
  return box;
}

// ---- 套图成品缩略图 ----

function renderImages(row, item) {
  if (!item.images || !item.images.length) return;
  const strip = el("div", "thumb-strip");
  for (const image of item.images) {
    const thumb = document.createElement("img");
    thumb.className = "thumb";
    thumb.src = image.url;
    thumb.alt = `${item.pattern || ""} · 第 ${image.sortNo} 张`;
    thumb.loading = "lazy";
    thumb.addEventListener("click", () => openLightbox(image.url, thumb.alt));
    strip.append(thumb);
  }
  row.append(strip);
}

function openLightbox(url, alt) {
  const box = document.getElementById("lightbox");
  box.replaceChildren();

  const image = document.createElement("img");
  image.src = url;
  image.alt = alt || "";
  box.append(image);

  if (alt) box.append(el("div", "lightbox-meta", alt));
  box.hidden = false;
}

function closeLightbox() {
  const box = document.getElementById("lightbox");
  box.hidden = true;
  box.replaceChildren();
}

async function syncJob(item, button) {
  // 只读平台、写本地状态;绝不发布。发布结果不明时先点这个。
  button.disabled = true;
  setStatus(`正在核对 task ${item.taskId} 的平台状态…`);
  try {
    const result = await api(`/api/jobs/${item.jobId}/sync`, { method: "POST" });
    const job = result.job;
    setStatus(
      `job ${item.jobId} 平台状态:${phaseText(job.phase)}` +
        (job.spu_list ? ` · SPU ${job.spu_list}` : ""),
      "ok"
    );
    pollRun();
  } catch (err) {
    setStatus(`核对失败:${err.message}`, "error");
    button.disabled = false;
  }
}

async function publishJob(item, button) {
  // 发布是真实对外动作:必须弹框,并把 taskId 摆给用户看
  const ok = window.confirm(
    `确认发布这一件?\n\n文件:${item.pattern}\ntaskId:${item.taskId}\n\n` +
      "这会在淘金平台上真实上架,无法撤销。"
  );
  if (!ok) return;

  button.disabled = true;
  setStatus(`正在发布 task ${item.taskId}…`);
  try {
    const result = await api(`/api/jobs/${item.jobId}/publish`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ confirm: "PUBLISH" }),
    });
    setStatus(`job ${item.jobId} 发布结果:${phaseText(result.job.phase)}`, "ok");
    pollRun();
  } catch (err) {
    // 结果未知时按钮保持禁用:让用户先用「核对」确认,而不是再点一次发布
    const uncertain = err.message.includes("结果未知");
    setStatus(
      uncertain ? `${err.message}(按钮已锁,先点「核对」)` : `发布失败:${err.message}`,
      "error"
    );
    if (!uncertain) button.disabled = false;
  }
}

// ---- 配置 ----

async function loadConfig() {
  try {
    state.config = await api("/api/config");
  } catch (err) {
    setStatus(`读取配置失败:${err.message}`, "error");
    return;
  }
  document.getElementById("cfg-prefix").value = state.config.title.prefix;
  document.getElementById("cfg-suffix").value = state.config.title.suffix;
  document.getElementById("cfg-blocked").value = state.config.title.blockedWords.join("\n");
  renderCategoryOptions();
  renderCategories();
}

function renderCategoryOptions() {
  const select = document.getElementById("category");
  const previous = select.value;
  const options = (state.config.categories || []).map((category) => {
    const option = el("option", "", `${category.key} (goods ${category.goodsId})`);
    option.value = String(category.goodsId);
    return option;
  });
  select.replaceChildren(...options);
  // 重新渲染别把用户刚选的品类弄丢
  if (options.some((option) => option.value === previous)) select.value = previous;
}

function renderCategories() {
  const tbody = document.getElementById("cfg-categories");
  const rows = (state.config.categories || []).map((category, index) => {
    const tr = el("tr");
    tr.append(el("td", "", category.key));
    tr.append(el("td", "", category.goodsId));
    tr.append(el("td", "", category.presetId));
    tr.append(el("td", "", (category.storeIds || []).join(",") || "-"));
    tr.append(
      el("td", "", (category.skuIds || []).length ? category.skuIds.join(",") : "全部")
    );
    tr.append(
      el(
        "td",
        "",
        (category.templateIds || []).length ? category.templateIds.join(",") : "系统默认"
      )
    );

    const actions = el("td");
    const pick = el("button", "", "选 SKU");
    pick.type = "button";
    pick.addEventListener("click", () => loadSkus(category));
    const pickTemplate = el("button", "", "选模板");
    pickTemplate.type = "button";
    pickTemplate.addEventListener("click", () => loadTemplates(category));
    const remove = el("button", "danger", "删除");
    remove.type = "button";
    remove.addEventListener("click", () => {
      state.config.categories.splice(index, 1);
      renderCategoryOptions();
      renderCategories();
    });
    actions.append(pick, " ", pickTemplate, " ", remove);
    tr.append(actions);
    return tr;
  });
  tbody.replaceChildren(...rows);
}

async function loadSkus(category) {
  setStatus(`正在拉取 goods ${category.goodsId} 的 SKU…`);
  try {
    const body = await api(
      `/api/goods/${category.goodsId}/skus?presetId=${encodeURIComponent(category.presetId)}`
    );
    state.skuGoodsId = category.goodsId;
    state.skuOutside = new Set(
      body.skus.filter((sku) => sku.inPreset === false).map((sku) => sku.id)
    );
    // 老配置里可能存着预设已剔除的 SKU:载入时直接忽略,别让人以为它还有效
    state.skuSelected = new Set(
      (category.skuIds || []).filter((id) => !state.skuOutside.has(id))
    );

    const inPreset = body.skus.filter((sku) => sku.inPreset !== false).length;
    const outside = body.skus.length - inPreset;
    let title =
      `${category.key} · goods ${category.goodsId} 共 ${body.skus.length} 个 SKU,` +
      `其中 ${inPreset} 个在预设 ${category.presetId} 里`;
    if (outside > 0) {
      // 预设里没有的 SKU 提交时会报错,必须在勾选前就说清楚
      title +=
        `;另外 ${outside} 个标了「预设未包含」,` +
        "要先在平台侧把 SKU 加进预设,本地才能发";
    }
    document.getElementById("sku-title").textContent = title + "。全不勾 = 发全部";
    renderSkus(body.skus);
    setStatus("");
  } catch (err) {
    setStatus(`拉取 SKU 失败:${err.message}`, "error");
  }
}

function renderSkus(skus) {
  const list = document.getElementById("sku-list");
  const rows = skus.map((sku) => {
    const row = el("li");

    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.checked = state.skuSelected.has(sku.id);
    checkbox.addEventListener("change", () => {
      if (checkbox.checked) state.skuSelected.add(sku.id);
      else state.skuSelected.delete(sku.id);
    });

    const label = el("label");
    label.append(
      checkbox,
      el("span", "sku-name", ` ${sku.skuName || sku.id}`),
      el(
        "span",
        "sku-meta",
        ` · ${sku.supplyPrice ?? "-"} 元 · ${sku.length}×${sku.width}×${sku.height} · ${sku.weight}g`
      )
    );
    if (sku.inPreset === false) {
      row.classList.add("outside");
      label.append(el("span", "sku-warn", " · 预设未包含"));
      // 禁用勾选,免得选完点应用才发现发不出去
      checkbox.disabled = true;
    }
    row.append(label);
    return row;
  });
  list.replaceChildren(...rows);
}

function applySku() {
  if (state.skuGoodsId === null) {
    setStatus("先点某个品类的「选 SKU」", "error");
    return;
  }
  const category = (state.config.categories || []).find(
    (item) => item.goodsId === state.skuGoodsId
  );
  if (!category) return;
  const outside = [...state.skuSelected].filter((id) => state.skuOutside.has(id));
  if (outside.length) {
    setStatus(
      `有 ${outside.length} 个 SKU 不在预设 ${category.presetId} 里(${outside.join(",")}),` +
        "发不出去;先在平台侧把它们加进预设",
      "error"
    );
    return;
  }
  category.skuIds = [...state.skuSelected];
  renderCategories();
  setStatus(`已为 ${category.key} 选择 ${category.skuIds.length} 个 SKU(记得保存配置)`, "ok");
}

async function loadTemplates(category) {
  setStatus(`正在拉取 goods ${category.goodsId} 的套图模板…`);
  try {
    const body = await api(`/api/goods/${category.goodsId}/templates`);
    state.templateGoodsId = category.goodsId;
    state.templateHasSystem = body.hasSystemTemplates;
    // 平台会把已删掉的模板从账号里移除:配置里留着的旧 id 别当成有效选项
    const available = new Set(body.templates.map((template) => template.templateId));
    state.templateSelected = new Set(
      (category.templateIds || []).filter((id) => available.has(id))
    );

    const custom = body.templates.filter((template) => template.source === "CUSTOM").length;
    const system = body.templates.length - custom;
    let title = `${category.key} · goods ${category.goodsId} 共 ${system} 个系统模板、${custom} 个自建模板`;
    if (!body.hasSystemTemplates) {
      // 地垫一个系统模板都没有,不选模板平台会直接报「没有选模板」
      title += ";该商品没有系统模板,必须勾至少一个自建模板";
    }
    document.getElementById("template-title").textContent = title + "。不勾 = 沿用系统模板";
    renderTemplates(body.templates);
    setStatus("");
  } catch (err) {
    setStatus(`拉取模板失败:${err.message}`, "error");
  }
}

function renderTemplates(templates) {
  const list = document.getElementById("template-list");
  if (!templates.length) {
    list.replaceChildren(
      el("li", "", "平台里一个模板都没有:先去平台侧建套图模板,本地才能发")
    );
    return;
  }
  const rows = templates.map((template) => {
    const row = el("li");
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.checked = state.templateSelected.has(template.templateId);
    checkbox.addEventListener("change", () => {
      if (checkbox.checked) state.templateSelected.add(template.templateId);
      else state.templateSelected.delete(template.templateId);
    });

    const label = el("label");
    label.append(
      checkbox,
      el("span", "sku-name", ` ${template.templateName || template.templateId}`),
      el(
        "span",
        "sku-meta",
        ` · ${template.source === "CUSTOM" ? "自建" : "系统"} · ${template.templateId}` +
          ` · 主图 ${template.carouselCount} 张` +
          (template.skuPreviewCount ? ` · SKU 图 ${template.skuPreviewCount} 张` : "")
      )
    );
    row.append(label);
    return row;
  });
  list.replaceChildren(...rows);
}

function applyTemplate() {
  const category = (state.config.categories || []).find(
    (item) => item.goodsId === state.templateGoodsId
  );
  if (!category) {
    setStatus("先点某个品类的「选模板」", "error");
    return;
  }
  if (!state.templateSelected.size && !state.templateHasSystem) {
    // 本地先拦下:真发出去平台只会回「提交载荷校验未通过:没有选模板」
    setStatus(
      `goods ${category.goodsId} 没有系统模板,至少要勾一个自建模板,否则提交会被平台拒`,
      "error"
    );
    return;
  }
  category.templateIds = [...state.templateSelected];
  renderCategories();
  setStatus(
    category.templateIds.length
      ? `已为 ${category.key} 选择 ${category.templateIds.length} 个模板(记得保存配置)`
      : `已为 ${category.key} 清空模板选择,将沿用系统模板(记得保存配置)`,
    "ok"
  );
}

async function saveConfig() {
  const blocked = document
    .getElementById("cfg-blocked")
    .value.split("\n")
    .map((line) => line.trim())
    .filter(Boolean);

  const payload = {
    title: {
      prefix: document.getElementById("cfg-prefix").value,
      suffix: document.getElementById("cfg-suffix").value,
      blockedWords: blocked,
    },
    categories: state.config.categories,
  };
  try {
    state.config = await api("/api/config", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    renderCategoryOptions();
    renderCategories();
    setStatus("配置已保存", "ok");
  } catch (err) {
    setStatus(`保存失败:${err.message}`, "error");
  }
}

function addCategory() {
  const key = document.getElementById("new-key").value.trim();
  const goodsId = Number(document.getElementById("new-goods").value);
  const presetId = Number(document.getElementById("new-preset").value);
  const storeIds = document
    .getElementById("new-stores")
    .value.split(",")
    .map((part) => Number(part.trim()))
    .filter((value) => Number.isInteger(value) && value > 0);

  if (!key || !Number.isInteger(goodsId) || goodsId <= 0 || !Number.isInteger(presetId) || presetId <= 0) {
    setStatus("品类名称、goodsId、presetId 都要填,且 id 必须是正整数", "error");
    return;
  }
  if (state.config.categories.some((item) => item.goodsId === goodsId)) {
    setStatus(`goodsId ${goodsId} 已经被别的品类占用`, "error");
    return;
  }
  state.config.categories.push({
    key,
    goodsId,
    presetId,
    storeIds,
    skuIds: [],
    templateIds: [],
  });
  renderCategoryOptions();
  renderCategories();
  document.getElementById("new-key").value = "";
  document.getElementById("new-goods").value = "";
  document.getElementById("new-preset").value = "";
  document.getElementById("new-stores").value = "";
  setStatus(`已添加品类 ${key}(记得保存配置)`, "ok");
}

// ---- 历史 ----

async function loadHistory() {
  try {
    const body = await api("/api/batches");
    const list = document.getElementById("history-list");
    list.replaceChildren(
      ...body.batches.map((batch) => {
        const row = el(
          "li",
          "",
          `#${batch.id} ${batch.base_title} · ${batch.status} · ` +
            `${batch.finished}/${batch.total} · 失败 ${batch.failed}`
        );
        row.addEventListener("click", () => loadRun(batch.id));
        return row;
      })
    );
  } catch (err) {
    setStatus(`读取历史失败:${err.message}`, "error");
  }
}

async function loadRun(batchId) {
  const box = document.getElementById("history-detail");
  setStatus(`正在读取批次 ${batchId}…`);
  try {
    const detail = await api(`/api/batches/${batchId}`);
    const jobs = await Promise.all(
      detail.jobs.map((job) => api(`/api/jobs/${job.id}`))
    );
    box.replaceChildren(...jobs.map((entry) => renderJobDetail(entry)));
    setStatus("");
  } catch (err) {
    setStatus(`读取批次失败:${err.message}`, "error");
  }
}

function renderJobDetail(entry) {
  const job = entry.job;
  const box = el("div");

  const title = el(
    "h2",
    "",
    `job ${job.id} · ${phaseText(job.phase)}${job.error ? " · 失败" : ""}`
  );
  box.append(title);

  const meta = [
    `图号=${job.picture_no || "-"}`,
    `task=${job.task_id || "-"}`,
    `SPU=${job.spu_list || "-"}`,
    `标题=${job.title_cn || "-"}`,
  ];
  if (job.error) meta.push(`错误=${job.error}`);
  box.append(el("p", "item-meta", meta.join(" · ")));

  const log = entry.events
    .map((event) => `${event.created_at}  ${event.step}  ${event.detail || ""}`)
    .join("\n");
  box.append(el("div", "log", log || "(无事件)"));
  return box;
}

// ---- 启动 ----

function bind() {
  for (const button of document.querySelectorAll("nav button")) {
    button.addEventListener("click", () => showTab(button.dataset.tab));
  }

  const drop = document.getElementById("drop");
  const input = document.getElementById("files");
  input.addEventListener("change", () => addFiles(input.files));
  drop.addEventListener("dragover", (event) => {
    event.preventDefault();
    drop.classList.add("over");
  });
  drop.addEventListener("dragleave", () => drop.classList.remove("over"));
  drop.addEventListener("drop", (event) => {
    event.preventDefault();
    drop.classList.remove("over");
    addFiles(event.dataTransfer.files);
  });

  document.getElementById("start").addEventListener("click", startRun);
  document.getElementById("save-config").addEventListener("click", saveConfig);
  document.getElementById("add-category").addEventListener("click", addCategory);
  document.getElementById("apply-sku").addEventListener("click", applySku);
  document.getElementById("apply-template").addEventListener("click", applyTemplate);
  document.getElementById("refresh-history").addEventListener("click", loadHistory);
  document.getElementById("theme").addEventListener("click", toggleTheme);

  const lightbox = document.getElementById("lightbox");
  lightbox.addEventListener("click", closeLightbox);
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") closeLightbox();
  });
}

async function boot() {
  initTheme();
  bind();
  await loadConfig();
  if (!state.config.categories.length) {
    setStatus("还没有品类配置,先到「配置」页添加一个");
    showTab("config");
  }
}

boot();
