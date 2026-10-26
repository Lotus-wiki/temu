from datetime import datetime, timezone

import pytest

from temu_pod.models import Tokens, parse_expiry, tokens_from_browser_json


def test_parse_expiry_iso():
    assert parse_expiry("2026-10-23T11:23:03Z") == datetime(2026, 10, 23, 11, 23, 3, tzinfo=timezone.utc)


def test_parse_expiry_epoch_seconds():
    assert parse_expiry(1792754583) == datetime(2026, 10, 23, 11, 23, 3, tzinfo=timezone.utc)


def test_parse_expiry_epoch_millis():
    assert parse_expiry(1792754583000) == datetime(2026, 10, 23, 11, 23, 3, tzinfo=timezone.utc)


@pytest.mark.parametrize("value", [None, "", "not-a-date"])
def test_parse_expiry_bad_values_return_none(value):
    assert parse_expiry(value) is None


# ---- 计划一延后 minors #11 #12 ----


def test_tokens_repr_hides_secrets():
    """异常回溯和日志里会打 repr,凭据不能跟着出去。"""
    text = repr(Tokens("access-secret-abc", "refresh-secret-xyz"))
    assert "access-secret-abc" not in text
    assert "refresh-secret-xyz" not in text


@pytest.mark.parametrize("value", ["1792754583", "1792754583000"])
def test_parse_expiry_accepts_numeric_strings(value):
    """平台偶尔把 epoch 当字符串回,解析失败会让提前续期整个失效。"""
    assert parse_expiry(value) == datetime(2026, 10, 23, 11, 23, 3, tzinfo=timezone.utc)


def test_parse_expiry_prefers_iso_over_epoch_for_digit_strings():
    """"20261023" 是合法 ISO 基本格式;不能因为全是数字就先当 epoch。"""
    assert parse_expiry("20261023") == datetime(2026, 10, 23, tzinfo=timezone.utc)


def test_tokens_from_browser_json_camel_case():
    tokens = tokens_from_browser_json(
        {
            "accessToken": "a",
            "refreshToken": "r",
            "accessTokenExpiresAt": 1792754583000,
            "refreshTokenExpiresAt": "2026-11-22T11:23:03Z",
        }
    )
    assert tokens.access_token == "a"
    assert tokens.refresh_token == "r"
    assert tokens.access_expires_at == datetime(2026, 10, 23, 11, 23, 3, tzinfo=timezone.utc)


def test_tokens_from_browser_json_snake_case():
    tokens = tokens_from_browser_json({"access_token": "a", "refresh_token": "r"})
    assert tokens == Tokens("a", "r", None, None)


def test_tokens_from_browser_json_missing_token_raises():
    with pytest.raises(ValueError):
        tokens_from_browser_json({"accessToken": "", "refreshToken": "r"})


# ---- Task 6: shelf/init 解析 ----

import json
from pathlib import Path

from temu_pod.models import parse_shelf_init

FIXTURES = Path(__file__).parent / "fixtures"


def _load(name):
    """返回响应信封的内层 data(解析器只认 data,信封归客户端)。"""
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))["data"]


def test_parse_shelf_init_goods_and_store():
    parsed = parse_shelf_init(_load("shelf_init.response.json"))
    assert parsed.goods.goods_id == 96
    assert parsed.goods.category_name == "化妆包"
    assert parsed.stores[0].store_id == 1216


def test_parse_shelf_init_templates():
    parsed = parse_shelf_init(_load("shelf_init.response.json"))
    assert len(parsed.mockup_templates) == 1
    template = parsed.mockup_templates[0]
    assert template.template_id == 2000
    assert len(template.images) == 9
    sku_previews = [i for i in template.images if i.image_type == "SKU_PREVIEW"]
    assert sku_previews[0].sku_key == "SPEC:111:264"
    assert sku_previews[0].spec_value == "22cmX15cm"


