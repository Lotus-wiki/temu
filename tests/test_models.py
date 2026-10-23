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
