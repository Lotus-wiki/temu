# temu-pod 计划二:图案上传、标题、提交与发布编排

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在计划一的只读客户端之上,做出完整的单件上架链路:图案入图库 → AI 标题 → 组装 `shelf/task/submit` 载荷(`REVIEW_FIRST`)→ 轮询套图 → 人工门确认后 `publish-start` → 轮询上架结果 → 落库报告。

**Architecture:** 网络方法继续放在 `cn_client`(与计划一一致);**载荷组装是纯函数**放 `payload.py`,不碰网络、可用真实样本逐字节比对;任务阶段判定放 `tasks.py`(纯函数);`pipeline.py` 只做编排;`reports.py` 落 SQLite。提交后永不自动发布——`publish-start` 必须显式传 `--confirm-publish`。

**Tech Stack:** Python 3.11+、uv、httpx、pytest、stdlib `sqlite3` 与 `dataclasses`(不引入 ORM / pydantic / CLI 框架)。

**Spec:** `docs/superpowers/specs/2026-10-19-temu-pod-design.md`

## Global Constraints

- 所有**业务**请求只允许打 `https://taojinchuhai.cn/api`;不访问 Temu 前台/卖家中心(红线)。
- **唯一例外**:图库上传的 OSS 预签名 PUT 会打到 `taojin-prod-public-assets.oss-cn-hangzhou.aliyuncs.com`。该 URL 由平台下发,必须原样使用,**且不得携带 `Authorization` 头或其他 token**。
- token、HAR、任何抓包内容只存本地,不得发送到第三方。
- 运行期依赖只允许 `httpx`;开发依赖只允许 `pytest`。新增依赖需用户同意。
- SKU 数据一律从接口动态读取,不写死任何规格名/值(样本是"尺码 22cmX15cm",仅作测试夹具)。本计划做**继承**;本地覆盖留到计划三的配置页。
- 提交模式固定 `REVIEW_FIRST`。**代码里不得出现 `IMMEDIATE` 字面量**(真实抓包样本是 `IMMEDIATE`,只在测试里把样本归一化后比较)。
- `publish-start` 是真实对外动作:代码里必须由 `confirm_publish: bool = False` 参数把关,CLI 必须显式 `--confirm-publish` 才会调用。
- 首次实跑(Task 9)的每一次写调用都要用户在单独一条消息里确认。
- 代码与测试注释用中文;标识符用英文。

## 已验证的平台事实(本计划据此设计,勿再猜)

来源标记:**L** = 本次 live 只读探针实测;**G** = 真实成功提交抓包(`tests/fixtures/submit_payload.golden.json`);**F** = 反编译前端 `_scratch/taojin-cn/*.js`。

1. **[G] 提交载荷可从三份只读数据精确重建。** 以 `shelf/init` + `preset/detail` + `GET /goods/{goodsId}/detail` 为输入,重建出的 17 个顶层键(含键序)、`attributes`、`skuSpecs`、`skus`、`mockupTemplates`、`carouselOrders` 与真实成功提交**逐字节相等**,只有两处例外:`templateName`(纯展示)与 `publishMode`(本项目固定 `REVIEW_FIRST`)。
2. **[F] `templateName` 纯展示。** 前端 `oo()` 用 `y(templateName) || 模板N` 兜底;真实抓包里写的是"模板1"而 init 返回"罗尔尼化妆包",提交同样成功。
3. **[G][F] 模板对象 8 个键**:`templateId, templateKey, templateName, ownerType, sourceTemplateId, previewObjectKey, previewUrl, images`;`templateKey = f"template-{templateId}"`;模板级 `previewUrl` 固定 `""`。
4. **[G][F] 图片对象 17 个键,顺序固定**:`templateId, templateKey, imageType, imageSource, psdFileId, sliceIndex, sourceObjectKey, previewUrl, needMockup, sortNo, skuKey, goodsSkuId, goodsSkuSpecId, goodsSkuSpecValueId, specName, specValue, sceneCode`。`sceneCode` 固定 `"MOCKUP_TEMPLATE_PREVIEW"`(前端 `pl()`:官方模板无 sceneCode 时取此值)。
5. **[F] 模板内图片分组重排**:`Oi()` = 先 `CAROUSEL` 最多 `rk=10` 张、`sortNo` 重排为 `index+1`;再全部 `SKU_PREVIEW`,**保留各自原 `sortNo`**(样本里是 `0`)。不是简单照抄 init 顺序。
6. **[G] `carouselOrders`** = 各模板 images 里 `imageType=="CAROUSEL"` 的**同一对象**(不复制、不精简),顺序同模板内顺序。
7. **[G] SKU 图不走 `skus[].images`**(提交里是 `[]`);绑定靠 `skuImageBindingKeys: ["SPEC_DRAFT:SOURCE:<specId>:<valueId>", "SPEC:<specId>:<valueId>"]` 与模板里 `SKU_PREVIEW` 图的 `skuKey: "SPEC:<specId>:<valueId>"` 对上。`skus` 与 `skuSpecs.skus` 内容相同。
8. **[G] `attributes` = `preset.attributeSnapshot` 原样**,只需两处规范化:每个 attribute 缺 `valueCode` 补 `""`;`form.packageImages[]` 缺 `previewUrl` 用 `patternImagePublicBaseUrl + "/" + objectKey` 补。
9. **[G] `categorySnapshot` = `preset.categorySnapshot` 原样**。
10. **[G] `shipmentSnapshot` 来自 `GET /goods/{id}/detail`** 的 `deliveryTime/deliveryTimeText/freightNotes`,但 `deliveryTime` 要归一:详情返回 `0`(数字),成功提交里是 `null`(前端 `mv()` 就是 `||null`)。
11. **[G][F] `uploadMaterials` 三个层级**:`materialImage` = `goodsDetail.uploadMaterials` 里第一个有 `objectKey` 或 `previewUrl` 的元素投影成 `{fileId: id, objectKey, url: previewUrl||downloadUrl, fileName}`;`materialImgUrl` = 该投影的 `url`(前端 `Uu()` 还会兜底到 `packageImages[0]`);`packageImages`/`videos` = `attributes.form` 里那两个;`uploadMaterials` = `goodsDetail.uploadMaterials` 原样。**`materialImgUrl` 为空时前端直接拒绝提交**,本地也要拦。
12. **[G] `patternImages[]` 6 个键**:`{galleryImageId, fileId: null, uploadProof: null, objectKey, fileName, pictureNo}`;`fileName` 是上传时的原始文件名。
13. **[G] `titles[]` 4 个键**:`{storeId, pictureNo, titleCn, titleEn}`;`LIMIT` 模式下 `storeId` 为 `null`;`titleEn` 为字符串(中文标题时是 `""`)。
14. **[F][L] 图案上传走图库三段式,usage 是 `SELECTION_PATTERN`**(选品页 `Mg({requestNo, targetFolderId: 0, usage:"SELECTION_PATTERN", items})`;图库页才用 `GALLERY`)。`items[] = {clientItemNo, originalFileName, fileSize, contentType, width?, height?}`。
15. **[F] confirm 直接回 `pictureNo`**:`POST /merchant/gallery/uploads/confirm {galleryImageIds}` → `data.items[] = {galleryImageId, success, pictureNo, originalFileName, errorMessage}`,同时带 `successCount/failedCount`(`GalleryView` 用计数,选品页用 items)。**无需再查 `/merchant/gallery/items`**。
16. **[F] 上传节奏**:`uk=50` 张/批,OSS PUT 并发 10,重试 `cc=2` 次、退避 `500ms * 2^n`;单张印花图上限 10MB,格式 jpg/jpeg/png;前端单次最多 1000 张(`_o=1e3`)。
17. **[L] 图库配额**:`GET /merchant/gallery/storage` → `availableBytes`(本次实测 9.07GB);create 响应也带 `allowed/requestedBytes/availableBytes`。
18. **[G] 标题生成**:`POST /merchant/selection/shelf/title/generate {goodsId, titleLanguage:"ZH", patternImages:[{galleryImageId, storeId, pictureNo}], baseTitle, titlePrefix, titleSuffix, blockedWords:[]}`,前端超时 **180s**。响应 `data.rows[] = {pictureNo, titleCn, titleEn, success, errorMessage, removedBlockedWords}`,**行序与请求顺序一致**(前端按下标回填)。前端默认 `prefix=""`、`suffix=""`、`blockedWords=[]`,不要在本地拼 `【JIT】`(那是服务端/用户填的)。
19. **[F] `titleEn` 规范化**:`_u()` 把非 ASCII 全删、弯引号转直引号、连续空白并一个。ZH 模式 `titleCn` 只 `trim()`。
20. **[L] `GET /goods/{goodsId}/detail` 不带 userId 也能取到全量**(31 键,含 `sizeCharts/sizeChartGroups/skus/uploadMaterials`)。
21. **[L][F] 任务查询支持按 `taskId` 过滤**:`GET /merchant/task/page?pageNo&pageSize&tab=ALL&taskId=...&platformCodes=TEMU` 实测只回 1 条,不必全量翻页。响应 `data.tabs[] + data.page.records[]`。
22. **[L][G] 任务记录关键字段**:`taskId, goodsId, storeId, totalCount, mockupSuccessCount, publishSuccessCount, successCount, failedCount, listingStatus, tabCode, status, content, mockupTime, publishTime`。
23. **[G] 子任务**:`GET /merchant/task/publish-items?taskId&pageNo&pageSize` → `data.records[]` 含 `subTaskId, taskId, spu, status(4=成功,5=失败,2=进行中), statusText, errorMessage, previewImageObjectKey`。
24. **[F] 阶段判定与前端口径一致**(`ListingTaskView.js`):`mockup_done = total>0 && mockupSuccess>=total`;`publish_done = total>0 && publishSuccess>=total`;`failed = total>0 && failed>0 && publishSuccess+failed>=total`;`wait_publish = mockup_done && listingStatus=="WAIT_PUBLISH" && publishSuccess==0 && failed==0`。展示优先级:`SUCCESS > FAILED > WAIT_PUBLISH > PUBLISHING > MOCKUP`;`total==0` 时 → UNKNOWN。
25. **[F] `publish-start`**:`POST /merchant/task/publish-start`,body 为 `{taskId}` 或 `{subTaskIds:[...]}`;同族还有 `task/pause|resume|delete {taskId}`、`task/retry-failed {taskId}`。
26. **[G] 提交响应**:`data = {submitBatchNo, taskIds[], tasks[{taskId,taskNo,submitBatchNo,storeId,storeName,totalCount}], totalCount}`。

