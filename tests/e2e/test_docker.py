"""E2E: build Docker image, start container, connect via MCP SSE, call tools.

Uses the existing test vault at tests/fixtures/vault.
Read-only tests mount the vault as "ro"; write tests copy it to a tmpdir
and mount "rw".  EMBEDDING_PROVIDER=mock so no Ollama needed.
"""

import json
import os
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path

import pytest

pytestmark = pytest.mark.e2e

PROJECT_ROOT = Path(__file__).parent.parent.parent
TEST_VAULT = Path(__file__).parent.parent / "fixtures" / "vault"


def _poll_health(url: str, timeout: int = 60) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{url}/", timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(1)
    return False


def _start_container(image, vault_host_path: str, mode: str = "ro"):
    from testcontainers.core.container import DockerContainer

    container = (
        DockerContainer(str(image))
        .with_env("EMBEDDING_PROVIDER", "mock")
        .with_env("VAULT_ENABLE_NOTE_EDITING", "true")
        .with_env("VAULT_PATH", "/opt/vault")
        .with_env("LANCE_DB_PATH", "/opt/data/vault.lance")
        .with_env("MCP_TRANSPORT", "sse")
        .with_env("MCP_HOST", "0.0.0.0")
        .with_env("MCP_PORT", "3789")
        .with_volume_mapping(vault_host_path, "/opt/vault", mode)
        .with_exposed_ports(3789)
    )
    return container


@pytest.fixture(scope="module")
def docker_image():
    from testcontainers.core.image import DockerImage

    with DockerImage(path=str(PROJECT_ROOT), tag="vault-mcp-e2e:latest") as image:
        yield image


@pytest.fixture(scope="module")
def mcp_url(docker_image):
    """Container with test vault mounted read-only."""
    container = _start_container(docker_image, str(TEST_VAULT.resolve()), "ro")
    with container:
        host = container.get_container_host_ip()
        port = container.get_exposed_port(3789)
        url = f"http://{host}:{port}"
        assert _poll_health(url), "Container did not become healthy within 60s"
        yield url


@pytest.fixture(scope="module")
def writable_vault(tmp_path_factory):
    vault_copy = tmp_path_factory.mktemp("vault_rw")
    shutil.copytree(TEST_VAULT, vault_copy, dirs_exist_ok=True)
    return vault_copy


@pytest.fixture(scope="module")
def mcp_rw_url(docker_image, writable_vault):
    """Container with a writable copy of the test vault."""
    container = _start_container(docker_image, str(writable_vault.resolve()), "rw")
    # Atomic replacements must retain the bind-mounted file owner and group.
    if hasattr(os, "getuid"):
        container.with_kwargs(user=f"{os.getuid()}:{os.getgid()}")
        container.with_env("HOME", "/tmp").with_env("LANCE_DB_PATH", "/tmp/vault.lance")
    with container:
        host = container.get_container_host_ip()
        port = container.get_exposed_port(3789)
        url = f"http://{host}:{port}"
        assert _poll_health(url), "Container did not become healthy within 60s"
        yield url


async def _mcp_result(url: str, tool: str, args: dict | None = None):
    from mcp.client.session import ClientSession
    from mcp.client.sse import sse_client

    async with sse_client(url=f"{url}/sse") as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            return await session.call_tool(tool, arguments=args or {})


async def _mcp_call(url: str, tool: str, args: dict | None = None) -> dict:
    result = await _mcp_result(url, tool, args)
    assert result.structured_content is None and len(result.content) == 1
    data = json.loads(result.content[0].text)
    assert bool(result.is_error) == (data.get("kind") == "error")
    return data


# ── container build + health ─────────────────────────────────────────────


class TestContainerHealth:
    def test_health_returns_ok(self, mcp_url):
        with urllib.request.urlopen(f"{mcp_url}/") as resp:
            assert resp.status == 200
            body = json.loads(resp.read())
            assert body["status"] == "ok"
            assert body["service"] == "some-vault-some-mcp"


# ── MCP protocol ─────────────────────────────────────────────────────────


class TestMCPProtocol:
    async def test_lists_expected_tools(self, mcp_url):
        from mcp.client.session import ClientSession
        from mcp.client.sse import sse_client

        async with sse_client(url=f"{mcp_url}/sse") as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.list_tools()
                names = {t.name for t in result.tools}

        expected = {
            "search", "get_note", "list_files", "create_note",
            "append_to_note", "prepend_to_note", "update_frontmatter",
            "move_note", "delete_note",
            "get_daily_note", "create_daily_note",
            "get_tags", "get_backlinks", "get_outlinks",
            "find_orphans", "find_broken_links", "get_graph_neighbors",
            "vault_index_status", "vault_reindex",
            "edit_note", "find_in_note", "patch_note",
        }
        assert expected <= names, f"Missing tools: {expected - names}"


