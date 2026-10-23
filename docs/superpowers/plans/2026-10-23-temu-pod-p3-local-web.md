# temu-pod 计划三:本地网页、配置中心与串行批次

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在计划二的命令行链路上加一层本地网页:拖图 → 串行跑完多件 → 逐条报告;配置页管理品类映射、标题规则与 SKU 数值覆盖;历史报告页读本地 SQLite。发布仍停在人工确认门。

**Architecture:** 网页服务用 **stdlib `http.server.ThreadingHTTPServer` + 原生 JS**,不引入新依赖(运行期只允许 httpx)。业务逻辑不写进 handler:`settings.py` 管配置、`batch.py` 管串行编排、`reports.py` 管落库,`web/server.py` 只做「解析请求 → 调函数 → 序列化结果」。HTTP handler 与编排逻辑可分别测试。

**Tech Stack:** Python 3.11+、uv、httpx、pytest、stdlib `http.server` / `sqlite3` / `json` / `threading`。**不新增任何依赖。**

**Spec:** `docs/superpowers/specs/2026-10-19-temu-pod-design.md` §5(使用形态)、§6(配置中心)、§10(页面与配置字段)

## Global Constraints

- 所有**业务**请求只允许打 `https://taojinchuhai.cn/api`;不访问 Temu 前台/卖家中心(红线)。
- **唯一例外**:图库上传的 OSS 预签名 PUT 打到 `taojin-prod-public-assets.oss-cn-hangzhou.aliyuncs.com`,原样使用,**不带 `Authorization` 或任何 token**。
- token、HAR、抓包内容只存本地,不得发送到第三方。
- **运行期依赖只允许 `httpx`**;本计划新增代码不得引入 FastAPI/Flask/Jinja 等任何第三方包。前端不引 CDN,离线可用。
- 提交模式固定 `REVIEW_FIRST`。代码里不得出现 `IMMEDIATE` 字面量。
- **发布门**:`publish-start` 必须由显式确认触发。网页端要求请求体里 `confirm` 字段精确等于 `"PUBLISH"`,并且服务端再做一次阶段校验;命令行仍要求 `--confirm-publish`。
- **SKU 只覆盖数值,不增删规格**。规格 id(`specId`/`goodsSkuSpecId`/`goodsSkuSpecValueId`)全部来自平台,本地不能凭空生成。
- **【JIT】前缀对所有品类默认生效**,由 `titlePrefix` 参数交给平台拼接;本地绝不往标题字符串里塞前缀。
- 违禁词表默认空;用户填了才传 `blockedWords`。
- **多张串行**:逐个图案各建一个 job(一件货),失败记录后**跳过继续**跑完剩下的。
- 代码与测试注释用中文;标识符用英文。

## 已验证事实与本计划的取舍

1. **[G] `titlePrefix` 由服务端拼接。** `tests/fixtures/title_generate.response.json` 里的真实 `titleCn` 以 `【JIT】` 开头,而请求参数是 `titlePrefix`。计划二事实 18 明确"不要在本地拼"。→ 本计划只透传参数。
2. **[L] `REVIEW_FIRST` 套图完成后 `listingStatus` 仍是 `PROCESSING`**,靠 `content="待上架"` 判定(计划二实测)。网页进度文案按 `derive_phase` 的五个阶段展示,不自创状态。
3. **[L] SKU 规格 id 来自 goods/init**:样本 `specId=3001`、`goodsSkuSpecId=111`、`goodsSkuSpecValueId=264`。→ 只做数值覆盖。
4. **[F] 标题生成响应行序与请求顺序一致**,`check_rows` 已按 `pictureNo` 集合校验。串行批次每次只传一张,天然对齐。
5. **本计划不碰模板生产**(计划四)。固定图/场景集配置项先留接口位,不做 UI。
6. **网页只监听 127.0.0.1**(`localhost`),不做鉴权——本机单用户工具。任何对外暴露都不在支持范围,README 里写明。

---

## File Structure

