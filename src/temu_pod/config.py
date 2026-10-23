import os
from pathlib import Path

API_BASE_URL = "https://taojinchuhai.cn/api"

PUBLISH_MODE_REVIEW_FIRST = "REVIEW_FIRST"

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