# ── read-only vault tool operations ─────────────────────────────────────


class TestVaultTools:
    async def test_list_notes_finds_fixtures(self, mcp_url):
        data = await _mcp_call(mcp_url, "list_files")
        assert {"simple.md", "linked-note.md", "large-note.md"} <= {note["path"] for note in data["files"]}

    async def test_read_note_content(self, mcp_url):
        data = await _mcp_call(mcp_url, "get_note", {"path": "simple.md"})
        assert data["resolved_path"] == "simple.md"
        assert "kind" not in data
        assert "Simple Note" in data["content"]
        assert "[[linked-note]]" in data["content"]

    async def test_read_note_not_found(self, mcp_url):
        data = await _mcp_call(mcp_url, "get_note", {"path": "nonexistent.md"})
        assert data["code"] == "NOT_FOUND"

    async def test_tags_from_vault(self, mcp_url):
        data = await _mcp_call(mcp_url, "get_tags")
        assert {"reference", "test", "project"} <= {item["tag"] for item in data["tags"]}

    async def test_backlinks(self, mcp_url):
        data = await _mcp_call(mcp_url, "get_backlinks", {"path": "linked-note.md"})
        assert "simple.md" in {link["source"] for link in data["results"]}

    async def test_outlinks(self, mcp_url):
        data = await _mcp_call(mcp_url, "get_outlinks", {"path": "simple.md"})
        assert {"linked-note.md", "projects/alpha/deep-note.md"} <= {
            link["resolved_path"] for link in data["valid"]
        }

    async def test_broken_links(self, mcp_url):
        data = await _mcp_call(mcp_url, "find_broken_links")
        assert "does-not-exist" in {link["target_link"] for link in data["results"]}

    async def test_find_orphans(self, mcp_url):
        data = await _mcp_call(mcp_url, "find_orphans")
        assert "no-frontmatter.md" in data["fully_isolated"]

    async def test_graph_neighbors(self, mcp_url):
        data = await _mcp_call(mcp_url, "get_graph_neighbors", {
            "path": "simple.md",
            "depth": 2,
        })
        assert "linked-note.md" in {neighbor["path"] for neighbor in data["results"]}

    async def test_exact_search(self, mcp_url):
        data = await _mcp_call(mcp_url, "search", {
            "query": "simple note with frontmatter",
            "mode": "exact",
        })
        assert "simple.md" in {hit["path"] for hit in data["hits"]}

    async def test_semantic_search(self, mcp_url):
        data = await _mcp_call(mcp_url, "search", {
            "query": "deeply nested architecture",
            "mode": "semantic",
        })
        assert data["hits"]

    async def test_index_status(self, mcp_url):
        data = await _mcp_call(mcp_url, "vault_index_status")
        assert data["search"] == "ready"
        assert data["files"] > 0
        assert data["chunks"] > 0

    async def test_vault_reindex(self, mcp_url):
        data = await _mcp_call(mcp_url, "vault_reindex")
        assert data["accepted"] is True


# ── read-only canvas operations ─────────────────────────────────────────


class TestCanvasReadOnly:
    async def test_list_canvases(self, mcp_url):
        data = await _mcp_call(mcp_url, "list_files", {"kinds": ["canvas"]})
        assert "test-canvas.canvas" in {entry["path"] for entry in data["files"]}

    async def test_read_canvas(self, mcp_url):
        data = await _mcp_call(mcp_url, "read_canvas", {"path": "test-canvas.canvas"})
        assert any(node["id"] == "node1aaa00000000" and node["text"] == "Hello world"
                   for node in data["canvas"]["nodes"])
        assert "edge1aaa00000000" in {edge["id"] for edge in data["canvas"]["edges"]}

    async def test_read_canvas_not_found(self, mcp_url):
        data = await _mcp_call(mcp_url, "read_canvas", {"path": "nope.canvas"})
        assert data["code"] == "NOT_FOUND"


# ── daily notes (read-only) ─────────────────────────────────────────────