```
src/temu_pod/
  config.py          # 追加:DEFAULT_TITLE_PREFIX = "【JIT】"
  settings.py        # 新增:AppConfig / TitleRules / CategoryMap / SkuOverride + 读写
  reports.py         # 追加:列迁移、batches 表、batch_id
  batch.py           # 新增:串行批次编排(失败跳过)
  payload.py         # 追加:build_skus 支持数值覆盖
  pipeline.py        # 追加:title_prefix / blocked_words / sku_overrides 透传
  web/__init__.py
  web/server.py      # 新增:HTTP 服务、路由、安全闸
  web/static/index.html
  web/static/app.js
  web/static/app.css
  cli.py             # 追加:serve / batch 子命令
tests/
  test_settings.py   # 新增
  test_reports.py    # 追加:迁移与批次
  test_batch.py      # 新增
  test_web.py        # 新增:真实 HTTP 走本地端口
```

职责边界:`web/server.py` 不组装载荷、不直接调用 `cn_client`;`batch.py` 不碰 HTTP;`settings.py` 是纯数据 + SQLite。

---

### Task 1: 列迁移与批次表

**Files:**
- Modify: `src/temu_pod/reports.py`
- Test: `tests/test_reports.py`

**Interfaces:**
- Produces:
  - `ReportStore.create_batch(goods_id, preset_id, base_title, total) -> int`
  - `ReportStore.update_batch(batch_id, *, status=None, finished=None, failed=None) -> None`
  - `ReportStore.get_batch(batch_id) -> dict | None`
  - `ReportStore.list_batches(limit=20) -> list[dict]`
  - `ReportStore.create_job(..., batch_id: int | None = None) -> int`
  - `ReportStore.fail_stale_batches() -> int`(进程启动时把上次残留的 RUNNING 标 FAILED)

**批次状态**:`QUEUED → RUNNING → DONE | FAILED`。`FAILED` 表示批次整体不可用;单个图案失败只累加 `failed` 计数,不改变批次状态。

- [ ] **Step 1: 写失败测试** — 追加到 `tests/test_reports.py`

```python
def test_existing_db_gets_batch_id_column(tmp_path):
    """老库(没有 batch_id)打开后必须自动补列,不能炸。"""
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,"
        " updated_at TEXT NOT NULL, goods_id INTEGER, preset_id INTEGER, pattern_path TEXT,"
        " gallery_image_id INTEGER, picture_no TEXT, title_cn TEXT, submit_batch_no TEXT,"
        " task_id INTEGER, phase TEXT, spu_list TEXT, error TEXT)"
    )
    conn.commit()
    conn.close()

    reports = ReportStore(path)
    job_id = reports.create_job(96, 1208, "p.png", batch_id=7)
    assert reports.get_job(job_id)["batch_id"] == 7


def test_batch_progress_and_stale_recovery(tmp_path):
    reports = ReportStore(tmp_path / "r.db")
    batch_id = reports.create_batch(96, 1208, "化妆包", total=3)
    assert reports.get_batch(batch_id)["status"] == "QUEUED"

    reports.update_batch(batch_id, status="RUNNING", finished=1, failed=1)
    batch = reports.get_batch(batch_id)
    assert (batch["finished"], batch["failed"], batch["total"]) == (1, 1, 3)

    # 进程重启:上次在跑的批次不能永远停在 RUNNING
    assert reports.fail_stale_batches() == 1
    assert reports.get_batch(batch_id)["status"] == "FAILED"
```

- [ ] **Step 2: 实现迁移与批次表**

```python
_SCHEMA_V2 = """
CREATE TABLE IF NOT EXISTS batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    goods_id INTEGER,
    preset_id INTEGER,
    base_title TEXT,
    total INTEGER NOT NULL DEFAULT 0,
    finished INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'QUEUED'
);
"""


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    """CREATE TABLE IF NOT EXISTS 不会给老库补列,这里显式检查一次。"""
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
```

