import json

import pytest
from fastmcp import Client

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.server import build_server


async def listing(client, **args):
    result = await client.call_tool("list_files", args, raise_on_error=False)
    return json.loads(result.content[0].text)


async def test_mixed_listing_pages_advance_past_oversized_metadata(tmp_path):
    (tmp_path / "a.md").write_text("---\ntitle: " + "large" * 1000 + "\n---\n", encoding="utf-8")
    (tmp_path / "b.JPG").touch()
    (tmp_path / "c.canvas").touch()
    (tmp_path / "d.txt").touch()
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    (hidden / "hidden.png").touch()
    config = VaultMcpConfig(vault_path=str(tmp_path), enable_images=True, max_read_response_bytes=512,
                            excluded_dirs=["hidden"])
    async with Client(build_server(config, None)) as client:
        first = await listing(client, limit=1)
        assert first["files"] == [{"path": "a.md", "type": "markdown", "metadata_omitted": True}]
        second = await listing(client, limit=1, cursor=first["next_cursor"])
        assert second["files"] == [{"path": "b.JPG", "type": "image"}]
        third = await listing(client, limit=1, cursor=second["next_cursor"])
        assert third == {"files": [{"path": "c.canvas", "type": "canvas"}], "next_cursor": None}
        assert (await listing(client, limit=1, kinds=["image"], cursor=first["next_cursor"]))[
            "code"] == "INVALID_CURSOR"


async def test_images_are_opt_in_and_filters_are_kind_specific(tmp_path):
    (tmp_path / "a.md").write_text("---\nstatus: done\n---\n", encoding="utf-8")
    (tmp_path / "b.png").touch()
    async with Client(build_server(VaultMcpConfig(vault_path=str(tmp_path)), None)) as client:
        tool_names = {tool.name for tool in await client.list_tools()}
        assert not tool_names.intersection({"list_notes", "list_canvases", "view_image", "create_image"})
        assert (await listing(client, kinds=["image"]))["files"] == []
        assert (await listing(client, kinds=["image"], frontmatter_property="status",
                              frontmatter_value="done"))["code"] == "INVALID_ARGUMENT"
        assert [row["path"] for row in (await listing(client, frontmatter_property="status",
                                                      frontmatter_value="done"))["files"]] == ["a.md"]


def test_retired_override_requires_explicit_migration():
    with pytest.raises(ValueError, match="Migrate retired"):
        VaultMcpConfig(disabled_tools={"list_canvases"})


async def test_shared_discover_only_kinds_reported_per_vault(tmp_path, monkeypatch):
    import yaml

    from some_vault_some_mcp.shared_policy import load_shared
    from some_vault_some_mcp.shared_runtime import Service
    from some_vault_some_mcp.shared_server import build_shared_server

    monkeypatch.setenv("VAULT_LOCK_DIR", str(tmp_path / "locks"))
    docs = tmp_path / "docs"
    media = tmp_path / "media"
    docs.mkdir()
    media.mkdir()
    (docs / "board.canvas").touch()
    (docs / "ignored.md").touch()
    for name in ("photo.JPEG", "hidden.png", "known.jpg", "ready.png"):
        (media / name).touch()
    policy_path = tmp_path / "policy.yml"
    policy_path.write_text(yaml.safe_dump({
        "index_root": str(tmp_path / "cache"),
        "features": {"semantic_search": False},
        "vaults": {"docs": {"path": str(docs)}, "media": {"path": str(media), "features": {"images": True}}},
        "identities": {"viewer": {"token_env": "TEST_TOKEN", "access": {
            "docs": [{"note": "board.canvas", "allow": ["discover"]}],
            "media": [{"note": "photo.JPEG", "allow": ["discover"]},
                      {"note": "hidden.png", "deny": ["*"]}],
        }}, "editor": {"token_env": "OTHER_TEST_TOKEN", "access": {
            "media": [{"note": "known.jpg", "allow": ["read"]},
                      {"note": "ready.png", "allow": ["create"]}],
        }}},
    }), encoding="utf-8")
    policy = load_shared(str(policy_path))
    assert policy.permits_tool("editor", "media", "view_image")
    assert policy.permits_tool("editor", "media", "create_image")
    assert not policy.permits_tool("viewer", "media", "view_image")
    assert not policy.permits_tool("viewer", "docs", "read_canvas")

    with Service(policy, VaultMcpConfig(), None) as service:
        async with Client(build_shared_server(service, "viewer")) as client:
            inventory = json.loads((await client.call_tool("list_vaults")).content[0].text)
            assert {entry["vault"]: entry["features"] for entry in inventory["vaults"]} == {
                "docs": ["canvas"], "media": ["images"],
            }
            assert (await listing(client, vault="docs"))["files"] == [{"path": "board.canvas", "type": "canvas"}]
            assert (await listing(client, vault="media"))["files"] == [{"path": "photo.JPEG", "type": "image"}]


def test_clean_final_listing_fits_minimum_wire_budget_exactly():
    from types import SimpleNamespace
    from some_vault_some_mcp.core.note_source import json_text, wire_size
    from some_vault_some_mcp.discovery.files import list_files

    path = "folder/image.png"
    expected = {"files": [{"path": path, "type": "image"}], "next_cursor": None}
    path = "a" * (512 - wire_size(json_text(expected))) + path
    expected["files"][0]["path"] = path
    assert wire_size(json_text(expected)) == 512
    ctx = SimpleNamespace(budget=512, unfiltered_local=False,
                          discovery_kinds=lambda: {"image": (".png",)}, paths=lambda *a, **kw: [path])
    assert list_files(ctx, {}) == expected
