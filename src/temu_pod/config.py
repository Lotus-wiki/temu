import os
from pathlib import Path

API_BASE_URL = "https://taojinchuhai.cn/api"

# 图库上传与套图成品(render-result/v2/mockup/...)的公共 OSS 地址。
# 前端缩略图不直接引用它,而是走本机 /api/media 代理(见 web/server.py)。
PUBLIC_ASSET_BASE_URL = "https://taojin-prod-public-assets.oss-cn-hangzhou.aliyuncs.com"

PUBLISH_MODE_REVIEW_FIRST = "REVIEW_FIRST"

# 自建套图模板的切片边长。平台前端(CAROUSEL)硬性要求 1:1 且每边 ≥800,
# 直接钉在 800:再大只是徒增上传体积,渲染尺寸由平台按需缩放。
TEMPLATE_SLICE_SIZE = 800

# 所有品类的标题前缀默认值。注意:这是作为 titlePrefix 参数交给平台拼接的,
# 本地绝不往标题字符串里塞前缀(平台会自己加,重复会变成【JIT】【JIT】…)。
DEFAULT_TITLE_PREFIX = "【JIT】"

_REPO_ROOT = Path(__file__).resolve().parents[2]


def data_dir() -> Path:
    """本地数据目录,可用环境变量 TEMU_POD_DATA_DIR 覆盖(便于打包与多机使用)。"""
    override = os.environ.get("TEMU_POD_DATA_DIR")
    path = Path(override) if override else _REPO_ROOT / "data"
    path.mkdir(parents=True, exist_ok=True)
    return path


def db_path() -> Path:
    return data_dir() / "temu-pod.db"
