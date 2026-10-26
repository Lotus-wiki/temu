# temu-pod 计划四:套图模板生产管线

> 2026-10-26。用户拍板的四个口径:
> 1. 依赖只加 **Pillow + numpy**;
> 2. 场景底图**先用少量图跑通最小闭环**(不接图像模型);
> 3. 掩码用**纯白阈值抠图**(不上 SAM 权重);
> 4. 第一版验收 = **1 张场景 → 1 个平台模板跑通**。

**Goal:** 本地把「场景图 + 图案」做成平台可用的自建套图模板:切出背景层/底层/掩码/顶层,
生成切片 JSON,按平台契约上传资产并 `POST /merchant/mockup-templates` 创建模板。
做出来之后,计划二/三的提交链路就能直接引用这个 templateId。

## 为什么必须自己做模板

- 地垫(95)在 `shelf/init` 里**没有任何系统模板**,不选自建模板提交会被拒(实测 job 3/4/5/6);
- 账号自建模板(2070/2040)是用户手工在平台上传 PSD 得到的,换场景就得重做一遍;
- 计划四的目标是让"新场景 → 新模板"变成一条本地命令。

## 平台契约(全部来自只读分析,已核实)

### 切片 JSON(`sliceParseJson`)

真实样本:`v2/mockup/template-parse-json/2026/10/23/6c6f5596-….json`(公开 OSS,已抓取)。
顶层键:`index, name, width, height, needMockup, layers, previewField, overlayBlendMode,
overlayOpacity, slots, assets, warnings`。

- `layers[]`:按**从底到顶**顺序,每项 `{type, name, field|slot…, blendMode, opacity, clipping}`;
  - `type:"image"` → `field` 指向 `assets[]` 里 `kind:"layer"` 的条目;
  - `type:"replace"` → `slot:"A"`, `patternField:"pattern"`, `maskField`, `fit:"distort"`,
    `transform:[x1,y1,x2,y2,x3,y3,x4,y4]`(切片内像素坐标,四角顺序 = 左上/右上/右下/左下)。
- `slots[]` 与 replace 层同源:`{key, slot, patternField, maskField, fit}`。
- `assets[]`:`{kind: preview|layer|mask, fieldName, filename, fileId, objectKey}`。
- 切片尺寸要求(前端 `Hd()` 实测逻辑):CAROUSEL 每片必须 **1:1 且边长 ≥ 800px**,
  否则前端直接拦下。SKU_PREVIEW 无此限制。

### 上传(资产)

`POST /api/common/file/upload-tokens {files:[{sceneCode,fileName,fileSize,contentType,bizType}]}`
→ 返回 `data[]` 每项含 `uploadUrl/objectKey/fileId`(与入参同序)
→ `PUT <uploadUrl>` 原样带返回的 headers,**不带 Authorization**
→ `POST /api/common/file/confirms {files:[…同上 + objectKey + fileId]}` → `data[]` 带最终 `fileId/objectKey`。

`sceneCode` 取值(前端 `oh()` 实测):
- PSD 占位 → `MOCKUP_TEMPLATE_PSD`
- 模板封面 → `MOCKUP_TEMPLATE_PREVIEW`
- 切片资产 → `kind=="preview"` 用 `MOCKUP_TEMPLATE_PREVIEW`,其余用 `MOCKUP_TEMPLATE_ASSET`
- 切片 JSON → `MOCKUP_TEMPLATE_PARSE_JSON`
- 以上 `bizType` 一律 `MOCKUP_TEMPLATE`。

### 创建模板

`POST /api/merchant/mockup-templates`

```json
{
  "templateName": "...",
  "previewFileId": 123, "previewObjectKey": "...",
  "files": [{
    "usageType": "CAROUSEL" | "SKU_PREVIEW",
    "fileId": 1, "objectKey": "...", "originalFileName": "xx.psd",
    "psdWidth": 800, "psdHeight": 800,
    "previewFileId": 2, "previewObjectKey": "...",
    "slices": [{
      "sliceIndex": 1, "sliceName": "场景 1",
      "sliceWidth": 800, "sliceHeight": 800,
      "needMockup": true,
      "sliceParseJsonFileId": 3, "sliceParseJsonObjectKey": "...",
      "previewFileId": 4, "previewObjectKey": "...",
      "sliceParseJson": { …上面那份 JSON… }
    }]
  }]
}
```

### PSD 占位

平台只把 PSD 当存档,真正参与渲染的是切片 JSON + 资产 PNG。但 `upload-tokens` 会校验扩展名,
所以本地仍要产出一个 `.psd` 文件。第一版:程序生成**最小合法 PSD**(8BPS 头 + 正确尺寸与图层数),
不含真实图层。若实测平台拒绝,退回"复用用户现有 PSD"方案。

