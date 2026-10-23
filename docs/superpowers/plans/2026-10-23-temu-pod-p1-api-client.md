# temu-pod 计划一:平台客户端与只读数据层

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 建立 Python 项目骨架与淘金出海 .cn 平台客户端:token 持久化与自动续期、统一响应/错误处理、`shelf/init` 与 `preset/detail` 的只读查询与解析,并提供可手动运行的 CLI 验证。

**Architecture:** 单体 Python 包 `temu_pod`。`cn_client` 只负责 HTTP/认证/错误码;`models` 只负责把平台 JSON 解析成带类型的数据类;`store` 只负责 SQLite 读写 token;`cli` 串起来。所有网络请求只打 `https://taojinchuhai.cn/api`。

**Tech Stack:** Python 3.11+、uv、httpx、pytest、stdlib `sqlite3` 与 `dataclasses`(不引入 ORM / pydantic / CLI 框架)。

**Spec:** `docs/superpowers/specs/2026-10-19-temu-pod-design.md`

## Global Constraints

- 所有请求只允许打 `https://taojinchuhai.cn/api`;不访问 Temu 前台/卖家中心(红线)。
- 本计划只包含**只读**接口(`shelf/init`、`preset/page`、`preset/detail`);任何写操作(上传、提交、发布)不在本计划内。
- token、HAR、任何抓包内容只存本地,不得发送到第三方。
- 运行期依赖只允许 `httpx`;开发依赖只允许 `pytest`。新增依赖需用户同意。
- SKU 数据一律从接口动态读取,不写死任何规格名/值(样本是"尺码",仅作测试夹具)。
- 发布模式常量固定为 `REVIEW_FIRST`(本计划只定义常量,不调用)。
- 代码与测试注释用中文;标识符用英文。

## 后续计划(本文件不展开)

- **计划二**:图案上传(`gallery/uploads`)+ 标题生成 + `shelf/task/submit`(REVIEW_FIRST)+ 轮询 + `publish-start`(人工门)+ 报告落库。
- **计划三**:本地网页(拖图页、配置页、历史报告页),包装计划二的编排。
- **计划四**:模板生产管线(场景生成、抠图/单应变换、切片 JSON、`template-test`、创建模板、模板集轮换、SKU 预览策略)。

---

## File Structure

```
E:\AI\temu-pod\
  pyproject.toml                     # 包元数据、依赖、pytest 配置
  .gitignore
  src/temu_pod/
    __init__.py                      # 版本号与应用常量
    config.py                        # 数据目录、DB 路径、平台 base_url、REVIEW_FIRST 常量
    models.py                        # Tokens / ShelfInit / PresetDetail 等数据类与解析函数
    store.py                         # SQLite: accounts 表(token 持久化)
    cn_client.py                     # CnClient / CnError / AuthRequired
    cli.py                           # python -m temu_pod login|goods
    __main__.py                      # 入口转发 cli.main
  tests/
    fixtures/
      shelf_init.response.json       # 由 _scratch 样本生成
      preset_page.response.json
      preset_detail.response.json
    test_models.py
    test_store.py
    test_client.py
    test_cli.py
```

职责边界:`cn_client` 不知道业务模型,`models` 不发请求,`store` 不碰网络,`cli` 不含业务规则。

---

### Task 1: 项目骨架

**Files:**
- Create: `pyproject.toml`
- Create: `.gitignore`
- Create: `src/temu_pod/__init__.py`
- Create: `src/temu_pod/__main__.py`
- Create: `tests/test_smoke.py`

**Interfaces:**
- Consumes: 无
- Produces: 可安装/可导入的包 `temu_pod`,`temu_pod.__version__: str`;`python -m temu_pod` 可运行。

- [ ] **Step 1: 初始化 git 仓库**

Run: `git init && git branch -M main`
Expected: `Initialized empty Git repository`

- [ ] **Step 2: 写 `pyproject.toml`**

```toml
[project]
name = "temu-pod"
version = "0.1.0"
requires-python = ">=3.11"
dependencies = ["httpx>=0.27"]

[dependency-groups]
dev = ["pytest>=8"]

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["src/temu_pod"]

[tool.pytest.ini_options]
testpaths = ["tests"]
```

- [ ] **Step 3: 写 `.gitignore`**

```
.venv/
__pycache__/
*.pyc
data/
.pytest_cache/
_scratch/*.har
```

