"""提交载荷组装:纯函数,不碰网络。"""

from __future__ import annotations

import copy

from temu_pod.config import PUBLISH_MODE_REVIEW_FIRST
from temu_pod.models import (
    CustomTemplateRef,
    CustomTemplateSlice,
    GalleryImage,
    GoodsDetail,
    MockupTemplateRef,
    PresetDetail,
    ShelfInit,
    TemplateImageRef,
    TitleRow,
)
from temu_pod.titles import normalize_row

# 前端常量 rk:每个模板的轮播图上限
MAX_CAROUSEL_PER_TEMPLATE = 10

SCENE_CODE = "MOCKUP_TEMPLATE_PREVIEW"

# 自建模板的切片多带一个 bizType;系统模板没有这个键
CUSTOM_BIZ_TYPE = "MOCKUP_TEMPLATE"

# ---- 前端提交时的固定键序(与抓包逐字段核对过,不要随手调换) ----

ATTRIBUTE_KEYS = [
    "id", "attributeId", "attributeCode", "attributeName", "propName", "templatePid",
    "pid", "refPid", "vid", "required", "isRequired", "valueCode", "propValue",
    "attributeValue", "valueText", "valueUnit", "numberInputValue", "valueExtendInfo",
    "controlType", "inputType", "sort", "values",
]

ATTRIBUTE_VALUE_KEYS = [
    "attributeValue", "attributeValueId", "valueCode", "vid", "propValue",
    "valueUnit", "sort",
]

FORM_KEYS = [
    "originCountry", "originProvince", "isCustomGoods", "customizedTechnologyType",
    "customizedTechnologyFirstType", "customizedTechnologyTwiceType", "shape", "editType",
    "material", "shippingMode", "weightRange", "craft", "materialType", "textileMaterial",
    "coverMaterial", "coverMaterialRatio", "packageType", "packageShape", "packageImages",
    "videos", "brandSource", "brandId", "brandName",
]

PACKAGE_IMAGE_KEYS = ["objectKey", "fileName", "previewUrl", "materialId"]

# attributes 里这几个嵌套小对象也有固定键序
CUSTOMIZED_TECHNOLOGY_TEXT_KEYS = ["technologyType", "firstType", "twiceType"]

SKU_PACKAGE_ITEM_KEYS = ["accessory", "quantity"]

SKU_SPEC_VALUE_REF_KEYS = [
    "bindingKey", "sourceSpecId", "sourceSpecValueId", "goodsSkuSpecId",
    "goodsSkuSpecValueId", "parentSpecId", "specId", "specName", "specValue",
]

ATTRIBUTES_KEYS = [
    "form", "customizedTechnologyReq", "customizedTechnologyText",
    "productSaleExtAttrReq", "productOuterPackageReq", "productOuterPackageText",
    "attributes", "originName", "originCode", "material", "craft",
]

SKU_KEYS = [
    "id", "clientSkuKey", "sourceSkuId", "skuName", "specText", "specValues", "skuCode",
    "costPrice", "supplyPrice", "barcodeType", "barcode", "isSensitive",
    "sensitiveAttribute", "sensitiveTypes", "liquidCapacity", "knifeLength",
    "knifeTipAngle", "batteryCapacity", "length", "width", "height", "weight",
    "netWeight", "salePrice", "skuCategory", "skuCategoryType", "skuCategoryQuantity",
    "skuCategoryUnit", "packageTotalQuantity", "packageUnit", "packageItems",
    "packageListText", "images", "specValueRefs", "skuImageBindingKeys", "codeType",
    "skuTotalQuantity", "skuTotalUnit", "packingList",
]

SKU_SPECS_KEYS = ["specColumns", "skus", "sizeCharts", "sizeChartGroups"]

PATTERN_IMAGE_KEYS = ["galleryImageId", "fileId", "uploadProof", "objectKey", "fileName", "pictureNo"]

REPLACEMENT_IMAGE_KEYS = [
    "templateId", "templateKey", "imageType", "imageSource", "psdFileId", "sliceIndex",
    "sourceObjectKey", "needMockup", "sortNo", "skuKey", "targetSpecKey", "bizType",
    "sceneCode",
]

