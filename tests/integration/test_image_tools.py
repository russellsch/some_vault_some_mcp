"""Exercise native image results and exclusive upload through tools/call."""

import asyncio
import base64
import io
import json
import random

import pytest
from fastmcp import Client
from PIL import Image, PngImagePlugin

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.server import build_server
from some_vault_some_mcp.images import handlers as shared_images


def fixture_image(color="red", fmt="PNG"):
    stream = io.BytesIO()
    Image.new("RGB", (8, 6), color).save(stream, fmt)
    return stream.getvalue()


def encoded(raw):
    return base64.b64encode(raw).decode("ascii")


def payload(result):
    return json.loads(result.content[0].text)


def client(root, **options):
    return Client(build_server(VaultMcpConfig(vault_path=str(root), enable_images=True, **options), None))


async def test_round_trip_native_pixels_and_exclusive_concurrent_create(tmp_path):
    red, blue = fixture_image("red"), fixture_image("blue")
    destination = "assets/sample one.png"
    async with client(tmp_path) as mcp:
        results = await asyncio.gather(*(mcp.call_tool_mcp("create_image", {
            "path": destination, "data": encoded(raw),
        }) for raw in (red, blue)))
        assert sum(not result.is_error for result in results) == 1
        winner = next((raw, payload(result)) for raw, result in zip((red, blue), results) if not result.is_error)
        assert winner[1] == {"kind": "created", "path": destination,
                             "embed": "![[/assets/sample one.png]]"}
        assert (tmp_path / destination).read_bytes() == winner[0]
        result = await mcp.call_tool_mcp("view_image", {"path": destination})
        assert not result.is_error
        assert payload(result) == {"path": destination, "original_dimensions": [8, 6],
                                   "dimensions": [8, 6], "preview": False}
        image = result.content[1]
        assert image.type == "image" and image.mime_type == "image/png"
        assert base64.b64decode(image.data) == winner[0]


@pytest.mark.parametrize(("folder", "expected"), [
    (None, "capture.jpg"), ("/", "capture.jpg"), ("Assets", "Assets/capture.jpg"),
    (".", "topic/capture.jpg"), ("./Figures", "topic/Figures/capture.jpg"),
])
async def test_obsidian_attachment_locations(tmp_path, folder, expected):
    (tmp_path / "topic").mkdir()
    note = tmp_path / "topic" / "Source.md"
    note.write_text("preserved", encoding="utf-8")
    if folder is not None:
        (tmp_path / ".obsidian").mkdir()
        (tmp_path / ".obsidian/app.json").write_text(json.dumps({"attachmentFolderPath": folder}), encoding="utf-8")
    async with client(tmp_path) as mcp:
        result = await mcp.call_tool_mcp("create_image", {
            "target_note": "topic/Source.md", "filename": "capture.jpg", "data": encoded(fixture_image(fmt="JPEG")),
        })
        assert not result.is_error, result
        assert payload(result)["path"] == expected
    assert (tmp_path / expected).is_file()
    assert note.read_text(encoding="utf-8") == "preserved"


async def test_invalid_settings_and_too_large_receipt_leave_no_image(tmp_path):
    (tmp_path / "Source.md").write_text("note", encoding="utf-8")
    (tmp_path / ".obsidian").mkdir()
    settings = tmp_path / ".obsidian/app.json"
    settings.write_text('{"attachmentFolderPath":"../escape"}', encoding="utf-8")
    async with client(tmp_path, max_read_response_bytes=512) as mcp:
        note_relative = {"target_note": "Source.md", "filename": "bad.png", "data": encoded(fixture_image())}
        result = await mcp.call_tool_mcp("create_image", note_relative)
        assert result.is_error
        folder = "/".join(["d" * 130, "d" * 130])
        settings.write_text(json.dumps({"attachmentFolderPath": folder}), encoding="utf-8")
        for destination in ({"path": f"{folder}/image.png"},
                            {"target_note": "Source.md", "filename": "image.png"}):
            result = await mcp.call_tool_mcp("create_image", dict(destination, data=note_relative["data"]))
            assert result.is_error and payload(result)["code"] == "LIMIT_EXCEEDED"
    assert not list(tmp_path.rglob("*.png"))
    assert (tmp_path / "Source.md").read_text(encoding="utf-8") == "note"
    assert sorted(p.name for p in tmp_path.iterdir()) == [".obsidian", "Source.md"]