- [ ] **Step 4: 写 `src/temu_pod/__init__.py` 与 `__main__.py`**

`__init__.py` 只含 `__version__ = "0.1.0"`。
`__main__.py` 内容为 `from temu_pod.cli import main` + `raise SystemExit(main())`(此时 `cli.py` 尚未存在,下一步的测试必须因此失败)。

- [ ] **Step 5: 写失败的冒烟测试 `tests/test_smoke.py`**

```python
from temu_pod import __version__


def test_package_importable():
    assert __version__ == "0.1.0"
```

- [ ] **Step 6: 安装并运行测试**

Run: `uv sync && uv run pytest tests/test_smoke.py -v`
Expected: PASS(1 passed)。若 `uv sync` 因缺少 `cli.py` 失败,先创建空的 `src/temu_pod/cli.py`(含 `def main(argv=None) -> int: return 0`),`__main__` 导入即可成功。

- [ ] **Step 7: 提交**

```bash
git add pyproject.toml .gitignore src/temu_pod tests/test_smoke.py
git commit -m "chore: scaffold temu_pod package"
```

---

### Task 2: Tokens 数据类与到期时间解析

**Files:**
- Create: `src/temu_pod/models.py`
- Test: `tests/test_models.py`

**Interfaces:**
- Consumes: 无
- Produces:
  - `@dataclass Tokens(access_token: str, refresh_token: str, access_expires_at: datetime | None = None, refresh_expires_at: datetime | None = None)`
  - `parse_expiry(value: object) -> datetime | None` —— 接受 ISO 8601 字符串、epoch 秒、epoch 毫秒、空值;返回 **UTC aware** datetime。
  - `tokens_from_browser_json(data: dict) -> Tokens` —— 接受浏览器 `localStorage["taojin_auth"]` 的形状(`accessToken`/`refreshToken`/`accessTokenExpiresAt`/`refreshTokenExpiresAt`),也接受 snake_case。

- [ ] **Step 1: 写失败的测试**

```python
from datetime import datetime, timezone

import pytest

from temu_pod.models import Tokens, parse_expiry, tokens_from_browser_json


def test_parse_expiry_iso():
    assert parse_expiry("2026-10-23T11:23:03Z") == datetime(2026, 10, 23, 11, 23, 3, tzinfo=timezone.utc)


def test_parse_expiry_epoch_seconds():
    assert parse_expiry(1761218583) == datetime(2026, 10, 23, 11, 23, 3, tzinfo=timezone.utc)


def test_parse_expiry_epoch_millis():
    assert parse_expiry(1761218583000) == datetime(2026, 10, 23, 11, 23, 3, tzinfo=timezone.utc)


@pytest.mark.parametrize("value", [None, "", "not-a-date"])
def test_parse_expiry_bad_values_return_none(value):
    assert parse_expiry(value) is None


def test_tokens_from_browser_json_camel_case():
    tokens = tokens_from_browser_json(
        {
            "accessToken": "a",
            "refreshToken": "r",
            "accessTokenExpiresAt": 1761218583000,
            "refreshTokenExpiresAt": "2026-11-22T11:23:03Z",
        }
    )
    assert tokens.access_token == "a"
    assert tokens.refresh_token == "r"
    assert tokens.access_expires_at == datetime(2026, 10, 23, 11, 23, 3, tzinfo=timezone.utc)


def test_tokens_from_browser_json_snake_case():
    tokens = tokens_from_browser_json({"access_token": "a", "refresh_token": "r"})
    assert tokens == Tokens("a", "r", None, None)


def test_tokens_from_browser_json_missing_token_raises():
    with pytest.raises(ValueError):
        tokens_from_browser_json({"accessToken": "", "refreshToken": "r"})
```

- [ ] **Step 2: 运行,确认失败**

Run: `uv run pytest tests/test_models.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'temu_pod.models'`

- [ ] **Step 3: 实现 `models.py` 中的 `Tokens` / `parse_expiry` / `tokens_from_browser_json`**

约定:epoch 大于 `10**11` 视为毫秒;ISO 字符串无时区时按 UTC 处理;解析失败返回 `None` 而不抛异常;缺少任一 token 时抛 `ValueError`。

- [ ] **Step 4: 运行,确认通过**

Run: `uv run pytest tests/test_models.py -v`
Expected: PASS(8 passed)

- [ ] **Step 5: 提交**