TITLE_KEYS = ["storeId", "pictureNo", "titleCn", "titleEn"]

SHIPMENT_KEYS = ["deliveryTime", "deliveryTimeText", "freightNotes"]

UPLOAD_MATERIALS_KEYS = ["materialImage", "materialImgUrl", "packageImages", "videos", "uploadMaterials"]

# 提交体 17 个顶层键的顺序
PAYLOAD_KEYS = [
    "goodsId", "storeIds", "publishMode", "patternAssignMode", "categorySnapshot",
    "mockupTemplates", "patternImages", "replacementImages", "attributes", "skuSpecs",
    "skus", "sizeCharts", "shipmentSnapshot", "uploadMaterials", "titleLanguage",
    "titles", "carouselOrders",
]


def _reorder(source: dict, order: list[str]) -> dict:
    """按固定键序重建;源里多出来的键原样接在后面,免得平台加字段时被悄悄丢掉。"""
    out = {key: copy.deepcopy(source[key]) for key in order if key in source}
    for key, value in source.items():
        if key not in out:
            out[key] = copy.deepcopy(value)
    return out


def template_key(template_id: int) -> str:
    return f"template-{template_id}"


def custom_template_key(template_id: int) -> str:
    """自建模板的 key 前缀与系统模板不同,镜像前端 Rr()。"""
    return f"merchant-template-{template_id}"


def _image_dict(
    template_id: int,
    image: TemplateImageRef,
    sort_no: int,
    *,
    key: str | None = None,
) -> dict:
    """17 个键按前端提交的固定顺序构造,顺序不对会被载荷比对测试抓到。"""
    if key is None:
        key = template_key(template_id)
    return {
        "templateId": template_id,
        "templateKey": key,
        "imageType": image.image_type,
        "imageSource": image.image_source,
        "psdFileId": image.psd_file_id,
        "sliceIndex": image.slice_index,
        "sourceObjectKey": image.source_object_key,
        "previewUrl": image.preview_url or "",
        "needMockup": image.need_mockup,
        "sortNo": sort_no,
        "skuKey": image.sku_key,
        "goodsSkuId": image.goods_sku_id,
        "goodsSkuSpecId": image.goods_sku_spec_id,
        "goodsSkuSpecValueId": image.goods_sku_spec_value_id,
        "specName": image.spec_name,
        "specValue": image.spec_value,
        "sceneCode": SCENE_CODE,
    }


def _template_images(
    template: MockupTemplateRef, sku_value_ids: set[int] | None = None
) -> list[dict]:
    """CAROUSEL 截前 10 张并重排 sortNo,再原样接上 SKU_PREVIEW。

    sku_value_ids 不为 None 时只保留绑定在被选 SKU 上的预览切片:SKU 被挑掉了,
    指向它的预览图不能留着(会变成指向不存在规格的悬空引用)。
    """
    key = template.template_key_override or template_key(template.template_id)
    carousel = [i for i in template.images if i.image_type == "CAROUSEL"][:MAX_CAROUSEL_PER_TEMPLATE]
    images = [
        _image_dict(template.template_id, image, index + 1, key=key)
        for index, image in enumerate(carousel)
    ]
    for image in template.images:
        if image.image_type != "SKU_PREVIEW":
            continue
        if sku_value_ids is not None and image.goods_sku_spec_value_id not in sku_value_ids:
            continue
        images.append(_image_dict(template.template_id, image, image.sort_no, key=key))
    return images


def build_mockup_templates(
    init: ShelfInit,
    sku_value_ids: set[int] | None = None,
    template_ids: tuple[int, ...] | None = None,
) -> list[dict]:
    """模板对象 8 个键;模板级 previewUrl 固定空串。

    template_ids 不为 None 时只保留选中的系统模板(自建模板不在这里)。
    """
    return build_system_templates(
        [
            t
            for t in init.mockup_templates
            if template_ids is None or t.template_id in template_ids
        ],
        sku_value_ids,
    )