## 已知遗留(写进 Task 9 记录)

- 2026-10-23 研究期曾用假文件对 `POST /merchant/gallery/uploads` 做过一次**未完成的上传探针**(未 PUT、未 confirm)。它可能在平台留下 `UPLOADING` 记录;写计划时已按文件名/文件大小翻查图库 103 条记录,**未发现残留**,视为已由服务端清理。若 Task 9 中在图库看到 1234 字节的空记录,手动删除即可(本计划不自动清理)。

---

## File Structure

```
src/temu_pod/
  models.py            # 追加:UploadToken/GalleryImage/TitleRow/TaskRecord/PublishItem/GoodsDetail + 解析
  cn_client.py         # 追加:图库三段式、标题、商品详情、任务四端点、提交、OSS PUT
  payload.py           # 新增:提交载荷组装(纯函数,无网络)
  tasks.py             # 新增:阶段判定 + 轮询
  reports.py           # 新增:SQLite jobs / job_events
  pipeline.py          # 新增:单件编排
  cli.py               # 追加:run / publish / status 子命令
tests/
  test_models.py       # 追加解析器测试
  test_gallery.py
  test_titles.py
  test_payload.py
  test_tasks.py
  test_reports.py
  test_pipeline.py
```

职责边界:`payload` 不发请求、不知道 HTTP;`cn_client` 不组装载荷;`tasks` 的阶段判定是纯函数;`pipeline` 是唯一知道"下一步做什么"的地方。

---

### Task 1: 夹具入库与只读模型

**Files:**
- Create: `tests/fixtures/*.json`(已在工作区,见 Step 1)
- Modify: `src/temu_pod/models.py`
- Test: `tests/test_models.py`

**Interfaces:**
- Consumes: 计划一已有的 `_to_int` / `_to_float`
- Produces:
  - `@dataclass UploadToken(gallery_image_id: int, client_item_no: str, object_key: str, upload_url: str, headers: dict)`
  - `@dataclass GalleryImage(gallery_image_id: int, picture_no: str, object_key: str, file_name: str)`
  - `@dataclass TitleRow(picture_no: str, title_cn: str, title_en: str, success: bool, error_message: str | None)`
  - `@dataclass TaskRecord(task_id, goods_id, store_id, total_count, mockup_success_count, publish_success_count, success_count, failed_count, listing_status, tab_code, content)`
  - `@dataclass PublishItem(sub_task_id, task_id, spu, status, status_text, error_message, preview_image_object_key)`
  - `@dataclass GoodsDetail(goods_id, title, delivery_time: int | None, delivery_time_text: str | None, freight_notes: list, upload_materials: list, size_charts: list, size_chart_groups: list)`
  - `parse_upload_tokens(data) -> list[UploadToken]`
  - `parse_confirm_result(data) -> tuple[list[GalleryImage], int]`(成功图列表 + 失败数)
  - `parse_title_rows(data) -> list[TitleRow]`
  - `parse_task_page(data) -> list[TaskRecord]`
  - `parse_publish_items(data) -> list[PublishItem]`
  - `parse_goods_detail(data) -> GoodsDetail`
  - `parse_submit_result(data) -> tuple[str, list[int]]`

- [ ] **Step 1: 确认夹具齐全** — `tests/fixtures/` 应有:`shelf_init.response.json`、`preset_detail.response.json`、`preset_page.response.json`(计划一已有)+ `goods_detail.response.json`、`gallery_items.response.json`、`gallery_storage.response.json`、`task_page.response.json`、`publish_items.response.json`、`title_generate.response.json`、`submit.response.json`、`submit_payload.golden.json`。全部来自真实账号只读响应,已扫描无 token。

- [ ] **Step 2: 写失败测试** — `tests/test_models.py` 追加

```python
def test_parse_upload_tokens_reads_url_and_headers():
    tokens = parse_upload_tokens({"items": [{
        "galleryImageId": 2406805, "clientItemNo": "1-abcd",
        "objectKey": "v2/gallery/x.png",
        "uploadUrl": "https://oss.example/x.png?sig=1",
        "headers": {"Content-Type": "image/png"},
    }]})
    assert tokens[0].gallery_image_id == 2406805
    assert tokens[0].client_item_no == "1-abcd"
    assert tokens[0].upload_url.endswith("sig=1")
    assert tokens[0].headers == {"Content-Type": "image/png"}


def test_parse_confirm_result_splits_success_and_failure():
    images, failed = parse_confirm_result({"items": [
        {"galleryImageId": 1, "success": True, "pictureNo": "TJ26AAA",
         "originalFileName": "a.png"},
        {"galleryImageId": 2, "success": False, "errorMessage": "校验失败"},
    ]})
    assert [i.picture_no for i in images] == ["TJ26AAA"]
    assert images[0].file_name == "a.png"
    assert failed == 1


def test_parse_title_rows_keeps_failure_flag():
    rows = parse_title_rows(_fixture("title_generate.response.json")["data"])
    assert len(rows) == 2
    assert all(r.success and r.title_cn for r in rows)


def test_parse_task_page_reads_counts():
    tasks = parse_task_page(_fixture("task_page.response.json")["data"])
    first = tasks[0]
    assert first.task_id == 20562
    assert (first.total_count, first.mockup_success_count,
            first.publish_success_count, first.failed_count) == (2, 2, 2, 0)
    assert first.listing_status == "SUCCESS"


def test_parse_publish_items_reads_spu():
    items = parse_publish_items(_fixture("publish_items.response.json")["data"])
    assert len(items) == 2
    assert all(i.status == 4 and i.spu.isdigit() for i in items)


def test_parse_goods_detail_reads_shipment_and_materials():
    goods = parse_goods_detail(_fixture("goods_detail.response.json")["data"])
    assert goods.goods_id == 96
    assert goods.delivery_time == 0
    assert goods.delivery_time_text == "24小时发货"
    assert goods.upload_materials and goods.upload_materials[0]["objectKey"]


def test_parse_submit_result_returns_batch_and_ids():
    batch_no, task_ids = parse_submit_result(_fixture("submit.response.json")["data"])
    assert batch_no.startswith("SSB")
    assert task_ids == [20562]


def test_parsers_tolerate_missing_keys():
    assert parse_task_page({}) == []
    assert parse_publish_items({}) == []
    assert parse_title_rows({}) == []
    assert parse_upload_tokens({}) == []
    assert parse_submit_result({}) == ("", [])
```

