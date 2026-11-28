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
class AppConfig:
    title: TitleRules = field(default_factory=TitleRules)
    categories: tuple[CategoryMap, ...] = ()
    image_providers: tuple[ImageProvider, ...] = ()
    # 常用提示词:生成页一键填入,纯本地配置
    gen_prompts: tuple[str, ...] = ()
    # 主题库:流水线的持久资产
    gen_themes: tuple[GenTheme, ...] = ()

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