def build_system_templates(
    templates: list[MockupTemplateRef], sku_value_ids: set[int] | None = None
) -> list[dict]:
    return [
        {
            "templateId": template.template_id,
            "templateKey": template_key(template.template_id),
            "templateName": template.template_name,
            "ownerType": template.owner_type,
            "sourceTemplateId": template.source_template_id,
            "previewObjectKey": template.preview_object_key,
            "previewUrl": "",
            "images": _template_images(template, sku_value_ids),
        }
        for template in templates
    ]


def build_custom_mockup_template(template: CustomTemplateRef, goods: GoodsDetail) -> dict:
    """把账号自建模板转成提交体里的模板对象(镜像前端 gm()/Oi())。

    与系统模板的区别:templateKey 用 merchant-template-{id}、ownerType 固定 MERCHANT、
    imageSource 是 CUSTOM_TEMPLATE,且每张图多一个 bizType。
    """
    key = custom_template_key(template.template_id)
    images: list[dict] = []

    # 轮播切片按原顺序重新编号 sortNo;超过上限的部分平台不认,截掉
    for index, slice_ in enumerate(template.carousel.slices[:MAX_CAROUSEL_PER_TEMPLATE]):
        images.append(
            _custom_image(
                template_id=template.template_id,
                key=key,
                image_type="CAROUSEL",
                psd_file_id=template.carousel.psd_file_id,
                slice_=slice_,
                sort_no=index + 1,
                sku_key=None,
            )
        )

    sku_preview = template.sku_preview
    if sku_preview is not None:
        for slice_ in sku_preview.slices:
            images.append(
                _custom_image(
                    template_id=template.template_id,
                    key=key,
                    image_type="SKU_PREVIEW",
                    psd_file_id=sku_preview.psd_file_id,
                    slice_=slice_,
                    sort_no=slice_.slice_index,
                    # 自建模板的预览切片只要求一个具体 skuKey,前端用 goods 的第一个 SKU
                    sku_key=goods.first_sku_key or "DEFAULT_SKU",
                )
            )

    return {
        "templateId": template.template_id,
        "templateKey": key,
        "templateName": template.template_name,
        "ownerType": "MERCHANT",
        "sourceTemplateId": template.template_id,
        "previewObjectKey": template.preview_object_key,
        "previewUrl": template.preview_url,
        "images": images,
    }


def _custom_image(
    *,
    template_id: int,
    key: str,
    image_type: str,
    psd_file_id: int | None,
    slice_: CustomTemplateSlice,
    sort_no: int,
    sku_key: str | None,
) -> dict:
    """自建模板切片:18 个键 = 系统模板的 17 键 + bizType,bizType 排在 sceneCode 之前。"""
    return {
        "templateId": template_id,
        "templateKey": key,
        "imageType": image_type,
        "imageSource": "CUSTOM_TEMPLATE",
        "psdFileId": psd_file_id,
        "sliceIndex": slice_.slice_index,
        "sourceObjectKey": slice_.preview_object_key,
        "previewUrl": slice_.preview_url or "",
        "needMockup": slice_.need_mockup,
        "sortNo": sort_no,
        "skuKey": sku_key,
        "goodsSkuId": None,
        "goodsSkuSpecId": None,
        "goodsSkuSpecValueId": None,
        "specName": None,
        "specValue": None,
        "bizType": CUSTOM_BIZ_TYPE,
        "sceneCode": SCENE_CODE,
    }


def build_selected_templates(
    init: ShelfInit,
    custom_templates: list[CustomTemplateRef],
    goods: GoodsDetail,
    template_ids: tuple[int, ...] | None,
    sku_value_ids: set[int] | None = None,
) -> list[dict]:
    """合并系统模板与自建模板,并按 templateIds 过滤。

    template_ids 为空:沿用系统模板的全部(与加入自建模板之前的行为一致)。
    自建模板必须显式点名才提交——平台默认也只勾第一个,不会自动把账号下所有
    自建模板都发出去。
    """
    if not template_ids:
        return build_system_templates(init.mockup_templates, sku_value_ids)

    wanted = set(template_ids)
    system = [t for t in init.mockup_templates if t.template_id in wanted]
    custom = [t for t in custom_templates if t.template_id in wanted]
    return [
        *build_system_templates(system, sku_value_ids),
        *(build_custom_mockup_template(template, goods) for template in custom),
    ]


