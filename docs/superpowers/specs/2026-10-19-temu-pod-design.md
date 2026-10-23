# temu-pod 设计文档(v2 · 淘金出海 .cn 平台版)

> 状态:待用户过目(先经施工者检查)
> 日期:2026-10-23(v2 全面取代 2026-10-19 的 .com 直调版)
> 配套资料:本目录下 `research/` 无更新;.cn 平台接口结论来自对前端代码的只读分析与用户两次 HAR 抓包(选品上架全流程 + 自定义模板上传)

## 1. 意图

用户是 Temu 全托管 POD 店主(主营地毯/地垫),在 **taojinchuhai.cn**(淘金出海新平台,供应链 ERP)已有统一账号、Temu 店铺已授权、各品类 goods 已在选品中心/商品管理建好。

**temu-pod**:用户把图案图拖进本地网页,系统全自动完成"传图 → AI 标题 → 套模板 → 提交上架任务 → 发布 → 轮询 → 报告"。每件新品的人工输入只有一张图案图。

## 2. 方案转向记录(重要)

2026-10-19 的 .com 直调方案(`report_collect` 伪造采集 + `batch_publish`)**整体废弃**,原因:用户发现 .cn 平台原生提供批量上架链路,且店铺为官方授权制。转向后:

- 不再伪造采集、不再需要自建图床(平台 OSS 直传)、不再需要自己接 Temu;
- 所有请求只打 `taojinchuhai.cn`,与用户在网页上点按钮完全等价(Temu 自动化红线依旧不触碰);
- .com 接口笔记保留作历史参考,不再作为实现依据。

## 3. 已确认的平台事实(来自 HAR 与前端代码)

### 3.1 认证
- `POST /api/auth/login/password`、`GET /api/auth/image-captcha`、`POST /api/auth/login/sms`、`POST /api/auth/refresh {refreshToken}`。
- 请求头 `Authorization: Bearer <accessToken>`;401 时用 refreshToken 换新 token。
- 统一账号(与 .com 同一套账号体系,用户已确认)。

### 3.2 上架主链路(用户在 .cn 网页上的实际流程,已抓包)
```
选品中心 goods → GET /merchant/selection/shelf/init?goodsId
→ GET /merchant/selection/shelf/preset/page + /preset/detail(preset = 店铺+类目+属性+SKU 四快照)
→ GET /integration/temu/category/attrs、/accessories、/sensitive-types 等 Temu 数据
→ POST /merchant/selection/shelf/title/generate(AI 标题,支持 baseTitle/titlePrefix/blockedWords)
→ POST /merchant/selection/shelf/task/submit(核心提交,返回 taskIds)
→ POST /merchant/task/publish-start{taskId|subTaskIds}
→ GET /merchant/task/page、/merchant/task/publish-items 轮询
→ POST /merchant/task/retry-failed / pause / resume
```

### 3.3 提交载荷要点(已取得真实样本)
- `shelf/task/submit` 请求体包含:`goodsId`、`storeIds`、`publishMode`、`patternAssignMode`、`categorySnapshot`、`mockupTemplates[]`、`patternImages[]`、`attributes`、`skuSpecs`、`skus`、`titles[]`、`carouselOrders[]`、`uploadMaterials`、`shipmentSnapshot` 等。
- `mockupTemplates[].images[]` 每张图带 `imageSource`:`OFFICIAL_TEMPLATE` / `CUSTOM_TEMPLATE`(需平台渲染,`needMockup:true`)/ `USER_UPLOAD`(`needMockup:false`,成品图直传)。
- 平台提示:"印花图会随机和不同模板套图,并随机上架到店铺中(一张印花只会套一次图,上架到一个店铺中)" —— 多套模板天然支持轮换。

### 3.4 文件上传链路(全部已验证)
```
POST /api/common/file/upload-token(s) {sceneCode,fileName,fileSize,contentType,bizType}
→ data: {uploadUrl(OSS 预签名), headers, objectKey, fileId}
PUT <uploadUrl> <bytes>
POST /api/common/file/confirm(s) {同上 + objectKey + fileId}
```
- 桶:平台自有 `taojin-prod-public-assets`(公开读)。**无需用户自购 OSS**。

### 3.5 自定义模板机制(路线 2 验证结论)
- 模板上传时前端解析 PSD,**真正参与渲染的是"每切片 JSON + 资产 PNG",PSD 仅作存档**。
- 用户已上传真实样本(templateId 2070,CAROUSEL 9 切片 + SKU_PREVIEW 4 切片),样本已取得完整创建请求与全部资产图。
- 单切片构成(样本实测):
  - `layers`: 背景层 → 底层(白底形状,带 alpha) → `replace` 层(图案替换) → 顶层(边缘阴影,alpha 0~64);
  - `replace.transform`: 四角坐标 `[x1,y1,x2,y2,x3,y3,x4,y4]`(切片内像素坐标);
  - `maskField`: 图案区域蒙版 PNG(RGBA,alpha 定义可见区域,800×800);
  - `assets[]`: preview/layer/mask 三类,带 `fileId` + `objectKey`;
  - `slots[]`: 替换槽描述(`slot:"A"`, `fit:"distort"`)。