**测试助手统一放新文件 `tests/helpers.py`**(`tests/` 没有 `__init__.py`,pytest 会把该目录加进 `sys.path`,测试里直接 `from helpers import ...`):

```python
FIXTURES = Path(__file__).parent / "fixtures"


def _fixture(name: str) -> dict:
    """读原始信封(含 code/data),不解包。"""
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def make_client(handler) -> CnClient:
    """带假 token 的客户端。写操作需要 token,tokens=None 会被 request() 拒绝。"""
    return CnClient(
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        tokens=Tokens("test-access", "test-refresh"),
    )


_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAYAAABytg0kAAAAFElEQVR4nGP8z8Dwn4GBgYGRgYEBAAz8Af8W8C4kAAAAAElFTkSuQmCC"
)


def _tiny_png(path: Path) -> Path:
    """写一张 2x2 的合法 PNG,返回路径(已校验签名与 IHDR 尺寸)。"""
    path.write_bytes(_TINY_PNG)
    return path
```

注意:`tests/test_client.py` 里现有的同名 `make_client`(带 `tokens=None`)保持不变——计划一的测试只做读操作,不受影响;新测试一律用 `helpers.make_client`。

- [ ] **Step 3: 跑测试确认失败**

Run: `uv run pytest tests/test_models.py -v`
Expected: FAIL —`ImportError: cannot import name 'parse_upload_tokens'`

- [ ] **Step 4: 在 `models.py` 实现**

要点:列表字段非 list 一律 `[]`;`success` 用 `bool(...)`;`error_message` 保留 `None`;`content` 用 `str(x or "")`。`parse_goods_detail` 的 `upload_materials` 保留原始 dict 列表(后面要原样回传)。

- [ ] **Step 5: 跑测试确认通过**

Run: `uv run pytest tests/test_models.py -v`
Expected: PASS

- [ ] **Step 6: 提交**

```bash
git add tests/fixtures tests/helpers.py src/temu_pod/models.py tests/test_models.py
git commit -m "feat: parse gallery, title, task and goods-detail responses"
```

---

### Task 2: 图库上传三段式

**Files:**
- Modify: `src/temu_pod/cn_client.py`
- Create: `src/temu_pod/gallery.py`
- Test: `tests/test_gallery.py`

**Interfaces:**
- Consumes: `UploadToken`、`GalleryImage`、`parse_upload_tokens`、`parse_confirm_result`
- Produces:
  - `CnClient.get_gallery_storage(self) -> dict`
  - `CnClient.create_gallery_uploads(self, files, request_no, folder_id=0, usage="SELECTION_PATTERN") -> tuple[bool, int, list[UploadToken]]`(返回 `(allowed, available_bytes, tokens)`)
  - `CnClient.put_to_oss(self, upload_url: str, content: bytes, headers: dict) -> None`
  - `CnClient.confirm_gallery_uploads(self, gallery_image_ids: list[int]) -> tuple[list[GalleryImage], int]`
  - `gallery.upload_patterns(client, paths: list[Path]) -> list[GalleryImage]`

- [ ] **Step 1: 写失败测试** — `tests/test_gallery.py`

```python
def test_create_uploads_uses_selection_pattern_usage():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"code": 0, "data": {
            "allowed": True, "availableBytes": 1000,
            "items": [{"galleryImageId": 1, "clientItemNo": "1-x",
                       "objectKey": "k", "uploadUrl": "https://oss.example/k",
                       "headers": {"Content-Type": "image/png"}}],
        }})

    allowed, available, tokens = make_client(handler).create_gallery_uploads(
        [{"clientItemNo": "1-x", "originalFileName": "图案 1.png",
          "fileSize": 10, "contentType": "image/png"}],
        request_no="req-1",
    )
    body = seen["body"]
    assert body["usage"] == "SELECTION_PATTERN"
    assert body["targetFolderId"] == 0
    assert body["requestNo"] == "req-1"
    assert body["items"][0]["originalFileName"] == "图案 1.png"
    assert (allowed, available) == (True, 1000)
    assert tokens[0].upload_url == "https://oss.example/k"


def test_create_uploads_reports_quota_refusal():
    def handler(request):
        return httpx.Response(200, json={"code": 0, "data": {
            "allowed": False, "requestedBytes": 500, "availableBytes": 100,
            "items": [],
        }})

    allowed, available, tokens = make_client(handler).create_gallery_uploads(
        [{"clientItemNo": "1-x", "originalFileName": "a.png",
          "fileSize": 500, "contentType": "image/png"}],
        request_no="r",
    )
    assert (allowed, available, tokens) == (False, 100, [])


def test_put_to_oss_sends_no_authorization_header():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("Authorization")
        seen["ctype"] = request.headers.get("Content-Type")
        seen["body"] = request.content
        return httpx.Response(200)

    client = CnClient(
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        tokens=Tokens("secret-token", "r1"),
    )
    client.put_to_oss("https://oss.example/k?sig=1", b"PNGDATA", {"Content-Type": "image/png"})
    assert seen["auth"] is None          # OSS 绝不能拿到我们的 token
    assert seen["ctype"] == "image/png"
    assert seen["body"] == b"PNGDATA"


def test_put_to_oss_raises_cn_error_on_non_2xx():
    client = make_client(lambda request: httpx.Response(403, text="denied"))
    with pytest.raises(CnError) as exc:
        client.put_to_oss("https://oss.example/k", b"x", {})
    assert exc.value.code == 403


def test_confirm_returns_picture_no_and_failure_count():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"code": 0, "data": {
            "successCount": 1, "failedCount": 1,
            "items": [
                {"galleryImageId": 9, "success": True, "pictureNo": "TJ26X",
                 "originalFileName": "a.png"},
                {"galleryImageId": 10, "success": False, "errorMessage": "确认失败"},
            ],
        }})

    images, failed = make_client(handler).confirm_gallery_uploads([9, 10])
    assert seen["body"] == {"galleryImageIds": [9, 10]}
    assert images[0].picture_no == "TJ26X"
    assert failed == 1


def test_upload_patterns_runs_three_steps_and_maps_names(tmp_path):
    calls = []

    def handler(request):
        calls.append(request.method)
        if request.url.path.endswith("/merchant/gallery/storage"):
            return httpx.Response(200, json={"code": 0, "data": {"availableBytes": 10**9}})
        if request.url.path.endswith("/merchant/gallery/uploads"):
            body = json.loads(request.content)
            return httpx.Response(200, json={"code": 0, "data": {
                "allowed": True, "availableBytes": 10**9,
                "items": [{"galleryImageId": 9,
                           "clientItemNo": body["items"][0]["clientItemNo"],
                           "objectKey": "k9", "uploadUrl": "https://oss.example/k9",
                           "headers": {}}],
            }})
        if request.url.host == "oss.example":
            return httpx.Response(200)
        if request.url.path.endswith("/gallery/uploads/confirm"):
            return httpx.Response(200, json={"code": 0, "data": {
                "successCount": 1, "failedCount": 0,
                "items": [{"galleryImageId": 9, "success": True, "pictureNo": "TJ26TEST",
                           "originalFileName": "a.png"}],
            }})
        raise AssertionError(request.url)

    images = upload_patterns(make_client(handler), [_tiny_png(tmp_path / "a.png")])
    assert images[0].picture_no == "TJ26TEST"
    assert images[0].file_name == "a.png"
    assert calls[0] == "GET" and calls.count("PUT") == 1


def test_upload_patterns_rejects_oversize_and_bad_suffix(tmp_path):
    big = tmp_path / "big.png"
    big.write_bytes(b"x" * (10 * 1024 * 1024 + 1))
    with pytest.raises(CnError) as exc:
        upload_patterns(make_client(lambda r: httpx.Response(200)), [big])
    assert "10MB" in str(exc.value)

    gif = tmp_path / "a.gif"
    gif.write_bytes(b"GIF89a")
    with pytest.raises(CnError):
        upload_patterns(make_client(lambda r: httpx.Response(200)), [gif])


def test_upload_patterns_stops_when_quota_insufficient(tmp_path):
    def handler(request):
        if request.url.path.endswith("/merchant/gallery/storage"):
            return httpx.Response(200, json={"code": 0, "data": {"availableBytes": 1}})
        raise AssertionError("配额不足时不应发起上传")

    with pytest.raises(CnError) as exc:
        upload_patterns(make_client(handler), [_tiny_png(tmp_path / "a.png")])
    assert "空间" in str(exc.value)
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/test_gallery.py -v`
Expected: FAIL —`AttributeError: 'CnClient' object has no attribute 'create_gallery_uploads'`