def check_template_selection(
    init: ShelfInit,
    custom_templates: list[CustomTemplateRef],
    template_ids: tuple[int, ...] | None,
) -> list[str]:
    """返回模板选择的问题清单。空列表才允许提交。

    "没有选模板"是用户在网页上最常撞到的一堵墙,所以这里把可选模板一并说清,
    而不是只丢一句平台报错。
    """
    if not template_ids:
        if init.mockup_templates:
            return []
        available = _describe_templates(custom_templates)
        hint = f"账号下可用的自建模板:{available}" if available else "账号下也没有自建模板"
        return [
            "没有选模板:该商品在平台上没有系统模板,请在配置里指定自建模板 templateIds"
            f"({hint})"
        ]

    known = {t.template_id for t in init.mockup_templates} | {
        t.template_id for t in custom_templates
    }
    missing = [str(i) for i in template_ids if i not in known]
    if missing:
        available = _describe_templates(custom_templates)
        return [
            f"模板 {('、'.join(missing))} 不存在或不属于这个账号"
            + (f";可用自建模板:{available}" if available else "")
        ]
    return []


def _describe_templates(templates: list[CustomTemplateRef]) -> str:
    return "、".join(
        f"{t.template_id}「{t.template_name}」({t.image_count} 张)" for t in templates
    )


def build_carousel_orders(templates: list[dict]) -> list[dict]:
    """直接引用模板内的图片对象,不复制——提交时两边必须是同一份。"""
    return [
        image
        for template in templates
        for image in template["images"]
        if image["imageType"] == "CAROUSEL"
    ]


# ---------------- 属性与素材 ----------------


def build_attributes(preset: PresetDetail, public_base_url: str) -> dict:
    """preset.attributeSnapshot 原样回传,只做两处规范化(事实 8)。"""
    snapshot = copy.deepcopy(preset.attribute_snapshot or {})

    attributes = []
    for item in snapshot.get("attributes") or []:
        if not isinstance(item, dict):
            continue
        # 先补齐再重排,否则新加的键会被排到末尾(键序和前端不一致)
        if item.get("valueCode") is None:
            item = {**item, "valueCode": ""}
        attribute = _reorder(item, ATTRIBUTE_KEYS)
        attribute["values"] = [
            _reorder(value, ATTRIBUTE_VALUE_KEYS)
            for value in (attribute.get("values") or [])
            if isinstance(value, dict)
        ]
        attributes.append(attribute)
    snapshot["attributes"] = attributes

    form = snapshot.get("form")
    if isinstance(form, dict):
        package_images = []
        for image in form.get("packageImages") or []:
            if not isinstance(image, dict):
                continue
            # 先补 previewUrl 再重排,否则新键会落到末尾
            if not image.get("previewUrl") and image.get("objectKey"):
                image = {
                    **image,
                    "previewUrl": f"{public_base_url.rstrip('/')}/{image['objectKey']}",
                }
            package_images.append(_reorder(image, PACKAGE_IMAGE_KEYS))
        form["packageImages"] = package_images
        snapshot["form"] = _reorder(form, FORM_KEYS)

    technology_text = snapshot.get("customizedTechnologyText")
    if isinstance(technology_text, dict):
        snapshot["customizedTechnologyText"] = _reorder(
            technology_text, CUSTOMIZED_TECHNOLOGY_TEXT_KEYS
        )

    return _reorder(snapshot, ATTRIBUTES_KEYS)


