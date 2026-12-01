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
  patterns: [],  // 上架选图:{kind:"file", file} 本机文件 | {kind:"stored", name} 服务端已存(图库送入)
  config: null,
  providers: null,
  providersLoaded: false,
  genPrompts: [],
  genPromptsLoaded: false,
  refImages: [],
  refSelected: null,  // 选中的参考图名字;null = 纯文生图
  refImagesLoaded: false,
  genStyle: "random",
  slotPools: null,
  slotPoolsLoaded: false,
  genFont: "",           // 选中的字体 EN;"" = 不用字体
  fontExamples: null,    // {font: url}
  buckets: null,
  bucketsLoaded: false,
  archetypes: null,
  archetypesLoaded: false,
  pipeline: { run: null, pollTimer: null, subjectsByTheme: {}, examples: null, showGallery: false },
  filesGroup: false,   // 图库按主题分组视图
  filesLoaded: false,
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
  if (text !== undefined && text !== null) {
    // input/textarea 的显示值来自 value;textContent 填进去不显示
    if (tag === "input" || tag === "textarea") node.value = String(text);
    else node.textContent = String(text);
  }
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
  for (const id of ["run", "gen", "pipeline", "files", "config", "history"]) {
    document.getElementById(`tab-${id}`).hidden = id !== name;
  }
  // 配置只在启动时读一次:切标签页不能把用户还没保存的改动冲掉
  if (name === "config" && state.config === null) loadConfig();
  if (name === "gen" && !state.providersLoaded) loadProviders();
  if (name === "gen" && !state.genPromptsLoaded) loadGenPrompts();
  if ((name === "gen" || name === "pipeline" || name === "config") && !state.slotPoolsLoaded) loadSlotPools();
  if (name === "gen" && !state.refImagesLoaded) loadRefImages();
  if (name === "pipeline" && !state.genPromptsLoaded) loadGenPrompts();
  if (name === "pipeline" && !state.refImagesLoaded) loadRefImages();
  if (name === "pipeline" && !state.bucketsLoaded) loadBuckets();
  if (name === "pipeline" && !state.archetypesLoaded) loadArchetypes();
  if (name === "files" && !state.filesLoaded) loadFiles();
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
    const duplicate = state.patterns.some(
      (item) => item.kind === "file" && item.file.name === file.name && item.file.size === file.size
    );
    if (!duplicate) state.patterns.push({ kind: "file", file });
  }
  renderPicked();
}

// 图库「送入上架」:文件已在服务端,直接登记名字,开始时不重复上传
function sendToRun(name) {
  if (state.patterns.some((item) => item.kind === "stored" && item.name === name)) {
    setStatus(`${name} 已经在选择区里`);
    return;
  }
  state.patterns.push({ kind: "stored", name });
  renderPicked();
  setStatus(`已把 ${name} 加入上架选择区(到「上架」页点开始)`, "ok");
}

function removePattern(item) {
  state.patterns = state.patterns.filter((entry) => entry !== item);
  renderPicked();
}

