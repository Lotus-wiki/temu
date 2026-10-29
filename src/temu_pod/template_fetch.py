"""把平台上的系统套图模板下载到本地,再原样传回自己的模板库。

系统模板只公开了切片 JSON 与切片资产(公共 OSS),PSD 原始文件只有 fileId、
没有 objectKey,下载不到。切片 JSON 里已经写明每张图放在哪一层、怎么摆,PSD
本身不参与渲染,所以回传时用 `minimal_psd()` 造一个同尺寸的空 PSD 顶上。

目录结构(便于人眼核对):

    <模板名>/
      manifest.json             模板级清单(含每个资产的 objectKey 与 sha256)
      mockup_template_cover.png 模板封面(平台给的总览图)
      carousel/                 轮播图部件
        part_preview.png        部件预览图(原 PSD 解析出的整图)
        slice_01/
          slice_01.json         切片 JSON(下载到的原件)
          preview_01.png        切片渲染图
          layer_01_001.png …
      skuPreview/               SKU 预览图部件(没有就整个目录不建)
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import httpx

from temu_pod.cn_client import CnClient, CnError
from temu_pod.config import PUBLIC_ASSET_BASE_URL, data_dir
from temu_pod.psd import minimal_psd
from temu_pod.template_build import TemplatePart, TemplatePlan, create_template

# 平台 options 里的部件键名 → 请求体里的 usageType
_PART_KEYS = (("carousel", "CAROUSEL"), ("skuPreview", "SKU_PREVIEW"))

_COVER_NAME = "mockup_template_cover.png"
_PART_PREVIEW_NAME = "part_preview.png"

# 切片资产里只有 preview 走 PREVIEW sceneCode,其余走 ASSET(前端 oh() 的取法)
_PREVIEW_KIND = "preview"

_SCENE_PSD = "MOCKUP_TEMPLATE_PSD"
_SCENE_PREVIEW = "MOCKUP_TEMPLATE_PREVIEW"
_SCENE_ASSET = "MOCKUP_TEMPLATE_ASSET"
_SCENE_PARSE_JSON = "MOCKUP_TEMPLATE_PARSE_JSON"
_BIZ_TYPE = "MOCKUP_TEMPLATE"


@dataclass(frozen=True)
class DownloadedSlice:
    """一个切片的落盘结果。`slice_json` 里的 fileId/objectKey 仍是平台原值。"""

    index: int
    name: str
    width: int
    height: int
    need_mockup: bool
    directory: Path
    slice_json: dict
    assets: dict[str, Path]


@dataclass(frozen=True)
class DownloadedPart:
    usage_type: str
    directory: Path
    preview: Path
    preview_object_key: str
    slices: tuple[DownloadedSlice, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class DownloadedTemplate:
    template_id: int
    name: str
    directory: Path
    cover: Path
    parts: tuple[DownloadedPart, ...] = field(default_factory=tuple)

    def slice_count(self, usage_type: str) -> int:
        for part in self.parts:
            if part.usage_type == usage_type:
                return len(part.slices)
        return 0


def list_system_templates(client: CnClient) -> list[dict]:
    """平台的管理员模板列表(系统模板都在这里,merchant 接口看不到)。只读。"""
    data = client.request(
        "GET", "/admin/mockup-templates/options", params={"usageType": "CAROUSEL"}
    )
    return data if isinstance(data, list) else []


def download_template(
    template: dict,
    target_dir: Path,
    *,
    http: httpx.Client | None = None,
    progress: Callable[[str], None] | None = None,
) -> DownloadedTemplate:
    """把一个系统模板的切片 JSON、切片资产、封面全下到 `target_dir`。

    `template` 是 `list_system_templates()` 里的一项。全部走公共 OSS 的 GET,
    **不带任何 token**。已存在的文件不重下,断点续传靠这个。
    """
    notify = progress or (lambda _message: None)
    template_id = int(template["templateId"])
    name = str(template.get("templateName") or f"template-{template_id}")
    target_dir.mkdir(parents=True, exist_ok=True)
    own_http = http is None
    fetcher = http or httpx.Client(timeout=httpx.Timeout(120.0))

    try:
        notify(f"下载模板封面:{name}")
        cover = _download(_key_of(template, "previewObjectKey"), target_dir / _COVER_NAME, fetcher)

        parts: list[DownloadedPart] = []
        for part_key, usage_type in _PART_KEYS:
            part = template.get(part_key)
            if not part:
                continue
            part_dir = target_dir / part_key
            part_dir.mkdir(parents=True, exist_ok=True)
            notify(f"下载 {usage_type} 部件预览图")
            part_preview_key = _key_of(part, "previewObjectKey")
            preview = _download(part_preview_key, part_dir / _PART_PREVIEW_NAME, fetcher)

            slices: list[DownloadedSlice] = []
            entries = sorted(part.get("slices") or [], key=lambda s: s.get("sliceIndex", 0))
            for entry in entries:
                index = int(entry["sliceIndex"])
                slice_dir = part_dir / f"slice_{index:02d}"
                slice_dir.mkdir(parents=True, exist_ok=True)
                notify(f"下载 {usage_type} 切片 {index}/{len(entries)}")

                slice_json = json.loads(
                    _download(
                        _key_of(entry, "sliceParseJsonObjectKey"),
                        slice_dir / f"slice_{index:02d}.json",
                        fetcher,
                    ).read_text(encoding="utf-8")
                )
                assets: dict[str, Path] = {}
                for asset in slice_json.get("assets") or []:
                    field_name = str(asset.get("fieldName") or "")
                    if not field_name:
                        raise CnError(0, f"{name} 切片 {index} 的资产缺少 fieldName")
                    assets[field_name] = _download(
                        str(asset.get("objectKey") or ""),
                        slice_dir / f"{field_name}.png",
                        fetcher,
                    )

                slices.append(
                    DownloadedSlice(
                        index=index,
                        name=str(slice_json.get("name") or entry.get("sliceName") or f"组 {index}"),
                        width=int(slice_json.get("width") or 0),
                        height=int(slice_json.get("height") or 0),
                        need_mockup=bool(
                            slice_json.get("needMockup", entry.get("needMockup", True))
                        ),
                        directory=slice_dir,
                        slice_json=slice_json,
                        assets=assets,
                    )
                )
            parts.append(
                DownloadedPart(
                    usage_type=usage_type,
                    directory=part_dir,
                    preview=preview,
                    preview_object_key=part_preview_key,
                    slices=tuple(slices),
                )
            )

        downloaded = DownloadedTemplate(
            template_id=template_id,
            name=name,
            directory=target_dir,
            cover=cover,
            parts=tuple(parts),
        )
        _write_manifest(downloaded, template)
        return downloaded
    finally:
        if own_http:
            fetcher.close()


def upload_downloaded_template(
    client: CnClient,
    downloaded: DownloadedTemplate,
    *,
    name: str | None = None,
    progress: Callable[[str], None] | None = None,
) -> dict:
    """把下载好的模板原样建到自己的模板库。**写操作**:调用方必须先确认。

    顺序与前端 `vm()` 一致:切片资产 → 切片 JSON → PSD → 部件预览图 → 封面 → 建模板。
    PSD 平台没给,按每个部件的切片边长造一个同尺寸的空 PSD 顶上。
    """
    notify = progress or (lambda _message: None)
    if not downloaded.parts:
        raise ValueError("这个模板没有任何部件,没法上传")

    parts: list[TemplatePart] = []
    for part in downloaded.parts:
        uploaded = _upload_slice_assets(client, part, notify)

        notify(f"上传 {part.usage_type} 切片 JSON")
        filled = [_filled_slice(item, uploaded) for item in part.slices]
        json_uploads = client.upload_files(
            [
                {
                    "name": f"slice_{item.index:02d}.json",
                    "content": json.dumps(entry["sliceParseJson"], ensure_ascii=False).encode(
                        "utf-8"
                    ),
                    "content_type": "application/json",
                }
                for item, entry in zip(part.slices, filled)
            ],
            scene_code=_SCENE_PARSE_JSON,
            biz_type=_BIZ_TYPE,
        )
        for entry, json_upload in zip(filled, json_uploads):
            entry["sliceParseJsonFileId"] = json_upload["fileId"]
            entry["sliceParseJsonObjectKey"] = json_upload["objectKey"]

        notify(f"上传 {part.usage_type} PSD")
        width, height = part.slices[0].width, part.slices[0].height
        psd_name = f"{part.usage_type.lower()}.psd"
        psd_upload = client.upload_files(
            [
                {
                    "name": psd_name,
                    "content": minimal_psd(width, height, layer_count=1),
                    "content_type": "application/octet-stream",
                }
            ],
            scene_code=_SCENE_PSD,
            biz_type=_BIZ_TYPE,
        )[0]

        notify(f"上传 {part.usage_type} 部件预览图")
        part_preview = client.upload_files(
            [
                {
                    "name": f"{part.usage_type.lower()}_preview.png",
                    "content": part.preview.read_bytes(),
                    "content_type": "image/png",
                }
            ],
            scene_code=_SCENE_PREVIEW,
            biz_type=_BIZ_TYPE,
        )[0]

        parts.append(
            TemplatePart(
                usage_type=part.usage_type,
                psd_filename=psd_name,
                psd_width=width,
                psd_height=height,
                psd_file_id=psd_upload["fileId"],
                psd_object_key=psd_upload["objectKey"],
                preview_file_id=part_preview["fileId"],
                preview_object_key=part_preview["objectKey"],
                slices=tuple(filled),
            )
        )

    notify("上传模板封面")
    cover_upload = client.upload_files(
        [
            {
                "name": _COVER_NAME,
                "content": downloaded.cover.read_bytes(),
                "content_type": "image/png",
            }
        ],
        scene_code=_SCENE_PREVIEW,
        biz_type=_BIZ_TYPE,
    )[0]

    notify("创建模板")
    plan = TemplatePlan(
        name=name or downloaded.name,
        preview_file_id=cover_upload["fileId"],
        preview_object_key=cover_upload["objectKey"],
        parts=tuple(parts),
    )
    return create_template(client, plan)


def _upload_slice_assets(
    client: CnClient, part: DownloadedPart, notify: Callable[[str], None]
) -> dict[tuple[int, str], tuple[int, str]]:
    """切片资产按 kind 分两个 sceneCode 上传,返回 (切片号, 字段名) → (fileId, objectKey)。"""
    notify(f"上传 {part.usage_type} 切片资产")
    preview_entries: list[tuple[DownloadedSlice, str]] = []
    other_entries: list[tuple[DownloadedSlice, str]] = []
    for item in part.slices:
        for field_name in item.assets:
            kind = _asset_kind(item.slice_json, field_name)
            (preview_entries if kind == _PREVIEW_KIND else other_entries).append(
                (item, field_name)
            )

    uploaded: dict[tuple[int, str], tuple[int, str]] = {}
    for scene_code, entries in (
        (_SCENE_PREVIEW, preview_entries),
        (_SCENE_ASSET, other_entries),
    ):
        if not entries:
            continue
        results = client.upload_files(
            [
                {
                    "name": f"slice_{item.index:02d}_{field_name}.png",
                    "content": item.assets[field_name].read_bytes(),
                    "content_type": "image/png",
                }
                for item, field_name in entries
            ],
            scene_code=scene_code,
            biz_type=_BIZ_TYPE,
        )
        for (item, field_name), result in zip(entries, results):
            uploaded[(item.index, field_name)] = (result["fileId"], result["objectKey"])
    return uploaded


def _filled_slice(item: DownloadedSlice, uploaded: dict[tuple[int, str], tuple[int, str]]) -> dict:
    """复制一份切片 JSON,把资产 fileId/objectKey 换成这次上传的结果。"""
    slice_json = json.loads(json.dumps(item.slice_json))
    preview_field = str(slice_json.get("previewField") or "")
    preview: tuple[int, str] | None = None
    for asset in slice_json.get("assets") or []:
        key = (item.index, str(asset.get("fieldName") or ""))
        if key in uploaded:
            asset["fileId"], asset["objectKey"] = uploaded[key]
            if asset.get("fieldName") == preview_field:
                preview = uploaded[key]
    if preview is None:
        raise ValueError(f"{item.name} 的切片 JSON 里没有预览图资产 {preview_field!r}")
    return {
        "sliceIndex": item.index,
        "sliceName": item.name,
        "sliceWidth": item.width,
        "sliceHeight": item.height,
        "needMockup": item.need_mockup,
        "sliceParseJsonFileId": None,
        "sliceParseJsonObjectKey": None,
        "previewFileId": preview[0],
        "previewObjectKey": preview[1],
        "sliceParseJson": slice_json,
    }


def _asset_kind(slice_json: dict, field_name: str) -> str:
    for asset in slice_json.get("assets") or []:
        if asset.get("fieldName") == field_name:
            return str(asset.get("kind") or "")
    return ""


def _download(object_key: str, path: Path, http: httpx.Client) -> Path:
    if path.exists():
        return path
    if not object_key:
        raise CnError(0, f"缺 objectKey,下载不了 {path.name}")
    response = http.get(f"{PUBLIC_ASSET_BASE_URL}/{object_key}")
    if response.status_code >= 400:
        raise CnError(response.status_code, f"下载 {path.name} 失败: HTTP {response.status_code}")
    path.write_bytes(response.content)
    return path


def _key_of(entry: dict, field: str) -> str:
    value = entry.get(field)
    if value:
        return str(value)
    # 有些条目只给了完整 URL,那就从 URL 里把 objectKey 抠出来
    return _key_from_url(entry.get(field.replace("ObjectKey", "Url")))


def _key_from_url(url: object) -> str:
    if not url:
        return ""
    return str(url).split(f"{PUBLIC_ASSET_BASE_URL}/", 1)[-1]


def _write_manifest(downloaded: DownloadedTemplate, template: dict) -> None:
    """清单只记来源与校验值,不记任何 token。"""
    manifest = {
        "templateId": downloaded.template_id,
        "templateName": downloaded.name,
        "sourcePreviewObjectKey": _key_of(template, "previewObjectKey"),
        "downloadedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "parts": [
            {
                "usageType": part.usage_type,
                "sliceCount": len(part.slices),
                "partPreviewObjectKey": part.preview_object_key,
                "slices": [
                    {
                        "sliceIndex": item.index,
                        "sliceName": item.name,
                        "width": item.width,
                        "height": item.height,
                        "needMockup": item.need_mockup,
                        "sliceJson": f"{_rel(downloaded, item.directory)}/slice_{item.index:02d}.json",
                        "assets": {
                            field_name: {
                                "path": _rel(downloaded, path),
                                "objectKey": _asset_object_key(item.slice_json, field_name),
                                "sha256": _sha256(path),
                            }
                            for field_name, path in sorted(item.assets.items())
                        },
                    }
                    for item in part.slices
                ],
            }
            for part in downloaded.parts
        ],
    }
    (downloaded.directory / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _rel(root: DownloadedTemplate, path: Path) -> str:
    return path.relative_to(root.directory).as_posix()


def _asset_object_key(slice_json: dict, field_name: str) -> str | None:
    for asset in slice_json.get("assets") or []:
        if asset.get("fieldName") == field_name:
            return asset.get("objectKey")
    return None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def default_download_dir() -> Path:
    return data_dir() / "templates" / "downloaded"


def slugify(template_id: int, name: str) -> str:
    """目录名:`<id>_<名字>`,把路径分隔符与空白都换掉。"""
    safe = "".join("_" if char in '\\/:*?"<>|' else char for char in name).strip()
    safe = "_".join(safe.split())
    return f"{template_id}_{safe}" if safe else str(template_id)