- [ ] **Step 3: 实现**

- `create_gallery_uploads`:POST `/merchant/gallery/uploads`;`allowed` 缺省按 `False` 处理(宁可停下)。
- `put_to_oss`:直接用 `self._http.put(url, content=..., headers=...)`,**不要**走 `_send`(它会加 Bearer 头并解析信封)。非 2xx 抛 `CnError(status, f"OSS 上传失败: HTTP {status}")`。
- `confirm_gallery_uploads`:POST `/merchant/gallery/uploads/confirm`;`items` 缺失时退回计数(返回空列表但 `failed` 正确)。
- `gallery.upload_patterns`:扩展名白名单 `{jpg,jpeg,png}`,≤10MB;先 `get_gallery_storage()` 比对 `availableBytes`(不够就抛,文案含"空间");每批 ≤50;`clientItemNo = f"{批次内序号}-{uuid4().hex[:8]}"`;PUT 失败重试 2 次(0.5s、1s)后计入失败;confirm 后按 `clientItemNo` 把 `pictureNo`/`originalFileName` 映射回原 `Path.name`。任一失败或返回数量不符 → 抛 `CnError`。

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/test_gallery.py -v`
Expected: PASS(8/8)

- [ ] **Step 5: 提交**

```bash
git add src/temu_pod/cn_client.py src/temu_pod/gallery.py tests/test_gallery.py
git commit -m "feat: upload pattern images to gallery via presigned OSS"
```

---

### Task 3: 标题生成

**Files:**
- Modify: `src/temu_pod/cn_client.py`
- Create: `src/temu_pod/titles.py`
- Test: `tests/test_titles.py`

**Interfaces:**
- Consumes: `TitleRow`、`GalleryImage`
- Produces:
  - `CnClient.generate_titles(self, goods_id, pattern_images, base_title, prefix="", suffix="", blocked_words=None, language="ZH") -> list[TitleRow]`(180s 超时)
  - `titles.normalize_row(row: TitleRow) -> dict`
  - `titles.check_rows(rows, expected_picture_nos) -> list[str]`(空 = 通过)

- [ ] **Step 1: 写失败测试** — `tests/test_titles.py`

```python
def test_generate_titles_posts_pattern_images_and_returns_rows():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=_fixture("title_generate.response.json"))

    rows = make_client(handler).generate_titles(
        goods_id=96,
        pattern_images=[GalleryImage(2403301, "TJ261023G222TX158AGY", "k1", "a.png")],
        base_title="1PC 化妆包",
    )
    body = seen["body"]
    assert body["goodsId"] == 96
    assert body["titleLanguage"] == "ZH"
    assert body["titlePrefix"] == "" and body["titleSuffix"] == ""
    assert body["blockedWords"] == []
    assert body["patternImages"] == [
        {"galleryImageId": 2403301, "storeId": None, "pictureNo": "TJ261023G222TX158AGY"}
    ]
    assert len(rows) == 2 and rows[0].title_cn


def test_check_rows_flags_missing_and_failed():
    ok = TitleRow("A", "标题", "", True, None)
    bad = TitleRow("B", "", "", False, "生成失败")
    assert check_rows([ok], ["A"]) == []
    assert any("B" in p for p in check_rows([ok], ["A", "B"]))
    assert any("生成失败" in p for p in check_rows([ok, bad], ["A", "B"]))
    assert any("为空" in p for p in check_rows([TitleRow("A", " ", "", True, None)], ["A"]))


def test_normalize_row_trims_chinese_and_sanitizes_english():
    row = TitleRow("A", "  中文标题  ", "Café — 杯", True, None)
    out = normalize_row(row)
    assert out["titleCn"] == "中文标题"
    assert out["titleEn"] == "Caf -"         # 非 ASCII 删除、连字符归一、空白压缩、首尾 trim
    assert out["pictureNo"] == "A"


def test_generate_titles_does_not_reorder_rows():
    def handler(request):
        return httpx.Response(200, json={"code": 0, "data": {"rows": [
            {"pictureNo": "B", "titleCn": "标题B", "success": True},
            {"pictureNo": "A", "titleCn": "标题A", "success": True},
        ]}})

    rows = make_client(handler).generate_titles(96, [
        GalleryImage(1, "A", "k", "a.png"), GalleryImage(2, "B", "k", "b.png")],
        base_title="x")
    assert [r.picture_no for r in rows] == ["B", "A"]   # 不重排,交给 check_rows 校验
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/test_titles.py -v`
Expected: FAIL —`AttributeError: ... 'generate_titles'`

- [ ] **Step 3: 实现**

- `generate_titles`:POST `/merchant/selection/shelf/title/generate`,请求级 `timeout=180.0`(用 `self._http.request(..., timeout=...)`,不改全局)。
- `check_rows`:三道检查 —— 数量一致、`pictureNo` 集合一致、每行 `success` 且 `titleCn.strip()` 非空;返回中文描述(含 pictureNo)。
- `normalize_row`:按事实 19,`titleCn` 只 `trim()`;`titleEn` 走 ASCII 规范化(非 ASCII 删除、`–—−` → `-`、弯引号 → 直引号、` ` → 空格、空白压缩)。

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/test_titles.py -v`
Expected: PASS(4/4)

- [ ] **Step 5: 提交**

```bash
git add src/temu_pod/cn_client.py src/temu_pod/titles.py tests/test_titles.py
git commit -m "feat: generate and normalize AI titles per pattern image"
```

---

### Task 4: 载荷组装 — 模板与轮播

**Files:**
- Create: `src/temu_pod/payload.py`
- Test: `tests/test_payload.py`

**Interfaces:**
- Consumes: `ShelfInit`、`MockupTemplateRef`
- Produces:
  - `build_mockup_templates(init: ShelfInit) -> list[dict]`
  - `build_carousel_orders(templates: list[dict]) -> list[dict]`
  - 常量 `MAX_CAROUSEL_PER_TEMPLATE = 10`

- [ ] **Step 1: 写失败测试** — `tests/test_payload.py`

```python
GOLDEN = json.loads((FIXTURES / "submit_payload.golden.json").read_text(encoding="utf-8"))


def _drop_volatile(obj):
    """templateName 是展示字段、publishMode 是项目固定值(样本是 IMMEDIATE),对比时忽略。"""
    if isinstance(obj, dict):
        return {k: _drop_volatile(v) for k, v in obj.items()
                if k not in ("templateName", "publishMode")}
    if isinstance(obj, list):
        return [_drop_volatile(v) for v in obj]
    return obj


def test_build_mockup_templates_matches_golden():
    init = parse_shelf_init(_fixture("shelf_init.response.json")["data"])
    assert _drop_volatile(build_mockup_templates(init)) == _drop_volatile(GOLDEN["mockupTemplates"])


def test_template_has_exactly_eight_keys_in_order():
    init = parse_shelf_init(_fixture("shelf_init.response.json")["data"])
    template = build_mockup_templates(init)[0]
    assert list(template) == ["templateId", "templateKey", "templateName", "ownerType",
                              "sourceTemplateId", "previewObjectKey", "previewUrl", "images"]
    assert template["templateKey"] == "template-2000"
    assert template["previewUrl"] == ""


def test_image_has_seventeen_keys_and_expected_scene():
    init = parse_shelf_init(_fixture("shelf_init.response.json")["data"])
    image = build_mockup_templates(init)[0]["images"][0]
    assert list(image) == ["templateId", "templateKey", "imageType", "imageSource",
                           "psdFileId", "sliceIndex", "sourceObjectKey", "previewUrl",
                           "needMockup", "sortNo", "skuKey", "goodsSkuId",
                           "goodsSkuSpecId", "goodsSkuSpecValueId", "specName",
                           "specValue", "sceneCode"]
    assert image["sceneCode"] == "MOCKUP_TEMPLATE_PREVIEW"


def test_carousel_images_get_sequential_sort_no_and_sku_preview_keeps_its_own():
    init = parse_shelf_init(_fixture("shelf_init.response.json")["data"])
    images = build_mockup_templates(init)[0]["images"]
    carousel = [i for i in images if i["imageType"] == "CAROUSEL"]
    sku_preview = [i for i in images if i["imageType"] == "SKU_PREVIEW"]
    assert [i["sortNo"] for i in carousel] == list(range(1, len(carousel) + 1))
    assert [i["sortNo"] for i in sku_preview] == [0]
    assert images[: len(carousel)] == carousel        # CAROUSEL 在前


def test_carousel_is_capped_at_ten():
    init = _init_with_images([_img("CAROUSEL", n) for n in range(1, 15)])
    template = build_mockup_templates(init)[0]
    assert len([i for i in template["images"] if i["imageType"] == "CAROUSEL"]) == 10


def test_build_carousel_orders_reuses_template_image_objects():
    init = parse_shelf_init(_fixture("shelf_init.response.json")["data"])
    templates = build_mockup_templates(init)
    orders = build_carousel_orders(templates)
    assert orders == GOLDEN["carouselOrders"]
    assert orders[0] is templates[0]["images"][0]     # 同一对象,不是副本


def test_empty_init_yields_empty_lists():
    assert build_mockup_templates(_init_with_images([])) == []
    assert build_carousel_orders([]) == []
```

