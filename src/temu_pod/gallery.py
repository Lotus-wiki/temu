"""图库上传:三段式(create → OSS PUT → confirm)。"""

from __future__ import annotations

import uuid
from pathlib import Path

from temu_pod.cn_client import CnClient, CnError
from temu_pod.models import GalleryImage

# 前端 uk=50:单批最多 50 张
BATCH_SIZE = 50
MAX_FILE_BYTES = 10 * 1024 * 1024
ALLOWED_SUFFIXES = {".jpg", ".jpeg", ".png"}
# 前端 cc=2:失败后最多重试 2 次
MAX_RETRIES = 2


def _validate(paths: list[Path]) -> int:
    """校验格式与大小,返回总字节数。"""
    total = 0
    for path in paths:
        suffix = path.suffix.lower()
        if suffix not in ALLOWED_SUFFIXES:
            raise CnError(0, f"印花图仅支持 jpg、jpeg、png 格式:{path.name}")
        size = path.stat().st_size
        if size > MAX_FILE_BYTES:
            raise CnError(0, f"印花图不能超过 10MB:{path.name} 为 {size} 字节")
        total += size
    return total


def upload_patterns(client: CnClient, paths: list[Path]) -> list[GalleryImage]:
    """把本地图片传到图库,返回带 pictureNo 的图。顺序与入参一致。"""
    if not paths:
        raise CnError(0, "没有要上传的印花图")

    total_bytes = _validate(paths)

    storage = client.get_gallery_storage()
    available = storage.get("availableBytes")
    if isinstance(available, int) and total_bytes > available:
        raise CnError(
            0, f"图库空间不足:本次需要 {total_bytes} 字节,剩余 {available} 字节"
        )

    results: list[GalleryImage] = []
    for start in range(0, len(paths), BATCH_SIZE):
        batch = paths[start : start + BATCH_SIZE]
        results.extend(_upload_batch(client, batch))
    return results


def _upload_batch(client: CnClient, batch: list[Path]) -> list[GalleryImage]:
    client_item_nos: list[str] = []
    items: list[dict] = []
    for index, path in enumerate(batch):
        client_item_no = f"{index + 1}-{uuid.uuid4().hex[:8]}"
        client_item_nos.append(client_item_no)
        items.append(
            {
                "clientItemNo": client_item_no,
                "originalFileName": path.name,
                "fileSize": path.stat().st_size,
                "contentType": _content_type(path),
            }
        )

    allowed, available, tokens = client.create_gallery_uploads(items, request_no=uuid.uuid4().hex)
    if not allowed:
        raise CnError(0, f"图库空间不足,剩余 {available} 字节")

    if len(tokens) != len(batch):
        raise CnError(0, f"上传签名数量不匹配:申请 {len(batch)} 个,返回 {len(tokens)} 个")

    uploaded_ids: list[int] = []
    for path, token in zip(batch, tokens):
        content = path.read_bytes()
        last_error: Exception | None = None
        for attempt in range(MAX_RETRIES + 1):
            try:
                client.put_to_oss(token.upload_url, content, token.headers)
                uploaded_ids.append(token.gallery_image_id)
                break
            except CnError as exc:
                last_error = exc
                if attempt < MAX_RETRIES:
                    _sleep(0.5 * 2**attempt)
        else:
            raise CnError(0, f"OSS 上传失败:{path.name} — {last_error}")

    images, failed = client.confirm_gallery_uploads(uploaded_ids)
    if failed or len(images) != len(uploaded_ids):
        raise CnError(0, f"图库图片确认失败:{failed} 张未通过")

    # 按 clientItemNo 把原始文件名映射回来(confirm 回的 originalFileName 可能与本地不同)
    by_id = {token.gallery_image_id: path for path, token in zip(batch, tokens)}
    mapped = [
        GalleryImage(
            gallery_image_id=image.gallery_image_id,
            picture_no=image.picture_no,
            object_key=image.object_key or _token_object_key(tokens, image.gallery_image_id),
            file_name=by_id.get(image.gallery_image_id, Path(image.file_name)).name,
        )
        for image in images
    ]
    for image in mapped:
        if not image.picture_no:
            raise CnError(0, f"图库图片缺少 pictureNo:{image.file_name}")

    # confirm 的返回顺序不保证与请求一致,按 clientItemNo 顺序重排
    order = {token.gallery_image_id: i for i, token in enumerate(tokens)}
    mapped.sort(key=lambda image: order.get(image.gallery_image_id, len(order)))
    return mapped


def _token_object_key(tokens, gallery_image_id: int) -> str:
    for token in tokens:
        if token.gallery_image_id == gallery_image_id:
            return token.object_key
    return ""


def _content_type(path: Path) -> str:
    return "image/png" if path.suffix.lower() == ".png" else "image/jpeg"


def _sleep(seconds: float) -> None:
    import time

    time.sleep(seconds)
