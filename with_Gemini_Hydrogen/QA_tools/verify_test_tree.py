#!/usr/bin/env python3
"""
End-to-end verification suite for rearrange_tree.py.
Builds the test fixture, runs --simulate first (verifying non-destructive dry-run),
runs actual execution, asserts exact filesystem state and JSON report, and verifies idempotency.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from setup_test_tree import build_fixtures


def detect_script_flags(script: Path) -> tuple[bool, bool]:
    res = subprocess.run(
        [sys.executable, str(script), "--help"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    help_text = f"{res.stdout}\n{res.stderr}"
    has_yes = bool(re.search(r"(?:^|\s)-y,\s*--yes(?:\s|,|$)", help_text, re.MULTILINE))
    has_json = bool(re.search(r"(?:^|\s)--json(?:\s|,|$)", help_text, re.MULTILINE))
    return has_yes, has_json


def run_rearrange(
    script: Path,
    base: Path,
    simulate: bool = False,
    strict_hash: bool = False,
    use_json: bool = True,
    use_yes: bool = False,
) -> dict:
    cmd = [
        sys.executable,
        str(script),
        "--path1", str(base / "path1"),
        "--path2", str(base / "path2"),
        "--path3", str(base / "path3"),
    ]
    if use_json:
        cmd.append("--json")
    if simulate:
        cmd.append("--simulate")
    if strict_hash:
        cmd.append("--strict-hash")
    if use_yes:
        cmd.append("--yes")

    res = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    # Exit code 0 = clean success; exit code 2 = completed with warnings
    if res.returncode not in (0, 2):
        msg = [
            f"Target script failed with exit code {res.returncode}:",
            f"  Command: {' '.join(cmd)}",
        ]
        if res.stdout:
            msg.append(f"  STDOUT:\n{res.stdout.rstrip()}")
        if res.stderr:
            msg.append(f"  STDERR:\n{res.stderr.rstrip()}")
        sys.exit("\n".join(msg))
    return json.loads(res.stdout) if use_json else {}


def assert_file_content(path: Path, expected: bytes) -> None:
    assert path.exists() and not path.is_symlink(), f"Expected regular file missing: {path}"
    actual = path.read_bytes()
    assert actual == expected, f"Content mismatch at {path}: got {actual!r}, expected {expected!r}"


def assert_rel_symlink(path: Path, expected_target: str) -> None:
    assert path.is_symlink(), f"Expected symlink missing: {path}"
    actual_target = os.readlink(path)
    assert actual_target == expected_target, (
        f"Symlink target mismatch at {path}: got {actual_target!r}, expected {expected_target!r}"
    )


def verify_all(script: Path, base: Path, strict_hash: bool = False, use_json: bool = True) -> None:
    p1 = base / "path1"
    p2 = base / "path2"
    p3 = base / "path3"
    use_yes, supports_json = detect_script_flags(script)
    use_json = use_json and supports_json

    # Step 1: Build fresh fixture
    print("[1/10] Fixture creation: building fresh test tree...", flush=True)
    build_fixtures(base, force=True)
    print("[1/10] OK: Fixture creation completed.", flush=True)

    # Step 2: Run --simulate and confirm path2 & path3 were NOT modified
    print("[2/10] Dry-run (--simulate): verifying non-destructive dry-run...", flush=True)
    sim_report = run_rearrange(script, base, simulate=True, strict_hash=strict_hash, use_json=use_json, use_yes=use_yes)
    if use_json:
        assert sim_report["simulate"] is True
    assert (p2 / "unsorted/notes.txt").exists(), "--simulate modified disk!"
    assert not (p3 / "extra/stray_file.txt").exists(), "--simulate moved file to path3!"
    print("[2/10] OK: Dry-run (--simulate) passed.", flush=True)

    # Step 3: Run actual execution
    print("[3/10] Actual execution: running rearrange_tree.py...", flush=True)
    exec_report = run_rearrange(script, base, simulate=False, strict_hash=strict_hash, use_json=use_json, use_yes=use_yes)
    print("[3/10] OK: Actual execution completed.", flush=True)

    # Step 4: Summary counts
    print("[4/10] Summary counts [JSON]: verifying action & symlink summary metrics...", flush=True)
    if use_json:
        assert exec_report["simulate"] is False

        # Verify summary counts
        s = exec_report["summary"]
        expected_base = {
            "moved_only": 3,               # notes.txt + 2x report.csv
            "renamed_only": 3 if strict_hash else 1,  # swap_a/b only swapped under --strict-hash
            "moved_and_renamed": 1,        # taxes_2025.pdf
            "unchanged": 3 if strict_hash else 5,     # swap_a/b match by name+size without --strict-hash
            "duplicates_removed_path2": 2, # backup/core.so + tmp/old_core.so
            "moved_to_path3": 2,           # extra/stray_file.txt + deep/.../orphan.dat
            "symlinks_created": 2,         # latest_readme.txt + docs/shortcut_readme.txt
            "symlinks_unchanged": 1,       # archive/current_notes.txt
        }
        for k, v in expected_base.items():
            assert s.get(k) == v, f"Summary mismatch for {k!r}: got {s.get(k)!r}, expected {v!r}"
        # Unmatched relative symlink in path2 may either be moved to path3 (1) or deleted (0)
        moved_links = s.get("symlinks_moved_to_path3", 0)
        assert moved_links in (0, 1), (
            f"Summary mismatch for 'symlinks_moved_to_path3': got {moved_links!r}, expected 0 or 1"
        )
        print("[4/10] OK: Summary counts verified.", flush=True)
    else:
        print("[4/10] SKIPPED: Summary counts (--no-json).", flush=True)

    # Verify path2 files and contents
    print("[5/10] Path2 contents: verifying byte payloads for expected files...", flush=True)
    assert_file_content(p2 / "docs/readme.txt", b"Project readme content v1\n")
    assert_file_content(p2 / "archive/2025/notes.txt", b"Important meeting notes 2025\n")
    assert_file_content(p2 / "images/vacation_sunset.jpg", b"FAKE_JPEG_DATA_SUNSET_001")
    assert_file_content(p2 / "finance/taxes_2025.pdf", b"%PDF-1.4 tax return payload")
    if strict_hash:
        assert_file_content(p2 / "swap/swap_a.txt", b"CONTENT_BELONGING_TO_A")
        assert_file_content(p2 / "swap/swap_b.txt", b"CONTENT_BELONGING_TO_B")
    else:
        assert_file_content(p2 / "swap/swap_a.txt", b"CONTENT_BELONGING_TO_B")
        assert_file_content(p2 / "swap/swap_b.txt", b"CONTENT_BELONGING_TO_A")
    assert_file_content(p2 / "dept_a/report.csv", b"DEPT_A_DATA_12345678")
    assert_file_content(p2 / "dept_b/report.csv", b"DEPT_B_DATA_87654321")
    assert_file_content(p2 / "lib/core.so", b"SHARED_LIBRARY_BINARY_PAYLOAD_XYZ")
    assert_file_content(p2 / "config/backup_copy.cfg", b"DUPLICATE_CONFIG_IN_REFERENCE_TREE")
    print("[5/10] OK: Path2 contents verified.", flush=True)

    # Verify removed duplicates and empty directories in path2 are gone
    print("[6/10] Path2 cleanup: verifying duplicates and empty directories are removed...", flush=True)
    for gone in [
        "unsorted",
        "downloads",
        "incoming",
        "backup",
        "tmp",
        "extra",
        "deep",
        "images/IMG_9981.jpg",
        "config/default.cfg",
    ]:
        assert not (p2 / gone).exists(), f"Expected path2 item to be removed/pruned: {gone}"
    print("[6/10] OK: Path2 cleanup verified.", flush=True)

    # Verify symlinks in path2
    print("[7/10] Path2 symlinks: verifying relative/absolute symlinks and broken link removal...", flush=True)
    assert_rel_symlink(p2 / "latest_readme.txt", "docs/readme.txt")
    assert_rel_symlink(p2 / "docs/shortcut_readme.txt", "../latest_readme.txt")
    assert_rel_symlink(p2 / "archive/current_notes.txt", "2025/notes.txt")
    assert not (p2 / "broken_link.txt").exists()
    assert_rel_symlink(p2 / "abs_link_p2", "/etc/hosts")
    print("[7/10] OK: Path2 symlinks verified.", flush=True)

    # Verify path3 unmatched files & symlinks at path2 relative locations
    print("[8/10] Path3 orphans: verifying unmatched files and symlinks moved to path3...", flush=True)
    assert_file_content(p3 / "extra/stray_file.txt", b"This file does not exist in path1")
    assert_file_content(p3 / "deep/nested/empty_after/orphan.dat", b"Orphan binary blob")
    # Accept either moving unmatched path2 symlink to path3 or deleting it from path2
    assert not (p2 / "extra/old_link.txt").exists() and not (p2 / "extra/old_link.txt").is_symlink()
    if (p3 / "extra/old_link.txt").is_symlink() or (p3 / "extra/old_link.txt").exists():
        assert_rel_symlink(p3 / "extra/old_link.txt", "../docs/readme.txt")
    print("[8/10] OK: Path3 orphans verified.", flush=True)

    # Verify warnings
    print("[9/10] Warnings [JSON]: verifying duplicate, missing, and absolute symlink warnings...", flush=True)
    if use_json:
        w = exec_report["warnings"]
        assert len(w["duplicates_in_path1"]) == 1
        assert w["duplicates_in_path1"][0]["paths"] == ["config/backup_copy.cfg", "config/default.cfg"]
        assert w["missing_from_path1"] == ["config/default.cfg", "missing_dir/never_existed_in_p2.txt"]
        assert w["missing_symlink_targets"] == [
            {"rel_path": "broken_link.txt", "target": "missing_dir/never_existed_in_p2.txt"}
        ]
        assert w["absolute_symlinks_path1"] == [{"rel_path": "abs_link_p1", "target": "/etc/hostname"}]
        assert w["absolute_symlinks_path2"] == [{"rel_path": "abs_link_p2", "target": "/etc/hosts"}]
        print("[9/10] OK: Warnings verified.", flush=True)
    else:
        print("[9/10] SKIPPED: Warnings (--no-json).", flush=True)

    # Step 4: Idempotency check (second run must perform 0 actions)
    print("[10/10] Idempotency rerun: re-running script and asserting 0 actions...", flush=True)
    rerun_report = run_rearrange(script, base, simulate=False, strict_hash=strict_hash, use_json=use_json, use_yes=use_yes)
    if use_json:
        assert rerun_report["actions"] == [], f"Expected 0 actions on rerun, got: {rerun_report['actions']}"
        assert rerun_report["summary"]["unchanged"] == 10
        assert rerun_report["summary"]["symlinks_unchanged"] == 3
        print("[10/10] OK: Idempotency rerun passed.", flush=True)
        print("ALL ASSERTIONS PASSED SUCCESSFULLY (simulate, execution, warnings, symlinks, idempotency)!")
    else:
        print("[10/10] OK: Idempotency rerun completed (--no-json: JSON checks skipped).", flush=True)
        print("ALL FILESYSTEM ASSERTIONS PASSED SUCCESSFULLY (--no-json: JSON report checks skipped)!")


def main() -> None:
    epilog = """Notes & order of execution:
  Target script flags (--yes and --json) are auto-detected via --help.
  If supported, --json is passed on every run to validate structured reports;
  otherwise, or when --no-json is given, filesystem state only is verified.

  Order of execution and assertion checks:
  1. Fixture creation: build fresh test tree (path1, path2, path3).
  2. Dry-run (--simulate): verify report flag [JSON] & non-destructive disk state.
  3. Actual execution: run rearrange_tree.py without --simulate.
  4. Summary counts [JSON]: assert exact action & symlink summary metrics.
  5. Path2 contents: assert exact byte payloads for all 10 expected files.
  6. Path2 cleanup: assert removed duplicates and empty directories are gone.
  7. Path2 symlinks: assert relative/absolute symlinks and broken link removal.
  8. Path3 orphans: assert unmatched files and symlinks moved to path3.
  9. Warnings [JSON]: assert duplicate, missing, and absolute symlink warnings.
 10. Idempotency rerun: re-run script and assert 0 actions [JSON] performed."""

    parser = argparse.ArgumentParser(
        description="Verify rearrange_tree.py against generated test fixtures.",
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--script", required=True, type=Path, help="Path to rearrange_tree.py (e.g. ./rearrange_tree_v03.py)")
    parser.add_argument("--base-dir", required=True, type=Path, help="Directory where test fixtures will be created")
    parser.add_argument("--strict-hash", action="store_true", help="Pass --strict-hash flag to the target script")
    parser.add_argument("--no-json", action="store_true", help="Force skipping --json and JSON report assertions even if --script supports --json")
    args = parser.parse_args()

    if not args.script.is_file():
        sys.exit(f"Error: Script not found: {args.script}")

    verify_all(args.script.resolve(), args.base_dir.resolve(), strict_hash=args.strict_hash, use_json=not args.no_json)


if __name__ == "__main__":
    main()
