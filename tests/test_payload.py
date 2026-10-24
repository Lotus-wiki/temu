"""载荷组装测试:与真实成功提交的抓包逐字段比对。"""

from __future__ import annotations

import copy
import json
from dataclasses import replace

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
    build_custom_mockup_template,
    build_mockup_templates,
    build_pattern_assign_mode,
    build_sku_specs,
    build_skus,
    build_shipment,
    build_submit_payload,
    build_upload_materials,
    check_sku_subset,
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


def _extra_sku() -> dict:
    """夹具只有 1 个 SKU;这里造第二个(真实数据里 8 个 SKU 是这个形状)。"""
    return {
        "id": 331,
        "skuName": "30cmX20cm",
        "specText": "30cmX20cm",
        "supplyPrice": "9.9",
        "length": "30",
        "width": "20",
        "height": "1",
        "weight": "40",
        "images": [],
        "packageItems": [],
        "specValues": {"尺码": "30cmX20cm"},
        "specValueRefs": [
            {
                "specId": None,
                "specName": "尺码",
                "specValue": "30cmX20cm",
                "bindingKey": "SPEC_DRAFT:SOURCE:111:265",
                "parentSpecId": 3001,
                "sourceSpecId": 111,
                "goodsSkuSpecId": 111,
                "sourceSpecValueId": 265,
                "goodsSkuSpecValueId": 265,
            }
        ],
        "skuImageBindingKeys": ["SPEC_DRAFT:SOURCE:111:265", "SPEC:111:265"],
    }


def _preset_with_extra_sku(preset, extra: dict):
    snapshot = copy.deepcopy(preset.sku_snapshot)
    snapshot["skus"] = [*snapshot.get("skus", []), extra]
    return replace(preset, sku_snapshot=snapshot)


def test_build_skus_none_keeps_everything():
    """不筛选时必须与今天的行为完全一致。"""
    preset = parse_preset_detail(_fixture("preset_detail.response.json")["data"])
    assert build_skus(preset) == build_skus(preset, None)


def test_build_skus_filters_to_subset():
    preset = parse_preset_detail(_fixture("preset_detail.response.json")["data"])
    assert [s["id"] for s in build_skus(preset, (330,))] == [330]


def test_build_skus_keeps_selection_order():
    preset = parse_preset_detail(_fixture("preset_detail.response.json")["data"])
    two = _preset_with_extra_sku(preset, _extra_sku())
    assert [s["id"] for s in build_skus(two, (331, 330))] == [331, 330]
    assert [s["id"] for s in build_skus(two)] == [330, 331]


def test_template_sku_preview_filtered_with_subset():
    """挑掉的 SKU 不能留着指向它的预览切片。"""
    init = parse_shelf_init(_fixture("shelf_init.response.json")["data"])
    kept = build_mockup_templates(init, sku_value_ids={264})
    previews = [i for t in kept for i in t["images"] if i["imageType"] == "SKU_PREVIEW"]
    assert previews and all(i["goodsSkuSpecValueId"] == 264 for i in previews)

    dropped = build_mockup_templates(init, sku_value_ids={999})
    assert [i for t in dropped for i in t["images"] if i["imageType"] == "SKU_PREVIEW"] == []


def test_check_sku_subset_reports_unknown_and_empty():
    preset = parse_preset_detail(_fixture("preset_detail.response.json")["data"])
    assert check_sku_subset(preset, None) == []
    assert any("999" in p for p in check_sku_subset(preset, (999,)))
    assert any("至少" in p for p in check_sku_subset(preset, ()))


def test_submit_payload_with_subset_drops_other_previews():
    preset = parse_preset_detail(_fixture("preset_detail.response.json")["data"])
    two = _preset_with_extra_sku(preset, _extra_sku())
    payload = build_submit_payload(
        init=parse_shelf_init(_fixture("shelf_init.response.json")["data"]),
        preset=two,
        goods=parse_goods_detail(_fixture("goods_detail.response.json")["data"]),
        pattern_images=[GalleryImage(1, "TJ1", "k.png", "p.png")],
        titles=[TitleRow("TJ1", "标题", "", success=True)],
        public_base_url="https://cdn.example",
        sku_ids=(331,),
    )
    assert [sku["id"] for sku in payload["skus"]] == [331]
    assert [sku["id"] for sku in payload["skuSpecs"]["skus"]] == [331]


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