助手 `_img(image_type, slice_index)`、`_init_with_images(images)`:直接构造 `ShelfInit`/`MockupTemplateRef`/`TemplateImageRef` 数据类,不读夹具。

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/test_payload.py -v`
Expected: FAIL —`ModuleNotFoundError: temu_pod.payload`

- [ ] **Step 3: 实现**

按事实 3/4/5/6:**显式按固定键序构造 dict**(不要 `dict(image)` 再补字段,键序会不对);`CAROUSEL` 先切 10 张再 `sortNo = index+1`;`SKU_PREVIEW` 原样保留;`carouselOrders` 直接引用模板内对象。

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/test_payload.py -v`
Expected: PASS(7/7)

- [ ] **Step 5: 提交**

```bash
git add src/temu_pod/payload.py tests/test_payload.py
git commit -m "feat: assemble mockup templates and carousel orders from shelf init"
```

---

### Task 5: 载荷组装 — 属性、素材、SKU 与完整提交体

**Files:**
- Modify: `src/temu_pod/payload.py`、`src/temu_pod/models.py`
- Test: `tests/test_payload.py`

**Interfaces:**
- Consumes: Task 1 的 `GoodsDetail`、`PresetDetail`、Task 4 的 builder
- Produces:
  - `build_attributes(preset, public_base_url) -> dict`
  - `build_upload_materials(goods, attributes) -> dict`
  - `build_shipment(goods) -> dict`
  - `build_skus(preset) -> list[dict]`
  - `build_sku_specs(preset, goods, skus) -> dict`
  - `build_pattern_assign_mode(preset) -> str`
  - `build_submit_payload(*, init, preset, goods, pattern_images, titles, public_base_url, store_ids=None) -> dict`
  - `validate_payload(payload) -> list[str]`

> `PresetDetail` 需扩展:计划一只有 `preset_id/preset_name/save_scopes/store_ids/category/sku_count`。本任务加四个原始快照字段 `store_snapshot/attribute_snapshot/category_snapshot/sku_snapshot`(默认 `{}`),解析函数照原样塞入。原字段保留,不动计划一的测试。

- [ ] **Step 1: 写失败测试** — `tests/test_payload.py` 追加

```python
def _build_golden_payload():
    init_data = _fixture("shelf_init.response.json")["data"]
    init = parse_shelf_init(init_data)
    preset = parse_preset_detail(_fixture("preset_detail.response.json")["data"])
    goods = parse_goods_detail(_fixture("goods_detail.response.json")["data"])
    patterns = [
        GalleryImage(2403301, "TJ261023G222TX158AGY",
                     "v2/gallery/image/user/3971/2026/10/23/dcab0207-324d-418c-887b-7d09cbee342a.png",
                     "202610230004.png"),
        GalleryImage(2403300, "TJ261023G222TX12QE4H",
                     "v2/gallery/image/user/3971/2026/10/23/a0d524d8-0ff9-4100-a201-f807894f74b3.png",
                     "202610230003.png"),
    ]
    titles = [TitleRow(r["pictureNo"], r["titleCn"], r["titleEn"], True, None)
              for r in GOLDEN["titles"]]
    return build_submit_payload(
        init=init, preset=preset, goods=goods, pattern_images=patterns,
        titles=titles, public_base_url=init_data["patternImagePublicBaseUrl"],
    )


def test_build_attributes_matches_golden():
    preset = parse_preset_detail(_fixture("preset_detail.response.json")["data"])
    attrs = build_attributes(preset, "https://taojin-prod-public-assets.oss-cn-hangzhou.aliyuncs.com")
    assert attrs == GOLDEN["attributes"]


def test_build_attributes_fills_missing_value_code():
    preset = parse_preset_detail({"attributeSnapshot": {"attributes": [{"id": "x"}]}})
    attrs = build_attributes(preset, "https://cdn")
    assert attrs["attributes"][0]["valueCode"] == ""


def test_build_upload_materials_matches_golden():
    goods = parse_goods_detail(_fixture("goods_detail.response.json")["data"])
    preset = parse_preset_detail(_fixture("preset_detail.response.json")["data"])
    attrs = build_attributes(preset, "https://taojin-prod-public-assets.oss-cn-hangzhou.aliyuncs.com")
    assert build_upload_materials(goods, attrs) == GOLDEN["uploadMaterials"]


def test_build_upload_materials_without_materials():
    goods = parse_goods_detail({"goodsId": 1, "uploadMaterials": []})
    out = build_upload_materials(goods, {"form": {"packageImages": [], "videos": []}})
    assert out["materialImage"] is None
    assert out["materialImgUrl"] == ""


def test_build_shipment_normalizes_zero_delivery_time():
    goods = parse_goods_detail(_fixture("goods_detail.response.json")["data"])
    assert goods.delivery_time == 0
    assert build_shipment(goods)["deliveryTime"] is None


def test_build_skus_clears_images_and_matches_golden():
    preset = parse_preset_detail(_fixture("preset_detail.response.json")["data"])
    skus = build_skus(preset)
    assert all(s["images"] == [] for s in skus)
    assert skus == GOLDEN["skus"]


def test_build_sku_specs_matches_golden():
    preset = parse_preset_detail(_fixture("preset_detail.response.json")["data"])
    goods = parse_goods_detail(_fixture("goods_detail.response.json")["data"])
    assert build_sku_specs(preset, goods, build_skus(preset)) == GOLDEN["skuSpecs"]


def test_full_payload_matches_golden_byte_for_byte():
    payload = _build_golden_payload()
    assert list(payload) == list(GOLDEN)                      # 键序一致
    assert _drop_volatile(payload) == _drop_volatile(GOLDEN)  # 忽略 templateName/publishMode


def test_payload_is_review_first():
    payload = _build_golden_payload()
    assert payload["publishMode"] == PUBLISH_MODE_REVIEW_FIRST
    assert "IMMEDIATE" not in json.dumps(payload, ensure_ascii=False)


def test_pattern_assign_mode_falls_back_to_limit():
    preset = parse_preset_detail({"storeSnapshot": {"storeIds": [1]}})
    assert build_pattern_assign_mode(preset) == "LIMIT"


def test_validate_payload_accepts_golden_shape():
    assert validate_payload(_build_golden_payload()) == []


def test_validate_payload_rejects_title_count_mismatch():
    payload = _build_golden_payload()
    payload["titles"] = payload["titles"][:1]
    assert any("标题数量" in p for p in validate_payload(payload))


def test_validate_payload_rejects_unknown_picture_no():
    payload = _build_golden_payload()
    payload["titles"][0]["pictureNo"] = "TJ_NOT_EXIST"
    assert any("印花图号" in p for p in validate_payload(payload))


def test_validate_payload_rejects_missing_material_image():
    payload = _build_golden_payload()
    payload["uploadMaterials"]["materialImgUrl"] = ""
    assert any("素材图" in p for p in validate_payload(payload))
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/test_payload.py -v -k "attributes or materials or shipment or skus or specs or full or review or validate or assign"`
Expected: FAIL —`ImportError: cannot import name 'build_attributes'`