```bash
git add src/temu_pod/models.py tests/test_models.py
git commit -m "feat: add Tokens model with tolerant expiry parsing"
```

---

### Task 3: SQLite token 存储

**Files:**
- Create: `src/temu_pod/store.py`
- Create: `src/temu_pod/config.py`
- Test: `tests/test_store.py`

**Interfaces:**
- Consumes: `Tokens`(Task 2)
- Produces:
  - `config.data_dir() -> Path` —— 默认 `<仓库根>/data`,可用环境变量 `TEMU_POD_DATA_DIR` 覆盖;目录不存在时创建。
  - `config.db_path() -> Path` —— `data_dir() / "temu-pod.db"`。
  - `config.API_BASE_URL = "https://taojinchuhai.cn/api"`
  - `config.PUBLISH_MODE_REVIEW_FIRST = "REVIEW_FIRST"`
  - `class Store(path: Path)`,方法 `save_tokens(account: str, tokens: Tokens) -> None`、`load_tokens(account: str) -> Tokens | None`;构造时自动建表。

- [ ] **Step 1: 写失败的测试**

```python
from datetime import datetime, timezone

from temu_pod.models import Tokens
from temu_pod.store import Store


def test_save_and_load_roundtrip(tmp_path):
    store = Store(tmp_path / "t.db")
    tokens = Tokens("a", "r", datetime(2026, 10, 23, tzinfo=timezone.utc), None)
    store.save_tokens("default", tokens)
    loaded = store.load_tokens("default")
    assert loaded == tokens


def test_load_missing_returns_none(tmp_path):
    assert Store(tmp_path / "t.db").load_tokens("nobody") is None


def test_save_overwrites(tmp_path):
    store = Store(tmp_path / "t.db")
    store.save_tokens("default", Tokens("a1", "r1", None, None))
    store.save_tokens("default", Tokens("a2", "r2", None, None))
    loaded = store.load_tokens("default")
    assert loaded.access_token == "a2"
```

- [ ] **Step 2: 运行,确认失败**

Run: `uv run pytest tests/test_store.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'temu_pod.store'`

- [ ] **Step 3: 实现 `config.py` 与 `store.py`**

建表语句:

```sql
CREATE TABLE IF NOT EXISTS accounts (
  name TEXT PRIMARY KEY,
  access_token TEXT NOT NULL,
  refresh_token TEXT NOT NULL,
  access_expires_at TEXT,
  refresh_expires_at TEXT
)
```

到期时间以 ISO 字符串存取;`None` 存 `NULL`。`save_tokens` 用 `INSERT ... ON CONFLICT(name) DO UPDATE`。

- [ ] **Step 4: 运行,确认通过**

Run: `uv run pytest tests/test_store.py -v`
Expected: PASS(3 passed)

- [ ] **Step 5: 提交**

```bash
git add src/temu_pod/config.py src/temu_pod/store.py tests/test_store.py
git commit -m "feat: persist tokens in sqlite"
```

---

### Task 4: HTTP 客户端与统一错误处理

**Files:**
- Create: `src/temu_pod/cn_client.py`
- Test: `tests/test_client.py`

**Interfaces:**
- Consumes: `config.API_BASE_URL`(Task 3)
- Produces:
  - `class CnError(Exception)` 属性 `code: int`、`message: str`、`trace_id: str | None`
  - `class AuthRequired(CnError)`
  - `class CnClient(base_url: str = API_BASE_URL, http: httpx.Client | None = None, tokens: Tokens | None = None, on_tokens: Callable[[Tokens], None] | None = None)`
  - `CnClient.request(method: str, path: str, *, params: dict | None = None, json: dict | None = None) -> object` —— 返回响应里的 `data`;失败抛 `CnError`/`AuthRequired`。
  - `CnClient.close() -> None`

- [ ] **Step 1: 写失败的测试**