function renderPicked() {
  const list = document.getElementById("picked");
  list.replaceChildren(
    ...state.patterns.map((item) => {
      const label = item.kind === "file" ? `${item.file.name} · ${(item.file.size / 1024).toFixed(0)} KB` : item.name;
      const row = el("li", "", label);
      const remove = el("button", "danger", "移除");
      remove.type = "button";
      remove.addEventListener("click", () => removePattern(item));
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

  if (!state.patterns.length) {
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
    for (const item of state.patterns) {
      if (item.kind === "stored") {
        names.push(item.name);
        continue;
      }
      const file = item.file;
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
    // 已经提交过的图不该留在选择区,免得手一滑重复发一遍
    state.patterns = [];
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

// ---- AI 生成:服务商 ----

async function loadProviders() {
  try {
    const body = await api("/api/providers");
    state.providers = body.providers || [];
  } catch (err) {
    setStatus(`读取生成服务商失败:${err.message}`, "error");
    state.providers = [];
  }
  state.providersLoaded = true;
  renderProviderSelect();
  renderProviderTable();
}

function renderProviderSelect() {
  const select = document.getElementById("gen-provider");
  const enabled = (state.providers || []).filter((p) => p.enabled);
  select.replaceChildren(
    ...enabled.map((p) => {
      const option = el("option", "", `${p.name} · ${p.model}`);
      option.value = p.name;
      return option;
    })
  );
  document.getElementById("gen-provider-hint").textContent = enabled.length
    ? ""
    : "还没有启用的服务商,到「配置」页添加";
}

function renderProviderTable() {
  const tbody = document.getElementById("cfg-providers");
  tbody.replaceChildren(
    ...(state.providers || []).map((provider, index) => {
      const tr = el("tr");
      tr.dataset.index = String(index);

      const enabledTd = el("td");
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.checked = provider.enabled;
      checkbox.dataset.field = "enabled";
      enabledTd.append(checkbox);

      tr.append(enabledTd);
      for (const [field, placeholder] of [
        ["name", "agnes-25"],
        ["baseUrl", "https://api.agnes-ai.cn/v1"],
        ["model", "agnes-image-2.5-flash"],
        ["apiKey", provider.hasKey ? "留空保持不变" : "必填"],
      ]) {
        const td = el("td");
        const input = el("input", "", provider[field] || "");
        input.placeholder = placeholder;
        input.dataset.field = field;
        td.append(input);
        tr.append(td);
      }

      const actions = el("td");
      const remove = el("button", "danger", "删除");
      remove.type = "button";
      remove.addEventListener("click", () => {
        state.providers.splice(index, 1);
        renderProviderTable();
      });
      actions.append(remove);
      tr.append(actions);
      return tr;
    })
  );
}

function addProvider() {
  const name = document.getElementById("new-prov-name").value.trim();
  if (!name) {
    setStatus("服务商名称不能为空", "error");
    return;
  }
  if ((state.providers || []).some((p) => p.name === name)) {
    setStatus(`服务商 ${name} 已存在`, "error");
    return;
  }
  state.providers.push({
    name,
    baseUrl: document.getElementById("new-prov-url").value.trim() || "https://api.openai.com/v1",
    model: document.getElementById("new-prov-model").value.trim() || "gpt-image-1",
    apiKey: document.getElementById("new-prov-key").value.trim(),
    hasKey: Boolean(document.getElementById("new-prov-key").value.trim()),
    enabled: true,
  });
  for (const id of ["new-prov-name", "new-prov-url", "new-prov-model", "new-prov-key"]) {
    document.getElementById(id).value = "";
  }
  renderProviderTable();
  renderProviderSelect();
}

async function saveProviders() {
  // 从表格行回读:用户可能在渲染后改过输入框
  const providers = [];
  for (const row of document.querySelectorAll("#cfg-providers tr")) {
    const item = { enabled: row.querySelector('[data-field="enabled"]').checked };
    for (const input of row.querySelectorAll("input[data-field]")) {
      if (input.dataset.field === "enabled") continue;
      item[input.dataset.field] = input.value.trim();
    }
    providers.push(item);
  }
  try {
    const body = await api("/api/providers", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ providers }),
    });
    state.providers = body.providers;
    state.providersLoaded = true;
    renderProviderTable();
    renderProviderSelect();
    setStatus("服务商配置已保存", "ok");
  } catch (err) {
    setStatus(`保存服务商失败:${err.message}`, "error");
  }
}

// ---- AI 生成:示例卡片 / 风格点选 / 字数统计 ----

const GEN_EXAMPLES = [
  { label: "圣诞地精", prompt: "cute christmas gnome holding gifts, warm colors" },
  { label: "雪橇夜空", prompt: "santa claus in sleigh pulled by reindeer over a snowy village" },
  { label: "复古卡车", prompt: "red vintage truck carrying a christmas tree on a snowy road" },
  { label: "雪花曼陀罗", prompt: "geometric snowflakes arranged in a symmetrical mandala pattern" },
  { label: "水牛格纹", prompt: "buffalo check plaid pattern with small pine trees and stars" },
  { label: "热可可", prompt: "hot cocoa mug with marshmallows, cozy winter scene" },
];

function renderGenExamples() {
  document.getElementById("gen-examples").replaceChildren(
    ...GEN_EXAMPLES.map((example) => {
      const card = el("li", "pick-card");
      card.append(el("p", "card-title", example.label));
      card.append(el("p", "card-en", example.prompt));
      card.addEventListener("click", () => {
        document.getElementById("gen-prompt").value = example.prompt;
        updateGenCharcount();
      });
      return card;
    })
  );
}

function updateGenCharcount() {
  const node = document.getElementById("gen-charcount");
  if (node) node.textContent = String(document.getElementById("gen-prompt").value.length);
}

function renderGenStyleChips() {
  const box = document.getElementById("gen-style-chips");
  if (!box) return;
  const chips = [["random", "随机变体"], ...poolOptions("styles").map((t) => [t.en, t.cn || t.en])];
  box.replaceChildren(
    ...chips.map(([value, label]) => {
      const chip = el(
        "button",
        state.genStyle === value ? "step-chip current" : "step-chip",
        label
      );
      chip.type = "button";
      chip.addEventListener("click", () => {
        state.genStyle = value;
        renderGenStyleChips();
      });
      return chip;
    })
  );
}

// ---- AI 生成:字体点选(带预览) ----

async function loadFontExamples() {
  try {
    const body = await api("/api/pipeline/font-examples");
    state.fontExamples = {};
    for (const item of body.examples) {
      if (item.ready) state.fontExamples[item.font] = item.url;
    }
    if (!body.allReady) setTimeout(loadFontExamples, 4000);
    renderFontCards();
  } catch (err) {
    setStatus(`字体预览加载失败:${err.message}`, "error");
  }
}

function renderFontCards() {
  const box = document.getElementById("gen-font-cards");
  if (!box) return;
  const fonts = poolOptions("fonts");
  if (!fonts.length) {
    box.replaceChildren();
    return;
  }
  if (!state.fontExamples) loadFontExamples();
  box.replaceChildren(
    ...fonts.map((term) => {
      const selected = state.genFont === term.en;
      const card = el("li", selected ? "slot-card selected" : "slot-card");
      const url = state.fontExamples && state.fontExamples[term.en];
      if (url) {
        const img = document.createElement("img");
        img.className = "slot-example";
        img.src = url;
        img.alt = term.cn || term.en;
        img.loading = "lazy";
        img.addEventListener("click", (event) => {
          event.stopPropagation();
          openLightbox(url, term.cn || term.en);
        });
        card.append(img);
      } else {
        card.append(el("p", "hint", "预览生成中…"));
      }
      card.append(el("p", "card-title", term.cn || term.en));
      card.addEventListener("click", () => {
        state.genFont = selected ? "" : term.en;
        renderFontCards();
      });
      return card;
    })
  );
}

// ---- AI 生成:常用提示词 ----

async function loadGenPrompts() {
  try {
    const body = await api("/api/gen-prompts");
    state.genPrompts = body.prompts || [];
  } catch (err) {
    setStatus(`读取常用提示词失败:${err.message}`, "error");
    state.genPrompts = [];
  }
  state.genPromptsLoaded = true;
  renderGenPromptPick();
  renderGenPromptsList();
}

function renderGenPromptPick() {
  const select = document.getElementById("gen-prompt-pick");
  const options = [
    el("option", "", state.genPrompts.length ? "选择一条填入…" : "(还没有常用提示词)"),
  ];
  for (const prompt of state.genPrompts) {
    const option = el("option", "", prompt.length > 50 ? `${prompt.slice(0, 50)}…` : prompt);
    option.value = prompt;
    options.push(option);
  }
  select.replaceChildren(...options);
  // 流水线的种子下拉复用同一份提示词
  const plSelect = document.getElementById("pl-seed-pick");
  if (plSelect) {
    plSelect.replaceChildren(...options.map((option) => option.cloneNode(true)));
  }
}

function renderGenPromptsList() {
  const list = document.getElementById("gen-prompts-list");
  list.replaceChildren(
    ...state.genPrompts.map((prompt, index) => {
      const row = el("li", "", prompt.length > 80 ? `${prompt.slice(0, 80)}…` : prompt);
      const remove = el("button", "danger", "删除");
      remove.type = "button";
      remove.addEventListener("click", () => deleteGenPrompt(index));
      row.append(" ", remove);
      return row;
    })
  );
}

async function putGenPrompts() {
  const body = await api("/api/gen-prompts", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ prompts: state.genPrompts }),
  });
  state.genPrompts = body.prompts || [];
  renderGenPromptPick();
  renderGenPromptsList();
}

async function saveCurrentPrompt() {
  const prompt = document.getElementById("gen-prompt").value.trim();
  if (!prompt) {
    setStatus("提示词为空,没得可存", "error");
    return;
  }
  if (state.genPrompts.includes(prompt)) {
    setStatus("这条已经在常用提示词里");
    return;
  }
  state.genPrompts = [...state.genPrompts, prompt];
  try {
    await putGenPrompts();
    setStatus("已存为常用提示词", "ok");
  } catch (err) {
    setStatus(`保存失败:${err.message}`, "error");
    await loadGenPrompts(); // 与服务端不一致时以服务端为准
  }
}

async function deleteGenPrompt(index) {
  state.genPrompts = state.genPrompts.filter((_, i) => i !== index);
  try {
    await putGenPrompts();
  } catch (err) {
    setStatus(`删除失败:${err.message}`, "error");
    await loadGenPrompts();
  }
}

// ---- AI 生成:参考图(图生图) ----

async function loadRefImages() {
  try {
    const body = await api("/api/ref-images");
    state.refImages = body.refs || [];
  } catch (err) {
    setStatus(`读取参考图失败:${err.message}`, "error");
    state.refImages = [];
  }
  state.refImagesLoaded = true;
  renderRefImages();
  // 流水线的「看图出主题」下拉共用同一份参考图列表
  const plSelect = document.getElementById("pl-ref");
  if (plSelect) {
    const none = el("option", "", "不使用参考图");
    none.value = "";
    plSelect.replaceChildren(
      none,
      ...state.refImages.map((ref) => {
        const option = el("option", "", ref.name);
        option.value = ref.name;
        return option;
      })
    );
  }
}