## 不做什么

- 不接图像模型生成场景(第 2 条口径);
- 不上 SAM(第 3 条口径);
- 不做模板集轮换、不做 SKU 预览策略的 UI(等模板跑通再说);
- 不改计划二/三的提交链路(本次只到"建成一个模板"为止)。

## 任务拆解

> **状态(2026-10-26):Task 1–7 已实现并有单测,共 326 个测试全绿。**
> 还没做的是「真实上传 + 平台渲染核对」——那一步要用户逐次确认后才能跑。

### Task 1 — 场景图 → 掩码与四角坐标(纯计算)✅
- `imaging.py`:`load_rgb`, `white_mask`(阈值可配,默认 240), `largest_component`
  (行程 + 并查集,线性时间,不依赖 scipy), `find_rug_quad`(一对对角 + 对角线两侧最远点,顺时针)。
- 校验:掩码面积占比过低/过高时报错(提示场景图不合格),不静默产废模板。
- 测试:`tests/test_imaging.py` 8 个。

### Task 2 — 切片资产合成 ✅
- `slices.py`:`build_slice(scene, mask, quad, size=800, pattern=None)` 产出
  - `layer_01_001` 背景层(场景图,800×800)
  - `layer_01_002` 底层(地毯形状纯白填充,alpha=掩码)
  - `mask_01_01` 掩码 PNG
  - `layer_01_003` 顶层(边缘阴影,alpha 0~64,**只在地毯内侧**)
  - `preview_01` 用样本图案透视贴合的成品图
- 全部 RGBA PNG,1:1 且 800(满足平台限制)。
- 测试:`tests/test_slices.py` 9 个。

### Task 3 — 切片 JSON 组装 ✅
- `slice_json.py`:`build_slice_json(assets, quad, size)`;`fill_asset_ids` 上传后回填。
- 真实样本已存为 fixtures:`tests/fixtures/slice_parse_json.golden.json`。
- 测试:`tests/test_slice_json.py` 11 个,含与真实样本的键集合/层序/transform 比对。

### Task 4 — 通用文件上传 ✅
- `cn_client.upload_files(files, scene_code, biz_type)`:upload-tokens → OSS PUT(不带 token)
  → confirms;批量 100/批、并发 10。
- 测试:`tests/test_file_upload.py` 9 个。

### Task 5 — PSD 占位生成 ✅
- `psd.py`:`minimal_psd(width, height, layer_count)` 产出合法 8BPS 字节。
- 测试:`tests/test_psd.py` 6 个,含用 Pillow 打开兜底。

### Task 6 — 建模板 ✅
- `cn_client` 侧走 `request("POST", "/merchant/mockup-templates")`。
- `template_build.py`:`TemplatePlan` + `build_template_payload` + `create_template`,
  并在本地提前拦 CAROUSEL 的 1:1/≥800 限制。
- 测试:`tests/test_templates.py` 7 个。

### Task 7 — CLI ✅
- `temu-pod template-build --scene <图> --pattern <图> --name <名字> [--threshold N] [--output DIR] [--upload]`
- **默认 dry-run**:只产出本地资产目录(5 张切片 PNG + 切片 JSON + 预览图 + 占位 PSD + 封面),
  不上传、不创建。
- 加 `--upload` 才真的调平台写接口;失败不重试,提示先核对平台。

### 还没做:真实链路核对
- 用一张真实场景图 `--upload` 建模板,再用该 templateId 走 `run`,比对平台套图与本地产物。
- 首次实测须用户逐次确认。
- **已记录的遗留问题**:用户手工上传的地垫模板图片不会自动转正(平台不认 EXIF orientation)。
  后续在 `slices.py` 输出侧统一按 EXIF 转正并剥掉 orientation 元数据,需要用户确认是
  「重做模板」还是「本地提供转正工具」。


## 验收(第 4 条口径)

1. `--dry-run` 产出 5 个资产 + 1 份 JSON,结构比对通过,本地渲染预览图肉眼可核对;
2. `--upload` 成功创建 1 个模板,返回 templateId;
3. 用该 templateId 走一次 `run`(计划二链路),平台套图结果与本地预览图一致;
4. 以上 3 步都通过,计划四才算跑通。

## 风险

- **最小 PSD 可能被拒**:平台若真解析 PSD,占位方案失效 → 退回复用用户现有 PSD。
- **纯白阈值对真实场景不稳定**:若场景有渐变/阴影,阈值掩码会破洞 → 第一版只接受"合格场景",
  不合格就报错让人换图,不硬做。
- **四角坐标顺序**:样本是左上/右上/右下/左下。顺序错了图案会镜像/翻转,靠预览图人工核对兜底。