- [ ] **Step 3: 实现**

- `build_attributes`:`copy.deepcopy(preset.attribute_snapshot)`;`attributes[]` 的 `valueCode` 为 `None` 或缺失时置 `""`;`form.packageImages[]` 缺 `previewUrl` 用 `public_base_url + "/" + objectKey` 补。
- `build_upload_materials`:`materialImage` 取 `goods.upload_materials` 里第一个 `objectKey` 或 `previewUrl` 非空的项,投影 `{fileId: id, objectKey, url: previewUrl or downloadUrl, fileName}`;没有则 `None`;`packageImages`/`videos` 从 `attributes["form"]` 取,缺省 `[]`;`uploadMaterials` = `goods.upload_materials` 原样。
- `build_shipment`:`deliveryTime` 的 `0/""/None` 一律 `None`。
- `build_skus`:`copy.deepcopy(preset.sku_snapshot["skus"])`,每项 `images=[]`。
- `build_sku_specs`:以 `preset.sku_snapshot["skuSpecs"]` 取 `specColumns`;**键序固定** `specColumns, skus, sizeCharts, sizeChartGroups`;`skus` 用传入的;`sizeCharts`/`sizeChartGroups` 取 `goods` 详情(`goods.size_charts/size_chart_groups`,`[]` 兜底)——前端 `pv()` 就是这么取的,`preset.skuSnapshot` 里那份不用于提交。
- `build_pattern_assign_mode`:大写等于 `UNLIMITED` 才返回它,否则 `LIMIT`(前端 `Du()`)。
- `build_submit_payload`:按事实 1 的 17 键顺序组装;`patternImages` 每项固定 6 键;`titles` 每项固定 4 键;`replacementImages: []`;`titleLanguage: "ZH"`;`publishMode` 用 `config.PUBLISH_MODE_REVIEW_FIRST`(计划一已定义,勿再写字面量);`categorySnapshot` 深拷贝 `preset.category_snapshot`;`storeIds` = 参数或 `preset.store_ids`。
- `validate_payload`:镜像前端 `Jf()` —— 标题非空、数量与印花图一致(LIMIT)、`pictureNo` 都在图案集合里、每行 `success` 且 `titleCn` 非空、`publishMode=="REVIEW_FIRST"`、`storeIds`/`mockupTemplates`/`patternImages` 非空、`materialImgUrl` 非空、`skuSpecs["skus"]` 非空。

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/test_payload.py -v`
Expected: PASS(21/21)

- [ ] **Step 5: 提交**

```bash
git add src/temu_pod/payload.py src/temu_pod/models.py tests/test_payload.py
git commit -m "feat: assemble full REVIEW_FIRST submit payload matching golden capture"
```

---

### Task 6: 任务端点、阶段判定与发布门

**Files:**
- Modify: `src/temu_pod/cn_client.py`
- Create: `src/temu_pod/tasks.py`
- Test: `tests/test_tasks.py`

**Interfaces:**
- Consumes: `TaskRecord`、`PublishItem`
- Produces:
  - `CnClient.get_task_page(self, tab="ALL", page_no=1, page_size=20, task_id=None) -> list[TaskRecord]`
  - `CnClient.get_publish_items(self, task_id, page_no=1, page_size=50) -> list[PublishItem]`
  - `CnClient.submit_task(self, payload) -> tuple[str, list[int]]`(180s 超时)
  - `CnClient.publish_start(self, *, task_id=None, sub_task_ids=None, confirm_publish=False) -> None`
  - `CnClient.retry_failed(self, task_id) -> None`
  - `CnClient.delete_task(self, task_id) -> None`
  - `tasks.PHASE_MOCKUP/PHASE_WAIT_PUBLISH/PHASE_PUBLISHING/PHASE_SUCCESS/PHASE_FAILED/PHASE_UNKNOWN`
  - `tasks.derive_phase(task) -> str`
  - `tasks.wait_for_mockup(client, task_id, timeout_s=1800, interval_s=5.0) -> TaskRecord`
  - `tasks.wait_for_publish(client, task_id, timeout_s=1800, interval_s=5.0) -> tuple[TaskRecord, list[PublishItem]]`

- [ ] **Step 1: 写失败测试** — `tests/test_tasks.py`

```python
@pytest.mark.parametrize("total,mockup,pub_ok,failed,listing,expected", [
    (10, 3, 0, 0, "PROCESSING", PHASE_MOCKUP),
    (10, 10, 0, 0, "WAIT_PUBLISH", PHASE_WAIT_PUBLISH),
    (10, 10, 4, 0, "PROCESSING", PHASE_PUBLISHING),
    (10, 10, 10, 0, "SUCCESS", PHASE_SUCCESS),
    (10, 10, 8, 2, "PROCESSING", PHASE_FAILED),
    (10, 10, 0, 10, "PROCESSING", PHASE_FAILED),
    (10, 10, 5, 3, "PROCESSING", PHASE_PUBLISHING),   # 失败+成功还没凑满
    (0, 0, 0, 0, "PROCESSING", PHASE_UNKNOWN),
])
def test_derive_phase(total, mockup, pub_ok, failed, listing, expected):
    task = _task_record(total=total, mockup=mockup, publish_ok=pub_ok,
                        failed=failed, listing=listing)
    assert derive_phase(task) == expected


def test_success_wins_over_failed_count():
    task = _task_record(total=2, mockup=2, publish_ok=2, failed=0, listing="SUCCESS")
    assert derive_phase(task) == PHASE_SUCCESS


def test_submit_task_posts_payload_and_parses_result():
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=_fixture("submit.response.json"))

    batch_no, task_ids = make_client(handler).submit_task({"goodsId": 96})
    assert seen["path"].endswith("/merchant/selection/shelf/task/submit")
    assert seen["body"] == {"goodsId": 96}
    assert (batch_no, task_ids) == ("SSB202610231123183996203", [20562])


def test_publish_start_refuses_without_confirmation():
    called = []

    def handler(request):
        called.append(request.url)
        return httpx.Response(200, json={"code": 0, "data": None})

    with pytest.raises(CnError) as exc:
        make_client(handler).publish_start(task_id=20562)
    assert "确认" in str(exc.value)
    assert called == []          # 一个请求都没打出去


def test_publish_start_sends_task_id_when_confirmed():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"code": 0, "data": None})

    make_client(handler).publish_start(task_id=20562, confirm_publish=True)
    assert seen["body"] == {"taskId": 20562}


def test_publish_start_sends_sub_task_ids_when_confirmed():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"code": 0, "data": None})

    make_client(handler).publish_start(sub_task_ids=[1, 2], confirm_publish=True)
    assert seen["body"] == {"subTaskIds": [1, 2]}


def test_get_task_page_passes_task_id_filter():
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        return httpx.Response(200, json=_fixture("task_page.response.json"))

    tasks = make_client(handler).get_task_page(task_id=20562)
    assert "taskId=20562" in seen["url"]
    assert tasks[0].task_id == 20562


def test_wait_for_mockup_polls_until_wait_publish():
    states = iter([
        [_task_record(total=2, mockup=1)],
        [_task_record(total=2, mockup=2, listing="WAIT_PUBLISH")],
    ])

    def handler(request):
        return httpx.Response(200, json={"code": 0, "data": {
            "tabs": [], "page": {"records": next(states)}}})

    task = wait_for_mockup(make_client(handler), 20562, timeout_s=5, interval_s=0.01)
    assert derive_phase(task) == PHASE_WAIT_PUBLISH


def test_wait_for_mockup_raises_on_timeout():
    def handler(request):
        return httpx.Response(200, json={"code": 0, "data": {"tabs": [], "page": {"records": []}}})

    with pytest.raises(CnError) as exc:
        wait_for_mockup(make_client(handler), 20562, timeout_s=0.05, interval_s=0.01)
    assert "超时" in str(exc.value)