function renderRefImages() {
  const list = document.getElementById("ref-list");
  const hint = document.getElementById("ref-hint");
  if (!state.refImages.length) {
    list.replaceChildren();
    hint.textContent = "还没有参考图;不选 = 纯文生图";
    return;
  }
  hint.textContent = state.refSelected
    ? `已选中:${state.refSelected}`
    : "点「选用」选一张做裂变;不选 = 纯文生图";
  list.replaceChildren(
    ...state.refImages.map((ref) => {
      const card = el("li", ref.name === state.refSelected ? "ref-card selected" : "ref-card");

      const thumb = document.createElement("img");
      thumb.className = "thumb";
      thumb.src = ref.url;
      thumb.alt = ref.name;
      thumb.loading = "lazy";
      thumb.addEventListener("click", () => openLightbox(ref.url, ref.name));
      card.append(thumb);

      card.append(el("p", "file-name", ref.name));
      card.append(
        el("p", "hint", `${(ref.bytes / 1024).toFixed(0)}KB` + (ref.width ? ` · ${ref.width}×${ref.height}` : ""))
      );

      const actions = el("p", "file-actions");
      const pick = el("button", ref.name === state.refSelected ? "" : "primary", ref.name === state.refSelected ? "取消选用" : "选用");
      pick.type = "button";
      pick.addEventListener("click", () => {
        state.refSelected = ref.name === state.refSelected ? null : ref.name;
        renderRefImages();
      });
      const remove = el("button", "danger", "删除");
      remove.type = "button";
      remove.addEventListener("click", () => deleteRefImage(ref));
      actions.append(pick, " ", remove);
      card.append(actions);
      return card;
    })
  );
}

async function uploadRefImage(file) {
  if (!/\.(png|jpe?g)$/i.test(file.name)) {
    setStatus(`参考图仅支持 jpg、png:${file.name}`, "error");
    return;
  }
  if (file.size > 10 * 1024 * 1024) {
    setStatus(`参考图不能超过 10MB:${file.name}`, "error");
    return;
  }
  try {
    const result = await api(`/api/ref-images?filename=${encodeURIComponent(file.name)}`, {
      method: "POST",
      body: file,
    });
    state.refSelected = result.name;  // 新上传的自动选中
    await loadRefImages();
    setStatus(`已上传参考图 ${result.name}`, "ok");
  } catch (err) {
    setStatus(`上传参考图失败:${err.message}`, "error");
  }
}

async function deleteRefImage(ref) {
  const ok = window.confirm(`删除参考图 ${ref.name}?`);
  if (!ok) return;
  try {
    await api(ref.url, { method: "DELETE" });
    if (state.refSelected === ref.name) state.refSelected = null;
    setStatus(`已删除 ${ref.name}`, "ok");
  } catch (err) {
    setStatus(`删除失败:${err.message}`, "error");
  }
  await loadRefImages();
}

// ---- AI 生成 ----

function renderGenRecord(record) {
  const box = el("div", "gen-result");
  if (record.status !== "ok") {
    box.append(
      el(
        "p",
        "hint",
        `${record.file || record.prompt}: ${record.error || (record.problems || []).join("、") || "失败"}`
      )
    );
    return box;
  }
  const thumb = document.createElement("img");
  thumb.className = "thumb";
  thumb.src = record.url;
  thumb.alt = record.file;
  thumb.addEventListener("click", () => openLightbox(record.url, record.prompt));
  box.append(thumb);
  box.append(
    el("p", "hint", `${record.file} · ${(record.bytes / 1024 / 1024).toFixed(1)}MB · ${record.model}`)
  );
  const send = el("button", "", "送入上架");
  send.type = "button";
  send.addEventListener("click", () => sendToRun(record.file));
  box.append(send);
  return box;
}

async function doGenerate() {
  const prompt = document.getElementById("gen-prompt").value.trim();
  const providerName = document.getElementById("gen-provider").value;
  const count = Math.max(1, Number(document.getElementById("gen-count").value) || 1);
  const interval = Number(document.getElementById("gen-interval").value);
  const mode = document.getElementById("gen-mode").value;
  if (!prompt) {
    setStatus("先写提示词", "error");
    return;
  }
  if (!providerName) {
    setStatus("先到「配置」页添加并启用一个生成服务商", "error");
    return;
  }
  if (mode === "img" && !state.refSelected) {
    setStatus("图生图模式要先在下面选中一张参考图", "error");
    return;
  }

  const button = document.getElementById("gen-submit");
  const resultBox = document.getElementById("gen-result");
  button.disabled = true;
  resultBox.replaceChildren(el("p", "hint", `生成中,一般需要十几秒到一分钟(共 ${count} 张)…`));
  setStatus("正在生成…", "busy");
  try {
    const data = await api("/api/generate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        provider: providerName,
        prompt,
        count,
        interval,
        tier: document.getElementById("gen-tier").value,
        ratio: document.getElementById("gen-ratio").value,
        style: state.genStyle,
        font: state.genFont || undefined,
        fullBleed: document.getElementById("gen-fullbleed").checked,
        ...(mode === "img" && state.refSelected ? { refImage: state.refSelected } : {}),
      }),
    });
    const records = data.records || [data];
    resultBox.replaceChildren(...records.map(renderGenRecord));
    const okCount = records.filter((record) => record.status === "ok").length;
    setStatus(`生成完成:成功 ${okCount}/${records.length} 张`, okCount ? "ok" : "error");
    await loadFiles(true); // 图库同步出新图
  } catch (err) {
    resultBox.replaceChildren();
    setStatus(`生成失败:${err.message}`, "error");
  } finally {
    button.disabled = false;
  }
}

// ---- 平台登录(cn 站) ----

async function loadLogin() {
  const node = document.getElementById("login-status");
  try {
    const body = await api("/api/login");
    if (!body.loggedIn) {
      node.textContent = "未登录";
      return;
    }
    const fmt = (iso) => (iso ? iso.replace("T", " ").slice(0, 19) : "未知");
    node.textContent =
      `已登录 · access 到期 ${fmt(body.accessExpiresAt)}` +
      ` · refresh 到期 ${fmt(body.refreshExpiresAt)}`;
  } catch (err) {
    node.textContent = `读取失败:${err.message}`;
  }
}

async function saveLogin() {
  const raw = document.getElementById("login-json").value.trim();
  if (!raw) {
    setStatus("先粘贴 taojin_auth", "error");
    return;
  }
  try {
    await api("/api/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ tokenJson: raw }),
    });
    document.getElementById("login-json").value = "";
    setStatus("登录成功", "ok");
    loadLogin();
  } catch (err) {
    setStatus(`登录失败:${err.message}`, "error");
  }
}

// ---- 槽位词库(配置页编辑 + 生成页/流水线共用) ----

async function loadSlotPools() {
  try {
    const body = await api("/api/gen-slot-pools");
    state.slotPools = body;
  } catch (err) {
    setStatus(`读取槽位词库失败:${err.message}`, "error");
    state.slotPools = { styles: [], compositions: [], colors: [] };
  }
  state.slotPoolsLoaded = true;
  renderGenStyleChips();
  renderPoolTerms();
  fillSlotCustomSelects();
  renderFontCards();
}

