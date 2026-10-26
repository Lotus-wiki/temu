"""平台响应模型与解析函数。

约定:字段缺失或非法一律降级为 None / 空集合,不抛异常(除了 token 缺失),
因为平台接口的字段会随品类变化。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone

# epoch 超过这个量级就当作毫秒
_MILLIS_THRESHOLD = 10**11


def parse_expiry(value: object) -> datetime | None:
    """把 ISO 8601 字符串 / epoch 秒 / epoch 毫秒统一解析为 UTC aware datetime。"""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = value / 1000 if abs(value) > _MILLIS_THRESHOLD else value
        try:
            return datetime.fromtimestamp(seconds, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            # 平台偶尔把 epoch 当字符串给。必须放在 ISO 之后试:"20261023" 这种
            # 基本格式日期 fromisoformat 认得,先转 int 会把它当成 1970 年的 epoch。
            try:
                return parse_expiry(int(text))
            except ValueError:
                return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    return None


@dataclass(frozen=True)
class Tokens:
    # 字段带 repr=False:回溯与日志里的 repr 不能把凭据原文带出去
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    access_expires_at: datetime | None = None
    refresh_expires_at: datetime | None = None


def tokens_from_browser_json(data: object) -> Tokens:
    """解析浏览器 localStorage["taojin_auth"] 的内容(也接受 snake_case)。

    DevTools 里 `localStorage.getItem(...)` 显示的是带引号的字符串,用户直接复制
    粘贴会得到 JSON 字符串而非对象,这里先解一层。
    """
    # DevTools 里复制的值可能被套了不止一层引号,逐层解直到对象或失败
    for _ in range(3):
        if not isinstance(data, str):
            break
        try:
            data = json.loads(data)
        except ValueError as exc:
            raise ValueError(f"token 文件不是合法 JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("token 文件内容必须是 JSON 对象")
    access = data.get("accessToken") or data.get("access_token") or ""
    refresh = data.get("refreshToken") or data.get("refresh_token") or ""
    if not access or not refresh:
        raise ValueError("缺少 accessToken 或 refreshToken")
    return Tokens(
        access_token=str(access),
        refresh_token=str(refresh),
        access_expires_at=parse_expiry(
            data.get("accessTokenExpiresAt", data.get("access_expires_at"))
        ),
        refresh_expires_at=parse_expiry(
            data.get("refreshTokenExpiresAt", data.get("refresh_expires_at"))
        ),
    )


# ---------------- 只读业务模型 ----------------


def _to_float(value: object) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_int(value: object) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class Goods:
    goods_id: int
    title: str
    category_id: int | None = None
    category_name: str | None = None


@dataclass(frozen=True)
class StoreRef:
    store_id: int
    store_name: str
    platform_id: int | None = None


@dataclass(frozen=True)
class CategoryRef:
    category_id: int
    name: str
    path: str
    path_ids: str


@dataclass(frozen=True)
class TemplateImageRef:
    image_type: str
    slice_index: int
    image_source: str
    need_mockup: bool
    sku_key: str | None = None
    spec_name: str | None = None
    spec_value: str | None = None
    # 提交载荷要原样回传的字段,解析时一并留住
    psd_file_id: int | None = None
    source_object_key: str = ""
    preview_url: str | None = None
    sort_no: int = 0
    goods_sku_id: int | None = None
    goods_sku_spec_id: int | None = None
    goods_sku_spec_value_id: int | None = None
    # 只有自建模板带;系统模板为 None,序列化时不出现这个键
    biz_type: str | None = None


@dataclass(frozen=True)
class MockupTemplateRef:
    template_id: int
    template_name: str
    owner_type: str
    images: list[TemplateImageRef] = field(default_factory=list)
    source_template_id: int | None = None
    preview_object_key: str = ""
    sort_no: int = 0
    preview_url: str = ""
    # 自建模板的 templateKey 是 merchant-template-{id},不是 template-{id}
    template_key_override: str | None = None


@dataclass(frozen=True)
class CustomTemplateSlice:
    """自建模板的一个切片。真正参与渲染的是 preview 资产 + 切片 JSON,这里只需引用。"""

    slice_index: int
    slice_name: str
    preview_object_key: str
    preview_url: str = ""
    need_mockup: bool = True


@dataclass(frozen=True)
class CustomTemplatePart:
    """一个 PSD 解析出的若干切片;carousel 与 skuPreview 各是一份。"""

    psd_file_id: int | None = None
    slices: list[CustomTemplateSlice] = field(default_factory=list)


@dataclass(frozen=True)
class CustomTemplateRef:
    """账号自建套图模板(GET /merchant/mockup-templates/options)。

    平台把系统模板放在 shelf/init、自建模板放在这里,**两者要合并才是完整可选集**。
    """

    template_id: int
    template_name: str
    preview_object_key: str = ""
    preview_url: str = ""
    carousel: CustomTemplatePart = field(default_factory=CustomTemplatePart)
    sku_preview: CustomTemplatePart | None = None

    @property
    def image_count(self) -> int:
        return len(self.carousel.slices) + len(self.sku_preview.slices if self.sku_preview else [])


def _parse_custom_part(data: object) -> CustomTemplatePart | None:
    if not isinstance(data, dict):
        return None
    slices = []
    for item in data.get("slices") or []:
        if not isinstance(item, dict):
            continue
        object_key = str(item.get("previewObjectKey") or "")
        # 没有资产引用的切片渲染不了,提交上去只会变成空图
        if not object_key:
            continue
        slices.append(
            CustomTemplateSlice(
                slice_index=_to_int(item.get("sliceIndex")) or 0,
                slice_name=str(item.get("sliceName") or ""),
                preview_object_key=object_key,
                preview_url=str(item.get("previewUrl") or ""),
                need_mockup=item.get("needMockup") is not False,
            )
        )
    return CustomTemplatePart(psd_file_id=_to_int(data.get("psdFileId")), slices=slices)


def parse_custom_templates(data: object) -> list[CustomTemplateRef]:
    """解析模板选项列表。接口直接返回数组,没有信封。"""
    if not isinstance(data, list):
        return []
    out: list[CustomTemplateRef] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        template_id = _to_int(item.get("templateId"))
        if template_id is None or template_id <= 0:
            continue
        carousel = _parse_custom_part(item.get("carousel")) or CustomTemplatePart()
        out.append(
            CustomTemplateRef(
                template_id=template_id,
                template_name=str(item.get("templateName") or ""),
                preview_object_key=str(item.get("previewObjectKey") or ""),
                preview_url=str(item.get("previewUrl") or ""),
                carousel=carousel,
                sku_preview=_parse_custom_part(item.get("skuPreview")),
            )
        )
    return out


@dataclass(frozen=True)
class SkuValueRef:
    id: int
    spec_value: str


@dataclass(frozen=True)
class SkuSpecRef:
    id: int
    spec_name: str
    values: list[SkuValueRef] = field(default_factory=list)


@dataclass(frozen=True)
class SkuSpecValueRef:
    """SKU 上带着的规格值,只用于展示(配置页勾选时给用户看)。"""

    spec_name: str
    spec_value: str


@dataclass(frozen=True)
class SkuRef:
    id: int
    sku_name: str
    supply_price: float | None = None
    length: float | None = None
    width: float | None = None
    height: float | None = None
    weight: float | None = None
    spec_values: list[SkuSpecValueRef] = field(default_factory=list)


@dataclass(frozen=True)
class SkuConfig:
    spec_columns: list[str] = field(default_factory=list)
    specs: list[SkuSpecRef] = field(default_factory=list)
    skus: list[SkuRef] = field(default_factory=list)


@dataclass(frozen=True)
class ShelfInit:
    goods: Goods
    stores: list[StoreRef] = field(default_factory=list)
    category: CategoryRef | None = None
    mockup_templates: list[MockupTemplateRef] = field(default_factory=list)
    sku: SkuConfig = field(default_factory=SkuConfig)
    # 提交时给 packageImages 补 previewUrl 用的公共资源前缀
    pattern_image_public_base_url: str = ""


def _parse_category(data: dict | None) -> CategoryRef | None:
    if not isinstance(data, dict):
        return None
    category_id = _to_int(data.get("categoryId"))
    if category_id is None:
        return None
    return CategoryRef(
        category_id=category_id,
        name=str(data.get("categoryName") or ""),
        path=str(data.get("categoryPath") or ""),
        path_ids=str(data.get("categoryPathIds") or ""),
    )


def _parse_template_image(data: dict) -> TemplateImageRef:
    return TemplateImageRef(
        image_type=str(data.get("imageType") or ""),
        slice_index=_to_int(data.get("sliceIndex")) or 0,
        image_source=str(data.get("imageSource") or ""),
        need_mockup=bool(data.get("needMockup")),
        sku_key=data.get("skuKey"),
        spec_name=data.get("specName"),
        spec_value=data.get("specValue"),
        psd_file_id=_to_int(data.get("psdFileId")),
        source_object_key=str(data.get("sourceObjectKey") or ""),
        preview_url=data.get("previewUrl"),
        sort_no=_to_int(data.get("sortNo")) or 0,
        goods_sku_id=_to_int(data.get("goodsSkuId")),
        goods_sku_spec_id=_to_int(data.get("goodsSkuSpecId")),
        goods_sku_spec_value_id=_to_int(data.get("goodsSkuSpecValueId")),
    )


def _parse_template(data: dict) -> MockupTemplateRef:
    return MockupTemplateRef(
        template_id=_to_int(data.get("templateId")) or 0,
        template_name=str(data.get("templateName") or ""),
        owner_type=str(data.get("ownerType") or ""),
        images=[_parse_template_image(i) for i in (data.get("images") or []) if isinstance(i, dict)],
        source_template_id=_to_int(data.get("sourceTemplateId")),
        preview_object_key=str(data.get("previewObjectKey") or ""),
        sort_no=_to_int(data.get("sortNo")) or 0,
    )


def _parse_sku_config(data: dict | None) -> SkuConfig:
    if not isinstance(data, dict):
        return SkuConfig()
    specs = []
    for spec in data.get("specs") or []:
        if not isinstance(spec, dict):
            continue
        specs.append(
            SkuSpecRef(
                id=_to_int(spec.get("id")) or 0,
                spec_name=str(spec.get("specName") or ""),
                values=[
                    SkuValueRef(id=_to_int(v.get("id")) or 0, spec_value=str(v.get("specValue") or ""))
                    for v in (spec.get("values") or [])
                    if isinstance(v, dict)
                ],
            )
        )
    skus = [
        SkuRef(
            id=_to_int(s.get("id")) or 0,
            sku_name=str(s.get("skuName") or ""),
            supply_price=_to_float(s.get("supplyPrice")),
            length=_to_float(s.get("length")),
            width=_to_float(s.get("width")),
            height=_to_float(s.get("height")),
            weight=_to_float(s.get("weight")),
            spec_values=[
                SkuSpecValueRef(
                    spec_name=str(v.get("specName") or ""),
                    spec_value=str(v.get("specValue") or ""),
                )
                for v in (s.get("specValues") or [])
                if isinstance(v, dict)
            ],
        )
        for s in (data.get("skus") or [])
        if isinstance(s, dict)
    ]
    return SkuConfig(
        spec_columns=[str(c) for c in (data.get("specColumns") or [])],
        specs=specs,
        skus=skus,
    )


def parse_shelf_init(data: dict) -> ShelfInit:
    """解析 shelf/init 的内层 data。信封由客户端负责拆,解析器不猜。"""
    goods_data = data.get("goods") or {}
    return ShelfInit(
        goods=Goods(
            goods_id=_to_int(goods_data.get("goodsId")) or 0,
            title=str(goods_data.get("goodsTitle") or ""),
            category_id=_to_int(goods_data.get("categoryId")),
            category_name=goods_data.get("categoryName"),
        ),
        stores=[
            StoreRef(
                store_id=_to_int(s.get("storeId")) or 0,
                store_name=str(s.get("storeName") or ""),
                platform_id=_to_int(s.get("platformId")),
            )
            for s in (data.get("stores") or [])
            if isinstance(s, dict)
        ],
        category=_parse_category(data.get("category")),
        mockup_templates=[
            _parse_template(t) for t in (data.get("mockupTemplates") or []) if isinstance(t, dict)
        ],
        sku=_parse_sku_config(data.get("skuSpecs")),
        pattern_image_public_base_url=str(data.get("patternImagePublicBaseUrl") or ""),
    )


@dataclass(frozen=True)
class PresetSummary:
    preset_id: int
    preset_name: str
    update_time: str | None = None


@dataclass(frozen=True)
class PresetDetail:
    preset_id: int
    preset_name: str
    save_scopes: list[str] = field(default_factory=list)
    store_ids: list[int] = field(default_factory=list)
    category: CategoryRef | None = None
    sku_count: int = 0
    # 原始快照:提交载荷要原样(或轻量规范化后)回传,不能只留摘要字段
    store_snapshot: dict = field(default_factory=dict)
    attribute_snapshot: dict = field(default_factory=dict)
    category_snapshot: dict = field(default_factory=dict)
    sku_snapshot: dict = field(default_factory=dict)


def parse_preset_page(data: dict) -> list[PresetSummary]:
    records = data.get("records")
    if not isinstance(records, list):
        records = []
    return [
        PresetSummary(
            preset_id=_to_int(r.get("presetId")) or 0,
            preset_name=str(r.get("presetName") or ""),
            update_time=r.get("updateTime"),
        )
        for r in (records or [])
        if isinstance(r, dict)
    ]


def parse_preset_detail(data: dict) -> PresetDetail:
    store_snapshot = data.get("storeSnapshot") or {}
    sku_snapshot = data.get("skuSnapshot") or {}
    skus = sku_snapshot.get("skus") if isinstance(sku_snapshot, dict) else None
    return PresetDetail(
        preset_id=_to_int(data.get("presetId")) or 0,
        preset_name=str(data.get("presetName") or ""),
        save_scopes=[str(s) for s in (data.get("saveScopes") or [])],
        store_ids=[
            sid
            for sid in (_to_int(x) for x in (store_snapshot.get("storeIds") or []))
            if sid is not None
        ],
        category=_parse_category(data.get("categorySnapshot")),
        sku_count=len(skus) if isinstance(skus, list) else 0,
        store_snapshot=store_snapshot if isinstance(store_snapshot, dict) else {},
        attribute_snapshot=(
            data.get("attributeSnapshot") if isinstance(data.get("attributeSnapshot"), dict) else {}
        ),
        category_snapshot=(
            data.get("categorySnapshot") if isinstance(data.get("categorySnapshot"), dict) else {}
        ),
        sku_snapshot=sku_snapshot if isinstance(sku_snapshot, dict) else {},
    )


# ---------------- 计划二:图库 / 标题 / 任务 / 商品详情 ----------------


@dataclass(frozen=True)
class UploadToken:
    gallery_image_id: int
    client_item_no: str
    object_key: str
    upload_url: str
    headers: dict


@dataclass(frozen=True)
class GalleryImage:
    gallery_image_id: int
    picture_no: str
    object_key: str
    file_name: str


@dataclass(frozen=True)
class TitleRow:
    picture_no: str
    title_cn: str
    title_en: str
    success: bool
    error_message: str | None = None


@dataclass(frozen=True)
class TaskRecord:
    task_id: int
    goods_id: int
    store_id: int
    total_count: int
    mockup_success_count: int
    publish_success_count: int
    success_count: int
    failed_count: int
    listing_status: str
    tab_code: str
    content: str = ""
    publish_mode: str = ""
    status: int = 0


@dataclass(frozen=True)
class MockupImage:
    """套图成品的一张图:轮播图或 SKU 预览图,按 sortNo 排序后就是商品图集。"""

    object_key: str
    image_type: str
    sort_no: int


@dataclass(frozen=True)
class PublishItem:
    sub_task_id: int
    task_id: int
    spu: str | None
    status: int
    status_text: str
    error_message: str | None = None
    preview_image_object_key: str | None = None
    mockup_images: tuple[MockupImage, ...] = ()


@dataclass(frozen=True)
class GoodsDetail:
    goods_id: int
    title: str
    delivery_time: int | None = None
    delivery_time_text: str | None = None
    freight_notes: list = field(default_factory=list)
    upload_materials: list = field(default_factory=list)
    size_charts: list = field(default_factory=list)
    size_chart_groups: list = field(default_factory=list)
    # 自建模板的 SKU_PREVIEW 切片要求一个具体 skuKey:前端固定取第一个 SKU
    first_sku_key: str = "DEFAULT_SKU"


def _first_sku_key(data: dict) -> str:
    """镜像前端 mo():只看第一个 SKU,取不到编码退回 SKU_{id},再不行 DEFAULT_SKU。"""
    for item in _as_list(data.get("skus")):
        if not isinstance(item, dict):
            continue
        for field_name in ("extCode", "factorySkuCode"):
            value = item.get(field_name)
            if isinstance(value, str) and value.strip():
                return value.strip()
        sku_id = _to_int(item.get("id"))
        return f"SKU_{sku_id}" if sku_id is not None else "DEFAULT_SKU"
    return "DEFAULT_SKU"


def _as_list(value: object) -> list:
    return value if isinstance(value, list) else []


def parse_upload_tokens(data: dict) -> list[UploadToken]:
    return [
        UploadToken(
            gallery_image_id=_to_int(item.get("galleryImageId")) or 0,
            client_item_no=str(item.get("clientItemNo") or ""),
            object_key=str(item.get("objectKey") or ""),
            upload_url=str(item.get("uploadUrl") or ""),
            headers=item.get("headers") if isinstance(item.get("headers"), dict) else {},
        )
        for item in _as_list(data.get("items"))
        if isinstance(item, dict)
    ]


def parse_confirm_result(data: dict) -> tuple[list[GalleryImage], int]:
    """confirm 响应同时给 items[] 和 successCount/failedCount,优先用 items 判断成败。"""
    images: list[GalleryImage] = []
    failures = 0
    for item in _as_list(data.get("items")):
        if not isinstance(item, dict):
            continue
        if not bool(item.get("success")):
            failures += 1
            continue
        images.append(
            GalleryImage(
                gallery_image_id=_to_int(item.get("galleryImageId")) or 0,
                picture_no=str(item.get("pictureNo") or ""),
                object_key=str(item.get("objectKey") or ""),
                file_name=str(item.get("originalFileName") or ""),
            )
        )
    counted = _to_int(data.get("failedCount"))
    if counted is not None and counted > failures:
        failures = counted
    return images, failures


def parse_title_rows(data: dict) -> list[TitleRow]:
    return [
        TitleRow(
            picture_no=str(row.get("pictureNo") or ""),
            title_cn=str(row.get("titleCn") or ""),
            title_en=str(row.get("titleEn") or ""),
            success=bool(row.get("success")),
            error_message=row.get("errorMessage"),
        )
        for row in _as_list(data.get("rows"))
        if isinstance(row, dict)
    ]


def parse_task_page(data: dict) -> list[TaskRecord]:
    page = data.get("page")
    records = page.get("records") if isinstance(page, dict) else None
    return [
        TaskRecord(
            task_id=_to_int(r.get("taskId")) or 0,
            goods_id=_to_int(r.get("goodsId")) or 0,
            store_id=_to_int(r.get("storeId")) or 0,
            total_count=_to_int(r.get("totalCount")) or 0,
            mockup_success_count=_to_int(r.get("mockupSuccessCount")) or 0,
            publish_success_count=_to_int(r.get("publishSuccessCount")) or 0,
            success_count=_to_int(r.get("successCount")) or 0,
            failed_count=_to_int(r.get("failedCount")) or 0,
            listing_status=str(r.get("listingStatus") or ""),
            tab_code=str(r.get("tabCode") or ""),
            content=str(r.get("content") or ""),
            publish_mode=str(r.get("publishMode") or ""),
            status=_to_int(r.get("status")) or 0,
        )
        for r in _as_list(records)
        if isinstance(r, dict)
    ]


def parse_publish_items(data: dict) -> list[PublishItem]:
    return [
        PublishItem(
            sub_task_id=_to_int(r.get("subTaskId")) or 0,
            task_id=_to_int(r.get("taskId")) or 0,
            spu=(str(r["spu"]) if r.get("spu") else None),
            status=_to_int(r.get("status")) or 0,
            status_text=str(r.get("statusText") or ""),
            error_message=r.get("errorMessage"),
            preview_image_object_key=r.get("previewImageObjectKey"),
            mockup_images=_parse_mockup_images(r.get("mockupImages")),
        )
        for r in _as_list(data.get("records"))
        if isinstance(r, dict)
    ]


def _parse_mockup_images(raw: object) -> tuple[MockupImage, ...]:
    """套图成品图集,按 sortNo 升序;没 objectKey 的条目渲染不出图,直接丢掉。"""
    images = [
        MockupImage(
            object_key=str(item.get("objectKey") or ""),
            image_type=str(item.get("imageType") or ""),
            sort_no=_to_int(item.get("sortNo")) or 0,
        )
        for item in _as_list(raw)
        if isinstance(item, dict) and item.get("objectKey")
    ]
    return tuple(sorted(images, key=lambda image: image.sort_no))


def parse_goods_detail(data: dict) -> GoodsDetail:
    return GoodsDetail(
        goods_id=_to_int(data.get("goodsId")) or 0,
        title=str(data.get("goodsTitle") or ""),
        delivery_time=_to_int(data.get("deliveryTime")),
        delivery_time_text=data.get("deliveryTimeText"),
        freight_notes=_as_list(data.get("freightNotes")),
        upload_materials=_as_list(data.get("uploadMaterials")),
        size_charts=_as_list(data.get("sizeCharts")),
        size_chart_groups=_as_list(data.get("sizeChartGroups")),
        first_sku_key=_first_sku_key(data),
    )


def parse_submit_result(data: dict) -> tuple[str, list[int]]:
    task_ids = [
        tid for tid in (_to_int(x) for x in _as_list(data.get("taskIds"))) if tid is not None
    ]
    return str(data.get("submitBatchNo") or ""), task_ids
