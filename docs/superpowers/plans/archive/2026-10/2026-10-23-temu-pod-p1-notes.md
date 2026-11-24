# 计划一 live 只读冒烟记录

- 日期:2026-10-23
- 账号:default(`auth.json` 导入,缓存于本地 `data/temu-pod.db`)
- 端点:`GET /merchant/selection/shelf/init`、`GET /merchant/selection/shelf/preset/page`、`GET /merchant/selection/shelf/preset/detail`
- 商品:goodsId=96

## 结论

**零差异。** `tests/fixtures/` 里三份抓包样本的字段名、层级、类型与真实响应完全一致,
`parse_shelf_init` / `parse_preset_page` / `parse_preset_detail` 无需改动。

## 实测输出

```
商品: 1PC  罗尔尼  化妆包 (goodsId=96)
类目: 化妆包 [19669] 美容和个人护理/工具和配件/化妆袋和化妆包/化妆包
店铺: SolarTerms (storeId=1216)
模板: 罗尔尼化妆包 (templateId=2000, ADMIN) CAROUSEL=8 SKU_PREVIEW=1
SKU 规格列: 尺码  →  尺码: 22cmX15cm
SKU 数量: 1
预设: 化妆包-罗尔尼1 (presetId=1208)  保存范围: STORE、CATEGORY、ATTRIBUTE、SKU
```

模板图片总数 9 张 = 8 CAROUSEL + 1 SKU_PREVIEW,与计划 Task 10 的预期一致。

## 形状核对(与夹具逐项比对)

| 项 | 真实值 | 与夹具 |
|---|---|---|
| HTTP 状态 | 200 | 一致 |
| 信封顶层键 | `code, message, data, timestamp, traceId, failed, success` | 一致(夹具同样多出 `timestamp/failed/success`,解析器只取 `code/message/data/traceId`) |
| `code` 类型 | **int**(`0`) | 一致 —— 字符串 code 的容错保留为防御,非必需 |
| `traceId` | 32 位 hex | 一致 |
| `data` 键 | `goods, stores, tutorialUrl, patternImagePublicBaseUrl, category, mockupTemplates, attributes, skuSpecs, uploadMaterials` | 一致(未解析的 `attributes`/`uploadMaterials` 留给计划二) |
| `stores[].storeNickname` | 存在 | 夹具也有,模型未取,无碍 |
| `mockupTemplates[].previewObjectKey` 等 | 存在 | 模型只取 `templateId/templateName/ownerType/images`,一致 |
| `images[]` 键 | `templateId, psdFileId, imageType, sliceIndex, sourceObjectKey, needMockup, sortNo, skuKey, goodsSkuId, goodsSkuSpecId, goodsSkuSpecValueId, specName, specValue, imageSource, previewUrl` | 一致 |
| `skuSpecs` 键 | `specColumns, specs, skus` | 一致(真实响应里**没有** `sizeCharts`/`sizeChartGroups`,与设计文档 §SKU 尺码表相关,见下) |
| `skus[].specValues` | 存在 | 模型未取,无碍 |
| `preset/detail` 键 | `presetId, presetName, saveScopes, storeSnapshot, categorySnapshot, mockupSnapshot, attributeSnapshot, skuSnapshot, updateTime` | 一致 |
| `storeSnapshot` | `{stores: [...], storeIds: [1216], patternAssignMode: 'LIMIT'}` | 夹具同形状;模型取 `storeIds` |
| `saveScopes` | `['STORE','CATEGORY','ATTRIBUTE','SKU']` | 一致 |

## 值得记给计划二的三点

1. **`skuSpecs` 不含 `sizeCharts`/`sizeChartGroups`。** 设计文档 §SKU 与尺码表提到平台原生支持尺码表
   字段,但本商品的 `shelf/init` 里没有这两个键。说明它们要么只在特定品类出现,要么由提交载荷
   自行构造。计划二做 `sizeCharts` 时必须按"可选字段 + 缺失即空"处理,不能假设存在。
2. **`mockupTemplates[].images[]` 是扁平列表**,用 `imageType` + `sliceIndex` 区分,`skuKey` 只在
   SKU_PREVIEW 上有值。与设计文档一致。
3. **`patternAssignMode: 'LIMIT'`** 出现在 `storeSnapshot` 里,而提交载荷也有同名字段。计划二拼
   载荷时应从预设快照继承该值,而不是写死。

## 未覆盖(本计划范围外)

- 真正的续期请求(`POST /auth/refresh`)。本地 access token 有效期至 2026-10-23 15:03 UTC,
  冒烟时尚未到期,且续期会轮换 refreshToken、可能挤掉浏览器会话,故未主动触发。
  持续刷新逻辑由 `tests/test_client.py` 用 MockTransport 覆盖。
- 任何写操作(上传、提交、发布)——按计划一约束,本计划只读。