def build_upload_materials(goods: GoodsDetail, attributes: dict) -> dict:
    """materialImage 取第一个有图的对象;materialImgUrl 为空会被前端拒绝提交。"""
    material_image = None
    for material in goods.upload_materials or []:
        if not isinstance(material, dict):
            continue
        if not material.get("objectKey") and not material.get("previewUrl"):
            continue
        material_image = {
            "fileId": material.get("id"),
            "objectKey": material.get("objectKey") or "",
            "url": material.get("previewUrl") or material.get("downloadUrl") or "",
            "fileName": material.get("fileName") or "",
        }
        break

    form = attributes.get("form") if isinstance(attributes.get("form"), dict) else {}
    package_images = form.get("packageImages") if isinstance(form.get("packageImages"), list) else []
    videos = form.get("videos") if isinstance(form.get("videos"), list) else []

    image_url = material_image["url"] if material_image else ""
    if not image_url:
        # 前端 Uu() 的兜底:没有素材图时用第一张包装图
        for image in package_images:
            if isinstance(image, dict) and image.get("previewUrl"):
                image_url = image["previewUrl"]
                break

    out = {
        "materialImage": material_image,
        "materialImgUrl": image_url,
        "packageImages": copy.deepcopy(package_images),
        "videos": copy.deepcopy(videos),
        "uploadMaterials": copy.deepcopy(goods.upload_materials or []),
    }
    return _reorder(out, UPLOAD_MATERIALS_KEYS)


def build_shipment(goods: GoodsDetail) -> dict:
    """详情里的 deliveryTime 是 0,成功提交里是 null(前端 mv() 的 ||null)。"""
    out = {
        "deliveryTime": goods.delivery_time if goods.delivery_time else None,
        "deliveryTimeText": goods.delivery_time_text,
        "freightNotes": copy.deepcopy(goods.freight_notes or []),
    }
    return _reorder(out, SHIPMENT_KEYS)


# ---------------- SKU ----------------


def _sku_id(item: dict) -> int | None:
    value = item.get("id")
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _binding_keys(sku: dict) -> list[str]:
    """skuImageBindingKeys 去空去重(保持快照原始顺序),这就是平台
    "第1行 SKU 缺少已绑定的规格图片"校验时要拿去和 replacementImages[].skuKey
    对的那串键。"""
    keys: list[str] = []
    seen: set[str] = set()
    for item in (sku.get("skuImageBindingKeys") or []):
        if not isinstance(item, str):
            continue
        key = item.strip()
        if key and key not in seen:
            seen.add(key)
            keys.append(key)
    return keys


def build_skus(preset: PresetDetail, sku_ids: tuple[int, ...] | None = None) -> list[dict]:
    """SKU 图不走 skus[].images,提交时一律清空(事实 7)。

    sku_ids 为 None 表示不筛选,用平台全部 SKU;否则只保留选中的那几项,
    并按入参顺序排列(前端勾选顺序 = 提交顺序)。
    """
    source = [
        item for item in (preset.sku_snapshot or {}).get("skus") or [] if isinstance(item, dict)
    ]
    if sku_ids is not None:
        wanted = {sku_id: index for index, sku_id in enumerate(sku_ids)}
        source = sorted(
            (item for item in source if _sku_id(item) in wanted),
            key=lambda item: wanted.get(_sku_id(item), 0),
        )

    skus = []
    for item in source:
        sku = _reorder(item, SKU_KEYS)
        sku["images"] = []
        sku["packageItems"] = [
            _reorder(package_item, SKU_PACKAGE_ITEM_KEYS)
            for package_item in (sku.get("packageItems") or [])
            if isinstance(package_item, dict)
        ]
        sku["specValueRefs"] = [
            _reorder(ref, SKU_SPEC_VALUE_REF_KEYS)
            for ref in (sku.get("specValueRefs") or [])
            if isinstance(ref, dict)
        ]
        # 规格绑定的键从快照原样带进提交体,提交时靠它和 replacementImages 对上
        sku["skuImageBindingKeys"] = _binding_keys(item)
        skus.append(sku)
    return skus


def _preset_replacement_images(preset: PresetDetail) -> list[dict]:
    """快照里历史存好的规格绑定图(前端预存进 preset,应用预设时再拿出来)。"""
    out: list[dict] = []
    for item in (preset.sku_snapshot or {}).get("replacementImages") or []:
        if not isinstance(item, dict):
            continue
        out.append(copy.deepcopy(item))
    return out


