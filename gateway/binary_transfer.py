"""Bounded, integrity-checked assembly of authorized Agent binary chunks."""
from __future__ import annotations

import base64
import binascii
import hashlib
import re
from typing import BinaryIO, Any

CHUNK_BYTES = 524288
NATIVE_BYTES = 4 * 1024 * 1024
DOWNLOAD_BYTES = 64 * 1024 * 1024
MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/webp", "application/zip"})
HEX = re.compile(r"[0-9a-f]{64}\Z")


class TransferError(ValueError):
    """Safe failure: no remote contents, paths, or credentials in messages."""


def is_hash(value: Any) -> bool:
    return isinstance(value, str) and HEX.fullmatch(value) is not None


class BinaryTransfer:
    def __init__(self, path: str, sink: BinaryIO, max_size: int,
                 *, image_only: bool = False):
        self.path = path
        self.sink = sink
        self.max_size = max_size
        self.image_only = image_only
        self.offset = 0
        self.size = 0
        self.version = None
        self.sha256 = None
        self.mime_type = None
        self.digest = hashlib.sha256()
        self.done = False

    def arguments(self, workspace_id: str) -> dict:
        return {"workspace_id": workspace_id, "path": self.path,
                "offset": self.offset, "max_bytes": CHUNK_BYTES,
                "expected_version": self.version}

    def accept(self, result: dict) -> None:
        if self.done or not isinstance(result, dict) or result.get("ok") is not True:
            raise TransferError("Binary read failed; check Agent version, path and permissions")
        item = result.get("data")
        if not isinstance(item, dict) or item.get("path") != self.path:
            raise TransferError("Invalid binary response")
        size = item.get("size_bytes")
        mime = item.get("mime_type")
        version = item.get("version")
        if (type(size) is not int or not 1 <= size <= DOWNLOAD_BYTES or
                not isinstance(mime, str) or mime not in MIME_TYPES or not is_hash(version)):
            raise TransferError("Invalid binary metadata")
        if size > self.max_size:
            raise TransferError("File exceeds this transfer limit; use chunk reads or owner browser download")
        if self.image_only and not mime.startswith("image/"):
            raise TransferError("File is not a supported image")
        if self.offset == 0:
            self.size, self.mime_type, self.version = size, mime, version
            self.sha256 = item.get("sha256")
            if not is_hash(self.sha256):
                raise TransferError("Missing file checksum")
        elif (size, mime, version) != (self.size, self.mime_type, self.version):
            raise TransferError("File changed during transfer")
        encoded = item.get("data_base64")
        if not isinstance(encoded, str) or len(encoded) > 4 * ((CHUNK_BYTES + 2) // 3):
            raise TransferError("Invalid binary chunk")
        try:
            data = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            raise TransferError("Invalid base64 chunk") from None
        next_offset = self.offset + len(data)
        if (len(data) != min(CHUNK_BYTES, self.size - self.offset) or next_offset > self.size or
                type(item.get("offset")) is not int or item["offset"] != self.offset or
                type(item.get("next_offset")) is not int or item["next_offset"] != next_offset or
                type(item.get("bytes_read")) is not int or item["bytes_read"] != len(data) or
                item.get("eof") is not (next_offset == self.size) or
                item.get("chunk_sha256") != hashlib.sha256(data).hexdigest()):
            raise TransferError("Binary chunk integrity check failed")
        if self.offset == 0:
            signature = (
                "image/png" if data.startswith(b"\x89PNG\r\n\x1a\n") else
                "image/jpeg" if data.startswith(b"\xff\xd8\xff") else
                "image/webp" if data[:4] == b"RIFF" and data[8:12] == b"WEBP" else
                "application/zip" if data[:4] in (b"PK\x03\x04", b"PK\x05\x06") else None
            )
            if signature != self.mime_type:
                raise TransferError("Binary signature does not match MIME type")
        self.sink.write(data)
        self.digest.update(data)
        self.offset = next_offset
        if next_offset == self.size:
            if self.digest.hexdigest() != self.sha256:
                raise TransferError("File checksum mismatch")
            self.done = True

    def metadata(self) -> dict:
        if not self.done:
            raise TransferError("Transfer incomplete")
        return {"path": self.path, "mime_type": self.mime_type,
                "size_bytes": self.size, "sha256": self.sha256}
