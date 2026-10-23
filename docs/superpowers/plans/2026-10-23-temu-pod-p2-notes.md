# 计划二首次真实冒烟记录

- **日期**:2026-10-23
- **执行人**:用户确认后由 Claude 执行
- **结论**:整条链路一次跑通(上传 → 标题 → 提交 → 套图 → 发布),期间发现并修复 1 个阶段判定 bug。

## 本次输入

| 项 | 值 |
|---|---|
| 商品 | goodsId=96「1PC 罗尔尼 化妆包」 |
| 预设 | presetId=1208「化妆包-罗尔尼1」 |
| 店铺 | storeId=1216 SolarTerms |
| 模板 | templateId=2000(CAROUSEL=8,SKU_PREVIEW=1) |
| 图案 | `files/1.png`,PNG 1792×1344,4.12 MB,1 张 |
| 基础标题 | `1PC 化妆包` |
| 提交模式 | `REVIEW_FIRST` |

## 结果

| 项 | 值 |
|---|---|
| job | 1 |
| galleryImageId | 2411884 |
| pictureNo | `TJ261023G22YASWQGPOI` |
| submitBatchNo | `SSB202610231713433344719` |
| taskId | 20688 |
| subTaskId | 2284188 |
| SPU | `53680813410` |
| 最终阶段 | SUCCESS(套图 1/1,上架 1,失败 0) |

生成的中文标题:

> 罗尼尔化妆包-万圣节主题南瓜鬼脸印花化妆包，搭配蝙蝠、幽灵与秋叶元素，橙色主调复古趣味风格，适用于节日派对、化妆收纳及夜间外出场景

时间线(平台时间):17:13:43 提交 → 17:14:04 套图完成 → 17:14 之后待上架 → 人工确认后发布成功。上传到提交约 **5 秒**。

## 步骤 4 要求的五项确认

1. **`SELECTION_PATTERN` 的 confirm 是否直接回 `pictureNo`**
   **是。** confirm 的 `items[]` 直接带回 `pictureNo`,无需再查 `/merchant/gallery/items`。事实 15 成立。
2. **标题生成实际耗时**
   **约 1 秒**(09:13:37→09:13:38),远低于 180s 上限。180s 超时仍是合理兜底,但正常情况不会触发。
3. **平台是否校验 `templateName`**
   **不校验。** 本次提交的 `templateName` 用的是 init 返回的「罗尔尼化妆包」,抓包样本里是「模板1」,两者都成功。事实 2 成立。
4. **`REVIEW_FIRST` 任务在 `task/page` 里 `tabCode` / `listingStatus` 的流转**
   **与计划假设不同,已修正代码。**
   - `tabCode`:提交后即为 `REVIEW_FIRST`,成功后转为 `SUCCESS`。
   - `listingStatus`:套图完成后**保持 `PROCESSING`**,不会出现 `WAIT_PUBLISH`。
   - 「待上架」只体现在 `content="待上架"` 和子任务 `status=2` 上。
   - 发布成功后 `listingStatus` 才变 `SUCCESS`、`content` 变「上架成功」。
   - 计划中的事实 24(据反编译前端推断)对 REVIEW_FIRST 不成立;**原有代码会导致 `run` 永远等不到目标阶段,直到 1800s 超时**。已改为同时接受 `content == "待上架"`,并补了回归用例。
5. **图库是否出现 1234 字节探针残留**
   **无。** 翻查 103 条记录,按 `fileSize == 1234` 筛出 0 条。

## 其他观察

- `GET /merchant/gallery/items` 返回的键是 `images`(不是 `records`),分页字段为 `pageNo/pageSize/total`。目前代码未依赖该端点,仅记录备用。
- 图库余量:quota 10 GB,已用 1.55 GB,可用 8.45 GB。
- 渲染检查:下载了 4 张成品图(2 张手持场景、1 张尺寸图、1 张 SKU 预览),图案贴合正确,无变形或裁切错误;SKU 预览图绑定到正确规格。
- `run` 命令未自动发布 —— `publish-start` 只在显式 `--confirm-publish` 下调用,实测符合预期。

## 仍需注意

- `derive_phase` 目前依赖中文文案 `content == "待上架"`。若平台改文案会失效,届时优先改用子任务 `status`(2=待上架)。
- 本地数据库 `data/temu-pod.db` 记录了本次 job 与 6 个事件(upload/title/submit/mockup/publish/publish-done)。