def build_replacement_images(
    templates: list[dict], preset: PresetDetail, sku_ids: tuple[int, ...] | None
) -> list[dict]:
    """SKU 预览图的规格绑定:每个要发的 SKU 都必须有一条对得上的记录。

    自建模板的预览切片 skuKey 是 goods 第一个 SKU(前端 mo()),和规格绑定键对不上;
    平台按 skuImageBindingKeys 逐行校验「缺少已绑定的规格图片」,绑定信息只能走
    replacementImages。前端应用预设时会把 preset 里存好的绑定图原样装回提交体,
    和当前选了哪个模板无关(那批绑定图就是给这些规格值用的)。
    """
    # 历史绑定:前端应用预设后直接进 Ie.value,提交时原样回传;缺的再按模板补
    saved_by_spec: dict[str, dict] = {}
    for item in _preset_replacement_images(preset):
        key = str(item.get("targetSpecKey") or "").strip()
        if key:
            saved_by_spec.setdefault(key, item)

    source = [
        item for item in (preset.sku_snapshot or {}).get("skus") or [] if isinstance(item, dict)
    ]
    if sku_ids is not None:
        wanted = set(sku_ids)
        source = [item for item in source if _sku_id(item) in wanted]

    def _target_spec_key(sku: dict) -> str:
        for ref in sku.get("specValueRefs") or []:
            if isinstance(ref, dict):
                column = str(ref.get("specName") or "").strip()
                value = str(ref.get("specValue") or "").strip()
                if column and value:
                    return f"{column}-{value}"
        return ""

    # 模板里现成的 SKU_PREVIEW 切片(自建模板按切片顺序 = 规格顺序)
    preview_slices = [
        image
        for template in templates
        for image in template.get("images") or []
        if image.get("imageType") == "SKU_PREVIEW"
    ]

    # 模板里已有的 SKU_PREVIEW 切片如果 skuKey 能对上绑定键,这个 SKU 不用补
    # (化妆包的系统模板就是这样:切片本身就是 SPEC:specId:valueId)
    def _template_satisfies(binding_keys: list[str]) -> bool:
        wanted = set(binding_keys)
        for template in templates:
            for image in template.get("images") or []:
                if image.get("imageType") != "SKU_PREVIEW":
                    continue
                if str(image.get("skuKey") or "").strip() in wanted:
                    return True
        return False

    out: list[dict] = []
    for position, sku in enumerate(source):
        binding_keys = _binding_keys(sku)
        if not binding_keys:
            continue
        # 模板里没有 SKU_PREVIEW 切片时,再补历史绑定也救不回来:标记缺绑定
        if not preview_slices:
            continue
        if _template_satisfies(binding_keys):
            continue
        spec_key = _target_spec_key(sku)
        target = saved_by_spec.get(spec_key) if spec_key else None
        if target is not None:
            image = copy.deepcopy(target)
            # 子集变化时规格值可能没变但绑定的 SKU 变了:键要跟着当前快照走
            image["skuKey"] = binding_keys[0]
            if spec_key:
                image["targetSpecKey"] = spec_key
            # 历史绑定图是给「这个规格值」用的,跟当时用哪个模板无关;
            # 提交时要把模板信息对齐到本次提交选中的自建模板
            if preview_slices:
                image["templateId"] = preview_slices[0].get("templateId")
                image["templateKey"] = preview_slices[0].get("templateKey")
                image["psdFileId"] = preview_slices[0].get("psdFileId")
            out.append(_reorder(image, REPLACEMENT_IMAGE_KEYS))
            continue

        # 没有历史绑定就按「模板预览切片顺序 = 规格顺序」补一条(地垫的用法)
        if position >= len(preview_slices):
            continue
        matched = preview_slices[position]
        out.append(
            _reorder(
                {
                    **{k: matched.get(k) for k in REPLACEMENT_IMAGE_KEYS},
                    "skuKey": binding_keys[0],
                    "targetSpecKey": spec_key,
                },
                REPLACEMENT_IMAGE_KEYS,
            )
        )
    return out


