# temu-pod

Temu 全托管 POD 自动上架系统的本地工具层。当前阶段:**命令行 + 本地网页**全链路,
含配置中心(标题规则 / 品类映射 / SKU 子集)与串行批次;模板生产管线尚未开始。

一次真实跑通的流程:

```
上传图案 → 图库取 pictureNo → AI 生成标题 → 组装提交载荷 → 提交上架任务(REVIEW_FIRST)
→ 轮询套图完成 → [人工确认] → 发布 → 轮询上架结果 → 落库报告
```

## 环境

- Python 3.11+
- [uv](https://github.com/astral-sh/uv)

## 快速开始

```bash
cd E:/AI/temu-pod      # 必须在项目目录里执行:uv 靠 pyproject.toml 找到本项目
uv sync                # 首次或依赖变化后执行,会生成 .venv 与 temu-pod 命令
```

> **在别的目录下运行 `uv run python -m temu_pod` 会报 `No module named temu_pod`。**
> 那不是装坏了:uv 找不到 `pyproject.toml` 时会退回一个空的托管解释器。两种解法:
> 先 `cd` 到项目目录,或者用 `uv run --project E:/AI/temu-pod ...`。

### 1. 导入 token

浏览器登录 https://taojinchuhai.cn,打开 DevTools Console,执行:

```js
localStorage.getItem("taojin_auth")
```

把输出的整段 JSON 保存为本地文件(例如 `tok.json`),然后:

```bash
uv run temu-pod login --token-json tok.json
```

token 存在本地 SQLite(`data/temu-pod.db`),不会外传。access token 会在到期前
60 秒自动续期;收到 401 时自动续期并重试一次。

### 2. 查询商品(只读)

```bash
uv run temu-pod goods 96
uv run temu-pod goods 96 --preset-id 1208
```

输出商品标题、类目、店铺、系统模板(轮播/SKU 预览图数量)、SKU 规格列与取值;
带 `--preset-id` 时再打印预设的保存范围与 SKU 数量。

> 平台把套图模板分两处存放:`shelf/init` 只返回**系统模板**,账号自建的模板在
> `/merchant/mockup-templates/options`。矩形地垫(95)一个系统模板都没有,必须显式
> 指定自建模板才发得出去——用下面的命令查:

```bash
uv run temu-pod templates 95
```

输出「系统模板」与「自建模板」两段,自建模板给出 templateId 与张数。

### 3. 上传图案并提交(写到"待发布"为止)

```bash
uv run temu-pod run --goods-id 96 --preset-id 1208 \
  --pattern files/1.png --base-title "化妆包"
```

`--pattern` 可重复,一次提交多张印花图。命令打印 `job`、`task` 与阶段;
**不会调用发布**,任务停在"待上架"。

没有系统模板的商品(例如矩形地垫)必须用 `--template-id` 指定自建模板,可重复:

```bash
uv run temu-pod run --goods-id 95 --preset-id 1226   --pattern files/1.png --base-title "地垫" --template-id 2070
```

不传 `--template-id` 时沿用系统模板,行为与之前一致。本地提交前会先核对模板:
没配且没有系统模板时直接拦下,并列出账号下可用的自建模板(id、名称、张数),
一个 `task/submit` 都不会发。

自建模板提交时,每个规格都要绑定一张 SKU 预览图(平台会校验「SKU 缺少已绑定的
规格图片」)。本地会优先沿用预设里已存的历史绑定图,再把模板信息对齐到当前选中的
模板;缺失的规格用模板的 SKU 预览切片补齐;仍缺绑定时在提交前直接报错拦下。

先检查渲染:

```bash
uv run temu-pod status --job-id 1
```

### 4. 启动本地网页

```bash
uv run temu-pod serve
```

打开 http://127.0.0.1:8765/ ,三个标签页:

- **上架**:拖入多张图案 → 选品类 → 填基础标题 → 开始。每张图一条独立 job,
  串行执行;单条失败只标记该条,不影响其它条。跑完的任务出现「发布」按钮,
  点击时会弹确认框并显示 taskId;旁边的「核对」按钮只读平台状态,用来确认
  上次发布到底成没成。
- **配置**:标题前缀(默认 `【JIT】`)、后缀、违禁词、品类映射,
  **SKU 勾选面板**(拉取平台现有 SKU,勾子集发布;全不勾 = 发全部),
  以及**套图模板选择**(系统模板 + 自建模板一起列出;不勾 = 沿用系统模板,
  商品没有系统模板时至少勾一个,否则本地会拦下)。
- **历史**:批次列表 → 每条 job 的阶段、图号、SPU、错误与事件时间线。

服务只监听 `127.0.0.1`,写请求校验 Origin;页面不引用任何外网资源。

### 5. 发布(真实对外动作)

```bash
uv run temu-pod publish --job-id 1 --confirm-publish
```

必须显式加 `--confirm-publish`,否则直接拒绝、一个请求都不发。已上架成功的 job
会被本地拦下(本地记录和平台实时状态各查一次),确需重发才加 `--force`。

**发布结果未知时不要重发。** 请求已经发出去、但轮询断网/超时时,命令会提示
「结果未知」并以退出码 `3` 结束(与明确失败的 `1` 区分),本地状态保持不变。
这时平台很可能已经上架了,先用核对命令把真实状态取回来:

```bash
uv run temu-pod sync --job-id 1
```

`sync` 只读平台、只写本地库,不会发任何发布请求。网页端对应「核对」按钮。

## 命令一览

| 命令 | 说明 |
|---|---|
| `login --token-json <文件>` | 导入浏览器导出的 token |
| `goods <goodsId> [--preset-id]` | 只读:商品/预设/系统模板/SKU 概况 |
| `templates <goodsId>` | 只读:系统模板 + 自建模板(都带张数) |
| `run --goods-id --preset-id --pattern --base-title [--store-id] [--template-id]` | 上传、标题、提交,停在待发布 |
| `batch --goods-id --preset-id --pattern --pattern ... --base-title [--template-id]` | 多张图串行,失败项跳过并继续 |
| `publish --job-id [--confirm-publish] [--force]` | 真实发布并轮询到结束 |
| `sync --job-id` | 只读平台,把 job 的阶段与 SPU 校正成本地记录(不发布) |
| `status [--job-id]` | 查看本地 job 与事件时间线 |
| `serve [--port]` | 启动本地网页(默认 8765) |

## 数据目录

默认 `<仓库>/data`,可用环境变量覆盖(便于打包到其它机器):

```bash
TEMU_POD_DATA_DIR=D:/temu-pod-data uv run temu-pod goods 96
```

## 测试

```bash
uv run pytest -v
```

测试全部使用 `MockTransport` 与真实抓包夹具,不发任何网络请求。

## 边界(红线)

- 业务请求只访问 `https://taojinchuhai.cn/api`;不操作 Temu 前台/卖家中心。
- **唯一例外**:图库上传的 OSS 预签名 PUT 打到 `taojin-prod-public-assets.oss-cn-hangzhou.aliyuncs.com`,
  原样使用预签名 URL,**不带 `Authorization` 头或任何 token**。
- 发布分两步:`run` / 网页「开始」永远停在待发布;`publish` 需 `--confirm-publish`,
  网页端要求 body 里 `confirm` 精确等于 `"PUBLISH"` 且必须先在弹框里点确定。
  首次实测中每次发布都要人工确认。
- 网页服务只绑 `127.0.0.1`,拒绝 `0.0.0.0`;写请求校验 `Origin`,外部网页发来的写操作一律 403。
- token、抓包内容只存本地,不入库、不外发(`auth.json` / `*.har` 已在 `.gitignore`)。

## 目录结构

```
src/temu_pod/
  config.py      # 数据目录、平台地址、发布模式常量
  models.py      # 数据类与响应解析
  store.py       # SQLite(token 持久化)
  cn_client.py   # HTTP 客户端、错误信封、token 续期、各业务端点
  gallery.py     # 图案上传三段式(create → OSS PUT → confirm)
  titles.py      # 标题规范化与提交前校验
  payload.py     # 提交载荷组装(纯函数)与校验
  tasks.py       # 任务阶段判定与轮询
  pipeline.py    # 单件编排:run_one / publish_and_wait
  reports.py     # job、批次与事件落库
  settings.py    # 本地配置:标题规则、品类映射、SKU 子集
  batch.py       # 串行批次编排(单件失败不中断)
  cli.py         # 命令行入口
  web/
    server.py    # 本地 HTTP 服务(只读 + 写接口 + 本地安全闸)
    runner.py    # 批次单工作线程执行器
    static/      # index.html / app.js / app.css(原生 JS,无 CDN)
tests/
  fixtures/      # 来自真实抓包的响应样本
docs/superpowers/
  specs/         # 设计文档
  plans/         # 当前阶段的计划与工作回顾
    archive/     # 已完成阶段(p1–p4)的计划与实测记录
```
