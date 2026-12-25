"""Exercise required product paths in the installed wheel. Skips fail this gate."""
import os
import platform
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree

import some_vault_some_mcp
from some_vault_some_mcp.shared_storage import root_topology

required = [
    "test_clients_have_independent_access", "test_mcp_split_restart_ownership_and_move",
    "test_single_vault_shared_handoff", "test_split_edit_detach_finalize", "test_transaction",
    "test_both_transports_isolate_sessions_and_dispatch", "test_native_crash_recovery",
    "test_native_process_ownership", "test_native_split_crash_transitions",
    "test_native_unbound_journal_preserved",
]

if Path("tests/integration/test_tag_server.py").is_file():
    required.extend(["test_shared_privacy_overrides_path_permissions_and_blind_append",
                     "test_single_vault_privacy_preserves_split_ownership_and_hidden_maintenance",
                     "test_restart_uses_recorded_renderer_after_handoff"])

with TemporaryDirectory() as folder:
    path = Path(folder).resolve()
    cpu = platform.machine().lower()
    topology = root_topology(path)
    print(sys.version, cpu, topology, some_vault_some_mcp.__file__, flush=True)
    assert Path(some_vault_some_mcp.__file__).is_relative_to(sys.prefix)
    if sys.platform == "darwin":
        assert cpu == "arm64" and topology[-1] == "apfs"
        (path / "A").touch()
        assert (path / "a").exists() != ("--case-sensitive" in sys.argv)
    if os.name == "nt":
        assert cpu == "amd64" and topology[-1] == "NTFS"
    report = path / "required.xml"
    selection = [] if "--full" in sys.argv else ["-k", " or ".join(required)]
    subprocess.run([sys.executable, "-m", "pytest", "-q", "--tb=short", *selection,
                    "tests/unit", "tests/integration", f"--junitxml={report}"], check=True)
    cases = list(ElementTree.parse(report).iter("testcase"))
    assert set(required) <= {case.get("name").split("[")[0] for case in cases}
    assert not any(case.find("skipped") is not None for case in cases
                   if case.get("name").split("[")[0] in required)