def build_sku_specs(preset: PresetDetail, goods: GoodsDetail, skus: list[dict]) -> dict:
    """sizeCharts 取商品详情那份,不是 preset 快照里那份(前端 pv())。"""
    snapshot = (preset.sku_snapshot or {}).get("skuSpecs")
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    out = {
        "specColumns": copy.deepcopy(snapshot.get("specColumns") or []),
        "skus": skus,
        "sizeCharts": copy.deepcopy(goods.size_charts or []),
        "sizeChartGroups": copy.deepcopy(goods.size_chart_groups or []),
    }
    return _reorder(out, SKU_SPECS_KEYS)


def build_pattern_assign_mode(preset: PresetDetail) -> str:
    """前端 Du():只有显式 UNLIMITED 才放行,其余一律 LIMIT。"""
    snapshot = preset.store_snapshot or {}
    mode = str(snapshot.get("patternAssignMode") or "").upper()
    return "UNLIMITED" if mode == "UNLIMITED" else "LIMIT"


def check_sku_subset(preset: PresetDetail, sku_ids: tuple[int, ...] | None) -> list[str]:
    """校验 SKU 子集,返回问题清单。

    空列表表示合法;None 不是问题(表示不筛选)。挑出来的子集必须非空:
    一个 SKU 都没有的提交平台会拒,不如本地先说清。
    """
    if sku_ids is None:
        return []
    problems: list[str] = []
    if not sku_ids:
        problems.append("SKU 子集不能为空:要么不筛选,要么至少选一个")
        return problems

    available = {
        _sku_id(item)
        for item in (preset.sku_snapshot or {}).get("skus") or []
        if isinstance(item, dict)
    }
    missing = [str(sku_id) for sku_id in sku_ids if sku_id not in available]
    if missing:
        problems.append("preset 里没有这些 SKU:" + "、".join(missing))
    return problems


def sku_value_ids_of(preset: PresetDetail, sku_ids: tuple[int, ...] | None) -> set[int] | None:
    """被选 SKU 绑定的规格值 id 集合,用来同步过滤模板里的 SKU_PREVIEW 切片。"""
    if sku_ids is None:
        return None
    wanted = set(sku_ids)
    value_ids: set[int] = set()
    for item in (preset.sku_snapshot or {}).get("skus") or []:
        if not isinstance(item, dict) or _sku_id(item) not in wanted:
            continue
        for ref in item.get("specValueRefs") or []:
            if not isinstance(ref, dict):
                continue
            value_id = ref.get("goodsSkuSpecValueId")
            if isinstance(value_id, int) and not isinstance(value_id, bool):
                value_ids.add(value_id)
    return value_ids


# ---------------- 完整提交体 ----------------


def build_pattern_images(pattern_images: list[GalleryImage]) -> list[dict]:
    out = []
    for image in pattern_images:
        item = {
            "galleryImageId": image.gallery_image_id,
            "fileId": None,
            "uploadProof": None,
            "objectKey": image.object_key,
            "fileName": image.file_name,
            "pictureNo": image.picture_no,
        }
        out.append(_reorder(item, PATTERN_IMAGE_KEYS))
    return out


def build_titles(titles: list[TitleRow]) -> list[dict]:
    """LIMIT 模式下 storeId 恒为 null(事实 13)。"""
    return [_reorder(normalize_row(row), TITLE_KEYS) for row in titles]


