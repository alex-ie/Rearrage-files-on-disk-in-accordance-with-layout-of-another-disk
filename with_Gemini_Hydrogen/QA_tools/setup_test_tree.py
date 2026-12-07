#!/usr/bin/env python3
"""
Creates comprehensive test directory structures (path1, path2, path3) under --base-dir
to test every requirement and edge case of rearrange_tree.py.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path


def write_file(base: Path, rel_path: str, content: bytes) -> None:
    full = base / rel_path
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_bytes(content)


def make_symlink(base: Path, rel_path: str, target: str) -> None:
    full = base / rel_path
    full.parent.mkdir(parents=True, exist_ok=True)
    if full.is_symlink() or full.exists():
        full.unlink()
    os.symlink(target, full)


def build_fixtures(base_dir: Path, force: bool = False) -> None:
    if base_dir.exists():
        if not force:
            sys.exit(f"Error: {base_dir} already exists. Pass --force to overwrite.")
        shutil.rmtree(base_dir)

    p1 = base_dir / "path1"
    p2 = base_dir / "path2"
    p3 = base_dir / "path3"

    p1.mkdir(parents=True)
    p2.mkdir(parents=True)
    p3.mkdir(parents=True)

    # 1. UNCHANGED file (same rel_path, same name, same content)
    write_file(p1, "docs/readme.txt", b"Project readme content v1\n")
    write_file(p2, "docs/readme.txt", b"Project readme content v1\n")

    # 2. MOVED_ONLY file (same name & content, different subfolder)
    write_file(p1, "archive/2025/notes.txt", b"Important meeting notes 2025\n")
    write_file(p2, "unsorted/notes.txt", b"Important meeting notes 2025\n")

    # 3. RENAMED_ONLY file (same folder & content, different name)
    write_file(p1, "images/vacation_sunset.jpg", b"FAKE_JPEG_DATA_SUNSET_001")
    write_file(p2, "images/IMG_9981.jpg", b"FAKE_JPEG_DATA_SUNSET_001")

    # 4. MOVED_AND_RENAMED file (different folder & name, same content)
    write_file(p1, "finance/taxes_2025.pdf", b"%PDF-1.4 tax return payload")
    write_file(p2, "downloads/scan_0042.bin", b"%PDF-1.4 tax return payload")

    # 5. IN-PLACE 2-WAY SWAP COLLISION (swap_a.txt <-> swap_b.txt)
    write_file(p1, "swap/swap_a.txt", b"CONTENT_BELONGING_TO_A")
    write_file(p1, "swap/swap_b.txt", b"CONTENT_BELONGING_TO_B")
    write_file(p2, "swap/swap_a.txt", b"CONTENT_BELONGING_TO_B")
    write_file(p2, "swap/swap_b.txt", b"CONTENT_BELONGING_TO_A")

    # 6. 1-TO-MANY NAME+SIZE COLLISION (same filename & exact byte length, different hashes)
    write_file(p1, "dept_a/report.csv", b"DEPT_A_DATA_12345678")  # 20 bytes
    write_file(p1, "dept_b/report.csv", b"DEPT_B_DATA_87654321")  # 20 bytes
    write_file(p2, "incoming/a/report.csv", b"DEPT_A_DATA_12345678")
    write_file(p2, "incoming/b/report.csv", b"DEPT_B_DATA_87654321")

    # 7. DUPLICATES IN PATH2 (Rule 3: 3 identical copies -> keep exact path1 match, delete 2)
    dup_p2_bytes = b"SHARED_LIBRARY_BINARY_PAYLOAD_XYZ"
    write_file(p1, "lib/core.so", dup_p2_bytes)
    write_file(p2, "lib/core.so", dup_p2_bytes)
    write_file(p2, "backup/core.so", dup_p2_bytes)
    write_file(p2, "tmp/old_core.so", dup_p2_bytes)

    # 8. DUPLICATES IN PATH1 (Rule 4 & Rule 4.1: 2 copies in path1, 1 copy in path2 at exact match)
    dup_p1_bytes = b"DUPLICATE_CONFIG_IN_REFERENCE_TREE"
    write_file(p1, "config/default.cfg", dup_p1_bytes)
    write_file(p1, "config/backup_copy.cfg", dup_p1_bytes)
    write_file(p2, "config/backup_copy.cfg", dup_p1_bytes)

    # 9. UNMATCHED FILES IN PATH2 -> moved to PATH3 preserving relative path (Rule 5)
    write_file(p2, "extra/stray_file.txt", b"This file does not exist in path1")
    write_file(p2, "deep/nested/empty_after/orphan.dat", b"Orphan binary blob")

    # 10. MISSING FILE IN PATH1 (Rule 6 warning)
    write_file(p1, "missing_dir/never_existed_in_p2.txt", b"Only present in path1")

    # 11. RELATIVE SYMLINKS IN PATH1 (Rule 7)
    # 11a. Valid relative symlink to a matched file
    make_symlink(p1, "latest_readme.txt", "docs/readme.txt")
    # 11b. Valid chained relative symlink (symlink -> valid symlink -> matched file)
    make_symlink(p1, "docs/shortcut_readme.txt", "../latest_readme.txt")
    # 11c. Valid relative symlink already existing identically in path2 (unchanged)
    make_symlink(p1, "archive/current_notes.txt", "2025/notes.txt")
    make_symlink(p2, "archive/current_notes.txt", "2025/notes.txt")
    # 11d. Broken/missing-target relative symlink in path1 -> warning
    make_symlink(p1, "broken_link.txt", "missing_dir/never_existed_in_p2.txt")

    # 12. UNMATCHED RELATIVE SYMLINK IN PATH2 -> moved to PATH3 preserving relative path
    make_symlink(p2, "extra/old_link.txt", "../docs/readme.txt")

    # 13. ABSOLUTE SYMLINKS IN PATH1 AND PATH2 (Rule 8 warnings, untouched)
    make_symlink(p1, "abs_link_p1", "/etc/hostname")
    make_symlink(p2, "abs_link_p2", "/etc/hosts")

    print(f"Test fixture created successfully at: {base_dir.resolve()}")
    print(f"  path1: {p1.resolve()}")
    print(f"  path2: {p2.resolve()}")
    print(f"  path3: {p3.resolve()}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Generate test directory fixtures (path1, path2, path3) for rearrange_tree.py."
    )
    parser.add_argument("--base-dir", required=True, type=Path, help="Base directory for test fixtures")
    parser.add_argument("--force", action="store_true", help="Overwrite --base-dir if it already exists")
    args = parser.parse_args()
    build_fixtures(args.base_dir, force=args.force)


if __name__ == "__main__":
    main()