```python
import httpx
import pytest

from temu_pod.cn_client import CnClient, CnError


def make_client(handler):
    return CnClient(http=httpx.Client(transport=httpx.MockTransport(handler)), tokens=None)


def test_returns_data_on_success():
    def handler(request):
        return httpx.Response(200, json={"code": 0, "message": "success", "data": {"x": 1}})

    assert make_client(handler).request("GET", "/ping") == {"x": 1}


def test_nonzero_code_raises():
    def handler(request):
        return httpx.Response(
            200,
            json={"code": 40001, "message": "参数错误", "traceId": "t1", "data": None},
        )

    with pytest.raises(CnError) as exc:
        make_client(handler).request("GET", "/ping")
    assert exc.value.code == 40001
    assert exc.value.trace_id == "t1"
    assert "参数错误" in str(exc.value)


def test_http_error_raises():
    def handler(request):
        return httpx.Response(500, text="oops")

    with pytest.raises(CnError) as exc:
        make_client(handler).request("GET", "/ping")
    assert exc.value.code == 500


def test_non_json_body_raises_clear_error():
    def handler(request):
        return httpx.Response(200, text="<html>gateway</html>")

    with pytest.raises(CnError) as exc:
        make_client(handler).request("GET", "/ping")
    assert "非 JSON" in str(exc.value)


def test_sends_bearer_when_tokens_present():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("Authorization")
        return httpx.Response(200, json={"code": 0, "data": {}})

    from temu_pod.models import Tokens

    CnClient(
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        tokens=Tokens("tok", "ref"),
    ).request("GET", "/ping")
    assert seen["auth"] == "Bearer tok"
```

- [ ] **Step 2: 运行,确认失败**

Run: `uv run pytest tests/test_client.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'temu_pod.cn_client'`

- [ ] **Step 3: 实现 `cn_client.py`(仅 Task 4 部分)**

`request` 流程:发请求 → 若 `status_code >= 400` 抛 `CnError(code=status)` → 若 body 不是 JSON 抛 `CnError(code=status, message="响应非 JSON")` → 若 `code != 0` 抛 `CnError(code, message, traceId)` → 返回 `data`。超时用 `httpx.Timeout(60.0)`。

- [ ] **Step 4: 运行,确认通过**

Run: `uv run pytest tests/test_client.py -v`
Expected: PASS(5 passed)

- [ ] **Step 5: 提交**

```bash
git add src/temu_pod/cn_client.py tests/test_client.py
git commit -m "feat: add api client with envelope and error handling"
```

---

### Task 5: token 续期(401 重试 + 到期前主动刷新)

**Files:**
- Modify: `src/temu_pod/cn_client.py`
- Test: `tests/test_client.py`(追加)

**Interfaces:**
- Consumes: Task 4 的 `CnClient`
- Produces:
  - `CnClient.refresh() -> Tokens` —— `POST /auth/refresh {"refreshToken": ...}`,解析 `data` 里的 token(字段名与登录一致,见下),回调 `on_tokens`。
  - `request()` 增强:无 token 的写请求 → `AuthRequired`;`access_expires_at` 距今 < 60 秒 → 先 `refresh()`;收到 401 → `refresh()` 一次后重试一次;refresh 失败 → `AuthRequired`。

- [ ] **Step 1: 写失败的测试(追加到 `tests/test_client.py`)**

```python
from datetime import datetime, timedelta, timezone

from temu_pod.cn_client import AuthRequired
from temu_pod.models import Tokens


def _ok(data=None):
    return httpx.Response(200, json={"code": 0, "message": "success", "data": data or {}})


def test_401_triggers_refresh_and_retry():
    calls = []

    def handler(request):
        calls.append((request.url.path, request.headers.get("Authorization")))
        if request.url.path.endswith("/auth/refresh"):
            return _ok({"accessToken": "new", "refreshToken": "r2"})
        if request.headers.get("Authorization") == "Bearer new":
            return _ok({"ok": True})
        return httpx.Response(401, json={"code": 401, "message": "unauthorized"})

    saved = []
    client = CnClient(
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        tokens=Tokens("old", "r1"),
        on_tokens=saved.append,
    )
    assert client.request("GET", "/x") == {"ok": True}
    assert [c[0] for c in calls] == ["/api/x", "/api/auth/refresh", "/api/x"]
    assert saved[-1].access_token == "new"


def test_refresh_failure_raises_auth_required():
    def handler(request):
        if request.url.path.endswith("/auth/refresh"):
            return httpx.Response(401, json={"code": 401})
        return httpx.Response(401, json={"code": 401})

    client = CnClient(
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        tokens=Tokens("old", "r1"),
    )
    with pytest.raises(AuthRequired):
        client.request("GET", "/x")


def test_no_refresh_loop_when_refresh_itself_401s():
    count = {"n": 0}

    def handler(request):
        count["n"] += 1
        return httpx.Response(401, json={"code": 401})

    client = CnClient(
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        tokens=Tokens("old", "r1"),
    )
    with pytest.raises(AuthRequired):
        client.request("GET", "/x")
    assert count["n"] <= 2


def test_expired_token_refreshes_before_request():
    seen = []

    def handler(request):
        if request.url.path.endswith("/auth/refresh"):
            return _ok({"accessToken": "fresh", "refreshToken": "r2"})
        seen.append(request.headers.get("Authorization"))
        return _ok({})

    client = CnClient(
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        tokens=Tokens("stale", "r1", datetime.now(timezone.utc) - timedelta(minutes=1), None),
    )
    client.request("GET", "/x")
    assert seen == ["Bearer fresh"]


def test_write_request_without_tokens_raises_auth_required():
    def handler(request):
        return _ok({})

    client = CnClient(http=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(AuthRequired):
        client.request("POST", "/x", json={})
```