# ---- 自建套图模板(shelf/init 里没有,必须单独拉) ----

from temu_pod.models import parse_custom_templates
from temu_pod.payload import custom_template_key


def _custom_options():
    return parse_custom_templates(_fixture("mockup_templates_options.response.json"))


def _custom_template(template_id: int):
    return next(t for t in _custom_options() if t.template_id == template_id)


def test_custom_template_options_are_parsed_from_the_real_sample():
    """地垫的模板只存在于 options 接口里;解析丢掉它,提交就永远缺模板。"""
    templates = _custom_options()
    assert [t.template_id for t in templates] == [2070, 2040, 1427]
    first = templates[0]
    assert first.template_name == "矩形地垫2"
    assert len(first.carousel.slices) == 9
    assert first.sku_preview is not None and len(first.sku_preview.slices) == 4
    assert first.carousel.psd_file_id == 3071


def test_custom_template_without_sku_preview_is_tolerated():
    """化妆包模板没有 SKU 预览 PSD;缺这一段不影响它可用。"""
    bag = _custom_template(1427)
    assert bag.sku_preview is None
    assert len(bag.carousel.slices) == 6


def test_custom_template_becomes_submittable_template(monkeypatch):
    template = _custom_template(2070)
    goods = replace(parse_goods_detail(_fixture("goods_detail.response.json")["data"]),
                    first_sku_key="SKU_350")
    built = build_custom_mockup_template(template, goods)

    assert built["templateId"] == 2070
    assert built["templateKey"] == custom_template_key(2070) == "merchant-template-2070"
    assert built["ownerType"] == "MERCHANT"
    assert built["sourceTemplateId"] == 2070
    assert built["previewUrl"] == template.preview_url

    carousel = [i for i in built["images"] if i["imageType"] == "CAROUSEL"]
    assert len(carousel) == 9
    assert [i["sortNo"] for i in carousel] == list(range(1, 10))
    assert all(i["imageSource"] == "CUSTOM_TEMPLATE" for i in carousel)
    assert all(i["needMockup"] is True for i in carousel)
    assert all(i["psdFileId"] == 3071 for i in carousel)
    # 轮播切片的 skuKey 必须是 None,写错会把轮播图挂到某个 SKU 上
    assert all(i["skuKey"] is None for i in carousel)


def test_custom_template_sku_preview_uses_goods_first_sku_key():
    """前端 mo() 固定用 goods detail 第一个 SKU 的编码做 skuKey。"""
    goods = replace(parse_goods_detail(_fixture("goods_detail.response.json")["data"]),
                    first_sku_key="SKU_350")
    built = build_custom_mockup_template(_custom_template(2070), goods)
    previews = [i for i in built["images"] if i["imageType"] == "SKU_PREVIEW"]
    assert len(previews) == 4
    assert all(i["skuKey"] == "SKU_350" for i in previews)
    assert all(i["psdFileId"] == 3072 for i in previews)


def test_custom_template_matches_the_frontend_shape():
    """键集合和键序都与系统模板一致;多出的 bizType 只出现在自建模板上。"""
    goods = replace(parse_goods_detail(_fixture("goods_detail.response.json")["data"]),
                    first_sku_key="SKU_350")
    built = build_custom_mockup_template(_custom_template(2070), goods)
    assert list(built) == [
        "templateId", "templateKey", "templateName", "ownerType", "sourceTemplateId",
        "previewObjectKey", "previewUrl", "images",
    ]
    image = built["images"][0]
    assert list(image) == [
        "templateId", "templateKey", "imageType", "imageSource", "psdFileId",
        "sliceIndex", "sourceObjectKey", "previewUrl", "needMockup", "sortNo",
        "skuKey", "goodsSkuId", "goodsSkuSpecId", "goodsSkuSpecValueId",
        "specName", "specValue", "bizType", "sceneCode",
    ]
    assert image["bizType"] == "MOCKUP_TEMPLATE"
    assert image["sceneCode"] == "MOCKUP_TEMPLATE_PREVIEW"