function poolKind() {
  const picked = document.querySelector('input[name="pool-kind"]:checked');
  return picked ? picked.value : "styles";
}

function renderPoolTerms() {
  const tbody = document.getElementById("pool-terms");
  if (!tbody || !state.slotPools) return;
  const terms = state.slotPools[poolKind()] || [];
  tbody.replaceChildren(
    ...terms.map((term, index) => {
      const tr = el("tr");
      const enTd = el("td");
      const en = el("input", "", term.en);
      en.dataset.field = "en";
      en.dataset.index = String(index);
      en.style.width = "100%";
      const cnTd = el("td");
      const cn = el("input", "", term.cn || "");
      cn.dataset.field = "cn";
      cn.dataset.index = String(index);
      cn.style.width = "140px";
      const actionsTd = el("td");
      const remove = el("button", "danger", "删除");
      remove.type = "button";
      remove.addEventListener("click", () => {
        state.slotPools[poolKind()].splice(index, 1);
        renderPoolTerms();
      });
      enTd.append(en);
      cnTd.append(cn);
      actionsTd.append(remove);
      tr.append(enTd, cnTd, actionsTd);
      return tr;
    })
  );
}

function addPoolTerm() {
  const kind = poolKind();
  state.slotPools[kind] = state.slotPools[kind] || [];
  state.slotPools[kind].push({ en: "", cn: "" });
  renderPoolTerms();
}

async function saveSlotPools() {
  const payload = {};
  for (const kind of ["styles", "compositions", "colors", "fonts"]) {
    payload[kind] = (state.slotPools[kind] || []).filter((t) => t.en && t.en.trim());
  }
  try {
    const body = await api("/api/gen-slot-pools", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    state.slotPools = body;
    renderPoolTerms();
    renderGenStyleChips();
    fillSlotCustomSelects();
    setStatus("词库已保存", "ok");
  } catch (err) {
    setStatus(`保存词库失败:${err.message}`, "error");
  }
}

async function resetSlotPools() {
  const ok = window.confirm("恢复内置默认词库?你的自定义词条会被覆盖。");
  if (!ok) return;
  try {
    // 传空数组会被拒;用内置默认覆盖 = 先清掉自定义(传当前默认由服务端决定)
    await api("/api/gen-slot-pools", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ reset: true }),
    });
    await loadSlotPools();
    setStatus("已恢复默认词库", "ok");
  } catch (err) {
    setStatus(`恢复失败:${err.message}`, "error");
  }
}

function poolOptions(kind) {
  return (state.slotPools && state.slotPools[kind]) || [];
}

function fillSlotCustomSelects() {
  for (const [id, kind] of [
    ["pl-slot-style", "styles"],
    ["pl-slot-comp", "compositions"],
    ["pl-slot-color", "colors"],
  ]) {
    const select = document.getElementById(id);
    if (!select) continue;
    select.replaceChildren(
      ...poolOptions(kind).map((term) => {
        const option = el("option", "", term.cn || term.en);
        option.value = term.en;
        return option;
      })
    );
  }
}

// ---- 流水线:内容翼配置 ----

async function loadBuckets() {
  try {
    const body = await api("/api/gen-buckets");
    state.buckets = body.buckets || [];
  } catch (err) {
    setStatus(`读取内容翼失败:${err.message}`, "error");
    state.buckets = [];
  }
  state.bucketsLoaded = true;
  renderBucketTable();
}

function renderBucketTable() {
  const tbody = document.getElementById("pl-buckets");
  tbody.replaceChildren(
    ...(state.buckets || []).map((bucket, index) => {
      const tr = el("tr");
      tr.dataset.index = String(index);

      const enabledTd = el("td");
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.checked = bucket.enabled !== false;
      checkbox.dataset.field = "enabled";
      enabledTd.append(checkbox);

      const codeTd = el("td");
      const code = el("input", "", bucket.code);
      code.dataset.field = "code";
      code.placeholder = "english-code";
      code.style.width = "110px";
      codeTd.append(code);

      const nameTd = el("td");
      const name = el("input", "", bucket.name);
      name.dataset.field = "name";
      name.style.width = "90px";
      nameTd.append(name);

      const weightTd = el("td");
      const weight = el("input", "");
      weight.type = "number";
      weight.min = "0";
      weight.max = "100";
      weight.value = String(bucket.weight ?? 10);
      weight.dataset.field = "weight";
      weightTd.append(weight);

      const scopeTd = el("td");
      const scope = el("input", "", bucket.scope || "");
      scope.dataset.field = "scope";
      scope.style.width = "100%";
      scopeTd.append(scope);

      const actionsTd = el("td");
      const remove = el("button", "danger", "删除");
      remove.type = "button";
      remove.addEventListener("click", () => {
        state.buckets.splice(index, 1);
        renderBucketTable();
      });
      actionsTd.append(remove);

      tr.append(enabledTd, codeTd, nameTd, weightTd, scopeTd, actionsTd);
      return tr;
    })
  );
  renderBucketSummary();
}

// 当前生效的翼配置摘要:启用翼 + 权重 + 归一化后的实际占比
function renderBucketSummary() {
  const node = document.getElementById("pl-bucket-summary");
  if (!node) return;
  const active = (state.buckets || []).filter(
    (b) => b.enabled !== false && Number(b.weight) > 0
  );
  if (!active.length) {
    node.textContent = "当前没有启用的翼(保存后这里显示生效配置)";
    return;
  }
  const total = active.reduce((sum, b) => sum + Number(b.weight), 0);
  const parts = active.map(
    (b) => `${b.name} ${b.weight}%(≈${Math.round((Number(b.weight) / total) * 100)}%)`
  );
  node.textContent = `当前生效 ${active.length} 翼:${parts.join(" · ")}`;
}

function addBucket() {
  state.buckets = state.buckets || [];
  state.buckets.push({ code: "", name: "", weight: 10, scope: "", enabled: true });
  renderBucketTable();
}

async function saveBuckets() {
  const buckets = [];
  const seenCodes = new Set();
  for (const row of document.querySelectorAll("#pl-buckets tr")) {
    const bucket = { enabled: row.querySelector('[data-field="enabled"]').checked };
    for (const input of row.querySelectorAll("input[data-field]")) {
      if (input.dataset.field === "enabled") continue;
      bucket[input.dataset.field] =
        input.dataset.field === "weight" ? Number(input.value) || 0 : input.value.trim();
    }
    if (!bucket.code || !bucket.name) {
      setStatus("每个翼都要填代号和名称", "error");
      return;
    }
    if (seenCodes.has(bucket.code)) {
      setStatus(`翼代号重复:${bucket.code}`, "error");
      return;
    }
    seenCodes.add(bucket.code);
    buckets.push(bucket);
  }
  if (!buckets.length) {
    setStatus("至少保留一个翼", "error");
    return;
  }
  try {
    const body = await api("/api/gen-buckets", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ buckets }),
    });
    state.buckets = body.buckets;
    renderBucketTable();
    setStatus("翼配置已保存", "ok");
  } catch (err) {
    setStatus(`保存翼配置失败:${err.message}`, "error");
  }
}