在 `__init__` 里:`executescript(_SCHEMA)` → `executescript(_SCHEMA_V2)` → `_ensure_column(conn, "jobs", "batch_id", "INTEGER")`。
`fail_stale_batches`:`UPDATE batches SET status='FAILED', updated_at=? WHERE status='RUNNING'` 返回 `cursor.rowcount`。

- [ ] **Step 3: 跑测试确认通过** — `uv run pytest tests/test_reports.py -q`
- [ ] **Step 4: 提交** — `git commit -m "feat: batch table and additive schema migration"`

---

### Task 2: 配置存储

**Files:**
- Modify: `src/temu_pod/config.py`(加 `DEFAULT_TITLE_PREFIX`)
- Create: `src/temu_pod/settings.py`
- Test: `tests/test_settings.py`

**Interfaces:**
- Produces:
  - `config.DEFAULT_TITLE_PREFIX = "【JIT】"`
  - `TitleRules(prefix=DEFAULT_TITLE_PREFIX, suffix="", blocked_words=())`
  - `CategoryMap(key: str, goods_id: int, preset_id: int, store_ids: tuple[int, ...] = ())`
  - `SkuOverride(goods_id: int, sku_id: int, fields: dict)` — 只允许 `SKU_OVERRIDE_FIELDS`
  - `AppConfig(title: TitleRules, categories: tuple[CategoryMap, ...], sku_overrides: tuple[SkuOverride, ...])`
  - `AppConfig.to_dict()` / `AppConfig.from_dict(data)`(容错:未知键忽略、类型错降级)
  - `SettingsStore(path).load() -> AppConfig` / `.save(AppConfig) -> None`
  - `validate_config(AppConfig) -> list[str]`(品类 key 重复、goodsId 非正、SKU 字段不在白名单)

```python
SKU_OVERRIDE_FIELDS = frozenset(
    {"supplyPrice", "costPrice", "length", "width", "height", "weight", "netWeight"}
)
```

配置以单个 JSON 文档存在 `app_config(key TEXT PRIMARY KEY, value TEXT)` 的 `key='app'` 行里;读不到时返回全默认值(`prefix="【JIT】"`、无品类、无覆盖)。**默认前缀写死在 `TitleRules`**,保证「所有品类生效」。

- [ ] **Step 1: 写失败测试**

```python
def test_defaults_use_jit_prefix_and_empty_blocked_words(tmp_path):
    config = SettingsStore(tmp_path / "s.db").load()
    assert config.title.prefix == "【JIT】"
    assert config.title.blocked_words == ()
    assert config.categories == ()


def test_round_trip(tmp_path):
    store = SettingsStore(tmp_path / "s.db")
    config = AppConfig(
        title=TitleRules(prefix="【JIT】", blocked_words=("促销", "包邮")),
        categories=(CategoryMap("地毯", 96, 1208, (1216,)),),
        sku_overrides=(SkuOverride(96, 330, {"supplyPrice": "12.5"}),),
    )
    store.save(config)
    assert store.load() == config


def test_sku_override_rejects_unknown_field():
    config = AppConfig(sku_overrides=(SkuOverride(96, 330, {"skuName": "x"}),))
    assert any("skuName" in p for p in validate_config(config))


def test_from_dict_tolerates_garbage():
    config = AppConfig.from_dict({"title": "nope", "categories": [1, 2], "sku_overrides": {}})
    assert config.title.prefix == "【JIT】"
    assert config.categories == ()
```

- [ ] **Step 2: 实现** — 注意 `load()` 只捕获 `OSError`/`ValueError`,任何损坏配置都降级为默认并**不覆盖**磁盘(下次保存才写)。
- [ ] **Step 3: 跑测试** — `uv run pytest tests/test_settings.py -q`
- [ ] **Step 4: 提交** — `git commit -m "feat: local settings store with title rules and sku overrides"`

---

### Task 3: 标题前缀与违禁词接线

**Files:**
- Modify: `src/temu_pod/pipeline.py`、`src/temu_pod/cli.py`
- Test: `tests/test_pipeline.py`