- [ ] **Step 2: 运行,确认失败**

Run: `uv run pytest tests/test_client.py -v`
Expected: 新增用例 FAIL(无 refresh 逻辑,401 直接抛 `CnError`)

- [ ] **Step 3: 实现刷新逻辑**

`refresh()` 请求体 `{"refreshToken": <refresh_token>}`;响应 `data` 按 `accessToken`/`refreshToken`/`accessTokenExpiresAt`/`refreshTokenExpiresAt` 读取(缺失项沿用旧值);成功后更新自身 tokens 并调用 `on_tokens`。`request()` 内用局部标志 `retried` 防止递归,refresh 请求本身不得再触发刷新。

- [ ] **Step 4: 运行,确认通过**

Run: `uv run pytest tests/test_client.py -v`
Expected: PASS(10 passed)

- [ ] **Step 5: 提交**

```bash
git add src/temu_pod/cn_client.py tests/test_client.py
git commit -m "feat: refresh tokens on 401 and before expiry"
```

---

### Task 6: `shelf/init` 响应解析

**Files:**
- Modify: `src/temu_pod/models.py`
- Create: `tests/fixtures/shelf_init.response.json`
- Create: `tests/test_models.py`(追加)

**Interfaces:**
- Consumes: 无(纯解析)
- Produces:
  - `@dataclass Goods(goods_id: int, title: str, category_id: int | None, category_name: str | None)`
  - `@dataclass StoreRef(store_id: int, store_name: str, platform_id: int | None)`
  - `@dataclass CategoryRef(category_id: int, name: str, path: str, path_ids: str)`
  - `@dataclass TemplateImageRef(image_type: str, slice_index: int, image_source: str, need_mockup: bool, sku_key: str | None, spec_name: str | None, spec_value: str | None)`
  - `@dataclass MockupTemplateRef(template_id: int, template_name: str, owner_type: str, images: list[TemplateImageRef])`
  - `@dataclass SkuValueRef(id: int, spec_value: str)`
  - `@dataclass SkuSpecRef(id: int, spec_name: str, values: list[SkuValueRef])`
  - `@dataclass SkuRef(id: int, sku_name: str, supply_price: float | None, length: float | None, width: float | None, height: float | None, weight: float | None)`
  - `@dataclass SkuConfig(spec_columns: list[str], specs: list[SkuSpecRef], skus: list[SkuRef])`
  - `@dataclass ShelfInit(goods: Goods, stores: list[StoreRef], category: CategoryRef | None, mockup_templates: list[MockupTemplateRef], sku: SkuConfig)`
  - `parse_shelf_init(data: dict) -> ShelfInit`

- [ ] **Step 1: 生成夹具(从已抓的真实样本)**

Run:
```bash
python -I -c "import json;d=json.load(open('_scratch/taojin-cn-demo/extract/shelf_init.json',encoding='utf-8'));json.dump(json.loads(d['response']),open('tests/fixtures/shelf_init.response.json','w',encoding='utf-8'),ensure_ascii=False,indent=1)"
```
Expected: 生成约 1 万行的 JSON,`data.goods.goodsId == 96`。

- [ ] **Step 2: 写失败的测试(追加到 `tests/test_models.py`)**