def test_system_template_images_have_no_biz_type_key():
    """系统模板的 17 键不能因为加了自建模板就多出 bizType。"""
    init = parse_shelf_init(_fixture("shelf_init.response.json")["data"])
    image = build_mockup_templates(init)[0]["images"][0]
    assert "bizType" not in image


def test_submit_payload_uses_custom_template_when_given():
    """没有系统模板的品类,提交体必须带上自建模板,否则平台报"没有选模板"。"""
    goods = replace(parse_goods_detail(_fixture("goods_detail.response.json")["data"]),
                    first_sku_key="SKU_350")
    preset = parse_preset_detail(_fixture("preset_detail.response.json")["data"])

    payload = build_submit_payload(
        init=ShelfInit(goods=Goods(goods_id=95, title="x")),
        preset=preset,
        goods=goods,
        pattern_images=[GalleryImage(1, "TJ1", "k.png", "p.png")],
        titles=[TitleRow("TJ1", "标题", "", success=True)],
        public_base_url="https://cdn.example",
        template_ids=(2070,),
        custom_templates=_custom_options(),
    )
    assert [t["templateId"] for t in payload["mockupTemplates"]] == [2070]
    assert payload["mockupTemplates"][0]["templateKey"] == "merchant-template-2070"
    # 轮播顺序必须和模板里的轮播图逐字段一致(提交时平台按这个顺序出图)
    carousel = [i for i in payload["carouselOrders"] if i["imageType"] == "CAROUSEL"]
    assert len(carousel) == 9
    assert carousel == [
        i for i in payload["mockupTemplates"][0]["images"] if i["imageType"] == "CAROUSEL"
    ]
    assert validate_payload(payload) == []


def test_no_template_error_lists_available_custom_templates():
    """撞到"没有选模板"时,报错必须告诉用户该填哪个模板 id。"""
    from temu_pod.payload import check_template_selection

    problems = check_template_selection(
        ShelfInit(goods=Goods(goods_id=95, title="x")), _custom_options(), None
    )
    assert len(problems) == 1
    assert "没有选模板" in problems[0]
    assert "2070" in problems[0] and "矩形地垫2" in problems[0]
    assert "templateIds" in problems[0]


def test_system_templates_need_no_selection():
    from temu_pod.payload import check_template_selection

    init = parse_shelf_init(_fixture("shelf_init.response.json")["data"])
    assert check_template_selection(init, [], None) == []


def test_unknown_template_id_is_rejected_before_submit():
    from temu_pod.payload import check_template_selection

    init = ShelfInit(goods=Goods(goods_id=95, title="x"))
    problems = check_template_selection(init, _custom_options(), (9999,))
    assert problems and "9999" in problems[0]


def test_selected_system_and_custom_templates_are_merged():
    """同一个品类也可能既有系统模板又想用自建模板,顺序 = 系统在前、自建在后。"""
    from temu_pod.payload import build_selected_templates

    init = parse_shelf_init(_fixture("shelf_init.response.json")["data"])
    goods = parse_goods_detail(_fixture("goods_detail.response.json")["data"])
    merged = build_selected_templates(init, _custom_options(), goods, (2000, 2070))
    assert [t["templateId"] for t in merged] == [2000, 2070]
    assert merged[0]["templateKey"] == "template-2000"
    assert merged[1]["templateKey"] == "merchant-template-2070"


def test_template_selection_keeps_system_only_when_ids_are_empty():
    """没配 templateIds 时行为不变:仍然只用系统模板。"""
    from temu_pod.payload import build_selected_templates

    init = parse_shelf_init(_fixture("shelf_init.response.json")["data"])
    goods = parse_goods_detail(_fixture("goods_detail.response.json")["data"])
    kept = build_selected_templates(init, _custom_options(), goods, None)
    assert [t["templateId"] for t in kept] == [2000]


# ---- SKU 规格图片绑定:平台要求每个 SKU 都有已绑定的 SKU 预览图 ----

def _mattress_preset():
    return parse_preset_detail(_fixture("preset_detail_mattress.response.json")["data"])