def test_wait_for_publish_returns_items_on_success():
    def handler(request):
        if "publish-items" in request.url.path:
            return httpx.Response(200, json=_fixture("publish_items.response.json"))
        return httpx.Response(200, json={"code": 0, "data": {"tabs": [], "page": {"records": [
            _task_record(total=2, mockup=2, publish_ok=2, failed=0, listing="SUCCESS")]}}})

    task, items = wait_for_publish(make_client(handler), 20562, timeout_s=5, interval_s=0.01)
    assert derive_phase(task) == PHASE_SUCCESS
    assert len(items) == 2
```

测试助手放 `tests/test_tasks.py` 顶部:

```python
def _task_record(*, total=2, mockup=0, publish_ok=0, failed=0, listing="PROCESSING",
                 task_id=20562):
    return TaskRecord(
        task_id=task_id, goods_id=96, store_id=1216, total_count=total,
        mockup_success_count=mockup, publish_success_count=publish_ok,
        success_count=publish_ok, failed_count=failed,
        listing_status=listing, tab_code="ALL", content="",
    )
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/test_tasks.py -v`
Expected: FAIL —`ImportError: cannot import name 'derive_phase'`

- [ ] **Step 3: 实现**

- `derive_phase` 按事实 24 顺序判定。
- `publish_start`:未传 `confirm_publish=True` 时**先抛错,不构造请求**;`task_id` 与 `sub_task_ids` 都没传也抛错。
- 轮询:`time.monotonic()`;每轮 `get_task_page(task_id=task_id)` 取第一条;空页不算失败、继续等;超时抛 `CnError(0, f"等待任务 {task_id} 超时({timeout_s}s)")`;`wait_for_mockup` 在 `WAIT_PUBLISH/SUCCESS/FAILED` 都返回,`wait_for_publish` 在 `SUCCESS/FAILED` 返回。

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/test_tasks.py -v`
Expected: PASS(17/17:8 个参数化用例 + 9 个单测)

- [ ] **Step 5: 提交**

```bash
git add src/temu_pod/cn_client.py src/temu_pod/tasks.py tests/test_tasks.py
git commit -m "feat: task endpoints, phase derivation, polling and publish gate"
```

---

### Task 7: 报告落库

**Files:**
- Create: `src/temu_pod/reports.py`
- Test: `tests/test_reports.py`

**Interfaces:**
- Produces:
  - `ReportStore(path)`
  - `create_job(goods_id, preset_id, pattern_path) -> int`
  - `record(job_id, *, gallery_image_id=None, picture_no=None, title_cn=None, submit_batch_no=None, task_id=None, phase=None, error=None, spu_list=None)` — 只更新传入的非 `None` 字段
  - `add_event(job_id, step, detail="")`
  - `get_job(job_id) -> dict | None`
  - `list_jobs(limit=20) -> list[dict]`
  - `list_events(job_id) -> list[dict]`

`jobs` 列:`id, created_at, updated_at, goods_id, preset_id, pattern_path, gallery_image_id, picture_no, title_cn, submit_batch_no, task_id, phase, spu_list, error`(`spu_list` 存逗号分隔字符串)。

- [ ] **Step 1: 写失败测试** — `tests/test_reports.py`

```python
def test_create_and_partial_update(tmp_path):
    store = ReportStore(tmp_path / "r.db")
    job_id = store.create_job(96, 1208, "a.png")
    store.record(job_id, phase="MOCKUP")
    store.record(job_id, task_id=20562)
    job = store.get_job(job_id)
    assert job["phase"] == "MOCKUP"       # 第二次没传 phase,不能被清空
    assert job["task_id"] == 20562


def test_record_ignores_unknown_job(tmp_path):
    ReportStore(tmp_path / "r.db").record(999, phase="X")   # 不抛异常


def test_events_are_ordered(tmp_path):
    store = ReportStore(tmp_path / "r.db")
    job_id = store.create_job(96, 1208, "a.png")
    store.add_event(job_id, "upload", "1 张")
    store.add_event(job_id, "submit", "task=20562")
    assert [e["step"] for e in store.list_events(job_id)] == ["upload", "submit"]


def test_list_jobs_newest_first(tmp_path):
    store = ReportStore(tmp_path / "r.db")
    first = store.create_job(96, 1208, "a.png")
    second = store.create_job(96, 1208, "b.png")
    assert [j["id"] for j in store.list_jobs()] == [second, first]


def test_unknown_job_returns_none(tmp_path):
    assert ReportStore(tmp_path / "r.db").get_job(999) is None


def test_spu_list_roundtrip(tmp_path):
    store = ReportStore(tmp_path / "r.db")
    job_id = store.create_job(96, 1208, "a.png")
    store.record(job_id, spu_list=["54573174625", "54573174626"])
    assert store.get_job(job_id)["spu_list"] == "54573174625,54573174626"
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/test_reports.py -v`
Expected: FAIL —`ModuleNotFoundError: temu_pod.reports`

- [ ] **Step 3: 实现**

`record()`:收集非 `None` 字段(`list` 转逗号串),空则直接返回;动态拼 `UPDATE ... SET k=?, ..., updated_at=? WHERE id=?`;每次操作独立 `sqlite3.connect`,用完即关。

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/test_reports.py -v`
Expected: PASS(6/6)

- [ ] **Step 5: 提交**

```bash
git add src/temu_pod/reports.py tests/test_reports.py
git commit -m "feat: persist job reports and events in sqlite"
```

---

### Task 8: 单件编排与 CLI

**Files:**
- Create: `src/temu_pod/pipeline.py`
- Modify: `src/temu_pod/cli.py`
- Test: `tests/test_pipeline.py`、`tests/test_cli.py`

**Interfaces:**
- Produces:
  - `@dataclass RunResult(job_id, phase, task_id, publish_ready, error)`
  - `pipeline.run_one(client, reports, *, goods_id, preset_id, pattern_paths, base_title, store_ids=None) -> RunResult` — **只跑到待发布,绝不调用 publish_start**
  - `pipeline.publish_and_wait(client, reports, *, job_id, task_id, timeout_s=1800) -> tuple[TaskRecord, list[PublishItem]]`
  - CLI:`run --goods-id --preset-id --pattern(可多次) --base-title [--store-id ...]`
  - CLI:`publish --job-id --confirm-publish`
  - CLI:`status [--job-id]`

- [ ] **Step 1: 写失败测试** — `tests/test_pipeline.py`(用 `MockTransport` 串联 Task 2~6 的样例响应,助手 `_scripted_client` 放本文件)

```python
def test_run_one_stops_before_publish(tmp_path):
    calls = []
    client = _scripted_client(calls)
    reports = ReportStore(tmp_path / "r.db")

    result = run_one(client, reports, goods_id=96, preset_id=1208,
                     pattern_paths=[_tiny_png(tmp_path / "p.png")], base_title="1PC 化妆包")

    assert result.publish_ready is True
    assert result.task_id == 20562
    assert not any("publish-start" in c for c in calls)   # 关键断言:没有自动发布


def test_run_one_records_job_progress(tmp_path):
    reports = ReportStore(tmp_path / "r.db")
    result = run_one(_scripted_client([]), reports, goods_id=96, preset_id=1208,
                     pattern_paths=[_tiny_png(tmp_path / "p.png")], base_title="x")
    job = reports.get_job(result.job_id)
    assert job["picture_no"].startswith("TJ")
    assert job["submit_batch_no"].startswith("SSB")
    assert job["task_id"] == 20562
    assert job["phase"] == PHASE_WAIT_PUBLISH
    assert [e["step"] for e in reports.list_events(result.job_id)] == [
        "upload", "title", "submit", "mockup"]


def test_run_one_aborts_and_records_when_title_fails(tmp_path):
    reports = ReportStore(tmp_path / "r.db")
    with pytest.raises(CnError) as exc:
        run_one(_scripted_client([], bad_title=True), reports, goods_id=96, preset_id=1208,
                pattern_paths=[_tiny_png(tmp_path / "p.png")], base_title="x")
    assert "标题" in str(exc.value)
    job = reports.list_jobs()[0]
    assert "标题" in (job["error"] or "")
    assert "submit" not in [e["step"] for e in reports.list_events(job["id"])]


def test_run_one_aborts_before_upload_when_pattern_count_wrong(tmp_path):
    with pytest.raises(CnError):
        run_one(_scripted_client([]), ReportStore(tmp_path / "r.db"),
                goods_id=96, preset_id=1208, pattern_paths=[], base_title="x")


