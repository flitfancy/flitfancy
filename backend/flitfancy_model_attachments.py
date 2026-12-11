"""Validate private chat attachments without putting files on public URLs."""
import base64
import binascii
import hashlib
import re
import uuid

MAX_INPUT_IMAGES = 2
MAX_INPUT_BYTES = 10 * 1024 * 1024
MAX_OUTPUT_BYTES = 8 * 1024 * 1024
FORMATS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif", "application/pdf": "pdf"}


class ImageError(ValueError):
    pass


def _matches(mime, raw):
    return ((mime == "image/png" and raw.startswith(b"\x89PNG\r\n\x1a\n")) or
            (mime == "image/jpeg" and raw.startswith(b"\xff\xd8\xff")) or
            (mime == "image/gif" and raw.startswith((b"GIF87a", b"GIF89a"))) or
            (mime == "image/webp" and raw.startswith(b"RIFF") and raw[8:12] == b"WEBP") or
            (mime == "application/pdf" and raw.startswith(b"%PDF-")))


def detect_mime(raw):
    return next((mime for mime in FORMATS if _matches(mime, raw)), "")


def read_attachments(values, *, output=False):
    if values is None:
        return []
    if not isinstance(values, list) or len(values) > (1 if output else MAX_INPUT_IMAGES):
        raise ImageError("一次最多发送两个附件。")
    limit = MAX_OUTPUT_BYTES if output else MAX_INPUT_BYTES
    result = []
    for value in values:
        if not isinstance(value, dict) or value.get("mime") not in FORMATS or not isinstance(value.get("data"), str):
            raise ImageError("附件格式无效，请选择 PNG、JPG、WebP、GIF 或 PDF。")
        encoded = value["data"]
        if not encoded or len(encoded) > ((limit + 2) // 3) * 4:
            raise ImageError("图片超过大小限制。")
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            raise ImageError("图片数据无效，请重新选择。") from None
        if not raw or len(raw) > limit or not _matches(value["mime"], raw) or (output and value["mime"] == "application/pdf"):
            raise ImageError("附件格式或大小无效，请重新选择。")
        name = value.get("name") if isinstance(value.get("name"), str) else ""
        name = re.sub(r"[\x00-\x1f\x7f]", "", name.replace("\\", "/").rsplit("/", 1)[-1]).strip()[:160]
        name = name or (("生成图片" if output else "附件") + "." + FORMATS[value["mime"]])
        result.append({"id": str(uuid.uuid4()), "mime": value["mime"], "name": name,
                       "bytes": raw, "sha256": hashlib.sha256(raw).hexdigest()})
    if not output and sum(len(value["bytes"]) for value in result) > MAX_INPUT_BYTES:
        raise ImageError("附件总大小不能超过 10 MB。")
    return result


def fingerprint(images, generation):
    if not images and generation is None:
        return ""
    digest = hashlib.sha256()
    for image in images:
        digest.update((image["mime"] + "\n" + image["name"] + "\n" + image["sha256"] + "\n").encode("utf-8"))
    digest.update((generation or "").encode("ascii"))
    return digest.hexdigest()


def encoded_image(row):
    return {"id": row["id"], "name": row["name"], "mime": row["mime"],
            "data": base64.b64encode(row["data"]).decode("ascii")}