async function loadArchetypes() {
  try {
    const body = await api("/api/gen-archetypes");
    state.archetypes = body.archetypes || [];
  } catch (err) {
    setStatus(`读取原型配置失败:${err.message}`, "error");
    state.archetypes = [];
  }
  state.archetypesLoaded = true;
  renderArchetypeTable();
}

function renderArchetypeTable() {
  const tbody = document.getElementById("pl-archetypes");
  if (!tbody) return;
  tbody.replaceChildren(
    ...(state.archetypes || []).map((archetype, index) => {
      const tr = el("tr");
      tr.dataset.index = String(index);

      const enabledTd = el("td");
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.checked = archetype.enabled !== false;
      checkbox.dataset.field = "enabled";
      enabledTd.append(checkbox);

      const nameTd = el("td", "", archetype.name);

      const weightTd = el("td");
      const weight = el("input", "");
      weight.type = "number";
      weight.min = "0";
      weight.max = "100";
      weight.value = String(archetype.weight ?? 25);
      weight.dataset.field = "weight";
      weightTd.append(weight);

      const variantsTd = el("td");
      const variants = el("input", "");
      variants.type = "number";
      variants.min = "1";
      variants.max = "8";
      variants.value = String(archetype.variants ?? 4);
      variants.dataset.field = "variants";
      variantsTd.append(variants);

      tr.append(enabledTd, nameTd, weightTd, variantsTd, el("td"));
      return tr;
    })
  );
}

async function saveArchetypes() {
  const archetypes = [];
  for (const row of document.querySelectorAll("#pl-archetypes tr")) {
    const archetype = { enabled: row.querySelector('[data-field="enabled"]').checked };
    for (const input of row.querySelectorAll("input[data-field]")) {
      if (input.dataset.field === "enabled") continue;
      archetype[input.dataset.field] = Number(input.value) || 0;
    }
    archetype.code = state.archetypes[Number(row.dataset.index)].code;
    archetype.name = state.archetypes[Number(row.dataset.index)].name;
    archetype.crafts = state.archetypes[Number(row.dataset.index)].crafts;
    archetypes.push(archetype);
  }
  try {
    const body = await api("/api/gen-archetypes", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ archetypes }),
    });
    state.archetypes = body.archetypes;
    renderArchetypeTable();
    setStatus("原型配比已保存", "ok");
  } catch (err) {
    setStatus(`保存原型配比失败:${err.message}`, "error");
  }
}

function plMode() {
  const picked = document.querySelector('input[name="pl-mode"]:checked');
  return picked ? picked.value : "buckets";
}

function renderPlMode() {
  const free = plMode() === "free";
  document.getElementById("pl-buckets-box").hidden = free;
  document.getElementById("pl-free-box").hidden = !free;
}

// ---- 流水线:主题 → 主体 → 6 槽量产 ----

function plRun() {
  return state.pipeline.run;
}

async function plStart() {
  const mode = plMode();
  const body = { mode, auto: document.getElementById("pl-auto").checked };
  if (mode === "buckets") {
    body.total = Math.max(1, Math.min(60, Number(document.getElementById("pl-total").value) || 12));
    if (!(state.buckets || []).some((b) => b.enabled !== false && Number(b.weight) > 0)) {
      setStatus("至少启用一个权重 > 0 的翼", "error");
      return;
    }
  } else {
    const seed = document.getElementById("pl-seed").value.trim();
    const refImage = document.getElementById("pl-ref").value || undefined;
    if (!seed && !refImage) {
      setStatus("方向种子和参考图至少要填一个", "error");
      return;
    }
    body.seed = seed;
    body.count = Math.max(1, Math.min(20, Number(document.getElementById("pl-count").value) || 8));
    body.refImage = refImage;
  }
  const button = document.getElementById(mode === "buckets" ? "pl-start" : "pl-start-free");
  button.disabled = true;
  setStatus(
    mode === "buckets" ? "正在按翼 brainstorm 主题(每翼一次,稍慢)…" : "正在 brainstorm 主题…",
    "busy"
  );
  try {
    const run = await api("/api/pipeline/runs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    state.pipeline.run = run;
    state.pipeline.subjectsByTheme = {};
    renderPipeline();
    if (run.proposedThemesError && !(run.proposedThemes || []).length) {
      setStatus(`brainstorm 失败:${run.proposedThemesError}(检查启用的服务商是否有文本能力)`, "error");
    } else {
      setStatus(
        run.auto ? "全自动:主题已确认,逐主题点「展开主体」" : "主题已生成,审核后确认",
        "ok"
      );
      if (run.auto) await plBrainstormAllThemes();
    }
  } catch (err) {
    setStatus(`流水线启动失败:${err.message}`, "error");
  } finally {
    button.disabled = false;
  }
}

async function plBrainstormAllThemes() {
  const run = plRun();
  if (!run) return;
  for (const theme of run.themes) {
    await plBrainstormSubjects(theme.id);
  }
}

// 主题卡片:点击选中/取消(默认全选);editing = 自定义卡片编辑中
function renderPipelineThemes() {
  const run = plRun();
  const list = document.getElementById("pl-themes");
  const defaultsBox = document.getElementById("pl-defaults");
  const box = document.getElementById("pl-themes-confirm");
  if (!run || run.stage !== "themes") {
    list.replaceChildren();
    defaultsBox.replaceChildren();
    box.hidden = true;
    return;
  }
  const items = run.proposedThemes || [];
  list.replaceChildren(...items.map((theme, index) => {
    if (theme.editing) {
      const card = el("li", "pick-card editing");
      const name = el("input", "", theme.name);
      name.placeholder = "主题名,如:雪夜村庄";
      const promptCn = el("input", "", theme.promptCn || "");
      promptCn.placeholder = "中文画面描述(可选)";
      const prompt = el("input", "", theme.prompt);
      prompt.placeholder = "英文生图方向,如:cozy snowy village at night";
      const save = el("button", "primary", "确定");
      save.type = "button";
      save.addEventListener("click", () => {
        theme.name = name.value.trim();
        theme.promptCn = promptCn.value.trim();
        theme.prompt = prompt.value.trim();
        theme.editing = false;
        theme.selected = true;
        renderPipelineThemes();
      });
      card.append(name, promptCn, prompt, save);
      return card;
    }
    const card = el("li", theme.selected === false ? "pick-card" : "pick-card selected");
    if (theme.bucketName) card.append(el("p", "card-bucket", theme.bucketName));
    card.append(el("p", "card-title", theme.name || "(未命名)"));
    if (theme.promptCn) card.append(el("p", "card-cn", theme.promptCn));
    card.append(el("p", "card-en", theme.prompt));
    card.addEventListener("click", () => {
      theme.selected = theme.selected === false;
      renderPipelineThemes();
    });
    return card;
  }));
  const defaults = (run.defaultThemeCards || []).map((card) => {
    const node = el("button", "default-card", card.name);
    node.type = "button";
    node.title = card.promptCn || card.prompt;
    node.addEventListener("click", () => {
      if (!(run.proposedThemes || []).some((t) => t.name === card.name)) {
        run.proposedThemes.push({ ...card, selected: true });
        renderPipelineThemes();
      }
    });
    return node;
  });
  defaultsBox.replaceChildren(
    el("span", "hint", "默认卡片(点选加入):"),
    ...defaults
  );
  box.hidden = !items.some((t) => t.selected !== false && t.name && t.prompt);
}

function plAddCustomTheme() {
  const run = plRun();
  if (!run) return;
  run.proposedThemes = run.proposedThemes || [];
  run.proposedThemes.push({ name: "", promptCn: "", prompt: "", editing: true, selected: true });
  renderPipelineThemes();
}

async function plConfirmThemes() {
  const run = plRun();
  const themes = (run.proposedThemes || []).filter(
    (t) => t.selected !== false && t.name && t.prompt
  );
  try {
    state.pipeline.run = await api(`/api/pipeline/runs/${run.runId}/themes`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ themes }),
    });
    renderPipeline();
    setStatus("主题已确认,正在逐主题预填主体…", "busy");
    await plBrainstormAllThemes();
    setStatus("主体已按推荐预填,点选卡片后「确认主体」", "ok");
  } catch (err) {
    setStatus(`确认主题失败:${err.message}`, "error");
  }
}

