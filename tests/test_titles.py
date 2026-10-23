"""标题生成接口与结果校验。"""

from __future__ import annotations

import json

import httpx
from helpers import _fixture, make_client

from temu_pod.models import GalleryImage, TitleRow
from temu_pod.titles import check_rows, normalize_row


def test_generate_titles_posts_pattern_images_and_returns_rows():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=_fixture("title_generate.response.json"))

    rows = make_client(handler).generate_titles(
        goods_id=96,
        pattern_images=[GalleryImage(2403301, "TJ261023G222TX158AGY", "k1", "a.png")],
        base_title="1PC 化妆包",
    )
    body = seen["body"]
    assert body["goodsId"] == 96
    assert body["titleLanguage"] == "ZH"
    assert body["titlePrefix"] == "" and body["titleSuffix"] == ""
    assert body["blockedWords"] == []
    assert body["patternImages"] == [
        {"galleryImageId": 2403301, "storeId": None, "pictureNo": "TJ261023G222TX158AGY"}
    ]
    assert len(rows) == 2 and rows[0].title_cn


def test_check_rows_flags_missing_and_failed():
    ok = TitleRow("A", "标题", "", True, None)
    bad = TitleRow("B", "", "", False, "生成失败")
    assert check_rows([ok], ["A"]) == []
    assert any("B" in p for p in check_rows([ok], ["A", "B"]))
    assert any("生成失败" in p for p in check_rows([ok, bad], ["A", "B"]))
    assert any("为空" in p for p in check_rows([TitleRow("A", " ", "", True, None)], ["A"]))


def test_normalize_row_trims_chinese_and_sanitizes_english():
    row = TitleRow("A", "  中文标题  ", "Café — 杯", True, None)
    out = normalize_row(row)
    assert out["titleCn"] == "中文标题"
    assert out["titleEn"] == "Caf -"  # 非 ASCII 删除、连字符归一、空白压缩、首尾 trim
    assert out["pictureNo"] == "A"


def test_generate_titles_does_not_reorder_rows():
    def handler(request):
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "rows": [
                        {"pictureNo": "B", "titleCn": "标题B", "success": True},
                        {"pictureNo": "A", "titleCn": "标题A", "success": True},
                    ]
                },
            },
        )

    rows = make_client(handler).generate_titles(
        96,
        [GalleryImage(1, "A", "k", "a.png"), GalleryImage(2, "B", "k", "b.png")],
        base_title="x",
    )
    assert [r.picture_no for r in rows] == ["B", "A"]  # 不重排,交给 check_rows 校验