def build_submit_payload(
    *,
    init: ShelfInit,
    preset: PresetDetail,
    goods: GoodsDetail,
    pattern_images: list[GalleryImage],
    titles: list[TitleRow],
    public_base_url: str,
    store_ids: list[int] | None = None,
    sku_ids: tuple[int, ...] | None = None,
    template_ids: tuple[int, ...] | None = None,
    custom_templates: list[CustomTemplateRef] | None = None,
) -> dict:
    """按 17 个顶层键的顺序组装提交体;模板与轮播共用同一份图片对象。

    sku_ids 非 None 时只提交这些 SKU,并同步裁掉模板里指向其它 SKU 的预览切片。
    模板来自两处:shelf/init 的系统模板 + 账号自建模板(由 template_ids 点名),
    只取其中一处都会漏——地垫没有系统模板,化妆包没有自建模板。
    """
    templates = build_selected_templates(
        init,
        list(custom_templates or []),
        goods,
        template_ids,
        sku_value_ids_of(preset, sku_ids),
    )
    attributes = build_attributes(preset, public_base_url)
    skus = build_skus(preset, sku_ids)

    payload = {
        "goodsId": init.goods.goods_id,
        "storeIds": list(store_ids if store_ids is not None else preset.store_ids),
        "publishMode": PUBLISH_MODE_REVIEW_FIRST,
        "patternAssignMode": build_pattern_assign_mode(preset),
        "categorySnapshot": copy.deepcopy(preset.category_snapshot or {}),
        "mockupTemplates": templates,
        "patternImages": build_pattern_images(pattern_images),
        "replacementImages": build_replacement_images(templates, preset, sku_ids),
        "attributes": attributes,
        "skuSpecs": build_sku_specs(preset, goods, skus),
        "skus": skus,
        "sizeCharts": copy.deepcopy(goods.size_charts or []),
        "shipmentSnapshot": build_shipment(goods),
        "uploadMaterials": build_upload_materials(goods, attributes),
        "titleLanguage": "ZH",
        "titles": build_titles(titles),
        "carouselOrders": build_carousel_orders(templates),
    }
    return _reorder(payload, PAYLOAD_KEYS)


def validate_payload(payload: dict) -> list[str]:
    """镜像前端 Jf():返回问题清单,空列表才允许提交。"""
    problems: list[str] = []

    if payload.get("publishMode") != PUBLISH_MODE_REVIEW_FIRST:
        problems.append("提交模式必须是 REVIEW_FIRST")
    if not payload.get("storeIds"):
        problems.append("没有选择店铺")
    if not payload.get("mockupTemplates"):
        problems.append("没有选模板")
    patterns = payload.get("patternImages") or []
    if not patterns:
        problems.append("没有印花图")

    picture_nos = [str(p.get("pictureNo") or "") for p in patterns if isinstance(p, dict)]
    titles = payload.get("titles") or []
    if len(titles) != len(picture_nos):
        problems.append(f"标题数量 {len(titles)} 与印花图数量 {len(picture_nos)} 不一致")

    known = set(picture_nos)
    for title in titles:
        if not isinstance(title, dict):
            continue
        no = str(title.get("pictureNo") or "")
        if no not in known:
            problems.append(f"标题里的印花图号 {no} 不在本次提交的印花图里")
        if not str(title.get("titleCn") or "").strip():
            problems.append(f"印花图 {no} 的中文标题为空")

    if not str((payload.get("uploadMaterials") or {}).get("materialImgUrl") or ""):
        problems.append("缺少素材图(materialImgUrl 为空),平台会拒绝提交")

    if not (payload.get("skuSpecs") or {}).get("skus"):
        problems.append("没有 SKU")

    # 平台对每个 SKU 校验:「SKU 缺少已绑定的规格图片」。本地先自己算一遍,
    # 别把能预见的错误留到提交之后。
    skus = (payload.get("skuSpecs") or {}).get("skus") or []
    replacement = payload.get("replacementImages") or []
    bound_sku_keys = {
        str(item.get("skuKey") or "").strip()
        for item in replacement
        if isinstance(item, dict) and str(item.get("skuKey") or "").strip()
    }
    for sku in skus:
        if not isinstance(sku, dict):
            continue
        keys = {k for k in (sku.get("skuImageBindingKeys") or []) if str(k).strip()}
        if not keys:
            continue
        # 模板切片本身就能对上(系统模板的 SKU_PREVIEW),也算已绑定
        satisfied = any(
            str(image.get("skuKey") or "").strip() in keys
            for template in payload.get("mockupTemplates") or []
            if isinstance(template, dict)
            for image in template.get("images") or []
            if isinstance(image, dict) and image.get("imageType") == "SKU_PREVIEW"
        )
        if satisfied:
            continue
        if not (keys & bound_sku_keys):
            label = sku.get("skuName") or sku.get("id") or "?"
            problems.append(f"SKU「{label}」缺少已绑定的规格图片")

    return problems