- 创建模板:`POST /api/merchant/mockup-templates`,体 = `{templateName, previewFileId, previewObjectKey, files:[{usageType, fileId(PSD), objectKey, originalFileName, psdWidth, psdHeight, previewFileId, previewObjectKey, slices:[{sliceIndex, sliceName, sliceWidth, sliceHeight, needMockup, sliceParseJsonFileId, sliceParseJsonObjectKey, previewFileId, previewObjectKey, sliceParseJson}]}]}`。
- **结论:模板可由做图管线程序化生成并直传,无需 Photoshop**;PSD 仅作占位存档,可用用户现有 PSD 或程序生成的最小合法 PSD。

### 3.6 场景/固定图能力
- 轮播图 = 模板切片渲染图或 `USER_UPLOAD` 成品图,**两者可在同一提交中混用**;
- SKU 预览图 = `SKU_PREVIEW` 类型,可绑定规格;
- 商品图库:图案上传后入图库(`galleryImageId` + `pictureNo`,如 `TJ261023G222TX158AGY`)。

## 4. 目标 / 非目标 / 反目标

**目标**
- 本地网页:拖图入口、配置页、历史报告、模板/场景库管理。
- 每件新品人工输入 = 1 张图案图;支持一次拖多张(串行)。
- 全自动跑完:传图 → 标题 → 套模板 → 提交 → 发布 → 轮询 → 报告。
- 每个品类多套自建模板,可定期切换/轮换。
- SKU 动态化:每个品可配置多项 SKU,默认跟随 goods/preset,本地可覆盖;价格/尺寸/重量随 SKU 走,不写死尺码清单。

**非目标**
- 不操作 Temu 前端/卖家中心(红线)。
- 不逆向 .com 采集插件;不再走伪造采集。
- 不做 .cn 的验证码自动识别(登录一次、token 持久化 + refresh)。
- 不复刻旧 pipeline 的本地审计门槛。

**反目标**
- 触碰 Temu 自动化;
- 花纹保真被破坏(模板生成必须保持图案几何/颜色);
- 未经实测验证就批量发布。

## 5. 用户拍板的方案

1. **使用形态**:本地网页,拖一张图案图 → 全自动 → 历史报告;支持多张串行。
2. **入口**:每个品类映射到一个已存在的 **goodsId**(用户已有,选 A);每次上架只加图案。
3. **模板**:每个品类可有多套自建模板,定期轮换,避免视觉疲劳;模板由系统程序化生成(路线 2 已证可行)。
4. **固定图**:白底主图、规格尺寸说明图 = 完全固定的同一批共用图(不含图案、不合成),配置入口一处维护;尺寸图默认作为所有 SKU 共用的预览图(见 §7 SKU 策略)。
5. **标题**:AI 生成 +【JIT】前缀 + 违禁词过滤。默认用平台 `shelf/title/generate`(已验证、原生支持前缀/违禁词);本地可配置外部视觉模型作为可选覆盖(用户此前要求的多模型配置保留)。
6. **AI 模型配置**:文本模型、图像模型分开配置,各支持多组(名称/接口地址/key/模型名),供场景底图生成与标题覆盖使用。
7. **店铺**:用户已有授权店铺(样本 storeId 1216 "SolarTerms");配置页可选目标店。
8. **图床**:使用平台 OSS 直传,无需自购云存储。

## 6. 系统架构

- **栈**:Python 单体服务 + 本地网页(拖拽/配置/报告)+ SQLite;本地单机运行。
- **模块划分**:
  1. `.cn API 客户端`:登录/refresh、Bearer 头、错误码与重试、任务轮询。
  2. **图案入库**:上传图案 → 图库(`galleryImageId`、`pictureNo`)。
  3. **配置中心**:品类 → (goodsId, storeId, presetId, 模板集, 场景集, **SKU 定义与预览策略**, 固定图, 标题规则)。
  4. **标题服务**:平台 `title/generate`(默认)+ 外部模型覆盖。
  5. **模板生产管线**(离线/按需):
     - 场景库:图像模型批量生成约 100 张纯白场景图;
     - 掩码:图案/场景合成依据(SAM + homography);
     - 每场景产出背景层/底层/蒙版/顶层/预览 + 切片 JSON;
     - 上传资产 → `POST /merchant/mockup-templates` 创建模板(PSD 占位)。
  6. **上架编排**:`shelf/init` → `preset/detail` → 组装提交体 → `task/submit` → `publish-start` → 轮询 → 报告。
  7. **报告与审计**:每步状态、taskId、subTask、Temu SPU、失败原因、重试入口。
  8. **幂等**:以 `pictureNo` + 提交批次号去重;`isFilterRepeatPublish` 思路仍适用(平台任务侧已有防重复)。

