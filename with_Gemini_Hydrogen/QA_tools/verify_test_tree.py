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
import subprocess
import sys
from pathlib import Path

from setup_test_tree import build_fixtures


def run_rearrange(
    script: Path, base: Path, simulate: bool = False, strict_hash: bool = False, use_json: bool = True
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

    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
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

    # Step 1: Build fresh fixture
    build_fixtures(base, force=True)

    # Step 2: Run --simulate and confirm path2 & path3 were NOT modified
    sim_report = run_rearrange(script, base, simulate=True, strict_hash=strict_hash, use_json=use_json)
    if use_json:
        assert sim_report["simulate"] is True
    assert (p2 / "unsorted/notes.txt").exists(), "--simulate modified disk!"
    assert not (p3 / "extra/stray_file.txt").exists(), "--simulate moved file to path3!"

    # Step 3: Run actual execution
    exec_report = run_rearrange(script, base, simulate=False, strict_hash=strict_hash, use_json=use_json)
    if use_json:
        assert exec_report["simulate"] is False

        # Verify summary counts
        s = exec_report["summary"]
        expected_summary = {
            "moved_only": 3,               # notes.txt + 2x report.csv
            "renamed_only": 3,             # vacation_sunset.jpg + swap_a.txt + swap_b.txt
            "moved_and_renamed": 1,        # taxes_2025.pdf
            "unchanged": 3,                # readme.txt + core.so + backup_copy.cfg
            "duplicates_removed_path2": 2, # backup/core.so + tmp/old_core.so
            "moved_to_path3": 2,           # extra/stray_file.txt + deep/.../orphan.dat
            "symlinks_created": 2,         # latest_readme.txt + docs/shortcut_readme.txt
            "symlinks_unchanged": 1,       # archive/current_notes.txt
            "symlinks_moved_to_path3": 1,  # extra/old_link.txt
        }
        assert s == expected_summary, f"Summary mismatch:\nGot:      {s}\nExpected: {expected_summary}"

    # Verify path2 files and contents
    assert_file_content(p2 / "docs/readme.txt", b"Project readme content v1\n")
    assert_file_content(p2 / "archive/2025/notes.txt", b"Important meeting notes 2025\n")
    assert_file_content(p2 / "images/vacation_sunset.jpg", b"FAKE_JPEG_DATA_SUNSET_001")
    assert_file_content(p2 / "finance/taxes_2025.pdf", b"%PDF-1.4 tax return payload")
    assert_file_content(p2 / "swap/swap_a.txt", b"CONTENT_BELONGING_TO_A")
    assert_file_content(p2 / "swap/swap_b.txt", b"CONTENT_BELONGING_TO_B")
    assert_file_content(p2 / "dept_a/report.csv", b"DEPT_A_DATA_12345678")
    assert_file_content(p2 / "dept_b/report.csv", b"DEPT_B_DATA_87654321")
    assert_file_content(p2 / "lib/core.so", b"SHARED_LIBRARY_BINARY_PAYLOAD_XYZ")
    assert_file_content(p2 / "config/backup_copy.cfg", b"DUPLICATE_CONFIG_IN_REFERENCE_TREE")

    # Verify removed duplicates and empty directories in path2 are gone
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

    # Verify symlinks in path2
    assert_rel_symlink(p2 / "latest_readme.txt", "docs/readme.txt")
    assert_rel_symlink(p2 / "docs/shortcut_readme.txt", "../latest_readme.txt")
    assert_rel_symlink(p2 / "archive/current_notes.txt", "2025/notes.txt")
    assert not (p2 / "broken_link.txt").exists()
    assert_rel_symlink(p2 / "abs_link_p2", "/etc/hosts")

    # Verify path3 unmatched files & symlinks at path2 relative locations
    assert_file_content(p3 / "extra/stray_file.txt", b"This file does not exist in path1")
    assert_file_content(p3 / "deep/nested/empty_after/orphan.dat", b"Orphan binary blob")
    assert_rel_symlink(p3 / "extra/old_link.txt", "../docs/readme.txt")

    # Verify warnings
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

    # Step 4: Idempotency check (second run must perform 0 actions)
    rerun_report = run_rearrange(script, base, simulate=False, strict_hash=strict_hash, use_json=use_json)
    if use_json:
        assert rerun_report["actions"] == [], f"Expected 0 actions on rerun, got: {rerun_report['actions']}"
        assert rerun_report["summary"]["unchanged"] == 10
        assert rerun_report["summary"]["symlinks_unchanged"] == 3
        print("ALL ASSERTIONS PASSED SUCCESSFULLY (simulate, execution, warnings, symlinks, idempotency)!")
    else:
        print("ALL FILESYSTEM ASSERTIONS PASSED SUCCESSFULLY (--no-json: JSON report checks skipped)!")


def main() -> None:
    epilog = """Notes & order of execution:
  By default, --json is passed to --script on every run to validate structured reports.
  Use --no-json to omit --json and verify filesystem state only.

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
    parser.add_argument("--no-json", action="store_true", help="Do not pass --json to --script and skip JSON report assertions")
    args = parser.parse_args()

    if not args.script.is_file():
        sys.exit(f"Error: Script not found: {args.script}")

    verify_all(args.script.resolve(), args.base_dir.resolve(), strict_hash=args.strict_hash, use_json=not args.no_json)


if __name__ == "__main__":
    main()