```python
import json
from pathlib import Path

from temu_pod.models import parse_shelf_init

FIXTURES = Path(__file__).parent / "fixtures"


def _load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_parse_shelf_init_goods_and_store():
    parsed = parse_shelf_init(_load("shelf_init.response.json"))
    assert parsed.goods.goods_id == 96
    assert parsed.goods.category_name == "化妆包"
    assert parsed.stores[0].store_id == 1216


def test_parse_shelf_init_templates():
    parsed = parse_shelf_init(_load("shelf_init.response.json"))
    assert len(parsed.mockup_templates) == 1
    template = parsed.mockup_templates[0]
    assert template.template_id == 2000
    assert len(template.images) == 9
    sku_previews = [i for i in template.images if i.image_type == "SKU_PREVIEW"]
    assert sku_previews[0].sku_key == "SPEC:111:264"
    assert sku_previews[0].spec_value == "22cmX15cm"


def test_parse_shelf_init_skus():
    parsed = parse_shelf_init(_load("shelf_init.response.json"))
    assert parsed.sku.spec_columns == ["尺码"]
    assert parsed.sku.specs[0].values[0].spec_value == "22cmX15cm"
    assert parsed.sku.skus[0].id == 330
    assert parsed.sku.skus[0].supply_price == 3.0
    assert parsed.sku.skus[0].weight == 28.0


def test_parse_shelf_init_tolerates_missing_sections():
    minimal = {"goods": {"goodsId": 1, "goodsTitle": "x"}}
    parsed = parse_shelf_init(minimal)
    assert parsed.stores == []
    assert parsed.mockup_templates == []
    assert parsed.sku.spec_columns == []
    assert parsed.category is None
```

- [ ] **Step 3: 运行,确认失败**

Run: `uv run pytest tests/test_models.py -v -k shelf_init`
Expected: FAIL — `ImportError: cannot import name 'parse_shelf_init'`

- [ ] **Step 4: 实现数据类与 `parse_shelf_init`**

约定:所有数字字段用 `_to_float` 容错(空串/`None` → `None`);缺 key 一律返回空列表/`None`,不抛异常;`category` 缺失或为 `null` 时为 `None`。

- [ ] **Step 5: 运行,确认通过**

Run: `uv run pytest tests/test_models.py -v`
Expected: PASS

- [ ] **Step 6: 提交**

```bash
git add src/temu_pod/models.py tests/test_models.py tests/fixtures/shelf_init.response.json
git commit -m "feat: parse shelf init response"
```

---

### Task 7: `preset/page` 与 `preset/detail` 解析

**Files:**
- Modify: `src/temu_pod/models.py`
- Create: `tests/fixtures/preset_page.response.json`、`tests/fixtures/preset_detail.response.json`
- Test: `tests/test_models.py`(追加)

**Interfaces:**
- Consumes: `StoreRef`、`CategoryRef`(Task 6)
- Produces:
  - `@dataclass PresetSummary(preset_id: int, preset_name: str, update_time: str | None)`
  - `parse_preset_page(data: dict) -> list[PresetSummary]`
  - `@dataclass PresetDetail(preset_id: int, preset_name: str, save_scopes: list[str], store_ids: list[int], category: CategoryRef | None, sku_count: int)`
  - `parse_preset_detail(data: dict) -> PresetDetail`

- [ ] **Step 1: 生成夹具**

Run:
```bash
python -I -c "import json;[json.dump(json.loads(json.load(open(f'_scratch/taojin-cn-demo/extract/{n}.json',encoding='utf-8'))['response']),open(f'tests/fixtures/{n}.response.json','w',encoding='utf-8'),ensure_ascii=False,indent=1) for n in ('preset_page','preset_detail')]"
```
Expected: 两个夹具文件生成。

- [ ] **Step 2: 写失败的测试(追加)**

```python
from temu_pod.models import parse_preset_detail, parse_preset_page


def test_parse_preset_page():
    presets = parse_preset_page(_load("preset_page.response.json"))
    assert presets
    assert all(p.preset_id > 0 for p in presets)


def test_parse_preset_detail():
    detail = parse_preset_detail(_load("preset_detail.response.json"))
    assert detail.preset_id == 1208
    assert detail.save_scopes == ["STORE", "CATEGORY", "ATTRIBUTE", "SKU"]
    assert detail.store_ids == [1216]
    assert detail.category.category_id == 19669
    assert detail.sku_count == 1


def test_parse_preset_detail_tolerates_nulls():
    detail = parse_preset_detail({"presetId": 1, "presetName": "x"})
    assert detail.store_ids == []
    assert detail.category is None
    assert detail.sku_count == 0
```

- [ ] **Step 3: 运行,确认失败**