## 7. 模板生产管线(路线 2 的实现形态)

**输入**:场景图库(按品类分组)、图案样本(用于生成预览)、模板集名称。

**每张场景生成一张切片**:
1. 背景层 = 场景图(地毯区域可为空/占位);
2. 底层 = 地毯形状纯白填充(alpha = 掩码);
3. 掩码 = 图案可见区域(alpha PNG,800×800);
4. 替换层 = `type:"replace"`, `slot:"A"`, `patternField:"pattern"`, `maskField`, `fit:"distort"`, `transform` = 四角坐标(homography 输出);
5. 顶层 = 阴影/边缘融合(alpha 0~64);
6. 预览 = 用样本图案渲染的成品图;
7. 切片 JSON 按样本格式组装;
8. 批量上传资产 → 创建模板(`usageType: CAROUSEL`)。

**模板粒度与轮换(我的决定)**:
- **一个平台模板 = 一个完整轮播**(6~8 张场景切片);一张印花只会被套进一个模板,所以模板必须自带整套轮播。
- **一个"模板集"= 该类目下多个平台模板**;提交时把当前集的模板一起带上,平台随机分配("印花图会随机和不同模板套图")。
- 轮换 = 切换到另一个模板集(按批次/按天数/手动)。
- 容量估算:9 切片模板约 70MB,100 张场景 ≈ 12~16 模板/品类 ≈ 1GB,账号 10GB 配额充足。

**SKU 预览图(与模板解耦)**:
- SKU 清单**不能写死**:每个品/品类可配置任意多项 SKU(后期多品类、多规格);模板只负责 CAROUSEL 轮播,**不预埋任何固定尺码切片**。
- SKU 数据来源:默认继承 goods/preset 的 `skuSpecs`/`skus`,本地可覆盖(规格名/值/价格/尺寸/重量)。
- SKU 预览图走 `USER_UPLOAD` 成品图(每 SKU 一张,按 `skuKey` 动态绑定),按品类选策略:
  - `shared`(默认):所有 SKU 绑定同一张通用尺寸说明图(用户已确认的固定图);
  - `generated`:按 SKU 实际尺寸,在固定底图上渲染文字生成(尺寸任意变化时使用,是"不渲染文字"的例外);
  - `manual`:每个 SKU 手工指定图片;
  - `none`:不传 SKU 预览图(若平台允许)。
- 这样新增品类/改尺码清单只改配置,不需要重做模板。
- **兜底**:若实测发现 `USER_UPLOAD` 不能用于 SKU_PREVIEW,则为该 goods 自动生成一个轻量"SKU 预览模板"(每个规格值一张切片、图像复用),SKU 清单变化时重建——它与轮播模板分开管理,互不影响。

**校验**:创建前用平台 `/render-api/api/mockup/template-test` 自测渲染,确认图案几何与蒙版正确再上传。

## 8. 上架链路(每件货)

1. 图案上传 → `galleryImageId`/`pictureNo`;
2. `GET shelf/init?goodsId` → 店铺/类目/模板/属性/SKU/实拍图;
3. `GET preset/detail?presetId&goodsId` → 四快照(店铺/类目/属性/SKU);
4. SKU 解析:从 goods/preset 取 `skuSpecs`,应用本地覆盖(动态、不写死);
5. `POST shelf/title/generate`(带 baseTitle、`【JIT】`、违禁词表);
6. 组装提交体:合并 init + preset + 标题 + 图案 + 当前模板集 + 固定图(USER_UPLOAD);
7. `POST shelf/task/submit`,**`publishMode:"REVIEW_FIRST"`** → taskIds(先套图,不直接发布);
8. 轮询套图渲染完成 → 校验/展示渲染结果(实测期人工确认,稳定后自动);
9. `POST merchant/task/publish-start` → 发布;
10. 轮询 `merchant/task/page` / `publish-items` → 状态、失败原因、SPU;
11. 失败:title 类改题重提;images 类补图;quota 类顺延;其余挂起报告;
12. 报告落库。

## 9. 我的技术决定(用户未反对,可推翻)

