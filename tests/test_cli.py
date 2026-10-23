import json

from temu_pod import cli


def test_login_saves_tokens(tmp_path, monkeypatch):
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    token_file = tmp_path / "tok.json"
    token_file.write_text(
        json.dumps({"accessToken": "a", "refreshToken": "r"}), encoding="utf-8"
    )
    assert cli.main(["login", "--token-json", str(token_file)]) == 0

    from temu_pod.store import Store

    assert Store(tmp_path / "temu-pod.db").load_tokens("default").access_token == "a"


def test_goods_prints_summary(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    from temu_pod.models import Goods, ShelfInit, SkuConfig

    fake = ShelfInit(
        goods=Goods(96, "测试商品", 161, "化妆包"),
        stores=[],
        category=None,
        mockup_templates=[],
        sku=SkuConfig(["尺码"], [], []),
    )
    monkeypatch.setattr(
        cli,
        "_make_client",
        lambda: type(
            "C",
            (),
            {
                "get_shelf_init": lambda self, gid: fake,
                "close": lambda self: None,
            },
        )(),
    )
    assert cli.main(["goods", "96"]) == 0
    out = capsys.readouterr().out
    assert "测试商品" in out
    assert "尺码" in out


def test_goods_with_preset_id_prints_detail(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    from temu_pod.models import CategoryRef, Goods, PresetDetail, ShelfInit, SkuConfig

    fake = ShelfInit(
        goods=Goods(96, "测试商品", 161, "化妆包"),
        stores=[],
        category=None,
        mockup_templates=[],
        sku=SkuConfig([], [], []),
    )
    detail = PresetDetail(
        preset_id=1208,
        preset_name="常用预设",
        save_scopes=["TITLE", "SKU"],
        store_ids=[11, 12],
        category=CategoryRef(161, "化妆包", "箱包/化妆包", "1,2"),
        sku_count=7,
    )
    monkeypatch.setattr(
        cli,
        "_make_client",
        lambda: type(
            "C",
            (),
            {
                "get_shelf_init": lambda self, gid: fake,
                "get_preset_detail": lambda self, pid, gid: detail,
                "close": lambda self: None,
            },
        )(),
    )
    assert cli.main(["goods", "96", "--preset-id", "1208"]) == 0
    out = capsys.readouterr().out
    assert "常用预设" in out
    assert "TITLE、SKU" in out
    assert "11、12" in out
    assert "SKU 数量: 7" in out
    assert "待 Task 8" not in out


def test_login_with_invalid_json_returns_1(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    bad = tmp_path / "bad.json"
    bad.write_text("not json at all", encoding="utf-8")
    assert cli.main(["login", "--token-json", str(bad)]) == 1
    assert "读取 token 文件失败" in capsys.readouterr().err


def test_login_with_json_array_returns_1(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    arr = tmp_path / "arr.json"
    arr.write_text("[1, 2]", encoding="utf-8")
    assert cli.main(["login", "--token-json", str(arr)]) == 1
    assert "必须是 JSON 对象" in capsys.readouterr().err


def test_login_with_missing_file_returns_1(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    assert cli.main(["login", "--token-json", str(tmp_path / "nope.json")]) == 1
    assert "读取 token 文件失败" in capsys.readouterr().err