def test_publish_and_wait_calls_publish_start_with_confirmation(tmp_path):
    calls = []
    client = _scripted_client(calls, publish_done=True)
    reports = ReportStore(tmp_path / "r.db")
    job_id = reports.create_job(96, 1208, "p.png")
    task, items = publish_and_wait(client, reports, job_id=job_id, task_id=20562)

    assert any("publish-start" in c for c in calls)
    assert derive_phase(task) == PHASE_SUCCESS
    assert items and items[0].spu
    job = reports.get_job(job_id)
    assert job["phase"] == PHASE_SUCCESS
    assert job["spu_list"] == "54573174625,54573174626"


def test_cli_run_prints_task_and_next_step(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "_make_client", lambda: _scripted_client([]))
    rc = cli.main(["run", "--goods-id", "96", "--preset-id", "1208",
                   "--pattern", str(_tiny_png(tmp_path / "p.png")), "--base-title", "x"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "20562" in out and "待发布" in out and "publish" in out


def test_cli_publish_without_flag_exits_2(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "_make_client", lambda: _scripted_client([]))
    rc = cli.main(["publish", "--job-id", "1"])
    assert rc == 2
    assert "--confirm-publish" in capsys.readouterr().err


def test_cli_status_prints_job(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    reports = ReportStore(tmp_path / "temu-pod.db")
    job_id = reports.create_job(96, 1208, "p.png")
    reports.record(job_id, phase="WAIT_PUBLISH", task_id=20562)
    rc = cli.main(["status", "--job-id", str(job_id)])
    out = capsys.readouterr().out
    assert rc == 0 and "20562" in out
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/test_pipeline.py tests/test_cli.py -v`
Expected: FAIL —`ModuleNotFoundError: temu_pod.pipeline`

- [ ] **Step 3: 实现**

`run_one` 顺序:
1. 校验图案数量 1~1000,否则抛 `CnError`(此时不建 job)
2. `create_job` → `add_event("upload")` → `upload_patterns` → `record(picture_no=...)`
3. `add_event("title")` → `generate_titles` → `check_rows`(不过就记 error 并抛)→ `record(title_cn=...)`
4. 拉 `get_shelf_init` / `get_preset_detail` / `get_goods_detail`(新增 `CnClient.get_goods_detail(goods_id)` → `GET /goods/{id}/detail`)
5. `build_submit_payload` + `validate_payload`(不过就记 error 并抛)
6. `add_event("submit")` → `submit_task` → `record(submit_batch_no, task_id)`
7. `add_event("mockup")` → `wait_for_mockup` → `record(phase=...)`
8. 返回 `RunResult(publish_ready=phase in (WAIT_PUBLISH, SUCCESS), ...)`

任何 `CnError` 先 `record(error=str(exc))` 再原样抛。

CLI:`publish` 的 `--confirm-publish` 用 `action="store_true"`,在 `_cmd_publish` 里判断;未传则 stderr 打印含 `--confirm-publish` 的提示并返回 2。

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/test_pipeline.py tests/test_cli.py -v`
Expected: PASS

- [ ] **Step 5: 跑全套件**

Run: `uv run pytest -q`
Expected: PASS(全绿,计划一 55 + 新增)

- [ ] **Step 6: 提交**

```bash
git add src/temu_pod/pipeline.py src/temu_pod/cli.py src/temu_pod/cn_client.py tests/test_pipeline.py tests/test_cli.py
git commit -m "feat: end-to-end run pipeline with explicit publish gate"
```

---

### Task 9: 首次真实冒烟(逐项经用户确认)

**Files:**
- Create: `docs/superpowers/plans/2026-10-23-temu-pod-p2-notes.md`

> **本任务每一条写操作都必须先在单独一条消息里得到用户明确同意。** 不得连续执行多个写步骤。

- [ ] **Step 1: 图案上传 + 标题 + 提交(写)** — 这条命令含 create(1 次)+ PUT(每张 1 次)+ confirm(1 次)+ 标题生成(1 次)+ 提交(1 次)。执行前把调用清单、目标商品、预设、图片、标题语言逐条列给用户并取得同意。

```bash
uv run python -m temu_pod run --goods-id 96 --preset-id 1208 \
  --pattern <用户指定图片> --base-title "<用户指定标题>"
```

Expected:打印 `taskId`、`submitBatchNo`、阶段 = 待发布;平台上出现一条"先套图,后上架"任务(`publishMode=REVIEW_FIRST`)。

- [ ] **Step 2: 人工检查渲染(只读)** — 打开平台任务或 `uv run python -m temu_pod status --job-id <id>`,确认套图完成、SKU 预览图绑定正确。**渲染不满意就到此为止**,平台里删除任务,不要发布。

- [ ] **Step 3: 发布(写,真实对外动作)** — 先向用户报告 taskId + 渲染检查结论,**取得单独确认后**执行:

```bash
uv run python -m temu_pod publish --job-id <id> --confirm-publish
```

Expected:轮询到 `phase=SUCCESS`,打印每个子任务的 `spu`。

- [ ] **Step 4: 记录差异** — 写入 `docs/superpowers/plans/2026-10-23-temu-pod-p2-notes.md`(无差异也要写日期与结论),重点确认:
  1. `POST /merchant/gallery/uploads` 用 `SELECTION_PATTERN` 时 confirm 是否直接回 `pictureNo`
  2. 标题生成实际耗时(是否接近 180s)
  3. 平台是否校验 `templateName`
  4. `REVIEW_FIRST` 任务在 `task/page` 里 `tabCode` / `listingStatus` 的流转
  5. 图库里是否出现 1234 字节的探针残留

- [ ] **Step 5: 提交**

```bash
git add docs/superpowers/plans/2026-10-23-temu-pod-p2-notes.md
git commit -m "test: record plan 2 live smoke results"
```

---

## Review Focus

| 可能咬人的输入/条件 | 期望行为 | 覆盖 |
|---|---|---|
| confirm 响应结构若与前端推断不同(无 `items[]`) | 退回计数模式;`pictureNo` 为空时抛错而不是带空号提交 | Task 2、Task 9 |
| 图库空间不足 | 上传前就拦下,文案含"空间",不发任何写请求 | Task 2 |
| 图案文件名含中文/空格 | 原样作为 `originalFileName`,不转义 | Task 2 |
| OSS 预签名 PUT | 不带 `Authorization`;非 2xx 抛 `CnError` | Task 2 |
| 标题部分失败 / 缺行 / 图号对不上 | `check_rows` 拦下,不提交并记 error | Task 3、Task 5、Task 8 |
| 任务计数全 0(刚提交) | `derive_phase` 返回 UNKNOWN,轮询继续 | Task 6 |
| 轮询页空 / 超时 | 继续等;超时抛带"超时"的 `CnError`,不重复提交 | Task 6 |
| `publish-start` 未确认 | 抛错且**一个请求都不发出** | Task 6 |
| `deliveryTime` 为 `0` | 归一为 `null` | Task 5 |
| 商品无上传素材图 | `materialImage=None`、`materialImgUrl=""`,随后被 `validate_payload` 拦下 | Task 5、Task 8 |
| 模板 CAROUSEL 超过 10 张 | 截断到 10 且 `sortNo` 重排 | Task 4 |
| 提交载荷混入 `IMMEDIATE` | 有测试扫描 payload 文本 | Task 5 |

## Self-Review

- **Spec 覆盖**:§8 的 1(图案上传)、2~4(init/preset/SKU)、5(标题)、6~7(组装 + submit REVIEW_FIRST)、8(轮询套图)、9(publish-start 人工门)、10(轮询结果)、12(报告)都有任务对应。
- **未覆盖并有意延后**:失败关键词分类重试(等 Task 9 拿到真实错误样本);SKU 本地覆盖(计划三);模板集轮换(计划四);多张串行队列(计划三);`title/import`(当前用生成即可)。
- **类型一致性**:`GoodsDetail` 在 Task 1 定义、Task 5 使用;`PresetDetail` 在 Task 5 Step 3 扩展四个快照字段(计划一字段不动);`build_skus(preset)`、`build_sku_specs(preset, goods, skus)` 与测试签名一致。
- **前置依赖**:Task 5 依赖 Task 1;Task 8 依赖 Task 2~7 全部。
- **风险**:confirm 响应形状由前端代码推断,没有抓包样本——Task 2 的解析做了双路兜底,Task 9 第一条就会验证。
