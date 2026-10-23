"""命令行入口:login 导入 token,goods 查询只读数据。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from temu_pod.cn_client import CnClient, CnError
from temu_pod.config import db_path
from temu_pod.models import PresetDetail, ShelfInit, Tokens, tokens_from_browser_json
from temu_pod.store import Store

_DEFAULT_ACCOUNT = "default"


def _make_client() -> CnClient:
    store = Store(db_path())
    tokens = store.load_tokens(_DEFAULT_ACCOUNT)
    if tokens is None:
        raise SystemExit("未找到 token,请先运行:python -m temu_pod login --token-json <文件>")

    def save(new_tokens: Tokens) -> None:
        Store(db_path()).save_tokens(_DEFAULT_ACCOUNT, new_tokens)

    return CnClient(tokens=tokens, on_tokens=save)


def _cmd_login(args: argparse.Namespace) -> int:
    source = Path(args.token_json)
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"读取 token 文件失败: {exc}", file=sys.stderr)
        return 1
    try:
        tokens = tokens_from_browser_json(raw)
    except ValueError as exc:
        print(f"token 内容不合法: {exc}", file=sys.stderr)
        return 1
    Store(db_path()).save_tokens(_DEFAULT_ACCOUNT, tokens)
    print(f"已保存 token(account={_DEFAULT_ACCOUNT})")
    return 0


def _print_preset_detail(detail: PresetDetail) -> None:
    print(f"预设: {detail.preset_name} (presetId={detail.preset_id})")
    print(f"  保存范围: {'、'.join(detail.save_scopes) or '-'}")
    print(f"  店铺: {'、'.join(str(s) for s in detail.store_ids) or '-'}")
    if detail.category is not None:
        print(f"  类目: {detail.category.name} [{detail.category.category_id}]")
    else:
        print("  类目: -")
    print(f"  SKU 数量: {detail.sku_count}")


def _print_shelf_init(init: ShelfInit) -> None:
    print(f"商品: {init.goods.title} (goodsId={init.goods.goods_id})")
    if init.category is not None:
        print(f"类目: {init.category.name} [{init.category.category_id}] {init.category.path}")
    else:
        print("类目: -")

    if init.stores:
        print("店铺:")
        for store in init.stores:
            print(f"  - {store.store_name} (storeId={store.store_id})")
    else:
        print("店铺: -")

    if init.mockup_templates:
        print("模板:")
        for template in init.mockup_templates:
            carousel = sum(1 for i in template.images if i.image_type == "CAROUSEL")
            sku_preview = sum(1 for i in template.images if i.image_type == "SKU_PREVIEW")
            print(
                f"  - {template.template_name} (templateId={template.template_id}, "
                f"{template.owner_type}) CAROUSEL={carousel} SKU_PREVIEW={sku_preview}"
            )
    else:
        print("模板: -")

    columns = "、".join(init.sku.spec_columns) if init.sku.spec_columns else "-"
    print(f"SKU 规格列: {columns}")
    for spec in init.sku.specs:
        values = "、".join(v.spec_value for v in spec.values) or "-"
        print(f"  - {spec.spec_name}: {values}")
    print(f"SKU 数量: {len(init.sku.skus)}")


def _cmd_goods(args: argparse.Namespace) -> int:
    client = _make_client()
    try:
        init = client.get_shelf_init(args.goods_id)
        _print_shelf_init(init)
        if args.preset_id is not None:
            _print_preset_detail(client.get_preset_detail(args.preset_id, args.goods_id))
    except CnError as exc:
        print(f"查询失败: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="temu-pod", description="temu-pod 本地工具")
    sub = parser.add_subparsers(dest="command", required=True)

    login = sub.add_parser("login", help="从浏览器导出的 JSON 导入 token")
    login.add_argument("--token-json", required=True, help="localStorage['taojin_auth'] 导出的 JSON 文件")
    login.set_defaults(func=_cmd_login)

    goods = sub.add_parser("goods", help="查询商品的上架初始化数据(只读)")
    goods.add_argument("goods_id", type=int)
    goods.add_argument("--preset-id", type=int, default=None)
    goods.set_defaults(func=_cmd_goods)

    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    return args.func(args)