async def test_image_limits_and_preview(tmp_path, monkeypatch):
    stream = io.BytesIO()
    Image.frombytes("RGB", (400, 300), random.Random(42).randbytes(400 * 300 * 3)).save(stream, "PNG")
    original = stream.getvalue()
    (tmp_path / "complex.png").write_bytes(original)
    monkeypatch.setattr(shared_images, "MAX_IMAGE_RESPONSE_BYTES", 16 * 1024)
    async with client(tmp_path) as mcp:
        result = await mcp.call_tool_mcp("view_image", {"path": "complex.png"})
        assert not result.is_error
        assert len(result.model_dump_json(by_alias=True, exclude_none=True).encode()) <= 16 * 1024
        meta = payload(result)
        assert meta["preview"] and meta["original_dimensions"] == [400, 300]
        with Image.open(io.BytesIO(base64.b64decode(result.content[1].data))) as preview:
            assert list(preview.size) == meta["dimensions"]
            assert preview.width < 400 and preview.height < 300
        assert (tmp_path / "complex.png").read_bytes() == original
        for data in (encoded(b"not an image"), encoded(fixture_image(fmt="JPEG")), "%%%%"):
            result = await mcp.call_tool_mcp("create_image", {"path": "invalid.png", "data": data})
            assert result.is_error
        monkeypatch.setattr(shared_images, "MAX_IMAGE_PIXELS", 47)
        result = await mcp.call_tool_mcp("create_image", {
            "path": "invalid.png", "data": encoded(fixture_image()),
        })
        assert result.is_error and payload(result)["code"] == "LIMIT_EXCEEDED"
    assert not (tmp_path / "invalid.png").exists()


async def test_shared_exact_image_grants_and_private_destinations(tmp_path, monkeypatch):
    import yaml

    from some_vault_some_mcp.permissions.config import load_shared
    from some_vault_some_mcp.vault.runtime import Service
    from some_vault_some_mcp.mcp.server import build_shared_server

    monkeypatch.setenv("VAULT_LOCK_DIR", str(tmp_path / "locks"))
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "Source.md").write_text("note", encoding="utf-8")
    (vault / "secret.png").write_bytes(fixture_image("green"))
    (vault / ".obsidian").mkdir()
    (vault / ".obsidian/app.json").write_text('{"attachmentFolderPath":"Private"}', encoding="utf-8")
    config = tmp_path / "policy.yaml"
    config.write_text(yaml.safe_dump({
        "index_root": str(tmp_path / "index"),
        "features": {"images": True, "semantic_search": False},
        "vaults": {"work": {"path": str(vault)}},
        "identities": {
            "deposit": {"token_env": "DEPOSIT_TOKEN", "access": {"work": [
                {"note": "upload.png", "allow": ["create"]},
                {"note": "Source.md", "allow": ["read"]},
            ]}},
            "read_image": {"token_env": "READ_TOKEN", "access": {"work": [
                {"note": "upload.png", "allow": ["read"]},
                {"note": "absent.png", "allow": ["read"]},
            ]}},
        },
    }), encoding="utf-8")
    with Service(load_shared(str(config)), VaultMcpConfig(), None) as service:
        async with (Client(build_shared_server(service, "deposit")) as deposit,
                    Client(build_shared_server(service, "read_image")) as viewer):
            assert {"create_image", "view_image"} & {t.name for t in await deposit.list_tools()} == {"create_image"}
            assert {"create_image", "view_image"} & {t.name for t in await viewer.list_tools()} == {"view_image"}
            data = encoded(fixture_image())
            denied = await deposit.call_tool_mcp("create_image", {
                "target_note": "Source.md", "filename": "upload.png", "data": data,
            })
            assert denied.is_error and payload(denied)["code"] == "NOT_FOUND"
            assert not (vault / "upload.png").exists() and not (vault / "Private").exists()
            saved = await deposit.call_tool_mcp("create_image", {"path": "upload.png", "data": data})
            assert not saved.is_error and payload(saved)["vault"] == "work"
            denied = await viewer.call_tool_mcp("view_image", {"path": "secret.png"})
            absent = await viewer.call_tool_mcp("view_image", {"path": "absent.png"})
            assert denied.is_error and absent.is_error and payload(denied) == payload(absent)
            read = await viewer.call_tool_mcp("view_image", {"path": "upload.png"})
            assert not read.is_error and payload(read)["vault"] == "work"
            assert read.content[1].data == data


