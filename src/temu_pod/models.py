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
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    return None


@dataclass(frozen=True)
class Tokens:
    access_token: str
    refresh_token: str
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


@dataclass(frozen=True)
class MockupTemplateRef:
    template_id: int
    template_name: str
    owner_type: str
    images: list[TemplateImageRef] = field(default_factory=list)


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
class SkuRef:
    id: int
    sku_name: str
    supply_price: float | None = None
    length: float | None = None
    width: float | None = None
    height: float | None = None
    weight: float | None = None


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
    )


def _parse_template(data: dict) -> MockupTemplateRef:
    return MockupTemplateRef(
        template_id=_to_int(data.get("templateId")) or 0,
        template_name=str(data.get("templateName") or ""),
        owner_type=str(data.get("ownerType") or ""),
        images=[_parse_template_image(i) for i in (data.get("images") or []) if isinstance(i, dict)],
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
    )