def test_parse_shelf_init_skus():
    parsed = parse_shelf_init(_load("shelf_init.response.json"))
    assert parsed.sku.spec_columns == ["尺码"]
    assert parsed.sku.specs[0].values[0].spec_value == "22cmX15cm"
    assert parsed.sku.skus[0].id == 330
    assert parsed.sku.skus[0].supply_price == 3.0
    assert parsed.sku.skus[0].weight == 28.0
    # 配置页勾选 SKU 时要显示规格文字
    assert parsed.sku.skus[0].spec_values[0].spec_name == "尺码"
    assert parsed.sku.skus[0].spec_values[0].spec_value == "22cmX15cm"


def test_parse_shelf_init_tolerates_missing_sections():
    minimal = {"goods": {"goodsId": 1, "goodsTitle": "x"}}
    parsed = parse_shelf_init(minimal)
    assert parsed.stores == []
    assert parsed.mockup_templates == []
    assert parsed.sku.spec_columns == []
    assert parsed.category is None


# ---- Task 7: preset 解析 ----

from temu_pod.models import parse_preset_detail, parse_preset_page


def test_parse_preset_page():
    presets = parse_preset_page(_load("preset_page.response.json"))
    assert presets
    assert all(p.preset_id > 0 for p in presets)


def test_parse_preset_detail():
    detail = parse_preset_detail(_load("preset_detail.response.json"))
    assert detail.preset_id == 1208
    assert detail.save_scopes == ["STORE", "CATEGORY", "ATTRIBUTE", "SKU"]
    assert detail.store_ids == [1216]
    assert detail.category.category_id == 19669
    assert detail.sku_count == 1


def test_parse_preset_detail_tolerates_nulls():
    detail = parse_preset_detail({"presetId": 1, "presetName": "x"})
    assert detail.store_ids == []
    assert detail.category is None
    assert detail.sku_count == 0


# ---- Final review fixes ----

import json as _json


def test_tokens_from_browser_json_accepts_quoted_json_string():
    inner = _json.dumps({"accessToken": "a", "refreshToken": "r"})
    quoted = _json.dumps(inner)  # DevTools 把字符串显示为带引号的文本
    tokens = tokens_from_browser_json(quoted)
    assert tokens.access_token == "a"
    assert tokens.refresh_token == "r"


@pytest.mark.parametrize("bad", ["[]", '"not json"', "[1,2]"])
def test_tokens_from_browser_json_rejects_non_object(bad):
    with pytest.raises(ValueError):
        tokens_from_browser_json(bad)


def test_parse_shelf_init_tolerates_bad_category_id():
    parsed = parse_shelf_init({"goods": {"goodsId": 1}, "category": {"categoryId": ""}})
    assert parsed.category is None


def test_parse_shelf_init_tolerates_non_numeric_category_id():
    parsed = parse_shelf_init({"goods": {"goodsId": 1}, "category": {"categoryId": "abc"}})
    assert parsed.category is None


def test_parse_shelf_init_tolerates_bad_template_id():
    parsed = parse_shelf_init(
        {"goods": {"goodsId": 1}, "mockupTemplates": [{"templateId": "T1", "templateName": "x"}]}
    )
    assert parsed.mockup_templates[0].template_id == 0
    assert parsed.mockup_templates[0].template_name == "x"


def test_parse_shelf_init_rejects_envelope_shaped_input():
    """去掉 _unwrap 后,完整信封不应被静默当成数据(它会缺 goods,但不该丢字段)。"""
    envelope = {"code": 0, "data": {"goods": {"goodsId": 99, "goodsTitle": "t"}}}
    parsed = parse_shelf_init(envelope)
    assert parsed.goods.goods_id == 0  # 信封不是数据;调用方必须传内层 data


# ---- 计划二 Task 1:图库 / 标题 / 任务 / 商品详情解析 ----

from helpers import _fixture
from temu_pod.models import (
    parse_confirm_result,
    parse_goods_detail,
    parse_publish_items,
    parse_submit_result,
    parse_task_page,
    parse_title_rows,
    parse_upload_tokens,
)


