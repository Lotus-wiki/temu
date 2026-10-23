# temu-pod

Temu 全托管 POD 自动上架系统的本地工具层。当前阶段:**只读数据层**(计划一)。

## 环境

- Python 3.11+
- [uv](https://github.com/astral-sh/uv)

## 快速开始

```bash
uv sync
```

### 1. 导入 token

浏览器登录 https://taojinchuhai.cn,打开 DevTools Console,执行:

```js
localStorage.getItem("taojin_auth")
```

把输出的整段 JSON 保存为本地文件(例如 `tok.json`),然后:

```bash
uv run python -m temu_pod login --token-json tok.json
```

token 存在本地 SQLite(`data/temu-pod.db`),不会外传。access token 会在到期前
60 秒自动续期;收到 401 时自动续期并重试一次。

### 2. 查询商品(只读)

```bash
uv run python -m temu_pod goods 96
```

输出商品标题、类目、店铺、可用模板(轮播/SKU 预览图数量)、SKU 规格列与取值。

## 数据目录

默认 `<仓库>/data`,可用环境变量覆盖(便于打包到其它机器):

```bash
TEMU_POD_DATA_DIR=D:/temu-pod-data uv run python -m temu_pod goods 96
```

## 测试

```bash
uv run pytest -v
```

## 边界(红线)

- 只访问 `https://taojinchuhai.cn/api`;不访问 Temu 前台/卖家中心。
- 当前阶段不含任何写操作(上传、提交、发布)。
- token、抓包内容只存本地。

## 目录结构

```
src/temu_pod/
  config.py      # 数据目录、平台地址、发布模式常量
  models.py      # 数据类与响应解析
  store.py       # SQLite(token 持久化)
  cn_client.py   # HTTP 客户端、错误信封、token 续期
  cli.py         # 命令行入口
tests/
  fixtures/      # 来自真实抓包的响应样本
```
