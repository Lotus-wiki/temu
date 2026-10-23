import os
from pathlib import Path

API_BASE_URL = "https://taojinchuhai.cn/api"

PUBLISH_MODE_REVIEW_FIRST = "REVIEW_FIRST"

_REPO_ROOT = Path(__file__).resolve().parents[2]


def data_dir() -> Path:
    """本地数据目录,可用环境变量 TEMU_POD_DATA_DIR 覆盖(便于打包与多机使用)。"""
    override = os.environ.get("TEMU_POD_DATA_DIR")
    path = Path(override) if override else _REPO_ROOT / "data"
    path.mkdir(parents=True, exist_ok=True)
    return path


def db_path() -> Path:
    return data_dir() / "temu-pod.db"
