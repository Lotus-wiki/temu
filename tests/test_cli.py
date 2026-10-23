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