class TestDailyReadOnly:
    async def test_get_daily_note_by_date(self, mcp_url):
        data = await _mcp_call(mcp_url, "get_daily_note", {"date": "2026-05-08"})
        assert data["date"] == "2026-05-08"
        assert "Today's daily note" in data["content"]

    async def test_get_daily_note_not_found(self, mcp_url):
        data = await _mcp_call(mcp_url, "get_daily_note", {"date": "1999-01-01"})
        assert data["code"] == "NOT_FOUND"


# ── write operations (writable vault) ───────────────────────────────────


class TestWriteTools:
    async def test_create_note(self, mcp_rw_url):
        data = await _mcp_call(mcp_rw_url, "create_note", {
            "path": "new-note.md",
            "content": "Hello from E2E test.",
        })
        assert data["kind"] == "created"

        data = await _mcp_call(mcp_rw_url, "get_note", {"path": "new-note.md"})
        assert "Hello from E2E test" in data["content"]

    async def test_create_note_with_frontmatter(self, mcp_rw_url):
        data = await _mcp_call(mcp_rw_url, "create_note", {
            "path": "fm-note.md",
            "content": "Body text.",
            "frontmatter": '{"title": "FM Note", "tags": ["e2e"]}',
        })
        assert data["kind"] == "created"

        data = await _mcp_call(mcp_rw_url, "get_note", {"path": "fm-note.md"})
        assert "FM Note" in data["content"]
        assert "e2e" in data["content"]

    async def test_create_note_duplicate_fails(self, mcp_rw_url):
        await _mcp_call(mcp_rw_url, "create_note", {
            "path": "dup-note.md",
            "content": "first",
        })
        data = await _mcp_call(mcp_rw_url, "create_note", {
            "path": "dup-note.md",
            "content": "second",
        })
        assert data["kind"] == "error"

    async def test_append_to_note(self, mcp_rw_url):
        await _mcp_call(mcp_rw_url, "create_note", {
            "path": "append-target.md",
            "content": "Original.",
        })
        data = await _mcp_call(mcp_rw_url, "append_to_note", {
            "path": "append-target.md",
            "content": "\nAppended line.",
        })
        assert data["appended"] is True

        data = await _mcp_call(mcp_rw_url, "get_note", {"path": "append-target.md"})
        assert "Original" in data["content"]
        assert "Appended line" in data["content"]

    async def test_prepend_to_note(self, mcp_rw_url):
        await _mcp_call(mcp_rw_url, "create_note", {
            "path": "prepend-target.md",
            "content": "Body text.",
            "frontmatter": '{"title": "Prepend Test"}',
        })
        data = await _mcp_call(mcp_rw_url, "prepend_to_note", {
            "path": "prepend-target.md",
            "content": "Prepended line.\n",
        })
        assert data["kind"] == "updated"

        data = await _mcp_call(mcp_rw_url, "get_note", {"path": "prepend-target.md"})
        assert "Prepend Test" in data["content"]
        assert "Prepended line" in data["content"]
        assert data["content"].index("Prepended line") < data["content"].index("Body text")

    async def test_update_frontmatter(self, mcp_rw_url):
        await _mcp_call(mcp_rw_url, "create_note", {
            "path": "fm-update.md",
            "content": "Content.",
            "frontmatter": '{"status": "draft"}',
        })
        data = await _mcp_call(mcp_rw_url, "update_frontmatter", {
            "path": "fm-update.md",
            "properties": '{"status": "done", "priority": "high"}',
        })
        assert data["kind"] == "updated"

        data = await _mcp_call(mcp_rw_url, "get_note", {"path": "fm-update.md"})
        assert "done" in data["content"]
        assert "high" in data["content"]

    async def test_delete_note_soft(self, mcp_rw_url, writable_vault):
        await _mcp_call(mcp_rw_url, "create_note", {
            "path": "to-delete.md",
            "content": "Goodbye.",
        })
        data = await _mcp_call(mcp_rw_url, "delete_note", {"path": "to-delete.md"})
        assert data["kind"] == "deleted"
        assert (writable_vault / ".trash" / "to-delete.md").read_text() == "Goodbye."

        data = await _mcp_call(mcp_rw_url, "get_note", {"path": "to-delete.md"})
        assert data["code"] == "NOT_FOUND"

    async def test_delete_note_permanent(self, mcp_rw_url, writable_vault):
        await _mcp_call(mcp_rw_url, "create_note", {
            "path": "to-perm-delete.md",
            "content": "Gone forever.",
        })
        data = await _mcp_call(mcp_rw_url, "delete_note", {
            "path": "to-perm-delete.md",
            "permanent": True,
        })
        assert data["kind"] == "deleted"
        assert not (writable_vault / "to-perm-delete.md").exists()
        assert not (writable_vault / ".trash" / "to-perm-delete.md").exists()

    async def test_move_note(self, mcp_rw_url):
        await _mcp_call(mcp_rw_url, "create_note", {
            "path": "move-source.md",
            "content": "Moving this.",
        })
        data = await _mcp_call(mcp_rw_url, "move_note", {
            "old_path": "move-source.md",
            "new_path": "moved/move-dest.md",
        })
        assert data["moved"] is True

        data = await _mcp_call(mcp_rw_url, "get_note", {"path": "move-source.md"})
        assert data["code"] == "NOT_FOUND"

        data = await _mcp_call(mcp_rw_url, "get_note", {"path": "moved/move-dest.md"})
        assert "Moving this" in data["content"]

    async def test_append_to_missing_note_fails(self, mcp_rw_url):
        data = await _mcp_call(mcp_rw_url, "append_to_note", {
            "path": "no-such-note.md",
            "content": "whatever",
        })
        assert data["code"] == "NOT_FOUND"