**Interfaces:**
- `run_one(..., title_prefix: str = "", blocked_words: list[str] | None = None)`
- CLI `run` 新增 `--title-prefix`(默认取 `DEFAULT_TITLE_PREFIX`)、`--blocked-word`(可重复)

关键点:**前缀只作为参数发送**,`check_rows` 仍校验 `titleCn` 非空;不本地拼接、不改 `sanitize_english`。

- [ ] **Step 1: 写失败测试**

```python
def test_run_one_sends_title_prefix_and_blocked_words(tmp_path):
    seen = {}
    client = _scripted_client([], on_title=lambda body: seen.update(body))
    run_one(
        client, ReportStore(tmp_path / "r.db"),
        goods_id=96, preset_id=1208,
        pattern_paths=[_tiny_png(tmp_path / "p.png")],
        base_title="化妆包",
        title_prefix="【JIT】",
        blocked_words=["促销"],
    )
    assert seen["titlePrefix"] == "【JIT】"
    assert seen["blockedWords"] == ["促销"]


def test_cli_run_defaults_to_jit_prefix(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(
        cli, "_make_client",
        lambda: _scripted_client([], on_title=lambda body: seen.update(body)),
    )
    cli.main(["run", "--goods-id", "96", "--preset-id", "1208",
              "--pattern", str(_tiny_png(tmp_path / "p.png")), "--base-title", "x"])
    assert seen["titlePrefix"] == "【JIT】"
```

`_scripted_client` 需加 `on_title` 回调参数(现有用例不受影响,默认 `None`)。

- [ ] **Step 2: 实现** — `run_one` 把两个参数透传给 `client.generate_titles(...)`;`_cmd_run` 用 `args.title_prefix if args.title_prefix is not None else DEFAULT_TITLE_PREFIX`,违禁词转 list。
- [ ] **Step 3: 跑测试** — `uv run pytest tests/test_pipeline.py -q`
- [ ] **Step 4: 提交** — `git commit -m "feat: send title prefix and blocked words"`

---

### Task 4: 串行批次编排

**Files:**
- Create: `src/temu_pod/batch.py`
- Modify: `src/temu_pod/cli.py`
- Test: `tests/test_batch.py`

**Interfaces:**
- Produces:
  - `BatchItem(job_id: int, pattern: Path, ok: bool, phase: str = "", error: str | None = None)`
  - `BatchResult(batch_id: int, items: list[BatchItem])`,属性 `failed`/`succeeded`
  - `run_batch(client, reports, *, goods_id, preset_id, pattern_paths, base_title, title_prefix="", blocked_words=None, store_ids=None, sku_overrides=None, on_item=None) -> BatchResult`
  - CLI `batch --goods-id --preset-id --pattern ... --base-title [--title-prefix] [--blocked-word]`

行为规定:
1. 先 `create_batch(total=len(paths))`,状态 `RUNNING`;
2. **逐个图案**调用 `run_one`(一次只传一张 → 一件货一个 task);
3. 单个失败:`run_one` 已把错误写进该 job,这里捕获 `CnError`、`BatchItem.ok=False`,**继续下一个**;
4. 结束时 `finished=len(items)`、`failed=失败数`,`status = DONE`(有失败也 DONE,批次本身跑完了);空图列表直接报错不建批次;
5. `on_item(item)` 在每件结束后回调(网页用来推进度)。

- [ ] **Step 1: 写失败测试**

```python
def test_batch_continues_after_single_failure(tmp_path):
    calls: list[str] = []
    reports = ReportStore(tmp_path / "r.db")
    client = _scripted_client(calls, fail_second_title=True)

    result = run_batch(
        client, reports,
        goods_id=96, preset_id=1208,
        pattern_paths=[_tiny_png(tmp_path / "a.png"), _tiny_png(tmp_path / "b.png")],
        base_title="x",
    )
    assert [item.ok for item in result.items] == [True, False]
    assert result.items[1].error            # 失败原因留在 item 上
    assert result.failed == 1 and result.succeeded == 2 - result.failed
    batch = reports.get_batch(result.batch_id)
    assert (batch["finished"], batch["failed"], batch["status"]) == (2, 1, "DONE")
    assert len(reports.list_jobs()) == 2   # 每张图一个 job


def test_batch_rejects_empty_input(tmp_path):
    with pytest.raises(CnError, match="至少要有一张"):
        run_batch(
            _scripted_client([]), ReportStore(tmp_path / "r.db"),
            goods_id=96, preset_id=1208, pattern_paths=[], base_title="x",
        )
    assert ReportStore(tmp_path / "r.db").list_batches() == []
```

