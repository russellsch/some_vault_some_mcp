"""Read and publish ordinary image attachments through the vault view."""

import base64
import binascii
import io
import json
import os
from dataclasses import dataclass

from fastmcp.tools import ToolResult
from mcp.types import ImageContent, TextContent

from ..core.atomic_write import atomic_create_bytes, file_locks, write_guard, write_root
from ..core.note_source import EditError
from ..mcp.responses import json_text, rpc_request_id, wire_result
from ..core.paths import check_blocked_suffixes
from ..core.split_storage import Storage
from ..core.wikilinks import IMAGE_SUFFIXES
from ..permissions.policy import path_parts
from ..vault.runtime import logical_path

MAX_UPLOAD_BYTES = 2 * 1024**2
MAX_IMAGE_SOURCE_BYTES = 16 * 1024**2
MAX_IMAGE_PIXELS = 16_000_000
MAX_IMAGE_RESPONSE_BYTES = 1024**2
_MAX_SETTINGS_BYTES = 64 * 1024
_SETTINGS = ".obsidian/app.json"
_MIME_TYPES = {"PNG": "image/png", "JPEG": "image/jpeg"}


@dataclass(frozen=True)
class ImageResult:
    metadata: dict
    mime_type: str
    data: str

    def to_tool_result(self) -> ToolResult:
        text = json_text(self.metadata)
        image = ImageContent(type="image", mimeType=self.mime_type, data=self.data)
        result = wire_result(text)
        result["content"].append(image.model_dump(by_alias=True, exclude_none=True))
        envelope = {"jsonrpc": "2.0", "id": rpc_request_id.get(), "result": result}
        if len(json_text(envelope).encode()) > MAX_IMAGE_RESPONSE_BYTES:
            raise EditError("LIMIT_EXCEEDED", "The image result exceeds the response budget.")
        return ToolResult(content=[TextContent(type="text", text=text), image])


def _read_at(store, parent, leaf, limit):
    before = store.stat_at(parent, leaf)
    if before is None or before.st_nlink != 1:
        raise ValueError("NOT_FOUND")
    if before.st_size > limit:
        raise EditError("LIMIT_EXCEEDED", "The source file exceeds the byte limit.")
    info, raw = store.read_at(parent, leaf, limit)
    if not os.path.samestat(info, before) or info.st_nlink != 1:
        raise ValueError("NOT_FOUND")
    store.check_entry(parent, leaf, before)
    store.check_parent(parent)
    return raw


def _settings(ctx):
    with Storage(ctx.root, ctx.config.active.identity) as store:
        if store.stat(".obsidian") is None:
            return "/"
        with store.parent(_SETTINGS) as (parent, leaf):
            if store.stat_at(parent, leaf) is None:
                return "/"
            raw = _read_at(store, parent, leaf, _MAX_SETTINGS_BYTES)
    try:
        config = json.loads(raw)
        folder = config.get("attachmentFolderPath", "/") if isinstance(config, dict) else None
    except (ValueError, RecursionError):
        folder = None
    if not isinstance(folder, str) or not folder:
        raise EditError("INVALID_ARGUMENT", "Invalid Obsidian attachment location.")
    return folder


def _attachment_destination(ctx, filename, target_note):
    if len(path_parts(filename)) != 1:
        raise ValueError("INVALID_ARGUMENT")
    note = ctx.resolve(target_note, fallback=False)
    ctx.require(note, "read")
    parent = note.rpartition("/")[0]
    setting = _settings(ctx)
    if setting == "/":
        folder = ""
    elif setting == ".":
        folder = parent
    else:
        relative = setting.startswith("./")
        folder = setting[2:] if relative else setting
        folder = "/".join(path_parts(folder.removesuffix("/")))
        if relative and parent:
            folder = f"{parent}/{folder}"
    return f"{folder}/{filename}" if folder else filename


def _image_path(path):
    logical_path(path)
    if not path.lower().endswith(IMAGE_SUFFIXES):
        raise ValueError("INVALID_ARGUMENT")
    return path


def _decode(raw, path):
    from PIL import Image

    expected = "PNG" if path.lower().endswith(".png") else "JPEG"
    try:
        with Image.open(io.BytesIO(raw), formats=(expected,)) as image:
            if image.width * image.height > MAX_IMAGE_PIXELS:
                raise EditError("LIMIT_EXCEEDED", "The image exceeds the decoded pixel limit.")
            if getattr(image, "n_frames", 1) != 1:
                raise ValueError("Animated image")
            image.verify()
        with Image.open(io.BytesIO(raw), formats=(expected,)) as image:
            image.load()
            return expected, image.copy()
    except Image.DecompressionBombError:
        raise EditError("LIMIT_EXCEEDED", "The image exceeds the decoded pixel limit.") from None
    except (OSError, ValueError, SyntaxError, OverflowError, TypeError):
        raise EditError("INVALID_ARGUMENT", "Expected a valid static image matching its filename extension.") from None