# ── canvas write operations (writable vault) ────────────────────────────


class TestCanvasWrite:
    async def test_create_canvas(self, mcp_rw_url):
        data = await _mcp_call(mcp_rw_url, "create_canvas", {
            "path": "e2e-canvas.canvas",
            "nodes": json.dumps([
                {"type": "text", "text": "Node A"},
                {"type": "text", "text": "Node B"},
            ]),
        })
        assert data["kind"] == "created"

        data = await _mcp_call(mcp_rw_url, "read_canvas", {"path": "e2e-canvas.canvas"})
        assert [node["text"] for node in data["canvas"]["nodes"]] == ["Node A", "Node B"]

    async def test_create_canvas_duplicate_fails(self, mcp_rw_url):
        await _mcp_call(mcp_rw_url, "create_canvas", {"path": "dup.canvas"})
        data = await _mcp_call(mcp_rw_url, "create_canvas", {"path": "dup.canvas"})
        assert data["kind"] == "error"

    async def test_add_and_update_canvas_node(self, mcp_rw_url):
        await _mcp_call(mcp_rw_url, "create_canvas", {"path": "node-ops.canvas"})

        data = await _mcp_call(mcp_rw_url, "add_canvas_node", {
            "canvas_path": "node-ops.canvas",
            "node_type": "text",
            "text": "Original text",
        })
        node_id = data["id"]

        data = await _mcp_call(mcp_rw_url, "update_canvas_node", {
            "canvas_path": "node-ops.canvas",
            "node_id": node_id,
            "text": "Updated text",
            "color": "1",
        })
        assert data["kind"] == "updated"

        data = await _mcp_call(mcp_rw_url, "read_canvas", {"path": "node-ops.canvas"})
        node = data["canvas"]["nodes"][0]
        assert node["id"] == node_id
        assert node["text"] == "Updated text"
        assert node["color"] == "1"

    async def test_add_edge_and_remove(self, mcp_rw_url):
        await _mcp_call(mcp_rw_url, "create_canvas", {"path": "edge-ops.canvas"})

        node_a = await _mcp_call(mcp_rw_url, "add_canvas_node", {
            "canvas_path": "edge-ops.canvas",
            "node_type": "text",
            "text": "From",
        })
        id_a = node_a["id"]

        node_b = await _mcp_call(mcp_rw_url, "add_canvas_node", {
            "canvas_path": "edge-ops.canvas",
            "node_type": "text",
            "text": "To",
        })
        id_b = node_b["id"]

        data = await _mcp_call(mcp_rw_url, "add_canvas_edge", {
            "canvas_path": "edge-ops.canvas",
            "from_node": id_a,
            "to_node": id_b,
            "label": "connects",
        })
        edge_id = data["id"]

        data = await _mcp_call(mcp_rw_url, "update_canvas_edge", {
            "canvas_path": "edge-ops.canvas",
            "edge_id": edge_id,
            "label": "updated-label",
        })
        assert data["kind"] == "updated"
        data = await _mcp_call(mcp_rw_url, "read_canvas", {"path": "edge-ops.canvas", "edge_id": edge_id})
        assert data["edge"]["label"] == "updated-label"

        data = await _mcp_call(mcp_rw_url, "remove_canvas_edges", {
            "canvas_path": "edge-ops.canvas",
            "edge_ids": json.dumps([edge_id]),
        })
        assert data["kind"] == "updated"
        data = await _mcp_call(mcp_rw_url, "read_canvas", {"path": "edge-ops.canvas"})
        assert data["canvas"]["edges"] == []

    async def test_remove_node_cleans_edges(self, mcp_rw_url):
        await _mcp_call(mcp_rw_url, "create_canvas", {"path": "cleanup.canvas"})

        node_a = await _mcp_call(mcp_rw_url, "add_canvas_node", {
            "canvas_path": "cleanup.canvas",
            "node_type": "text",
            "text": "Keep",
        })
        id_a = node_a["id"]

        node_b = await _mcp_call(mcp_rw_url, "add_canvas_node", {
            "canvas_path": "cleanup.canvas",
            "node_type": "text",
            "text": "Remove me",
        })
        id_b = node_b["id"]

        await _mcp_call(mcp_rw_url, "add_canvas_edge", {
            "canvas_path": "cleanup.canvas",
            "from_node": id_a,
            "to_node": id_b,
        })

        data = await _mcp_call(mcp_rw_url, "remove_canvas_nodes", {
            "canvas_path": "cleanup.canvas",
            "node_ids": json.dumps([id_b]),
        })
        assert data["kind"] == "updated"
        data = await _mcp_call(mcp_rw_url, "read_canvas", {"path": "cleanup.canvas"})
        assert [node["id"] for node in data["canvas"]["nodes"]] == [id_a]
        assert data["canvas"]["edges"] == []