async function plBrainstormSubjects(themeId) {
  const run = plRun();
  if (!run) return;
  setStatus("正在按原型展开主体(每原型一次,稍慢)…", "busy");
  try {
    const result = await api(`/api/pipeline/runs/${run.runId}/subjects/expand`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ themeId }),
    });
    // 各原型分组拍平,卡片带原型标签
    const flat = [];
    for (const group of result.groups || []) {
      for (const s of group.subjects) {
        flat.push({ ...s, themeId, master: false });
      }
    }
    state.pipeline.subjectsByTheme[themeId] = flat;
    renderPipelineSubjects();
    setStatus(
      result.rejected.length
        ? `展开完成,${result.rejected.length} 条因违禁词被剔除`
        : "主体已展开,审核后确认",
      result.error ? "error" : "ok"
    );
  } catch (err) {
    setStatus(`展开主体失败:${err.message}`, "error");
  }
}

function renderPipelineSubjects() {
  const run = plRun();
  const box = document.getElementById("pl-subjects");
  const card = document.getElementById("pl-subjects-card");
  const confirm = document.getElementById("pl-subjects-confirm");
  if (!run || run.stage !== "subjects") {
    box.replaceChildren();
    card.hidden = true;
    return;
  }
  card.hidden = false;
  const groups = run.themes.map((theme) => {
    const wrap = el("div", "pl-theme-group");
    wrap.append(el("h3", "", theme.name));
    const items = state.pipeline.subjectsByTheme[theme.id] || [];
    if (!items.length) {
      const expand = el("button", "", "展开主体");
      expand.type = "button";
      expand.addEventListener("click", () => plBrainstormSubjects(theme.id));
      wrap.append(expand);
    } else {
      const grid = el("ul", "card-grid");
      grid.replaceChildren(...items.map((subject) => {
        if (subject.editing) {
          const node = el("li", "pick-card editing");
          const name = el("input", "", subject.name);
          name.placeholder = "主体名,如:抱礼物的地精";
          const promptCn = el("input", "", subject.promptCn || "");
          promptCn.placeholder = "中文画面描述(可选)";
          const prompt = el("input", "", subject.prompt);
          prompt.placeholder = "英文生图提示词";
          const save = el("button", "primary", "确定");
          save.type = "button";
          save.addEventListener("click", () => {
            subject.name = name.value.trim();
            subject.promptCn = promptCn.value.trim();
            subject.prompt = prompt.value.trim();
            subject.editing = false;
            subject.selected = true;
            renderPipelineSubjects();
          });
          node.append(name, promptCn, prompt, save);
          return node;
        }
        const node = el("li", subject.selected === false ? "pick-card" : "pick-card selected");
        if (subject.archetypeName) node.append(el("p", "card-bucket", subject.archetypeName));
        node.append(el("p", "card-title", subject.name || "(未命名)"));
        if (subject.storyCn) node.append(el("p", "card-cn", subject.storyCn));
        if (subject.promptCn) node.append(el("p", "card-cn", subject.promptCn));
        node.append(el("p", "card-en", subject.story || subject.prompt));
        node.addEventListener("click", () => {
          subject.selected = subject.selected === false;
          renderPipelineSubjects();
        });
        return node;
      }));
      wrap.append(grid);
      const actions = el("p", "file-actions");
      const redo = el("button", "", "重新展开");
      redo.type = "button";
      redo.addEventListener("click", () => plBrainstormSubjects(theme.id));
      const custom = el("button", "", "添加自定义主体");
      custom.type = "button";
      custom.addEventListener("click", () => {
        items.push({ name: "", promptCn: "", prompt: "", editing: true, selected: true, themeId: theme.id, master: false });
        renderPipelineSubjects();
      });
      actions.append(redo, " ", custom);
      wrap.append(actions);
    }
    return wrap;
  });
  box.replaceChildren(...groups);
  const anySelected = Object.values(state.pipeline.subjectsByTheme).some(
    (bucket) =>
      bucket.filter((s) => s.selected !== false && s.name && (s.prompt || s.story)).length
  );
  confirm.hidden = !anySelected;
}

async function plConfirmSubjects() {
  const run = plRun();
  const subjects = [];
  for (const bucket of Object.values(state.pipeline.subjectsByTheme)) {
    for (const subject of bucket) {
      // story 优先的新 schema 下 prompt 可缺省,有 story 就算有效主体
      if (subject.selected !== false && subject.name && (subject.prompt || subject.story)) {
        subjects.push(subject);
      }
    }
  }
  try {
    state.pipeline.run = await api(`/api/pipeline/runs/${run.runId}/subjects`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ subjects }),
    });
    renderPipeline();
    setStatus("主体与风格槽就绪,可以量产", "ok");
  } catch (err) {
    setStatus(`确认主体失败:${err.message}`, "error");
  }
}

// SLOT_STYLE_OPTIONS 已迁移到 /api/gen-slot-pools(state.slotPools)
// SLOT_COMPOSITION_OPTIONS 已迁移到 /api/gen-slot-pools(state.slotPools)
// SLOT_COLOR_OPTIONS 已迁移到 /api/gen-slot-pools(state.slotPools)

// 示例图(每画风一张,服务端懒生成):{style: url},未就绪时轮询补
async function loadStyleExamples() {
  try {
    const body = await api("/api/pipeline/style-examples");
    state.pipeline.examples = {};
    for (const item of body.examples) {
      if (item.ready) state.pipeline.examples[item.style] = item.url;
    }
    if (!body.allReady) {
      setTimeout(loadStyleExamples, 4000); // 后台还在生成,稍后刷新
    }
    renderPipelineMass();
  } catch (err) {
    setStatus(`示例图加载失败:${err.message}`, "error");
  }
}

function slotCardImage(slot) {
  const url = state.pipeline.examples && state.pipeline.examples[slot.style];
  if (!url) return el("p", "hint", "示例图生成中…");
  const img = document.createElement("img");
  img.className = "slot-example";
  img.src = url;
  img.alt = slot.style;
  img.loading = "lazy";
  img.addEventListener("click", () => openLightbox(url, slot.style));
  return img;
}