def _preview(raw, path, vault):
    from PIL import Image, ImageOps

    source_format, source = _decode(raw, path)
    metadata = {"path": path, "original_dimensions": list(source.size)}
    if vault is not None:
        metadata["vault"] = vault

    def fit(data, size, resized):
        # Skip encoding candidates that cannot fit even before adding metadata.
        if 4 * ((len(data) + 2) // 3) > MAX_IMAGE_RESPONSE_BYTES:
            return None
        result = ImageResult(dict(metadata, dimensions=list(size), preview=resized),
                             _MIME_TYPES[source_format], base64.b64encode(data).decode("ascii"))
        try:
            result.to_tool_result()
        except EditError as exc:
            if exc.code != "LIMIT_EXCEEDED":
                raise
            return None
        return result

    if result := fit(raw, source.size, False):
        return result

    oriented = ImageOps.exif_transpose(source)
    mode = ("RGBA" if source_format == "PNG" and
            ("A" in oriented.getbands() or "transparency" in oriented.info) else "RGB")
    # Construct a fresh image to omit private or oversized ancillary metadata from previews.
    pixels = Image.new(mode, oriented.size)
    pixels.paste(oriented.convert(mode))
    dimension = min(2048, max(pixels.size))
    while dimension:
        pixels.thumbnail((dimension, dimension), Image.Resampling.LANCZOS)
        output = io.BytesIO()
        pixels.save(output, format=source_format)
        if result := fit(output.getvalue(), pixels.size, True):
            return result
        dimension //= 2
    raise EditError("LIMIT_EXCEEDED", "The image result exceeds the response budget.")


def view_image(ctx, path):
    rel = _image_path(path)
    ctx.require(rel, "read")
    try:
        target = ctx.path(rel)
        canonical = target.relative_to(ctx.root).as_posix()
        ctx.require(canonical, "read")
        with Storage(ctx.root, ctx.config.active.identity) as store:
            with store.parent(canonical) as (parent, leaf):
                raw = _read_at(store, parent, leaf, MAX_IMAGE_SOURCE_BYTES)
    except EditError as exc:
        if exc.code == "LIMIT_EXCEEDED":
            raise
        raise ValueError("NOT_FOUND") from None
    except (OSError, ValueError):
        raise ValueError("NOT_FOUND") from None
    return _preview(raw, canonical, None if ctx.single_vault else ctx.vault)


async def create_image(ctx, data, *, path=None, filename=None, target_note=None):
    from_note = path is None and filename is not None and target_note is not None
    direct = path is not None and filename is None and target_note is None
    if not (from_note or direct):
        raise ValueError("INVALID_ARGUMENT")

    def destination():
        rel = _image_path(_attachment_destination(ctx, filename, target_note) if from_note else path)
        ctx.require(rel, "create")
        check_blocked_suffixes(rel, ctx.config.blocked_path_suffixes, ctx.config.blocked_suffix_message)
        target = ctx.path(rel, prospective=True)
        canonical = target.relative_to(ctx.root).as_posix()
        ctx.require(canonical, "create")
        return target, canonical

    target, canonical = destination()
    if (any(char in canonical for char in "#|^[]:") or "%%" in canonical
            or any(part != part.strip() for part in canonical.split("/"))):
        raise EditError("INVALID_ARGUMENT", "The destination cannot be represented safely in an Obsidian embed.")
    embed = f"![[/{canonical}]]"
    receipt = {"kind": "created", "path": canonical, "embed": embed}
    wire_receipt = receipt if ctx.single_vault else dict(receipt, vault=ctx.vault)
    if len(json_text(wire_result(json_text(wire_receipt))).encode()) > ctx.budget:
        raise ValueError("LIMIT_EXCEEDED")
    if len(data) > 4 * ((MAX_UPLOAD_BYTES + 2) // 3):
        raise EditError("LIMIT_EXCEEDED", "The image exceeds the upload byte limit.")
    try:
        raw = base64.b64decode(data, validate=True)
    except (ValueError, binascii.Error):
        raise EditError("INVALID_ARGUMENT", "Expected base64 image bytes.") from None
    if len(raw) > MAX_UPLOAD_BYTES:
        raise EditError("LIMIT_EXCEEDED", "The image exceeds the upload byte limit.")
    _decode(raw, canonical)

    def check(_path, _raw):
        ctx.ensure_available()
        if destination() != (target, canonical):
            raise EditError("STALE_REVISION", "The attachment destination changed.")

    root_token = write_root.set(ctx.config)
    guard_token = write_guard.set(check)
    try:
        async with file_locks(str(target)):
            await atomic_create_bytes(str(target), raw)
    except FileExistsError:
        if ctx.listed(canonical) and "discover" in ctx.actions(canonical):
            raise EditError("ALREADY_EXISTS", "The image destination already exists.") from None
        raise ValueError("NOT_FOUND") from None
    finally:
        write_guard.reset(guard_token)
        write_root.reset(root_token)
    return receipt
