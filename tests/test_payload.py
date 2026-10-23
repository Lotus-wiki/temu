"""载荷组装测试:与真实成功提交的抓包逐字段比对。"""

from __future__ import annotations

import json

from helpers import FIXTURES, _fixture

from temu_pod.config import PUBLISH_MODE_REVIEW_FIRST
from temu_pod.models import (
    GalleryImage,
    Goods,
    MockupTemplateRef,
    ShelfInit,
    TemplateImageRef,
    TitleRow,
    parse_goods_detail,
    parse_preset_detail,
    parse_shelf_init,
)
from temu_pod.payload import (
    build_attributes,
    build_carousel_orders,
    build_mockup_templates,
    build_pattern_assign_mode,
    build_sku_specs,
    build_skus,
    build_shipment,
    build_submit_payload,
    build_upload_materials,
    validate_payload,
)

GOLDEN = json.loads((FIXTURES / "submit_payload.golden.json").read_text(encoding="utf-8"))


def _drop_volatile(obj):
    """templateName 是展示字段、publishMode 是项目固定值(样本是 IMMEDIATE),对比时忽略。"""
    if isinstance(obj, dict):
        return {
            k: _drop_volatile(v) for k, v in obj.items() if k not in ("templateName", "publishMode")
        }
    if isinstance(obj, list):
        return [_drop_volatile(v) for v in obj]
    return obj


def _img(image_type: str, slice_index: int) -> TemplateImageRef:
    return TemplateImageRef(
        image_type=image_type,
        slice_index=slice_index,
        image_source="OFFICIAL_TEMPLATE",
        need_mockup=True,
        sku_key="SPEC:1:2" if image_type == "SKU_PREVIEW" else None,
        spec_name="尺码" if image_type == "SKU_PREVIEW" else None,
        spec_value="22cmX15cm" if image_type == "SKU_PREVIEW" else None,
        psd_file_id=2961,
        source_object_key=f"k/{slice_index}.png",
        preview_url=f"https://cdn/k/{slice_index}.png",
        sort_no=0 if image_type == "SKU_PREVIEW" else slice_index,
        goods_sku_spec_id=111 if image_type == "SKU_PREVIEW" else None,
        goods_sku_spec_value_id=264 if image_type == "SKU_PREVIEW" else None,
    )


def _init_with_images(images: list[TemplateImageRef]) -> ShelfInit:
    templates = []
    if images:
        templates.append(
            MockupTemplateRef(
                template_id=2000,
                template_name="罗尔尼化妆包",
                owner_type="ADMIN",
                images=images,
                preview_object_key="k/preview.png",
            )
        )
    return ShelfInit(goods=Goods(goods_id=96, title="x"), mockup_templates=templates)


def test_build_mockup_templates_matches_golden():
    init = parse_shelf_init(_fixture("shelf_init.response.json")["data"])
    assert _drop_volatile(build_mockup_templates(init)) == _drop_volatile(
        GOLDEN["mockupTemplates"]
    )


def test_template_has_exactly_eight_keys_in_order():
    init = parse_shelf_init(_fixture("shelf_init.response.json")["data"])
    template = build_mockup_templates(init)[0]
    assert list(template) == [
        "templateId",
        "templateKey",
        "templateName",
        "ownerType",
        "sourceTemplateId",
        "previewObjectKey",
        "previewUrl",
        "images",
    ]
    assert template["templateKey"] == "template-2000"
    assert template["previewUrl"] == ""


def test_image_has_seventeen_keys_and_expected_scene():
    init = parse_shelf_init(_fixture("shelf_init.response.json")["data"])
    image = build_mockup_templates(init)[0]["images"][0]
    assert list(image) == [
        "templateId",
        "templateKey",
        "imageType",
        "imageSource",
        "psdFileId",
        "sliceIndex",
        "sourceObjectKey",
        "previewUrl",
        "needMockup",
        "sortNo",
        "skuKey",
        "goodsSkuId",
        "goodsSkuSpecId",
        "goodsSkuSpecValueId",
        "specName",
        "specValue",
        "sceneCode",
    ]
    assert image["sceneCode"] == "MOCKUP_TEMPLATE_PREVIEW"


def test_carousel_images_get_sequential_sort_no_and_sku_preview_keeps_its_own():
    init = parse_shelf_init(_fixture("shelf_init.response.json")["data"])
    images = build_mockup_templates(init)[0]["images"]
    carousel = [i for i in images if i["imageType"] == "CAROUSEL"]
    sku_preview = [i for i in images if i["imageType"] == "SKU_PREVIEW"]
    assert [i["sortNo"] for i in carousel] == list(range(1, len(carousel) + 1))
    assert [i["sortNo"] for i in sku_preview] == [0]
    assert images[: len(carousel)] == carousel  # CAROUSEL 在前


def test_carousel_is_capped_at_ten():
    init = _init_with_images([_img("CAROUSEL", n) for n in range(1, 15)])
    template = build_mockup_templates(init)[0]
    assert len([i for i in template["images"] if i["imageType"] == "CAROUSEL"]) == 10