function renderPipelineMass() {
  const run = plRun();
  const card = document.getElementById("pl-mass-card");
  const slotsBox = document.getElementById("pl-slots");
  const start = document.getElementById("pl-mass-start");
  const stopButton = document.getElementById("pl-mass-stop");
  const saveButton = document.getElementById("pl-slots-save");
  const status = document.getElementById("pl-mass-status");
  if (!run || run.stage === "themes" || run.stage === "subjects") {
    card.hidden = true;
    stopPipelinePoll();
    return;
  }
  card.hidden = false;
  if (!state.pipeline.examples) loadStyleExamples();

  const running = Boolean(run.massRunning);
  const finished = run.stage === "done";
  const slots = run.styleSlots || [];

  // 槽位卡片:点选 + 删除;运行中锁定编辑
  slotsBox.replaceChildren(
    el("p", "hint", `风格槽(点卡片选中/取消,可删除或添加;每张主体各出 ${slots.length} 张):`),
    ...slots.map((slot, index) => {
      const node = el("li", slot.selected === false ? "slot-card" : "slot-card selected");
      node.append(slotCardImage(slot));
      node.append(el("p", "card-title", `${index + 1}·${slot.label || slot.style}`));
      node.addEventListener("click", () => {
        if (running) return;
        slot.selected = slot.selected === false;
        renderPipelineMass();
      });
      if (!running && !finished) {
        const actions = el("p", "file-actions");
        const remove = el("button", "danger", "删除");
        remove.type = "button";
        remove.addEventListener("click", (event) => {
          event.stopPropagation();
          slots.splice(index, 1);
          renderPipelineMass();
        });
        actions.append(remove);
        node.append(actions);
      }
      return node;
    })
  );
  slotsBox.className = "card-grid";

  // 画廊 + 自定义(运行中隐藏)
  const gallery = document.getElementById("pl-slot-gallery");
  const custom = document.getElementById("pl-slot-custom");
  gallery.hidden = running || finished || !state.pipeline.showGallery;
  custom.hidden = running || finished;
  if (!running && !finished) {
    gallery.replaceChildren(
      ...poolOptions("styles").map((term) => {
        const style = term.en;
        const label = term.cn || term.en;
        const used = slots.some((s) => s.style === style && s.selected !== false);
        const node = el("li", used ? "slot-card dimmed" : "slot-card");
        node.append(slotCardImage({ style }));
        node.append(el("p", "card-title", label));
        node.addEventListener("click", () => {
          if (used) return;
          // 构图/色调按列表轮转,保证新槽组合不与前边重复
          const comps = poolOptions("compositions");
          const colors = poolOptions("colors");
          const comp = comps[slots.length % comps.length].en;
          const color = colors[slots.length % colors.length].en;
          slots.push({ style, composition: comp, color, selected: true });
          renderPipelineMass();
        });
        return node;
      })
    );
  }

  const anySelected = slots.some((s) => s.selected !== false);
  start.hidden = running || finished || !anySelected;
  stopButton.hidden = !running;
  saveButton.hidden = running || finished;
  saveButton.disabled = !anySelected;
  status.textContent = finished
    ? `量产完成 ${run.massSummary ? `${run.massSummary.ok}/${run.massSummary.total}` : ""}${run.massError ? `( ${run.massError})` : ""}`
    : running
      ? `量产中…已可点「取消量产」,已完成的保留`
      : run.massError || "";
  renderPipelineProgress();
  if (running) startPipelinePoll();
}

async function plSaveSlots() {
  const run = plRun();
  if (!run) return;
  const slots = (run.styleSlots || [])
    .filter((s) => s.selected !== false)
    .map((s) => ({ style: s.style, composition: s.composition, color: s.color }));
  try {
    state.pipeline.run = await api(`/api/pipeline/runs/${run.runId}/slots`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ slots }),
    });
    renderPipeline();
    setStatus(`风格槽已保存(共 ${slots.length} 槽)`, "ok");
  } catch (err) {
    setStatus(`保存风格槽失败:${err.message}`, "error");
  }
}

function plAddCustomSlot() {
  const run = plRun();
  if (!run) return;
  const style = document.getElementById("pl-slot-style").value;
  const composition = document.getElementById("pl-slot-comp").value;
  const color = document.getElementById("pl-slot-color").value;
  run.styleSlots = run.styleSlots || [];
  run.styleSlots.push({ style, composition, color, selected: true });
  renderPipelineMass();
}

function plToggleSlotGallery() {
  state.pipeline.showGallery = !state.pipeline.showGallery;
  renderPipelineMass();
}

async function plStopMass() {
  const run = plRun();
  if (!run) return;
  const ok = window.confirm("取消量产?\n已生成的图保留,未开始的槽不再跑,可以随时续跑。");
  if (!ok) return;
  try {
    await api(`/api/pipeline/runs/${run.runId}/stop`, { method: "POST" });
    setStatus("正在停止,稍候…", "busy");
  } catch (err) {
    setStatus(`停止失败:${err.message}`, "error");
  }
}

function startPipelinePoll() {
  stopPipelinePoll();
  state.pipeline.pollTimer = setInterval(async () => {
    const run = plRun();
    if (!run) return stopPipelinePoll();
    try {
      const fresh = await api(`/api/pipeline/runs/${run.runId}`);
      state.pipeline.run = fresh;
      renderPipelineMass();
      if (!fresh.massRunning) {
        stopPipelinePoll();
        if (fresh.stage === "done") {
          setStatus(
            `流水线完成:${fresh.massSummary.ok}/${fresh.massSummary.total} 张,已进图库`,
            fresh.massSummary.ok ? "ok" : "error"
          );
          await loadFiles(true);
        }
      }
    } catch (err) {
      setStatus(`轮询失败:${err.message}`, "error");
    }
  }, 2000);
}

function stopPipelinePoll() {
  if (state.pipeline.pollTimer !== null) {
    clearInterval(state.pipeline.pollTimer);
    state.pipeline.pollTimer = null;
  }
}

async function plStartMass() {
  const run = plRun();
  if (!run) return;
  try {
    await api(`/api/pipeline/runs/${run.runId}/mass`, { method: "POST" });
    run.massRunning = true;
    renderPipelineMass();
    setStatus("量产中,每张十几秒,可切走再回来", "busy");
  } catch (err) {
    setStatus(`启动量产失败:${err.message}`, "error");
  }
}

function renderPipeline() {
  renderPipelineThemes();
  renderPipelineSubjects();
  renderPipelineMass();
}

// ---- 图库 ----

async function loadFiles(force = false) {
  if (state.filesLoaded && !force) return;
  try {
    const body = await api("/api/gen-files");
    state.files = body.files || [];
  } catch (err) {
    setStatus(`读取图库失败:${err.message}`, "error");
    state.files = [];
  }
  state.filesLoaded = true;
  renderFiles();
}

