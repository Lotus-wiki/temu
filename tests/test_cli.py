import json

from temu_pod import cli


def test_token_refresh_callback_reuses_the_store(tmp_path, monkeypatch):
    """续期回调不该再建一个 Store:每次构造都会 mkdir + 跑建表 SQL。"""
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    from temu_pod.models import Tokens
    from temu_pod.store import Store

    Store(tmp_path / "temu-pod.db").save_tokens("default", Tokens("a", "r"))

    captured = {}

    class FakeClient:
        def __init__(self, tokens, on_tokens):
            captured["on_tokens"] = on_tokens

    real_store = cli.Store
    built = []

    def counting_store(path):
        built.append(path)
        return real_store(path)

    monkeypatch.setattr(cli, "CnClient", FakeClient)
    monkeypatch.setattr(cli, "Store", counting_store)
    cli._make_client()
    built.clear()  # 构造客户端时建一次是应该的
    captured["on_tokens"](Tokens("b", "r2"))
    assert built == []
    assert real_store(tmp_path / "temu-pod.db").load_tokens("default").access_token == "b"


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


def test_templates_lists_system_and_custom(tmp_path, monkeypatch, capsys):
    """地垫系统模板为空时,必须把自建模板也列出来,否则用户不知道该填哪个 id。"""
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    from temu_pod.models import Goods, ShelfInit, SkuConfig

    fake = ShelfInit(
        goods=Goods(95, "矩形地垫", 300, "地垫"),
        stores=[],
        category=None,
        mockup_templates=[],
        sku=SkuConfig([], [], []),
    )
    from temu_pod.models import CustomTemplatePart, CustomTemplateRef, CustomTemplateSlice

    custom = [
        CustomTemplateRef(
            template_id=2070,
            template_name="矩形地垫2",
            carousel=CustomTemplatePart(
                psd_file_id=3071,
                slices=[CustomTemplateSlice(i, f"c{i}", f"k{i}") for i in (1, 2)],
            ),
            sku_preview=CustomTemplatePart(
                psd_file_id=3072, slices=[CustomTemplateSlice(1, "s1", "k/s1")]
            ),
        )
    ]
    monkeypatch.setattr(
        cli,
        "_make_client",
        lambda: type(
            "C",
            (),
            {
                "get_shelf_init": lambda self, gid: fake,
                "list_custom_templates": lambda self, name=None: custom,
                "close": lambda self: None,
            },
        )(),
    )
    assert cli.main(["templates", "95"]) == 0
    out = capsys.readouterr().out
    assert "系统模板" in out and "自建模板" in out
    assert "2070" in out and "矩形地垫2" in out
    assert "CAROUSEL=2" in out and "SKU_PREVIEW=1" in out


# ---- 计划四:template-build ----


def _scene_png(path):
    import numpy as np
    from PIL import Image

    array = np.zeros((800, 800, 3), dtype=np.uint8)
    array[:, :] = (200, 190, 180)
    array[200:600, 100:700] = (255, 255, 255)
    Image.fromarray(array).save(path)
    return path


def test_template_build_defaults_to_dry_run(tmp_path, monkeypatch, capsys):
    """默认只产出本地资产,绝不联网 —— 写操作必须显式加 --upload。"""
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    scene = _scene_png(tmp_path / "scene.png")

    def boom():
        raise AssertionError("dry-run 不该构造客户端")

    monkeypatch.setattr(cli, "_make_client", boom)

    assert cli.main(["template-build", "--scene", str(scene), "--name", "测试模板"]) == 0
    out = capsys.readouterr().out
    assert "dry-run" in out
    assert "preview_01.png" in out

    output = tmp_path / "templates" / "scene"
    assert (output / "slice_01.json").is_file()
    assert (output / "template.psd").is_file()
    assert (output / "layer_01_001.png").is_file()


def test_template_build_reports_bad_scene(tmp_path, monkeypatch, capsys):
    """整张白图抠不出地毯,要明确报错而不是产出一个盖满全图的模板。"""
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    from PIL import Image

    scene = tmp_path / "white.png"
    Image.new("RGB", (800, 800), (255, 255, 255)).save(scene)

    assert cli.main(["template-build", "--scene", str(scene), "--name", "x"]) == 1
    assert "占满" in capsys.readouterr().err


def test_template_build_missing_scene_returns_1(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))

    assert cli.main(["template-build", "--scene", str(tmp_path / "nope.png"), "--name", "x"]) == 1
    assert "找不到场景图" in capsys.readouterr().err


def test_template_build_upload_creates_the_template(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    scene = _scene_png(tmp_path / "scene.png")
    created = {}

    class FakeClient:
        def upload_files(self, files, *, scene_code, biz_type):
            # 每个文件给一对唯一 ID,顺便记下 sceneCode 顺序
            created.setdefault("scenes", []).append(scene_code)
            return [
                {"fileId": 100 + index, "objectKey": f"v2/{scene_code}/{index}"}
                for index, _ in enumerate(files)
            ]

        def request(self, method, path, **kwargs):
            created["path"] = path
            created["body"] = kwargs["json"]
            return {"templateId": 4242}

        def close(self):
            pass

    monkeypatch.setattr(cli, "_make_client", lambda: FakeClient())

    assert cli.main(
        ["template-build", "--scene", str(scene), "--name", "测试模板", "--upload"]
    ) == 0
    assert created["path"] == "/merchant/mockup-templates"
    body = created["body"]
    assert body["templateName"] == "测试模板"
    file_entry = body["files"][0]
    assert file_entry["slices"][0]["sliceParseJsonFileId"] is not None
    # 切片 JSON 里引用的资产 ID 必须来自上传结果
    asset_ids = {a["fileId"] for a in file_entry["slices"][0]["sliceParseJson"]["assets"]}
    assert all(isinstance(file_id, int) for file_id in asset_ids)
    assert "templateId" in capsys.readouterr().out
