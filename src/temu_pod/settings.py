"""本地配置:标题规则、品类映射、SKU 子集、AI 图案生成服务商。

配置整体存成一行 JSON,读不出来就用默认值。**不使用 dataclass 的默认工厂去猜
平台字段**——这里只有用户自己的选择,平台数据一律实时拉取。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from temu_pod.config import DEFAULT_TITLE_PREFIX

_SCHEMA = """
CREATE TABLE IF NOT EXISTS app_config (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

_CONFIG_KEY = "app"


@dataclass(frozen=True)
class TitleRules:
    prefix: str = DEFAULT_TITLE_PREFIX
    suffix: str = ""
    blocked_words: tuple[str, ...] = ()


@dataclass(frozen=True)
class CategoryMap:
    """一个品类的映射。

    sku_ids 是**从平台已有 SKU 里挑的子集**,不是新建 SKU:空元组表示不筛选、
    用平台全部 SKU;以后想把挑掉的加回来,只改这一项即可。

    template_ids 是要提交的套图模板:空元组表示沿用系统模板(shelf/init 里的全部);
    非空时只提交这些模板,自建模板也可以写在这里(地垫就属于这种情况)。
    """

    key: str
    goods_id: int
    preset_id: int
    store_ids: tuple[int, ...] = ()
    sku_ids: tuple[int, ...] = ()
    template_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class ImageProvider:
    """AI 图案生成服务商。按多家设计:现在只接 OpenAI,加 Gemini/fal 只加配置。

    api_key 只存在本地 settings.db,绝不外传;enabled=False 的留在库里但不参与选择。
    chat_model 是可选的文本模型(brainstorm 用):agnes 与图像同一个 key,
    默认 agnes-3.0-flash(2.0 免费档实测不稳);OpenAI 兼容 relay 填自家的文本模型名。
    """

    name: str
    base_url: str = "https://api.openai.com/v1"
    model: str = "gpt-image-1"
    api_key: str = ""
    enabled: bool = True
    chat_model: str = ""

    @property
    def effective_chat_model(self) -> str:
        # agnes-2.0-flash 免费档不稳(实测 429/500),3.0 可用且更新
        return self.chat_model or "agnes-3.0-flash"


@dataclass(frozen=True)
class GenTheme:
    """主题库条目:持久资产,LLM brainstorm 与手写主题同库。"""

    id: int
    name: str
    prompt: str


@dataclass(frozen=True)
class ArchetypeConfig:
    """产物原型:地垫印花的四种形态,决定 prompt 骨架与变体数。

    crafts 是该原型可用的工艺(image_gen 词库 EN 子集,印刷友好优先);
    文字款用字体库不用工艺库。
    """

    code: str
    name: str
    weight: int = 25
    variants: int = 4
    enabled: bool = True
    crafts: tuple[str, ...] = ()


DEFAULT_ARCHETYPES: tuple[ArchetypeConfig, ...] = (
    ArchetypeConfig(
        "text", "文字款", 30, 3,
        crafts=(
            "clean geometric flat vector, crisp edges, subtle paper grain",
            "vintage screen print, halftone dot shading, limited 3-color registration, retro poster texture",
            "bold black linocut, carved wood grain texture, hand-printed ink with slight imperfections",
        ),
    ),
    ArchetypeConfig(
        "symbol", "符号款", 30, 4,
        crafts=(
            "clean geometric flat vector, crisp edges, subtle paper grain",
            "bold black linocut, carved wood grain texture, hand-printed ink with slight imperfections",
            "vintage screen print, halftone dot shading, limited 3-color registration, retro poster texture",
            "risograph print, grainy ink texture, overprinted color layers, slight misregistration",
        ),
    ),
    ArchetypeConfig(
        "allover", "满铺款", 25, 4,
        crafts=(
            "clean geometric flat vector, crisp edges, subtle paper grain",
            "hand-drawn doodle, wobbly ink outlines, visible pen strokes, sketchbook feel",
            "vintage screen print, halftone dot shading, limited 3-color registration, retro poster texture",
            "risograph print, grainy ink texture, overprinted color layers, slight misregistration",
        ),
    ),
    ArchetypeConfig(
        "border", "边框款", 15, 3,
        crafts=(
            "clean geometric flat vector, crisp edges, subtle paper grain",
            "soft storybook gouache, gentle matte colors, rounded cozy shapes, picture-book charm",
            "bold black linocut, carved wood grain texture, hand-printed ink with slight imperfections",
        ),
    ),
)


@dataclass(frozen=True)
class SlotTerm:
    """槽位词库条目:英文进 prompt,中文做展示标签。"""

    en: str
    cn: str = ""


@dataclass(frozen=True)
class BucketConfig:
    """内容翼:流水线 Stage 1 按权重把主题分配到各翼。

    scope 是该翼的内容范围(元素池),既是 brainstorm 的约束,
    也是 Stage 2 主体辅助元素的取材来源。权重只是相对比例,
    分配时按启用翼的权重归一化。
    """

    code: str
    name: str
    weight: int = 10
    scope: str = ""
    enabled: bool = True


DEFAULT_BUCKETS: tuple[BucketConfig, ...] = (
    BucketConfig("christmas", "圣诞", 20, "圣诞老人装备/冬青/槲寄生/彩灯/姜饼/雪夜器物+全部动物/文字/食品组合"),
    BucketConfig("thanksgiving", "感恩节", 10, "南瓜/火鸡/秋叶/丰收器物/感恩文字"),
    BucketConfig("newyear", "新年(元旦)", 4, "金星星/彩带/倒计时/新年文字"),
    BucketConfig("cny", "春节", 12, "红金/灯笼/祥云/生肖动物/春节文字"),
    BucketConfig("valentine", "情人节", 10, "爱心/玫瑰/成双成对/告白文字"),
    BucketConfig("stpatrick", "圣帕特里克", 4, "三叶草/绿色系/爱尔兰风文字"),
    BucketConfig("easter", "复活节", 4, "彩蛋/兔子/春色花卉/复活节文字"),
    BucketConfig("spring", "春日", 6, "春花/新芽/春季动物(无节日绑定)"),
    BucketConfig("evergreen", "常青翼", 20, "全年可卖:门口萌宠、农舍风、植物纹样、几何纹、家居器物、爱好主题"),
    BucketConfig("humor", "幽默文案", 10, "纯文字款:宠物梗/家居梗/门垫霸榜句式(Nice Butt 类)"),
)


@dataclass(frozen=True)
class AppConfig:
    title: TitleRules = field(default_factory=TitleRules)
    categories: tuple[CategoryMap, ...] = ()
    image_providers: tuple[ImageProvider, ...] = ()
    # 常用提示词:生成页一键填入,纯本地配置
    gen_prompts: tuple[str, ...] = ()
    # 主题库:流水线的持久资产
    gen_themes: tuple[GenTheme, ...] = ()
    # 内容翼配置;空元组 = 用内置默认 10 翼
    gen_buckets: tuple[BucketConfig, ...] = ()
    # 槽位词库(画风/构图/色彩);空元组 = 用内置默认词库
    gen_styles: tuple[SlotTerm, ...] = ()
    gen_compositions: tuple[SlotTerm, ...] = ()
    gen_colors: tuple[SlotTerm, ...] = ()
    # 字体风格库(文字款用);空元组 = 内置默认 9 种
    gen_fonts: tuple[SlotTerm, ...] = ()
    # 产物原型配比;空元组 = 内置默认 4 原型
    gen_archetypes: tuple[ArchetypeConfig, ...] = ()

    def provider_for(self, name: str) -> ImageProvider | None:
        for provider in self.image_providers:
            if provider.name == name:
                return provider
        return None

    def sku_ids_for(self, goods_id: int) -> tuple[int, ...] | None:
        """None 表示不筛选(用平台全部 SKU)。"""
        for category in self.categories:
            if category.goods_id == goods_id:
                return category.sku_ids or None
        return None

    def category_for(self, goods_id: int) -> CategoryMap | None:
        for category in self.categories:
            if category.goods_id == goods_id:
                return category
        return None

    def template_ids_for(self, goods_id: int) -> tuple[int, ...] | None:
        """None 表示没指定,沿用系统模板;空元组与未配置同义。"""
        category = self.category_for(goods_id)
        if category is None or not category.template_ids:
            return None
        return category.template_ids

    def to_dict(self) -> dict:
        return {
            "title": {
                "prefix": self.title.prefix,
                "suffix": self.title.suffix,
                "blockedWords": list(self.title.blocked_words),
            },
            "categories": [
                {
                    "key": category.key,
                    "goodsId": category.goods_id,
                    "presetId": category.preset_id,
                    "storeIds": list(category.store_ids),
                    "skuIds": list(category.sku_ids),
                    "templateIds": list(category.template_ids),
                }
                for category in self.categories
            ],
            "imageProviders": [
                {
                    "name": provider.name,
                    "baseUrl": provider.base_url,
                    "model": provider.model,
                    "apiKey": provider.api_key,
                    "enabled": provider.enabled,
                    "chatModel": provider.chat_model,
                }
                for provider in self.image_providers
            ],
            "genPrompts": list(self.gen_prompts),
            "genThemes": [
                {"id": theme.id, "name": theme.name, "prompt": theme.prompt}
                for theme in self.gen_themes
            ],
            "genStyles": [{"en": t.en, "cn": t.cn} for t in self.gen_styles],
            "genCompositions": [{"en": t.en, "cn": t.cn} for t in self.gen_compositions],
            "genColors": [{"en": t.en, "cn": t.cn} for t in self.gen_colors],
            "genFonts": [{"en": t.en, "cn": t.cn} for t in self.gen_fonts],
            "genArchetypes": [
                {
                    "code": a.code,
                    "name": a.name,
                    "weight": a.weight,
                    "variants": a.variants,
                    "enabled": a.enabled,
                    "crafts": list(a.crafts),
                }
                for a in self.gen_archetypes
            ],
            "genBuckets": [
                {
                    "code": b.code,
                    "name": b.name,
                    "weight": b.weight,
                    "scope": b.scope,
                    "enabled": b.enabled,
                }
                for b in self.gen_buckets
            ],
        }

    @classmethod
    def from_dict(cls, data: object) -> AppConfig:
        """容错:未知键忽略,类型不对的整段降级为默认,不抛异常。"""
        if not isinstance(data, dict):
            return cls()

        title_data = data.get("title")
        title = TitleRules()
        if isinstance(title_data, dict):
            prefix = title_data.get("prefix")
            suffix = title_data.get("suffix")
            words = title_data.get("blockedWords")
            title = TitleRules(
                prefix=prefix if isinstance(prefix, str) else DEFAULT_TITLE_PREFIX,
                suffix=suffix if isinstance(suffix, str) else "",
                blocked_words=tuple(str(w) for w in words if isinstance(w, (str, int)))
                if isinstance(words, list)
                else (),
            )

        categories: list[CategoryMap] = []
        raw_categories = data.get("categories")
        if isinstance(raw_categories, list):
            for item in raw_categories:
                if not isinstance(item, dict):
                    continue
                goods_id = _as_int(item.get("goodsId"))
                preset_id = _as_int(item.get("presetId"))
                if goods_id is None or preset_id is None:
                    continue
                categories.append(
                    CategoryMap(
                        key=str(item.get("key") or ""),
                        goods_id=goods_id,
                        preset_id=preset_id,
                        store_ids=_as_int_tuple(item.get("storeIds")),
                        sku_ids=_as_int_tuple(item.get("skuIds")),
                        template_ids=_as_int_tuple(item.get("templateIds")),
                    )
                )
        return cls(
            title=title,
            categories=tuple(categories),
            image_providers=cls._image_providers_from(data.get("imageProviders")),
            gen_prompts=cls._gen_prompts_from(data.get("genPrompts")),
            gen_themes=cls._gen_themes_from(data.get("genThemes")),
            gen_buckets=cls._gen_buckets_from(data.get("genBuckets")),
            gen_styles=cls._slot_terms_from(data.get("genStyles")),
            gen_compositions=cls._slot_terms_from(data.get("genCompositions")),
            gen_colors=cls._slot_terms_from(data.get("genColors")),
            gen_fonts=cls._slot_terms_from(data.get("genFonts")),
            gen_archetypes=cls._archetypes_from(data.get("genArchetypes")),
        )

    @staticmethod
    def _gen_themes_from(data: object) -> tuple[GenTheme, ...]:
        if not isinstance(data, list):
            return ()
        themes: list[GenTheme] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            theme_id = _as_int(item.get("id"))
            name = item.get("name")
            if theme_id is None or not isinstance(name, str) or not name.strip():
                continue
            themes.append(
                GenTheme(
                    id=theme_id,
                    name=name.strip(),
                    prompt=str(item.get("prompt") or ""),
                )
            )
        return tuple(themes)

    @staticmethod
    def _gen_prompts_from(data: object) -> tuple[str, ...]:
        if not isinstance(data, list):
            return ()
        prompts: list[str] = []
        for item in data:
            if isinstance(item, str) and item.strip():
                prompts.append(item.strip())
        return tuple(prompts)

    @staticmethod
    def _archetypes_from(data: object) -> tuple[ArchetypeConfig, ...]:
        if not isinstance(data, list):
            return ()
        out: list[ArchetypeConfig] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            code = str(item.get("code") or "").strip()
            name = str(item.get("name") or "").strip()
            if not code or not name:
                continue
            weight = _as_int(item.get("weight"))
            variants = _as_int(item.get("variants"))
            crafts = item.get("crafts")
            out.append(
                ArchetypeConfig(
                    code=code,
                    name=name,
                    weight=weight if weight is not None and weight >= 0 else 25,
                    variants=variants if variants is not None and 1 <= variants <= 8 else 4,
                    enabled=item.get("enabled") is not False,
                    crafts=tuple(str(c) for c in crafts if str(c).strip())
                    if isinstance(crafts, list)
                    else (),
                )
            )
        return tuple(out)

    @staticmethod
    def _slot_terms_from(data: object) -> tuple[SlotTerm, ...]:
        if not isinstance(data, list):
            return ()
        terms: list[SlotTerm] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            en = str(item.get("en") or "").strip()
            if not en:
                continue
            terms.append(SlotTerm(en=en, cn=str(item.get("cn") or "").strip()))
        return tuple(terms)

    @staticmethod
    def _gen_buckets_from(data: object) -> tuple[BucketConfig, ...]:
        if not isinstance(data, list):
            return ()
        buckets: list[BucketConfig] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            code = str(item.get("code") or "").strip()
            name = str(item.get("name") or "").strip()
            if not code or not name:
                continue
            weight = _as_int(item.get("weight"))
            buckets.append(
                BucketConfig(
                    code=code,
                    name=name,
                    weight=weight if weight is not None and weight >= 0 else 10,
                    scope=str(item.get("scope") or "").strip(),
                    enabled=item.get("enabled") is not False,
                )
            )
        return tuple(buckets)

    @staticmethod
    def _image_providers_from(data: object) -> tuple[ImageProvider, ...]:
        if not isinstance(data, list):
            return ()
        providers: list[ImageProvider] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            base_url = item.get("baseUrl")
            model = item.get("model")
            api_key = item.get("apiKey")
            enabled = item.get("enabled")
            chat_model = item.get("chatModel")
            providers.append(
                ImageProvider(
                    name=name.strip(),
                    base_url=base_url if isinstance(base_url, str) and base_url else ImageProvider.base_url,
                    model=model if isinstance(model, str) and model else ImageProvider.model,
                    api_key=api_key if isinstance(api_key, str) else "",
                    enabled=enabled is not False,
                    chat_model=chat_model if isinstance(chat_model, str) else "",
                )
            )
        return tuple(providers)


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _as_int_tuple(value: object) -> tuple[int, ...]:
    if not isinstance(value, list):
        return ()
    out = []
    for item in value:
        number = _as_int(item)
        if number is not None:
            out.append(number)
    return tuple(out)


def validate_config(config: AppConfig) -> list[str]:
    """返回问题清单,空表示可以保存。"""
    problems: list[str] = []
    seen_keys: set[str] = set()
    seen_goods: set[int] = set()

    for category in config.categories:
        if not category.key.strip():
            problems.append(f"品类 goodsId={category.goods_id} 缺少名称")
        if category.key in seen_keys:
            problems.append(f"品类名称重复:{category.key}")
        seen_keys.add(category.key)

        if category.goods_id in seen_goods:
            problems.append(f"goodsId {category.goods_id} 被多个品类引用")
        seen_goods.add(category.goods_id)

        if category.goods_id <= 0:
            problems.append(f"品类 {category.key} 的 goodsId 必须是正整数")
        if category.preset_id <= 0:
            problems.append(f"品类 {category.key} 的 presetId 必须是正整数")
        for store_id in category.store_ids:
            if store_id <= 0:
                problems.append(f"品类 {category.key} 的 storeId {store_id} 不合法")
        for sku_id in category.sku_ids:
            if sku_id <= 0:
                problems.append(f"品类 {category.key} 的 SKU {sku_id} 不合法")
        for template_id in category.template_ids:
            if template_id <= 0:
                problems.append(f"品类 {category.key} 的模板 {template_id} 不合法")

    for word in config.title.blocked_words:
        if not word.strip():
            problems.append("违禁词里有空字符串")

    seen_providers: set[str] = set()
    for provider in config.image_providers:
        if not provider.name.strip():
            problems.append("图案生成服务商缺少名称")
        if provider.name in seen_providers:
            problems.append(f"图案生成服务商名称重复:{provider.name}")
        seen_providers.add(provider.name)
        if not provider.api_key.strip():
            problems.append(f"图案生成服务商 {provider.name} 缺少 apiKey")
        if not provider.base_url.startswith(("http://", "https://")):
            problems.append(f"图案生成服务商 {provider.name} 的 baseUrl 不合法")

    seen_prompts: set[str] = set()
    for prompt in config.gen_prompts:
        if not prompt.strip():
            problems.append("常用提示词里有空字符串")
        if prompt in seen_prompts:
            problems.append(f"常用提示词重复:{prompt[:30]}")
        seen_prompts.add(prompt)
        if len(prompt) > 500:
            problems.append(f"常用提示词超长(>500 字):{prompt[:30]}…")
    if len(config.gen_prompts) > 100:
        problems.append("常用提示词最多 100 条")

    for kind, terms in (
        ("画风", config.gen_styles),
        ("构图", config.gen_compositions),
        ("色彩", config.gen_colors),
        ("字体", config.gen_fonts),
    ):
        if not terms:
            continue  # 空 = 用内置默认
        seen_en: set[str] = set()
        for term in terms:
            if not term.en.strip():
                problems.append(f"槽位词库{kind}里有空英文词条")
            if term.en in seen_en:
                problems.append(f"槽位词库{kind}英文重复:{term.en[:40]}")
            seen_en.add(term.en)
        if len(terms) > 30:
            problems.append(f"槽位词库{kind}最多 30 条")

    seen_archetype_codes: set[str] = set()
    for archetype in config.gen_archetypes:
        if not archetype.code.strip():
            problems.append("原型缺少代号")
        if archetype.code in seen_archetype_codes:
            problems.append(f"原型代号重复:{archetype.code}")
        seen_archetype_codes.add(archetype.code)
        if not (0 <= archetype.weight <= 100):
            problems.append(f"原型 {archetype.name} 的权重 {archetype.weight} 超出 0-100")
        if not (1 <= archetype.variants <= 8):
            problems.append(f"原型 {archetype.name} 的变体数 {archetype.variants} 超出 1-8")

    seen_bucket_codes: set[str] = set()
    for bucket in config.gen_buckets:
        if not bucket.code.strip():
            problems.append("内容翼缺少代号")
        if bucket.code in seen_bucket_codes:
            problems.append(f"内容翼代号重复:{bucket.code}")
        seen_bucket_codes.add(bucket.code)
        if not bucket.name.strip():
            problems.append(f"内容翼 {bucket.code} 缺少名称")
        if not (0 <= bucket.weight <= 100):
            problems.append(f"内容翼 {bucket.name} 的权重 {bucket.weight} 超出 0-100")

    seen_theme_ids: set[int] = set()
    seen_theme_names: set[str] = set()
    for theme in config.gen_themes:
        if not theme.name.strip():
            problems.append(f"主题 id={theme.id} 缺少名称")
        if theme.id in seen_theme_ids:
            problems.append(f"主题 id 重复:{theme.id}")
        seen_theme_ids.add(theme.id)
        if theme.name in seen_theme_names:
            problems.append(f"主题名称重复:{theme.name}")
        seen_theme_names.add(theme.name)

    return problems


class SettingsStore:
    def __init__(self, path: str | Path) -> None:
        self._path = str(path)
        Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path)
        conn.row_factory = sqlite3.Row
        return conn

    def load(self) -> AppConfig:
        """读不到或内容损坏都返回默认配置,且**不覆盖磁盘**(下次保存才写)。"""
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT value FROM app_config WHERE key=?", (_CONFIG_KEY,)
                ).fetchone()
        except sqlite3.Error:
            return AppConfig()
        if row is None:
            return AppConfig()
        try:
            return AppConfig.from_dict(json.loads(row["value"]))
        except (TypeError, ValueError):
            return AppConfig()

    def save(self, config: AppConfig) -> None:
        payload = json.dumps(config.to_dict(), ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO app_config (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (_CONFIG_KEY, payload),
            )