`_scripted_client` 增加 `fail_second_title=True`:第二次标题请求返回 `success=False` 的行(用闭包计数器)。

- [ ] **Step 2: 实现** — 注意 `run_one` 内部已 `create_job`,`run_batch` 把 `batch_id` 传进去(需要给 `run_one` 加 `batch_id=None` 参数)。
- [ ] **Step 3: 跑测试** — `uv run pytest tests/test_batch.py -q`
- [ ] **Step 4: 提交** — `git commit -m "feat: serial batch runner that skips failures"`

---

### Task 5: SKU 数值覆盖

**Files:**
- Modify: `src/temu_pod/payload.py`、`src/temu_pod/pipeline.py`、`src/temu_pod/batch.py`、`src/temu_pod/settings.py`
- Test: `tests/test_payload.py`、`tests/test_settings.py`

**Interfaces:**
- `build_skus(preset, overrides: dict[int, dict] | None = None) -> list[dict]`(`overrides` 以 `sku_id` 为键)
- `check_sku_overrides(preset, overrides: dict[int, dict]) -> list[str]` — 未知 sku id、非白名单字段、非数值一律报出
- `AppConfig.sku_overrides_for(goods_id) -> dict[int, dict]`
- `run_one(..., sku_overrides: dict[int, dict] | None = None)`

规则:
- 只覆盖 `SKU_OVERRIDE_FIELDS`;
- 值保持入参原始类型(字符串/数字都可),**不做单位换算**;
- 覆盖发生在 `_reorder` **之前**,保证键序仍是固定 38 键;
- 未知 sku id → `check_sku_overrides` 报错,`run_one` 抛 `CnError`,**不静默忽略**。

- [ ] **Step 1: 写失败测试**

```python
def test_build_skus_applies_numeric_override(preset):
    skus = build_skus(preset, {330: {"supplyPrice": "12.5", "weight": "30"}})
    assert skus[0]["supplyPrice"] == "12.5"
    assert skus[0]["weight"] == "30"
    assert list(skus[0]) == SKU_KEYS          # 键序不能因覆盖而变
    assert skus[0]["skuName"] == "22cmX15cm"  # 非白名单字段不受影响


def test_check_sku_overrides_reports_unknown_id(preset):
    assert any("999" in p for p in check_sku_overrides(preset, {999: {"weight": "1"}}))
```

- [ ] **Step 2: 实现** — `payload.py` 里覆盖写成 `{**item, **{k: v for k, v in override.items() if k in SKU_OVERRIDE_FIELDS}}`(从 `settings` 导入白名单会形成循环依赖 → **白名单常量放 `payload.py`**,`settings.py` 反向导入)。
- [ ] **Step 3: 跑测试** — `uv run pytest -q`
- [ ] **Step 4: 提交** — `git commit -m "feat: numeric sku overrides"`

---

### Task 6: Web 服务骨架与只读接口

**Files:**
- Create: `src/temu_pod/web/__init__.py`、`src/temu_pod/web/server.py`、`src/temu_pod/web/static/index.html`(占位)
- Test: `tests/test_web.py`