def test_custom_template_binds_each_spec_to_a_sku_preview_slice():
    """平台会拒"第1行 SKU 缺少已绑定的规格图片":绑定信息只能走 replacementImages。

    自建模板的预览切片 skuKey 是 goods 首个 SKU(前端 mo()),跟规格绑定键对不上;
    前端会为每个规格值补一条 replacementImage,把 skuKey 换成规格的 bindingKey。
    """
    goods = replace(parse_goods_detail(_fixture("goods_detail.response.json")["data"]),
                    first_sku_key="SKU_350")
    payload = build_submit_payload(
        init=ShelfInit(goods=Goods(goods_id=95, title="x")),
        preset=_mattress_preset(),
        goods=goods,
        pattern_images=[GalleryImage(1, "TJ1", "k.png", "p.png")],
        titles=[TitleRow("TJ1", "标题", "", success=True)],
        public_base_url="https://cdn.example",
        sku_ids=(350, 351, 352, 371),
        template_ids=(2070,),
        custom_templates=_custom_options(),
    )

    replacement = payload["replacementImages"]
    assert [r["targetSpecKey"] for r in replacement] == [
        "尺码-40cmX60cm", "尺码-50cmX80cm", "尺码-60cmX90cm", "尺码-80X120cm",
    ]
    assert [r["skuKey"] for r in replacement] == [
        "SPEC_DRAFT:SOURCE:110:261", "SPEC_DRAFT:SOURCE:110:262",
        "SPEC_DRAFT:SOURCE:110:263", "SPEC_DRAFT:SOURCE:110:300",
    ]
    assert [r["sliceIndex"] for r in replacement] == [1, 2, 3, 4]
    assert [r["sortNo"] for r in replacement] == [1, 2, 3, 4]
    saved = _mattress_preset().sku_snapshot["replacementImages"]
    assert [r["sourceObjectKey"] for r in replacement] == [s["sourceObjectKey"] for s in saved]
    assert all(r["templateId"] == 2070 for r in replacement)
    assert all(r["templateKey"] == "merchant-template-2070" for r in replacement)
    assert all(r["imageType"] == "SKU_PREVIEW" for r in replacement)
    assert all(r["imageSource"] == "CUSTOM_TEMPLATE" for r in replacement)
    assert all(r["bizType"] == "MOCKUP_TEMPLATE" for r in replacement)
    assert all(r["sceneCode"] == "MOCKUP_TEMPLATE_PREVIEW" for r in replacement)
    assert validate_payload(payload) == []


def test_selected_sku_subset_only_binds_selected_specs():
    """只发 350/371 时,不能把另外两个规格的绑定一起塞进去。"""
    goods = replace(parse_goods_detail(_fixture("goods_detail.response.json")["data"]),
                    first_sku_key="SKU_350")
    payload = build_submit_payload(
        init=ShelfInit(goods=Goods(goods_id=95, title="x")),
        preset=_mattress_preset(),
        goods=goods,
        pattern_images=[GalleryImage(1, "TJ1", "k.png", "p.png")],
        titles=[TitleRow("TJ1", "标题", "", success=True)],
        public_base_url="https://cdn.example",
        sku_ids=(350, 371),
        template_ids=(2070,),
        custom_templates=_custom_options(),
    )
    assert [r["skuKey"] for r in payload["replacementImages"]] == [
        "SPEC_DRAFT:SOURCE:110:261", "SPEC_DRAFT:SOURCE:110:300",
    ]


def test_system_template_payload_still_has_no_replacement_images():
    """化妆包走系统模板:预览切片本身就是 SPEC 键,不需要 replacementImages。"""
    payload = _build_golden_payload()
    assert payload["replacementImages"] == []


def test_validate_flags_sku_without_bound_preview_image():
    """模板没有 SKU 预览切片时,本地就和平台一样拦下,不必等一次真实提交。"""
    goods = replace(parse_goods_detail(_fixture("goods_detail.response.json")["data"]),
                    first_sku_key="SKU_350")
    payload = build_submit_payload(
        init=ShelfInit(goods=Goods(goods_id=95, title="x")),
        preset=_mattress_preset(),
        goods=goods,
        pattern_images=[GalleryImage(1, "TJ1", "k.png", "p.png")],
        titles=[TitleRow("TJ1", "标题", "", success=True)],
        public_base_url="https://cdn.example",
        sku_ids=(350,),
        template_ids=(1427,),  # 化妆包模板没有 skuPreview
        custom_templates=_custom_options(),
    )
    problems = validate_payload(payload)
    assert any("已绑定的规格图片" in p for p in problems)