# ── daily note write operations ─────────────────────────────────────────


class TestDailyWrite:
    async def test_create_daily_note(self, mcp_rw_url):
        data = await _mcp_call(mcp_rw_url, "create_daily_note", {
            "date": "2099-12-31",
            "content": "Future daily note.",
        })
        assert data["kind"] == "created"

        data = await _mcp_call(mcp_rw_url, "get_daily_note", {"date": "2099-12-31"})
        assert "Future daily note" in data["content"]

    async def test_create_daily_note_duplicate_fails(self, mcp_rw_url):
        await _mcp_call(mcp_rw_url, "create_daily_note", {
            "date": "2099-01-01",
            "content": "First.",
        })
        data = await _mcp_call(mcp_rw_url, "create_daily_note", {
            "date": "2099-01-01",
            "content": "Second.",
        })
        assert data["kind"] == "error"


# ── cross-tool workflow ─────────────────────────────────────────────────


class TestWorkflow:
    async def test_create_link_move_verify(self, mcp_rw_url):
        """Create two linked notes, move one, verify links updated."""
        await _mcp_call(mcp_rw_url, "create_note", {
            "path": "wf-target.md",
            "content": "I am the target.",
            "frontmatter": '{"tags": ["workflow"]}',
        })
        await _mcp_call(mcp_rw_url, "create_note", {
            "path": "wf-source.md",
            "content": "Link to [[wf-target]].",
        })

        data = await _mcp_call(mcp_rw_url, "get_backlinks", {"path": "wf-target.md"})
        assert "wf-source.md" in {link["source"] for link in data["results"]}

        data = await _mcp_call(mcp_rw_url, "get_outlinks", {"path": "wf-source.md"})
        assert "wf-target.md" in {link["resolved_path"] for link in data["valid"]}

        data = await _mcp_call(mcp_rw_url, "search", {
            "query": "I am the target",
            "mode": "exact",
        })
        assert "wf-target.md" in {hit["path"] for hit in data["hits"]}

        await _mcp_call(mcp_rw_url, "move_note", {
            "old_path": "wf-target.md",
            "new_path": "workflow/wf-target-moved.md",
        })

        data = await _mcp_call(mcp_rw_url, "get_note", {"path": "wf-source.md"})
        assert "wf-target-moved" in data["content"]

        data = await _mcp_call(mcp_rw_url, "get_note", {"path": "wf-target.md"})
        assert data["code"] == "NOT_FOUND"

        data = await _mcp_call(mcp_rw_url, "get_note", {
            "path": "workflow/wf-target-moved.md",
        })
        assert "I am the target" in data["content"]

    async def test_note_lifecycle(self, mcp_rw_url):
        """Create → update frontmatter → append → prepend → delete."""
        await _mcp_call(mcp_rw_url, "create_note", {
            "path": "lifecycle.md",
            "content": "Initial body.",
            "frontmatter": '{"status": "draft"}',
        })

        await _mcp_call(mcp_rw_url, "update_frontmatter", {
            "path": "lifecycle.md",
            "properties": '{"status": "active", "priority": "high"}',
        })

        await _mcp_call(mcp_rw_url, "append_to_note", {
            "path": "lifecycle.md",
            "content": "\nAppended.",
        })

        await _mcp_call(mcp_rw_url, "prepend_to_note", {
            "path": "lifecycle.md",
            "content": "Prepended.\n",
        })

        data = await _mcp_call(mcp_rw_url, "get_note", {"path": "lifecycle.md"})
        assert "active" in data["content"]
        assert "high" in data["content"]
        assert "Prepended" in data["content"]
        assert "Initial body" in data["content"]
        assert "Appended" in data["content"]
        assert data["content"].index("Prepended") < data["content"].index("Initial body")
        assert data["content"].index("Initial body") < data["content"].index("Appended")

        data = await _mcp_call(mcp_rw_url, "delete_note", {
            "path": "lifecycle.md",
            "permanent": True,
        })
        assert data["kind"] == "deleted"

        data = await _mcp_call(mcp_rw_url, "get_note", {"path": "lifecycle.md"})
        assert data["code"] == "NOT_FOUND"