async def test_root_embed_resolves_with_nested_duplicate(tmp_path):
    (tmp_path / "Nested").mkdir()
    (tmp_path / "Nested/figure.png").write_bytes(fixture_image("blue"))
    async with client(tmp_path) as mcp:
        saved = await mcp.call_tool_mcp("create_image", {
            "path": "figure.png", "data": encoded(fixture_image()),
        })
        assert not saved.is_error
        (tmp_path / "Nested/Source.md").write_text(payload(saved)["embed"], encoding="utf-8")
        links = await mcp.call_tool_mcp("get_outlinks", {"path": "Nested/Source.md"})
        assert not links.is_error
        entry, = payload(links)["embeds"]
        assert entry["resolved_path"] == "figure.png"


async def test_view_source_byte_limit_before_decode(tmp_path, monkeypatch):
    original = fixture_image()
    (tmp_path / "image.png").write_bytes(original)
    monkeypatch.setattr(shared_images, "MAX_IMAGE_SOURCE_BYTES", len(original) - 1)

    def fail(*args):
        pytest.fail("Oversized source reached decoder")

    monkeypatch.setattr(shared_images, "_decode", fail)
    async with client(tmp_path) as mcp:
        result = await mcp.call_tool_mcp("view_image", {"path": "image.png"})
    assert result.is_error and payload(result)["code"] == "LIMIT_EXCEEDED"


def png_with_size(size):
    def render(text):
        stream = io.BytesIO()
        metadata = PngImagePlugin.PngInfo()
        metadata.add_text("fixture", text)
        Image.new("RGB", (8, 6)).save(stream, "PNG", pnginfo=metadata)
        return stream.getvalue()

    return render("x" * (size - len(render(""))))


async def test_image_wire_budgets(tmp_path):
    from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE

    upload = png_with_size(shared_images.MAX_UPLOAD_BYTES)
    assert len(upload) == shared_images.MAX_UPLOAD_BYTES
    response_limit = shared_images.MAX_IMAGE_RESPONSE_BYTES
    native = png_with_size((response_limit - 512) // 4 * 3)
    async with client(tmp_path) as mcp:
        args = {"path": "max.png", "data": encoded(upload)}
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "create_image", "arguments": args}}
        serialized_request = json.dumps(request, separators=(",", ":")).encode()
        assert len(serialized_request) < DEFAULT_MAX_REQUEST_BODY_SIZE
        saved = await mcp.call_tool_mcp("create_image", args)
        assert not saved.is_error
        rejected = await mcp.call_tool_mcp("create_image", {"path": "over.png", "data": encoded(upload + b"x")})
        assert rejected.is_error and payload(rejected)["code"] == "LIMIT_EXCEEDED"

        (tmp_path / "native.png").write_bytes(native)
        result = await mcp.call_tool_mcp("view_image", {"path": "native.png"})
        assert not result.is_error and payload(result)["preview"] is False
        envelope = {"jsonrpc": "2.0", "id": 2, "result": result.model_dump(by_alias=True, exclude_none=True)}
        wire_size = len(json.dumps(envelope, separators=(",", ":")).encode())
        assert response_limit - 512 < wire_size <= response_limit
        assert base64.b64decode(result.content[1].data) == native
    assert not (tmp_path / "over.png").exists()


def test_native_image_budget_counts_json_rpc_request_id(monkeypatch):
    from some_vault_some_mcp.core.note_source import EditError
    from some_vault_some_mcp.mcp.responses import rpc_request_id

    result = shared_images.ImageResult({}, "image/png", encoded(fixture_image()))
    monkeypatch.setattr(shared_images, "MAX_IMAGE_RESPONSE_BYTES", 512)
    assert result.to_tool_result().content[1].type == "image"
    token = rpc_request_id.set("x" * 400)
    try:
        with pytest.raises(EditError, match="response budget"):
            result.to_tool_result()
    finally:
        rpc_request_id.reset(token)
