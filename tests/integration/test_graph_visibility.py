"""Graph results follow the caller's current visibility, including intermediate notes."""

import pytest
from fastmcp import Client

from some_vault_some_mcp.shared_server import build_shared_server
from tests.integration.test_shared_server import call, setup
from tests.integration.test_tag_server import single_vault


async def test_discover_only_target_stops_traversal(setup):
    _, root, data, start = setup
    (root / "A.md").write_text("[[B]]")
    (root / "B.md").write_text("sensitive [[C]]")
    (root / "C.md").write_text("end")
    data["identities"]["viewer"]["access"]["other"].append(
        {"note": "B.md", "allow": ["discover"], "deny": ["read"]}
    )
    with start() as service:
        async with (Client(build_shared_server(service, "user")) as full,
                    Client(build_shared_server(service, "viewer")) as restricted):
            for client in (full, restricted, full):
                graph = await call(client, "get_graph_neighbors", vault="other", path="A", depth=2)
                back = await call(client, "get_backlinks", vault="other", path="C")
                orphans = await call(client, "find_orphans", vault="other")
                paths = [n["path"] for n in graph["results"]]
                if client is full:
                    assert paths == ["B.md", "C.md"]
                    assert back["results"] == [{"source": "B.md", "line": 1, "context": "sensitive [[C]]"}]
                    assert orphans["total_notes"] == 3 and not orphans["fully_isolated"]
                else:
                    assert paths == ["B.md"]
                    assert back["results"] == [] and back["total"] == 0
                    assert orphans["total_notes"] == 2 and orphans["fully_isolated"] == ["C.md"]


@pytest.mark.parametrize("hidden_by", ["tag", "permissions"])
async def test_hidden_alias_backlink_and_closer_basename(setup, hidden_by):
    _, root, data, start = setup
    (root / "near").mkdir()
    (root / "near/Index.md").write_text("[[Spelling]] [[Target]]")
    (root / "near/Target.md").write_text("---\naliases: [Spelling]\n---\n#private secret [[A]]")
    (root / "far").mkdir()
    (root / "far/Target.md").write_text("public")
    viewer = data["identities"]["viewer"]
    if hidden_by == "tag":
        viewer["privacy"] = {"excluded_tags": ["private"]}
    else:
        viewer["access"]["other"] = [
            {"folder": "far/", "allow": ["read"]},
            {"note": "near/Index.md", "allow": ["read"]},
            {"note": "A.md", "allow": ["read"]},
        ]
    with start() as service:
        async with Client(build_shared_server(service, "user")) as full:
            out = await call(full, "get_outlinks", vault="other", path="near/Index.md")
            assert [link["resolved_path"] for link in out["valid"]] == ["near/Target.md"] * 2
            back = await call(full, "get_backlinks", vault="other", path="A")
            assert [link["source"] for link in back["results"]] == ["near/Target.md"]
        async with Client(build_shared_server(service, "viewer")) as client:
            out = await call(client, "get_outlinks", path="near/Index.md")
            assert [link["resolved_path"] for link in out["valid"]] == ["far/Target.md"]
            assert [(link["target"], link["resolved_path"]) for link in out["broken"]] == [("Spelling", None)]
            assert (await call(client, "get_backlinks", path="A"))["results"] == []


async def test_equal_depth_mixed_direction(tmp_path):
    root = tmp_path / "notes"
    root.mkdir()
    (root / "A.md").write_text("[[B]] [[C]]")
    (root / "C.md").write_text("body")
    async with single_vault(root) as client:
        for b, d, allowed in (("[[D]]", "[[C]]", {"inbound", "outbound"}),
                              ("[[D]]", "body", {"outbound"}), ("body", "[[C]]", {"inbound"})):
            (root / "B.md").write_text(b)
            (root / "D.md").write_text(d)
            graph = await call(client, "get_graph_neighbors", path="A", depth=2, direction="both")
            first, second, last = graph["results"]
            assert first == {"path": "B.md", "depth": 1, "direction": "outbound"}
            assert second == {"path": "C.md", "depth": 1, "direction": "outbound"}
            assert last["path"] == "D.md" and last["depth"] == 2 and last["direction"] in allowed