def test_build_carousel_orders_reuses_template_image_objects():
    init = parse_shelf_init(_fixture("shelf_init.response.json")["data"])
    templates = build_mockup_templates(init)
    orders = build_carousel_orders(templates)
    assert orders == GOLDEN["carouselOrders"]
    assert orders[0] is templates[0]["images"][0]  # 同一对象,不是副本


def test_empty_init_yields_empty_lists():
    assert build_mockup_templates(_init_with_images([])) == []
    assert build_carousel_orders([]) == []


# ---- Task 5:属性、素材、SKU 与完整提交体 ----

PUBLIC_BASE = "https://taojin-prod-public-assets.oss-cn-hangzhou.aliyuncs.com"


def _build_golden_payload():
    init_data = _fixture("shelf_init.response.json")["data"]
    init = parse_shelf_init(init_data)
    preset = parse_preset_detail(_fixture("preset_detail.response.json")["data"])
    goods = parse_goods_detail(_fixture("goods_detail.response.json")["data"])
    patterns = [
        GalleryImage(
            2403301,
            "TJ261023G222TX158AGY",
            "v2/gallery/image/user/3971/2026/10/23/dcab0207-324d-418c-887b-7d09cbee342a.png",
            "202610230004.png",
        ),
        GalleryImage(
            2403300,
            "TJ261023G222TX12QE4H",
            "v2/gallery/image/user/3971/2026/10/23/a0d524d8-0ff9-4100-a201-f807894f74b3.png",
            "202610230003.png",
        ),
    ]
    titles = [
        TitleRow(r["pictureNo"], r["titleCn"], r["titleEn"], True, None) for r in GOLDEN["titles"]
    ]
    return build_submit_payload(
        init=init,
        preset=preset,
        goods=goods,
        pattern_images=patterns,
        titles=titles,
        public_base_url=init_data["patternImagePublicBaseUrl"],
    )


def test_build_attributes_matches_golden():
    preset = parse_preset_detail(_fixture("preset_detail.response.json")["data"])
    attrs = build_attributes(preset, PUBLIC_BASE)
    assert attrs == GOLDEN["attributes"]


def test_build_attributes_fills_missing_value_code():
    preset = parse_preset_detail({"attributeSnapshot": {"attributes": [{"id": "x"}]}})
    attrs = build_attributes(preset, PUBLIC_BASE)
    assert attrs["attributes"][0]["valueCode"] == ""


def test_build_upload_materials_matches_golden():
    goods = parse_goods_detail(_fixture("goods_detail.response.json")["data"])
    preset = parse_preset_detail(_fixture("preset_detail.response.json")["data"])
    attrs = build_attributes(preset, PUBLIC_BASE)
    assert build_upload_materials(goods, attrs) == GOLDEN["uploadMaterials"]


def test_build_upload_materials_without_materials():
    goods = parse_goods_detail({"goodsId": 1, "uploadMaterials": []})
    out = build_upload_materials(goods, {"form": {"packageImages": [], "videos": []}})
    assert out["materialImage"] is None
    assert out["materialImgUrl"] == ""


def test_build_shipment_normalizes_zero_delivery_time():
    goods = parse_goods_detail(_fixture("goods_detail.response.json")["data"])
    assert goods.delivery_time == 0
    assert build_shipment(goods)["deliveryTime"] is None


def test_build_skus_clears_images_and_matches_golden():
    preset = parse_preset_detail(_fixture("preset_detail.response.json")["data"])
    skus = build_skus(preset)
    assert all(s["images"] == [] for s in skus)
    assert skus == GOLDEN["skus"]


def test_build_sku_specs_matches_golden():
    preset = parse_preset_detail(_fixture("preset_detail.response.json")["data"])
    goods = parse_goods_detail(_fixture("goods_detail.response.json")["data"])
    assert build_sku_specs(preset, goods, build_skus(preset)) == GOLDEN["skuSpecs"]


def test_full_payload_matches_golden_byte_for_byte():
    payload = _build_golden_payload()
    assert list(payload) == list(GOLDEN)  # 键序一致
    assert _drop_volatile(payload) == _drop_volatile(GOLDEN)  # 忽略 templateName/publishMode


def test_payload_is_review_first():
    payload = _build_golden_payload()
    assert payload["publishMode"] == PUBLISH_MODE_REVIEW_FIRST
    assert "IMMEDIATE" not in json.dumps(payload, ensure_ascii=False)


def test_pattern_assign_mode_falls_back_to_limit():
    preset = parse_preset_detail({"storeSnapshot": {"storeIds": [1]}})
    assert build_pattern_assign_mode(preset) == "LIMIT"


def test_validate_payload_accepts_golden_shape():
    assert validate_payload(_build_golden_payload()) == []


def test_validate_payload_rejects_title_count_mismatch():
    payload = _build_golden_payload()
    payload["titles"] = payload["titles"][:1]
    assert any("标题数量" in p for p in validate_payload(payload))


def test_validate_payload_rejects_unknown_picture_no():
    payload = _build_golden_payload()
    payload["titles"][0]["pictureNo"] = "TJ_NOT_EXIST"
    assert any("印花图号" in p for p in validate_payload(payload))


def test_validate_payload_rejects_missing_material_image():
    payload = _build_golden_payload()
    payload["uploadMaterials"]["materialImgUrl"] = ""
    assert any("素材图" in p for p in validate_payload(payload))