**Interfaces:**
- `ServerContext(reports, settings, runner, static_dir, pattern_dir, client_factory)`
- `create_server(*, host="127.0.0.1", port=8765, context) -> ThreadingHTTPServer`
- 路由(只读):
  - `GET /` → `index.html`
  - `GET /static/<name>` → 白名单静态文件(`app.js` / `app.css`)
  - `GET /api/config` → `AppConfig.to_dict()`
  - `GET /api/jobs?limit=20` → `{jobs: [...]}`(每条附 `events` 数量,不含全量事件)
  - `GET /api/jobs/<id>` → `{job, events}`
  - `GET /api/batches?limit=20`、`GET /api/batches/<id>` → 批次 + 其 jobs

**安全闸**(全部在本任务实现并有测试):
- 绑定 `127.0.0.1`,拒绝 `0.0.0.0`(构造函数里断言);
- 写请求检查 `Origin`:存在且不是 `http://127.0.0.1:<port>` / `http://localhost:<port>` → 403(防本机浏览器被外部页面 CSRF);
- GET 不检查 Origin;
- 路径遍历:`/static/../..` 一律 404,只按白名单名字查表;
- `Content-Length` 上限:JSON 1 MB、图案 12 MB,超限 413;
- 任何响应都不包含 token 字段(测试里断言 JSON 文本不含 `access_token`/`Bearer`)。

- [ ] **Step 1: 写失败测试**(真实 HTTP,端口 0)

```python
@pytest.fixture
def server(tmp_path):
    context = ServerContext(
        reports=ReportStore(tmp_path / "r.db"),
        settings=SettingsStore(tmp_path / "s.db"),
        runner=_FakeRunner(),
        static_dir=STATIC_DIR,
        pattern_dir=tmp_path / "uploads",
        client_factory=lambda: _scripted_client([]),
    )
    httpd = create_server(port=0, context=context)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def test_config_route_returns_jit_default(server):
    body = httpx.get(f"{server}/api/config").json()
    assert body["title"]["prefix"] == "【JIT】"


def test_static_traversal_is_404(server):
    assert httpx.get(f"{server}/static/../server.py").status_code in (403, 404)


def test_write_from_foreign_origin_is_403(server):
    response = httpx.post(
        f"{server}/api/config",
        json={},
        headers={"Origin": "https://evil.example"},
    )
    assert response.status_code == 403


def test_responses_never_leak_tokens(server):
    assert "access_token" not in httpx.get(f"{server}/api/jobs").text
```

- [ ] **Step 2: 实现** — `BaseHTTPRequestHandler` 子类,`do_GET`/`do_POST` 分派到 `_routes` 字典;`log_message` 静音;错误统一 `{"error": "..."}` + 4xx/5xx。
- [ ] **Step 3: 跑测试** — `uv run pytest tests/test_web.py -q`
- [ ] **Step 4: 提交** — `git commit -m "feat: local web server with read-only api"`

---

### Task 7: Web 写接口 — 上传、发起批次、发布门

**Files:**
- Modify: `src/temu_pod/web/server.py`
- Test: `tests/test_web.py`

**Interfaces:**
- `POST /api/patterns?filename=<原名>` — 原始字节 body(不用 multipart,`cgi` 在 3.13 已移除)
  → `{"name": "<存储名>"}`;只接受 `.png/.jpg/.jpeg`,大小 ≤ 10 MB,文件名只取 basename
- `POST /api/runs` — `{goodsId, presetId, baseTitle, patterns: [存储名], storeIds?}` → `{"batchId": N}`;缺参数 400;`patterns` 为空 400
- `GET /api/runs/<batchId>` — 批次 + 每个 item(job 的 phase/error/pictureNo/spu)
- `POST /api/jobs/<id>/publish` — body `{"confirm": "PUBLISH"}`;不匹配 400;本地 phase 非 `WAIT_PUBLISH` 409;**平台实时二次校验**后调 `publish_and_wait`
- `BatchRunner`:`submit(batch_id)` 入队;单工作线程串行执行;`shutdown()` 等待退出

行为规定:
- 上传完成后文件落在 `pattern_dir/<uuid>-<basename>`,**保留**(报告页要能溯源);
- 发起批次后立刻返回 `batchId`,前端轮询 `/api/runs/<id>`;
- 发布调用在请求线程里同步执行(用户就点了这一下,等它跑完最直观),超时沿用 1800 s。