- **发布模式固定用 REVIEW_FIRST**(先套图后上架):提交后平台先渲染,系统校验渲染结果后再调 `publish-start`。实测期这一步人工确认,稳定后自动——仍是全自动,但保留可见检查点,不绕过确认门。
- **SKU 不写死**:每个品/品类可配置多项 SKU,默认继承 goods/preset,本地可覆盖;模板与 SKU 清单完全解耦,SKU 预览图默认 `shared`,可按品类切到 `generated`/`manual`/`none`。
- 默认使用平台 AI 标题;外部模型为可选覆盖。
- 实测门控:首次实测全部通过前,"发布前人工确认"强制开启;通过后用户可关,进入全自动。
- 模板 PSD 占位:优先复用用户现有的 PSD 文件(模板 2070 上传的那两个),避免程序生成 PSD 的兼容风险。
- 模板校验先走 `template-test`,再创建;创建后用一条真实上架验证(人工确认)。
- 一次拖多张:串行队列,逐条报告。
- 场景库生成模型由用户在配置页选择;每个品类独立场景集。

## 10. 页面与配置字段

**页面**
1. 主拖图页:拖放区(多张)、品类选择(记住上次)、每件实时步骤、确认模式停在发布前。
2. 配置页:
   - 账号:用户名/密码(可选)、accessToken/refreshToken(粘贴或登录获取)、测试连接;
   - 店铺:目标 storeId(可多选);
   - 品类映射:品类 → goodsId + presetId + 当前模板集 + 场景集;
   - **SKU 管理**:每个品可增删多项 SKU(规格名/规格值/价格/尺寸/重量),默认从 goods/preset 拉取后本地覆盖;SKU 预览策略(shared/generated/manual/none);
   - 标题:平台/外部模型、前缀【JIT】、违禁词表、截断规则;外部模型多组配置;
   - 图像模型多组配置(场景生成);
   - 固定图:白底主图、尺寸说明图(上传到平台 OSS,存 objectKey);
   - 模板:模板集管理、轮换策略;
   - 发布:人工确认开关、失败重试策略;
   - 风险提示与红线说明。
3. 历史报告页:列表 + 详情(taskId、subTask、SPU、失败原因、重试)。
4. 模板/场景库管理页:场景集 CRUD、批量生成、预览、模板集组装与上传。

## 11. 首次实测计划(逐项经用户确认后执行)

1. **只读**:`shelf/init`、`preset/page`、`preset/detail`、`category/attrs`,确认字段与样本一致。
2. **图案上传**:一张测试图走 `/merchant/gallery/uploads`(usage GALLERY)→ OSS PUT → `/merchant/gallery/uploads/confirm` → 图库查询。
3. **模板生产最小闭环**:用 1 张场景生成 1 张切片 → template-test 渲染 → 创建 1 个测试模板 → 删除或保留。
4. **提交不发布**:一条真实 goods + 1 张图案 → `shelf/task/submit`(`REVIEW_FIRST`)→ 检查套图渲染结果与 `SKU_PREVIEW` 是否必填 → 删除任务(`task/delete`)。
5. **发布空跑**:一条真实任务 `publish-start`,轮询至结束(真实动作,逐次确认)。
6. **轮换验证**:同一品类两个模板集,连续两件货分别使用,确认平台套图分配。

## 12. 风险与未决

1. 服务端是否校验模板 PSD 内容(占位 PSD 是否可行)——实测 3 验证。
2. 模板渲染服务字段语义(transform 坐标系、顶层混合、SKU_PREVIEW 绑定)——以样本 JSON 为准,实测 3 验证。
3. 平台配额/频率限制/发布限制——实测 5 观察。
4. 图案入库端点已确认:`POST /merchant/gallery/uploads`(requestNo/targetFolderId/usage/items)→ OSS PUT → `POST /merchant/gallery/uploads/confirm {galleryImageIds}`;配额查询走 `/merchant/gallery/storage` 与 `/storage/quote`。
5. token 有效期与 refresh 行为——登录一次后自动续期,失效时重新登录。
6. 平台条款:自动化调用界面接口属于用户自有账号操作,发布等价于手动点击;仍建议控制节奏。
7. SKU_PREVIEW 是否必填、`USER_UPLOAD` 能否用于 SKU_PREVIEW——实测 4 验证;默认策略 `shared`+USER_UPLOAD,失败则切"每 goods 轻量 SKU 预览模板"兜底。
8. `skuSpecs` 多规格(如尺寸+颜色)时的 `skuKey` 组合规则——以实测接口返回为准。

## 13. 待用户补充

- 品类清单(地毯/地垫/其他)与对应 goodsId、presetId(可登录后在页面上配)。
- 每品类初始模板集数量与轮换周期。
- 场景风格偏好(100 张场景生成时的提示词方向)。
- 现有 PSD 模板文件路径(用于占位存档)。
- 后续其它品类的 goodsId/presetId 与各自 SKU 规格(上线后在配置页逐项添加,不写死)。