Run: `uv run pytest tests/test_models.py -v -k preset`
Expected: FAIL — `ImportError`

- [ ] **Step 4: 实现两个解析函数与数据类**

`parse_preset_page` 从 `data.records` 取;`parse_preset_detail` 从 `storeSnapshot.storeIds`、`categorySnapshot`、`skuSnapshot.skus` 取,全部容错。

- [ ] **Step 5: 运行,确认通过**

Run: `uv run pytest tests/test_models.py -v`
Expected: PASS

- [ ] **Step 6: 提交**

```bash
git add src/temu_pod/models.py tests/test_models.py tests/fixtures
git commit -m "feat: parse preset page and detail"
```

---

### Task 8: 客户端只读方法

**Files:**
- Modify: `src/temu_pod/cn_client.py`
- Test: `tests/test_client.py`(追加)

**Interfaces:**
- Consumes: `CnClient.request`(Task 5)、`parse_shelf_init`/`parse_preset_page`/`parse_preset_detail`(Task 6/7)
- Produces:
  - `CnClient.get_shelf_init(goods_id: int) -> ShelfInit`
  - `CnClient.list_presets(goods_id: int, page_no: int = 1, page_size: int = 20) -> list[PresetSummary]`
  - `CnClient.get_preset_detail(preset_id: int, goods_id: int) -> PresetDetail`

- [ ] **Step 1: 写失败的测试(追加)**

```python
import json
from pathlib import Path

FIXTURES = Path(__file__).parent / "fixtures"


def _fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_get_shelf_init_hits_expected_url():
    requested = {}

    def handler(request):
        requested["url"] = str(request.url)
        return httpx.Response(200, json=_fixture("shelf_init.response.json"))

    parsed = CnClient(http=httpx.Client(transport=httpx.MockTransport(handler))).get_shelf_init(96)
    assert parsed.goods.goods_id == 96
    assert requested["url"] == "https://taojinchuhai.cn/api/merchant/selection/shelf/init?goodsId=96"


def test_list_presets_passes_paging():
    requested = {}

    def handler(request):
        requested["url"] = str(request.url)
        return httpx.Response(200, json=_fixture("preset_page.response.json"))

    CnClient(http=httpx.Client(transport=httpx.MockTransport(handler))).list_presets(96, page_no=2, page_size=5)
    assert "pageNo=2" in requested["url"]
    assert "pageSize=5" in requested["url"]


def test_get_preset_detail_passes_both_ids():
    requested = {}

    def handler(request):
        requested["url"] = str(request.url)
        return httpx.Response(200, json=_fixture("preset_detail.response.json"))

    detail = CnClient(http=httpx.Client(transport=httpx.MockTransport(handler))).get_preset_detail(1208, 96)
    assert detail.preset_id == 1208
    assert "presetId=1208" in requested["url"]
    assert "goodsId=96" in requested["url"]
```

- [ ] **Step 2: 运行,确认失败**

Run: `uv run pytest tests/test_client.py -v -k "shelf_init or presets or preset_detail"`
Expected: FAIL — `AttributeError`

- [ ] **Step 3: 实现三个方法**

路径:`GET /merchant/selection/shelf/init`、`GET /merchant/selection/shelf/preset/page`、`GET /merchant/selection/shelf/preset/detail`。

- [ ] **Step 4: 运行,确认通过**

Run: `uv run pytest tests/test_client.py -v`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add src/temu_pod/cn_client.py tests/test_client.py
git commit -m "feat: add read-only selection endpoints"
```

---

### Task 9: CLI `login` 与 `goods`

**Files:**
- Modify: `src/temu_pod/cli.py`(替换 Task 1 的占位实现)
- Test: `tests/test_cli.py`

**Interfaces:**
- Consumes: `Store`、`CnClient`、`tokens_from_browser_json`
- Produces:
  - `cli.main(argv: list[str] | None = None) -> int`
  - 子命令 `login --token-json <path>`:读取浏览器导出的 `taojin_auth` JSON,存入 `Store`(账号名 `default`)。
  - 子命令 `goods <goods_id> [--preset-id N]`:打印商品标题、类目路径、店铺、模板列表(名称 + 各类图片数量)、SKU 列与取值、preset 信息(若给了 `--preset-id`)。

- [ ] **Step 1: 写失败的测试**

```python
import json

from temu_pod import cli