- [ ] **Step 1: 写失败测试**

```python
def test_upload_pattern_then_run(server, tmp_path):
    png = _tiny_png(tmp_path / "图案 1.png").read_bytes()
    name = httpx.post(
        f"{server}/api/patterns", params={"filename": "图案 1.png"}, content=png
    ).json()["name"]
    assert name.endswith("图案 1.png") and ".." not in name

    batch_id = httpx.post(
        f"{server}/api/runs",
        json={"goodsId": 96, "presetId": 1208, "baseTitle": "化妆包", "patterns": [name]},
    ).json()["batchId"]
    detail = _poll_batch(server, batch_id)
    assert detail["batch"]["status"] == "DONE"
    assert detail["items"][0]["phase"] in ("WAIT_PUBLISH", "SUCCESS")


def test_upload_rejects_wrong_suffix(server):
    response = httpx.post(f"{server}/api/patterns", params={"filename": "a.gif"}, content=b"x")
    assert response.status_code == 400


def test_publish_requires_exact_confirm(server):
    response = httpx.post(f"{server}/api/jobs/1/publish", json={"confirm": "yes"})
    assert response.status_code == 400
```

- [ ] **Step 2: 实现** — 写接口共用 Task 6 的 Origin/长度闸;`_read_json` 统一解析并限制 1 MB;发布前先 `reports.get_job`,再做本地 + 平台两道阶段检查(复用 CLI 的逻辑,抽成 `publish_guard(job, client) -> str | None`)。
- [ ] **Step 3: 跑测试** — `uv run pytest tests/test_web.py -q`
- [ ] **Step 4: 提交** — `git commit -m "feat: web write routes for upload, batch run and publish gate"`

---

### Task 8: 前端页面

**Files:**
- Create/Modify: `src/temu_pod/web/static/index.html`、`app.js`、`app.css`
- Modify: `src/temu_pod/cli.py`(加 `serve` 子命令)
- Test: 手工验收清单(本任务不写 JS 自动化测试)

**页面结构**(三个标签页,原生 JS、无框架、无 CDN):

1. **上架**:文件选择/拖放(多张)→ 品类下拉(读 `/api/config.categories`)→ 基础标题 → 「开始」;
   提交后逐条显示:文件名 / 阶段(套图中·待上架·发布中·成功·失败)/ 图片预览? (**不显示图案图**,避免额外接口)→ 每条完成后出现「发布」按钮。
   发布按钮必须弹确认框,显示 `taskId`,用户点确定后才发 `{"confirm": "PUBLISH"}`。
2. **配置**:标题前缀(默认 `【JIT】`)、违禁词(每行一个)、品类映射表(goodsId/presetId/storeIds)、SKU 覆盖表(按 goodsId + skuId,只列白名单字段)。保存调 `PUT /api/config`。
3. **历史**:`/api/batches` 列表 → 点开看每条 job 的阶段、pictureNo、SPU、错误、事件时间线。

**验收清单(手工,写进 PR/提交说明):**
- [ ] 一次拖 2 张图,两条独立 job,第二条失败时第一条的成功不受影响
- [ ] 浏览器刷新后历史页仍能看到刚才的批次
- [ ] 把违禁词填成"测试",标题里确实不出现该词
- [ ] 发布按钮不点确认不发请求(DevTools Network 核对)
- [ ] 断网时错误信息显示在对应条目上,页面不白屏
- [ ] 页面不引用任何外网资源(DevTools Network 只有 localhost)

- [ ] **Step 1: 写 `index.html` 骨架** — 三个 `<section>`,用 `hidden` 切换;`<script src="/static/app.js">`
- [ ] **Step 2: 写 `app.js`** — `fetch` 封装、轮询 `setInterval(2s)`、渲染函数;**HTML 用 `textContent` 而不是 `innerHTML`**(标题/错误信息来自平台,防 XSS)
- [ ] **Step 3: 写 `app.css`** — 单列布局,等宽字体显示日志
- [ ] **Step 4: 加 `serve` 子命令**