function renderFiles() {
  const list = document.getElementById("files-list");
  const groupsBox = document.getElementById("files-groups");
  const files = state.files || [];
  if (!files.length) {
    list.replaceChildren(el("li", "hint", "还没有生成过图片,去「生成」页跑一张"));
    groupsBox.replaceChildren();
    return;
  }
  const themed = files.filter((file) => file.theme);
  if (state.filesGroup && themed.length) {
    list.replaceChildren();
    list.hidden = true;
    const byTheme = {};
    for (const file of files) {
      const key = file.theme || "未分组";
      (byTheme[key] = byTheme[key] || []).push(file);
    }
    groupsBox.replaceChildren(
      ...Object.entries(byTheme).map(([theme, items]) => {
        const section = el("div", "file-group");
        section.append(el("h3", "", `${theme} · ${items.length} 张`));
        const grid = el("ul", "file-grid");
        grid.replaceChildren(...items.map(renderFileCard));
        section.append(grid);
        return section;
      })
    );
    return;
  }
  groupsBox.replaceChildren();
  list.hidden = false;
  list.replaceChildren(...files.map(renderFileCard));
}

function renderFileCard(file) {
  const card = el("li", "file-card");

  const thumb = document.createElement("img");
  thumb.className = "thumb";
  thumb.src = file.url;
  thumb.alt = file.name;
  thumb.loading = "lazy";
  thumb.addEventListener("click", () => openLightbox(file.url, file.name));
  card.append(thumb);

  card.append(el("p", "file-name", file.name));
  const meta =
    `${file.date} · ${(file.bytes / 1024).toFixed(0)}KB` +
    (file.width ? ` · ${file.width}×${file.height}` : "") +
    (file.subject ? ` · ${file.subject}${file.slot ? ` #${file.slot}` : ""}` : "");
  card.append(el("p", "hint", meta));

  const actions = el("p", "file-actions");
  const send = el("button", "", "送入上架");
  send.type = "button";
  send.addEventListener("click", () => sendToRun(file.name));
  const remove = el("button", "danger", "删除");
  remove.type = "button";
  remove.addEventListener("click", () => deleteGenFile(file));
  actions.append(send, " ", remove);
  card.append(actions);
  return card;
}

function toggleFilesGroup() {
  state.filesGroup = !state.filesGroup;
  document.getElementById("files-group").textContent = state.filesGroup ? "平铺显示" : "按主题分组";
  renderFiles();
}

async function deleteGenFile(file) {
  const ok = window.confirm(`删除 ${file.name}?\n文件在本机,删了不可恢复。`);
  if (!ok) return;
  try {
    await api(`/api/gen-files/${file.date}/${file.name}`, { method: "DELETE" });
    setStatus(`已删除 ${file.name}`, "ok");
  } catch (err) {
    setStatus(`删除失败:${err.message}`, "error");
  }
  await loadFiles(true);
}

// ---- 配置页子页签 ----

const CFG_TABS = {
  platform: ["cfgtab-platform", "cfgtab-platform2"],
  title: ["cfgtab-title"],
  ai: ["cfgtab-ai"],
  pools: ["cfgtab-pools"],
};

function showCfgTab(name) {
  for (const button of document.querySelectorAll(".subnav button")) {
    button.classList.toggle("active", button.dataset.cfgtab === name);
  }
  for (const ids of Object.values(CFG_TABS)) {
    for (const id of ids) {
      const node = document.getElementById(id);
      if (node) node.hidden = true;
    }
  }
  for (const id of CFG_TABS[name] || []) {
    const node = document.getElementById(id);
    if (node) node.hidden = false;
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
  loadProviders(); // 配置页的服务商表也要渲染,不依赖先进过「生成」页
  loadLogin();     // 平台登录状态同理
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
  for (const button of document.querySelectorAll(".subnav button")) {
    button.addEventListener("click", () => showCfgTab(button.dataset.cfgtab));
  }
  document.getElementById("add-category").addEventListener("click", addCategory);
  document.getElementById("apply-sku").addEventListener("click", applySku);
  document.getElementById("apply-template").addEventListener("click", applyTemplate);
  document.getElementById("refresh-history").addEventListener("click", loadHistory);
  document.getElementById("theme").addEventListener("click", toggleTheme);
  document.getElementById("gen-submit").addEventListener("click", doGenerate);
  document.getElementById("gen-prompt-save").addEventListener("click", saveCurrentPrompt);
  document.getElementById("gen-prompt").addEventListener("input", updateGenCharcount);
  renderGenExamples();
  updateGenCharcount();
  renderGenStyleChips();
  document.getElementById("ref-file").addEventListener("change", (event) => {
    const file = event.target.files && event.target.files[0];
    if (file) uploadRefImage(file);
    event.target.value = ""; // 同名文件也能重复触发 change
  });
  document.getElementById("gen-prompt-pick").addEventListener("change", (event) => {
    if (event.target.value) document.getElementById("gen-prompt").value = event.target.value;
  });
  document.getElementById("files-refresh").addEventListener("click", () => loadFiles(true));
  document.getElementById("files-group").addEventListener("click", toggleFilesGroup);
  document.getElementById("pl-start").addEventListener("click", plStart);
  document.getElementById("pl-start-free").addEventListener("click", plStart);
  document.getElementById("pl-buckets-save").addEventListener("click", saveBuckets);
  document.getElementById("pl-bucket-add").addEventListener("click", addBucket);
  document.getElementById("pl-archetypes-save").addEventListener("click", saveArchetypes);
  document.getElementById("pl-buckets").addEventListener("input", () => {
    // 输入只改 DOM,先把值同步回 state 再刷新摘要
    for (const row of document.querySelectorAll("#pl-buckets tr")) {
      const bucket = state.buckets[Number(row.dataset.index)];
      if (!bucket) continue;
      for (const input of row.querySelectorAll("input[data-field]")) {
        if (input.dataset.field === "enabled") bucket.enabled = input.checked;
        else if (input.dataset.field === "weight") bucket.weight = Number(input.value) || 0;
        else bucket[input.dataset.field] = input.value;
      }
    }
    renderBucketSummary();
  });
  for (const radio of document.querySelectorAll('input[name="pl-mode"]')) {
    radio.addEventListener("change", renderPlMode);
  }
  renderPlMode();
  document.getElementById("pl-theme-custom").addEventListener("click", plAddCustomTheme);
  document.getElementById("pl-themes-confirm").addEventListener("click", plConfirmThemes);
  document.getElementById("pl-subjects-confirm").addEventListener("click", plConfirmSubjects);
  document.getElementById("pl-mass-start").addEventListener("click", plStartMass);
  document.getElementById("pl-mass-stop").addEventListener("click", plStopMass);
  document.getElementById("pl-slots-save").addEventListener("click", plSaveSlots);
  document.getElementById("pl-slot-gallery-toggle").addEventListener("click", plToggleSlotGallery);
  document.getElementById("pl-slot-custom-add").addEventListener("click", plAddCustomSlot);
  document.getElementById("pool-add").addEventListener("click", addPoolTerm);
  document.getElementById("pool-save").addEventListener("click", saveSlotPools);
  document.getElementById("pool-reset").addEventListener("click", resetSlotPools);
  for (const radio of document.querySelectorAll('input[name="pool-kind"]')) {
    radio.addEventListener("change", renderPoolTerms);
  }
  document.getElementById("pl-seed-pick").addEventListener("change", (event) => {
    if (event.target.value) document.getElementById("pl-seed").value = event.target.value;
  });
  document.getElementById("add-provider").addEventListener("click", addProvider);
  document.getElementById("save-providers").addEventListener("click", saveProviders);
  document.getElementById("login-save").addEventListener("click", saveLogin);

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