def test_login_saves_tokens(tmp_path, monkeypatch):
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    token_file = tmp_path / "tok.json"
    token_file.write_text(
        json.dumps({"accessToken": "a", "refreshToken": "r"}), encoding="utf-8"
    )
    assert cli.main(["login", "--token-json", str(token_file)]) == 0

    from temu_pod.store import Store

    assert Store(tmp_path / "temu-pod.db").load_tokens("default").access_token == "a"


def test_goods_prints_summary(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    from temu_pod.models import Goods, ShelfInit, SkuConfig

    fake = ShelfInit(
        goods=Goods(96, "测试商品", 161, "化妆包"),
        stores=[],
        category=None,
        mockup_templates=[],
        sku=SkuConfig(["尺码"], [], []),
    )
    monkeypatch.setattr(cli, "_make_client", lambda: type("C", (), {"get_shelf_init": lambda self, gid: fake})())
    assert cli.main(["goods", "96"]) == 0
    out = capsys.readouterr().out
    assert "测试商品" in out
    assert "尺码" in out
```

- [ ] **Step 2: 运行,确认失败**

Run: `uv run pytest tests/test_cli.py -v`
Expected: FAIL — `cli.main` 不存在或不支持子命令

- [ ] **Step 3: 实现 `cli.py`**

用 `argparse`。`login` 输出 `已保存 token(account=default)`;`goods` 用纯文本分级缩进输出。`_make_client()` 从 `Store` 读取 `default` 账号的 token 构造 `CnClient`,并把刷新后的 token 写回 `Store`。

- [ ] **Step 4: 运行,确认通过**

Run: `uv run pytest tests/test_cli.py -v` 以及 `uv run pytest -v`
Expected: 全部 PASS

- [ ] **Step 5: 提交**

```bash
git add src/temu_pod/cli.py src/temu_pod/__main__.py tests/test_cli.py
git commit -m "feat: add login and goods cli commands"
```

---

### Task 10: 真实接口只读冒烟(需用户提供 token)

**Files:** 无代码改动

**Interfaces:**
- Consumes: Task 9 的 CLI
- Produces: 一次真实只读查询的确认结论

- [ ] **Step 1: 让用户导出 token**

指导用户:浏览器登录 `taojinchuhai.cn` → DevTools Console → `localStorage.getItem("taojin_auth")` → 把整段 JSON 存为本地文件(不通过聊天发送)。

- [ ] **Step 2: 导入并查询**

Run: `uv run python -m temu_pod login --token-json <用户给的文件路径> && uv run python -m temu_pod goods 96`
Expected: 打印出与夹具一致的 商品 96 / Store 1216 / 模板 2000 及其 9 张图 / SKU 规格"尺码 22cmX15cm"。

- [ ] **Step 3: 记录结论**

把"实际返回与夹具的差异"写进 `docs/superpowers/plans/2026-10-23-temu-pod-p1-notes.md`(若无差异,也写明日期与结论)。此步无 git 提交要求(该文件可随后续提交)。

---

## Review Focus

| 可能咬人的输入/条件 | 期望行为 | 覆盖任务 |
|---|---|---|
| `accessTokenExpiresAt` 是毫秒数 / 秒数 / ISO 串 / 空 | 都能正确解析;到期前主动刷新 | Task 2、Task 5 |
| 续期接口自身返回 401 或 `code!=0` | 抛 `AuthRequired`,不无限重试 | Task 5 |
| HTTP 200 但 `code != 0` | 抛 `CnError` 并带上服务端 message 与 traceId | Task 4 |
| 网关返回 HTML 而非 JSON | 抛带"非 JSON"字样的 `CnError`,不崩溃 | Task 4 |
| `shelf/init` 里模板为空、SKU 多规格、字段为 null | 解析不抛异常,返回空集合 | Task 6、Task 7 |

## Self-Review

- **Spec 覆盖**:本计划对应 spec §3.1(认证)、§3.2 前两跳(init/preset)、§6 模块 1 与 3 的只读部分、§11.1(只读实测)。§7 模板管线、§8 后段提交/发布属计划二/四,已在"后续计划"标明。
- **类型一致性**:`Tokens`/`Store`/`ShelfInit` 在后续任务中引用名称与 Task 2/3/6 定义一致;`on_tokens` 回调签名在 Task 4 定义、Task 5 使用一致。
- **未决项**:密码登录接口字段未知,本计划故意不实现,仅支持 token 粘贴——与 spec §10 的"可选"一致。