@pytest.mark.parametrize("fixture", ["mcp_url", "mcp_rw_url"])
async def test_targeted_edit_over_sse(fixture, request):
    url = request.getfixturevalue(fixture)
    args = {"path": "simple", "old_string": "This is a simple note", "new_string": "Edited note"}
    preview = await _mcp_result(url, "edit_note", {**args, "dry_run": True})
    assert not preview.is_error and preview.structured_content is None and len(preview.content) == 1
    assert len(preview.model_dump_json(by_alias=True, exclude_none=True).encode()) <= 12288
    plan = json.loads(preview.content[0].text)
    assert plan["kind"] == "preview"
    result = await _mcp_result(url, "edit_note", {**args, "expected_revision": plan["source_revision"]})
    data = json.loads(result.content[0].text)
    if fixture == "mcp_url":
        assert result.is_error and data["code"] == "WRITE_FAILED"
    else:
        assert not result.is_error and data["result_revision"] == plan["result_revision"]


async def test_paged_read_and_lookup_on_writable_mount(mcp_rw_url):
    raw = "Line 🐾\n" * 3000 + "last needle\n"
    await _mcp_call(mcp_rw_url, "create_note", {"path": "Paged", "content": raw})
    first = await _mcp_result(mcp_rw_url, "get_note", {"path": "Paged"})
    assert not first.is_error and first.structured_content is None and len(first.content) == 1
    page = json.loads(first.content[0].text)
    assert page["resolved_path"] == "Paged.md" and "kind" not in page
    parts = [page["content"]]
    while page.get("next_cursor"):
        page = await _mcp_call(mcp_rw_url, "get_note", {
            "path": page["resolved_path"], "cursor": page["next_cursor"],
        })
        assert "revision" not in page
        parts.append(page["content"])
    assert "".join(parts) == raw
    result = await _mcp_call(mcp_rw_url, "find_in_note", {"path": "Paged", "query": "needle"})
    assert result["matches"][0]["line"] == 3001


def test_git_autosave_preserves_working_branch(docker_image, tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")

    def git(*args, check=True):
        return subprocess.run(["git", "-C", str(vault), *args], env=env, check=check,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)

    git("init", "-q")
    git("config", "user.name", "Autosave Test")
    git("config", "user.email", "autosave@example.invalid")
    note = vault / "Note.md"
    note.write_bytes(b"original\n")
    git("add", "Note.md")
    git("commit", "-qm", "Initial note")
    head = git("rev-parse", "HEAD").stdout
    index = (vault / ".git" / "index").read_bytes()
    note.write_bytes(b"saved outside MCP\n")

    container = (_start_container(docker_image, str(vault), "rw")
                 .with_env("VAULT_GIT_AUTO_COMMIT", "true")
                 .with_env("VAULT_GIT_AUTO_COMMIT_INTERVAL_SECONDS", "1")
                 .with_env("HOME", "/tmp")
                 .with_env("LANCE_DB_PATH", "/tmp/vault.lance"))
    if hasattr(os, "getuid"):
        container.with_kwargs(user=f"{os.getuid()}:{os.getgid()}")
    with container:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            snapshot = git("show", "refs/vault-mcp/autosave:Note.md", check=False)
            if snapshot.returncode == 0:
                break
            time.sleep(1)
        assert snapshot.returncode == 0, container.get_logs()
        assert snapshot.stdout == b"saved outside MCP\n"
        assert git("rev-parse", "HEAD").stdout == head
        assert (vault / ".git" / "index").read_bytes() == index
