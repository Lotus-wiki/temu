"""标题生成结果的规范化与校验。"""

from __future__ import annotations

import re

from temu_pod.models import TitleRow

# 前端 _u():只留可打印 ASCII,统一连字符/引号,压缩空白
_DASHES = str.maketrans({"–": "-", "—": "-", "−": "-"})
_SINGLE_QUOTES = str.maketrans({"‘": "'", "’": "'"})
_DOUBLE_QUOTES = str.maketrans({"“": '"', "”": '"'})


def sanitize_english(text: str) -> str:
    cleaned = (text or "").strip()
    cleaned = cleaned.translate(_DASHES).translate(_SINGLE_QUOTES).translate(_DOUBLE_QUOTES)
    cleaned = cleaned.replace(" ", " ")
    cleaned = re.sub(r"[^\x20-\x7E]", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.strip()


def normalize_row(row: TitleRow) -> dict:
    """提交用的四键形态:中文只 trim,英文走 ASCII 规范化。"""
    return {
        "storeId": None,
        "pictureNo": row.picture_no,
        "titleCn": (row.title_cn or "").strip(),
        "titleEn": sanitize_english(row.title_en),
    }


def check_rows(rows: list[TitleRow], expected_picture_nos: list[str]) -> list[str]:
    """返回问题清单,空列表表示可以提交。"""
    problems: list[str] = []
    expected = list(expected_picture_nos)

    if len(rows) != len(expected):
        problems.append(f"标题数量 {len(rows)} 与印花图数量 {len(expected)} 不一致")

    actual_nos = {row.picture_no for row in rows}
    missing = [no for no in expected if no not in actual_nos]
    if missing:
        problems.append(f"缺少这些印花图的标题:{'、'.join(missing)}")

    unexpected = [no for no in actual_nos if no not in set(expected)]
    if unexpected:
        problems.append(f"标题里出现未提交的印花图号:{'、'.join(unexpected)}")

    for row in rows:
        if not row.success:
            detail = row.error_message or "未知原因"
            problems.append(f"印花图 {row.picture_no} 标题生成失败:{detail}")
        elif not (row.title_cn or "").strip():
            problems.append(f"印花图 {row.picture_no} 的中文标题为空")

    return problems
