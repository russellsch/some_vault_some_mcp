"""Shared MCP image discovery checks the visibility of each resolved target."""

import json

import pytest
import yaml
from fastmcp import Client

from some_vault_some_mcp.config import VaultMcpConfig
from some_vault_some_mcp.permissions.config import load_shared
from some_vault_some_mcp.shared_runtime import Service
from some_vault_some_mcp.mcp.server import build_shared_server


@pytest.mark.asyncio
@pytest.mark.parametrize("images_enabled", [False, True])
async def test_image_references_resolve_visible_files_only(tmp_path, monkeypatch, images_enabled):
    work = tmp_path / "work"
    for directory in ("assets", "private"):
        (work / directory).mkdir(parents=True)
        (work / directory / "photo.png").touch()
    (work / "Index.md").write_text(
        "![[photo.png|200]]\n[Shown](assets/photo.png)\n[Restricted](private/photo.png)\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("VAULT_LOCK_DIR", str(tmp_path / "locks"))
    config = tmp_path / "shared.yml"
    config.write_text(yaml.safe_dump({
        "default_vault": "work",
        "index_root": str(tmp_path / "index"),
        "features": {"semantic_search": False, "images": images_enabled},
        "vaults": {"work": {"path": str(work)}},
        "identities": {"viewer": {"token_env": "VIEWER_TOKEN", "access": {"work": [
            {"note": "Index.md", "allow": ["read"]},
            {"folder": "assets/", "allow": ["discover"]},
            {"folder": "private/", "deny": ["*"]},
        ]}}},
    }), encoding="utf-8")
    policy = load_shared(str(config))
    with Service(policy, VaultMcpConfig(), None) as service:
        async with Client(build_shared_server(service, "viewer")) as client:
            outgoing = await client.call_tool_mcp("get_outlinks", {"path": "Index"})
            broken = await client.call_tool_mcp("find_broken_links", {})
    assert not outgoing.is_error and not broken.is_error
    out = json.loads(outgoing.content[0].text)
    broken_links = json.loads(broken.content[0].text)["results"]
    if images_enabled:
        assert [e["resolved_path"] for e in out["embeds"]] == ["assets/photo.png"]
        assert [e["resolved_path"] for e in out["valid"]] == ["assets/photo.png"]
        assert out["broken"] == [{
            "target": "private/photo.png", "resolved_path": None, "is_valid": False, "is_embed": False,
        }]
        assert broken_links == [{"source_path": "Index.md", "target_link": "private/photo.png", "line": 3}]
    else:
        assert [e["resolved_path"] for e in out["embeds"]] == [None]
        assert not out["valid"]
        assert broken_links == [{"source_path": "Index.md", "target_link": "photo.png", "line": 1}]


@pytest.mark.asyncio
async def test_repeated_ambiguous_results_stop_at_budget(tmp_path):
    from some_vault_some_mcp.server import build_server

    for index in range(50):
        folder = tmp_path / f"{index:02}"
        folder.mkdir()
        (folder / "photo.png").touch()
    (tmp_path / "Index.md").write_text("[[photo.png]]\n" * 1000, encoding="utf-8")
    config = VaultMcpConfig(vault_path=str(tmp_path), enable_images=True, max_read_response_bytes=900)
    async with Client(build_server(config, None)) as client:
        outgoing = await client.call_tool_mcp("get_outlinks", {"path": "Index"})
        broken = await client.call_tool_mcp("find_broken_links", {"max_results": 1000})
    assert outgoing.is_error
    assert json.loads(outgoing.content[0].text)["code"] == "LIMIT_EXCEEDED"
    assert not broken.is_error
    report = json.loads(broken.content[0].text)
    assert report["truncated"] and "total" not in report
    assert 0 < len(report["results"]) < 4
    assert report["results"][0]["candidates_truncated"]
    assert report["results"][0]["candidates"] == [f"{index:02}/photo.png" for index in range(16)]