```python
serve = sub.add_parser("serve", help="启动本地网页")
serve.add_argument("--port", type=int, default=8765)
serve.set_defaults(func=_cmd_serve)
```

`_cmd_serve` 打印 `http://127.0.0.1:<port>`,阻塞 `serve_forever()`;`KeyboardInterrupt` 正常退出。

- [ ] **Step 5: 手工跑一遍** — `uv run python -m temu_pod serve`,完成上面 6 条验收
- [ ] **Step 6: 提交** — `git commit -m "feat: local web ui for drag, config and history"`

---

### Task 9: 真实冒烟(逐项经用户确认)

> 本任务每一条写操作都必须先在单独一条消息里得到用户明确同意。

- [ ] **Step 1: 只读检查配置** — 打开网页,确认品类映射里 goods 96 / preset 1208 / store 1216 正确;标题前缀显示 `【JIT】`。
- [ ] **Step 2: 单张真实跑** — 选 1 张图、点开始;确认打印的标题带 `【JIT】` 前缀,任务停在待发布。
- [ ] **Step 3: 渲染检查后发布(真实对外动作)** — 先报告 taskId 与渲染结论,**取得单独确认**后点发布;核对 SPU。
- [ ] **Step 4: 串行与失败隔离** — 选 2 张图,人为让第二张失败(例如临时改名成 `.gif` 会被前端拦,改用超大图或重复提交后观察),确认第一条照常完成。
- [ ] **Step 5: 记录** — 写入 `docs/superpowers/plans/2026-10-23-temu-pod-p3-notes.md`,然后提交。

---

## Review Focus

| 可能咬人的输入/条件 | 期望行为 | 覆盖 |
|---|---|---|
| 老数据库缺 `batch_id` | 自动补列,旧数据可读 | Task 1 |
| 进程在批次中途被杀 | 重启后 `RUNNING` 批次标 `FAILED`,能看到断点 | Task 1 |
| 配置 JSON 损坏 / 类型错 | 降级为默认值,不崩、不覆盖磁盘 | Task 2 |
| 标题前缀 | 只作为 `titlePrefix` 参数发送,标题字符串由平台拼 | Task 3 |
| 违禁词为空 | 传 `[]`,不传 `null` | Task 3 |
| 第 2 张图失败 | 第 1 张结果保留,第 3 张继续跑,批次最终 DONE | Task 4 |
| SKU 覆盖写了不存在的 skuId | 明确报错,不静默忽略 | Task 5 |
| SKU 覆盖字段不在白名单 | `validate_config` 报错 | Task 2、5 |
| 外部网页发起 POST | 403(Origin 检查) | Task 6 |
| `/static/../server.py` | 404 | Task 6 |
| 上传 `.gif` / 超大文件 | 400 / 413,不落盘 | Task 7 |
| 发布 body 不是 `"PUBLISH"` | 400,不发请求 | Task 7 |
| 对已成功 job 点发布 | 409/409 本地+平台两道拦 | Task 7 |
| 平台返回的标题含 HTML | `textContent` 渲染,不执行 | Task 8 |
| 网页绑定 `0.0.0.0` | 构造时断言失败 | Task 6 |

## Self-Review

- **Spec 覆盖**:§5 使用形态(拖图/串行)、§6.3 配置中心、§10.1/10.2/10.3 页面、§9「实测期人工确认」都有任务对应。
- **有意不做**:固定图与场景集 UI(计划四);模板集轮换(计划四);增删 SKU(需平台 spec 定义,未验证);外部标题模型(可选覆盖,当前不需要);失败关键词分类重试(仍缺真实错误样本)。
- **依赖方向**:`web → batch/pipeline/reports/settings → cn_client/payload`;`payload` 不导入 `settings`,白名单常量住在 `payload`。
- **风险**:网页发布在同一请求内跑完最长 30 分钟,浏览器可能先超时——前端 fetch 不设超时,服务端照常跑完,刷新历史页仍能看到结果。
