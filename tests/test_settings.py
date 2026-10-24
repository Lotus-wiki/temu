"""本地配置存储测试。"""

from __future__ import annotations

import sqlite3

from temu_pod.config import DEFAULT_TITLE_PREFIX
from temu_pod.settings import (
    AppConfig,
    CategoryMap,
    SettingsStore,
    TitleRules,
    validate_config,
)


def test_defaults_use_jit_prefix_and_empty_blocked_words(tmp_path):
    config = SettingsStore(tmp_path / "s.db").load()
    assert config.title.prefix == DEFAULT_TITLE_PREFIX == "【JIT】"
    assert config.title.suffix == ""
    assert config.title.blocked_words == ()
    assert config.categories == ()


def test_round_trip(tmp_path):
    store = SettingsStore(tmp_path / "s.db")
    config = AppConfig(
        title=TitleRules(prefix="【JIT】", blocked_words=("促销", "包邮")),
        categories=(CategoryMap("化妆包", 96, 1208, (1216,), (330, 331, 332, 333)),),
    )
    store.save(config)
    assert store.load() == config


def test_sku_ids_empty_means_all_platform_skus(tmp_path):
    store = SettingsStore(tmp_path / "s.db")
    store.save(AppConfig(categories=(CategoryMap("化妆包", 96, 1208),)))
    assert store.load().sku_ids_for(96) is None  # 不筛选
    assert store.load().sku_ids_for(999) is None  # 未配置的 goods 也不筛选


def test_sku_ids_subset_is_picked_up():
    config = AppConfig(categories=(CategoryMap("化妆包", 96, 1208, (), (330, 332)),))
    assert config.sku_ids_for(96) == (330, 332)


def test_validate_rejects_non_positive_sku_id():
    config = AppConfig(categories=(CategoryMap("化妆包", 96, 1208, (), (0,)),))
    assert any("SKU" in problem for problem in validate_config(config))


def test_validate_rejects_duplicate_category_and_goods():
    config = AppConfig(
        categories=(
            CategoryMap("化妆包", 96, 1208),
            CategoryMap("化妆包", 96, 1209),
        )
    )
    problems = validate_config(config)
    assert any("名称重复" in p for p in problems)
    assert any("被多个品类引用" in p for p in problems)


def test_from_dict_tolerates_garbage():
    config = AppConfig.from_dict({"title": "nope", "categories": [1, 2]})
    assert config.title.prefix == DEFAULT_TITLE_PREFIX
    assert config.categories == ()


def test_from_dict_keeps_valid_categories_around_bad_ones():
    config = AppConfig.from_dict(
        {
            "categories": [
                {"key": "化妆包", "goodsId": 96, "presetId": 1208, "skuIds": [330]},
                {"key": "坏的", "goodsId": "abc"},
                {"key": "地毯", "goodsId": "97", "presetId": "1209"},
            ]
        }
    )
    assert [c.key for c in config.categories] == ["化妆包", "地毯"]
    assert config.categories[1].goods_id == 97
    assert config.categories[0].sku_ids == (330,)


def test_corrupt_json_falls_back_to_default_without_overwriting(tmp_path):
    path = tmp_path / "s.db"
    store = SettingsStore(path)
    store.save(AppConfig(categories=(CategoryMap("化妆包", 96, 1208),)))

    conn = sqlite3.connect(path)
    conn.execute("UPDATE app_config SET value='not json' WHERE key='app'")
    conn.commit()
    conn.close()

    assert SettingsStore(path).load().categories == ()

    # 磁盘上还是坏数据,证明 load() 没有擅自改写
    conn = sqlite3.connect(path)
    value = conn.execute("SELECT value FROM app_config WHERE key='app'").fetchone()[0]
    conn.close()
    assert value == "not json"


def test_to_dict_uses_camel_case_for_the_web_layer():
    config = AppConfig(
        title=TitleRules(blocked_words=("促销",)),
        categories=(CategoryMap("化妆包", 96, 1208, (1216,), (330,)),),
    )
    data = config.to_dict()
    assert data["title"]["blockedWords"] == ["促销"]
    assert data["categories"][0] == {
        "key": "化妆包",
        "goodsId": 96,
        "presetId": 1208,
        "storeIds": [1216],
        "skuIds": [330],
        "templateIds": [],
    }


def test_template_ids_round_trip_and_none_when_empty(tmp_path):
    """templateIds 是「这条品类用哪些套图模板」;没填表示沿用系统模板。"""
    store = SettingsStore(tmp_path / "s.db")
    store.save(AppConfig(categories=(CategoryMap("地垫", 95, 1226, (1216,), (350,), (2070,)),)))
    loaded = store.load()
    assert loaded.category_for(95).template_ids == (2070,)
    assert loaded.template_ids_for(95) == (2070,)
    assert loaded.template_ids_for(96) is None


def test_empty_template_ids_means_use_system_templates(tmp_path):
    config = AppConfig(categories=(CategoryMap("化妆包", 96, 1208),))
    assert config.template_ids_for(96) is None


def test_validate_rejects_non_positive_template_id():
    config = AppConfig(categories=(CategoryMap("地垫", 95, 1226, (), (), (0,)),))
    assert any("模板" in problem for problem in validate_config(config))