def test_parse_upload_tokens_reads_url_and_headers():
    tokens = parse_upload_tokens({"items": [{
        "galleryImageId": 2406805, "clientItemNo": "1-abcd",
        "objectKey": "v2/gallery/x.png",
        "uploadUrl": "https://oss.example/x.png?sig=1",
        "headers": {"Content-Type": "image/png"},
    }]})
    assert tokens[0].gallery_image_id == 2406805
    assert tokens[0].client_item_no == "1-abcd"
    assert tokens[0].upload_url.endswith("sig=1")
    assert tokens[0].headers == {"Content-Type": "image/png"}


def test_parse_confirm_result_splits_success_and_failure():
    images, failed = parse_confirm_result({"items": [
        {"galleryImageId": 1, "success": True, "pictureNo": "TJ26AAA",
         "originalFileName": "a.png"},
        {"galleryImageId": 2, "success": False, "errorMessage": "校验失败"},
    ]})
    assert [i.picture_no for i in images] == ["TJ26AAA"]
    assert images[0].file_name == "a.png"
    assert failed == 1


def test_parse_title_rows_keeps_failure_flag():
    rows = parse_title_rows(_fixture("title_generate.response.json")["data"])
    assert len(rows) == 2
    assert all(r.success and r.title_cn for r in rows)


def test_parse_task_page_reads_counts():
    tasks = parse_task_page(_fixture("task_page.response.json")["data"])
    first = tasks[0]
    assert first.task_id == 20562
    assert (first.total_count, first.mockup_success_count,
            first.publish_success_count, first.failed_count) == (2, 2, 2, 0)
    assert first.listing_status == "SUCCESS"


def test_parse_publish_items_reads_spu():
    items = parse_publish_items(_fixture("publish_items.response.json")["data"])
    assert len(items) == 2
    assert all(i.status == 4 and i.spu.isdigit() for i in items)


def test_parse_publish_items_keeps_mockup_image_set():
    """套图成品图集:网页上要做缩略图,不能只留一张预览图。"""
    items = parse_publish_items(_fixture("publish_items.response.json")["data"])
    first = items[0]
    assert len(first.mockup_images) == 9
    assert [i.sort_no for i in first.mockup_images] == list(range(9))
    assert all(i.object_key.startswith("render-result/20562/2276898/") for i in first.mockup_images)
    assert {i.image_type for i in first.mockup_images} == {"CAROUSEL", "SKU_PREVIEW"}


def test_parse_publish_items_skips_entries_without_object_key():
    items = parse_publish_items(
        {
            "records": [
                {
                    "subTaskId": 1,
                    "mockupImages": [
                        {"objectKey": "a.jpg", "sortNo": 2},
                        {"imageType": "CAROUSEL"},  # 没 objectKey:渲染不出图,丢掉
                        "not-a-dict",
                        {"objectKey": "b.jpg", "sortNo": 1},
                    ],
                }
            ]
        }
    )
    assert [i.object_key for i in items[0].mockup_images] == ["b.jpg", "a.jpg"]


def test_parse_goods_detail_reads_shipment_and_materials():
    goods = parse_goods_detail(_fixture("goods_detail.response.json")["data"])
    assert goods.goods_id == 96
    assert goods.delivery_time == 0
    assert goods.delivery_time_text == "24小时发货"
    assert goods.upload_materials and goods.upload_materials[0]["objectKey"]


def test_parse_submit_result_returns_batch_and_ids():
    batch_no, task_ids = parse_submit_result(_fixture("submit.response.json")["data"])
    assert batch_no.startswith("SSB")
    assert task_ids == [20562]


def test_parsers_tolerate_missing_keys():
    assert parse_task_page({}) == []
    assert parse_publish_items({}) == []
    assert parse_title_rows({}) == []
    assert parse_upload_tokens({}) == []
    assert parse_submit_result({}) == ("", [])
