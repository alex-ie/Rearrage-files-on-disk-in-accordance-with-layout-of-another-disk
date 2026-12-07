#!/usr/bin/env python3
"""
Rearranges files and relative symlinks in --path2 to match the directory structure
and filenames of --path1, deduplicating --path2 and moving unmatched items to --path3.
"""

from __future__ import annotations

REQUIREMENTS_DETAILS = """\
Rearrange Tree Specification & Rules:
1) Two-tier matching from --path2 against --path1 (one-tier if --strict-hash is passed):
   1.1) Fast match: unique name + size in --path1 (skipped when --strict-hash is enabled).
   1.2) Fallback / strict match: size + SHA-256 hash when 1.1 does not uniquely match (or when --strict-hash is enabled).
2) Modes: actual execution (default) and --simulate (dry-run printing all planned actions and summary).
3) Duplicates by size+hash in --path2 are removed (retaining the copy closest to --path1's path/name).
4) Duplicates by size+hash in --path1 are reported as warnings at the end.
   4.1) When --path1 contains duplicates by size+hash, --path2 keeps at most one copy (per Rule 3)
        and places it at the --path1 duplicate location chosen by priority:
        1. An exact relative path already occupied by a file in --path2 (if one and only one matched),
        2. A --path1 file matching by name+size (if unique among unmatched --path1 files),
        3. Otherwise, the first --path1 size+hash match in filesystem scan order.
5) Unmatched files and unmatched relative symlinks in --path2 are moved to --path3 at their --path2 relative paths.
6) Unmatched files from --path1 are reported as "missing" warnings at the end.
7) Relative symlinks in --path1 pointing to matched/found files (or valid recreated symlinks) are recreated in --path2;
   relative symlinks in --path1 pointing to missing/unmatched targets are reported as "missing" warnings.
8) Absolute symlinks in both --path1 and --path2 are left untouched and reported as warnings at the end.
9) Matched files in --path2 are moved and/or renamed to match their exact relative location and name in --path1.
10) Changes in --path2 are classified and reported as MOVED_ONLY, RENAMED_ONLY, or MOVED_AND_RENAMED.
"""

import argparse
import hashlib
import json
import os
import shutil
import sys
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple


@dataclass(slots=True)
class FileEntry:
    root: Path
    rel_path: str
    name: str
    size: int
    _sha256: Optional[str] = field(default=None, repr=False)

    @property
    def abs_path(self) -> Path:
        return self.root / self.rel_path

    @property
    def rel_dir(self) -> str:
        d = os.path.dirname(self.rel_path)
        return "" if d == "." else d

    def get_sha256(self) -> str:
        """Lazily computes and caches the SHA-256 hash of the file."""
        if self._sha256 is None:
            h = hashlib.sha256()
            with open(self.abs_path, "rb") as f:
                while chunk := f.read(65536):
                    h.update(chunk)
            self._sha256 = h.hexdigest()
        return self._sha256


@dataclass(slots=True)
class SymlinkEntry:
    root: Path
    rel_path: str
    target: str
    is_abs: bool

    @property
    def abs_path(self) -> Path:
        return self.root / self.rel_path


@dataclass(slots=True)
class Action:
    kind: str
    src: str
    dst: Optional[str] = None
    detail: Optional[str] = None


def scan_tree(root: Path, ignore_prefix: Optional[str] = None) -> Tuple[List[FileEntry], List[SymlinkEntry]]:
    """Walks a directory tree without following symlinks."""
    files: List[FileEntry] = []
    symlinks: List[SymlinkEntry] = []

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        rel_dir = os.path.relpath(dirpath, root)
        if rel_dir == ".":
            rel_dir = ""

        # Skip internal staging directory if present
        if ignore_prefix and rel_dir.startswith(ignore_prefix):
            dirnames.clear()
            continue

        # os.walk places directory symlinks in dirnames; handle them without descending
        real_dirs: List[str] = []
        for d in dirnames:
            if ignore_prefix and not rel_dir and d.startswith(ignore_prefix):
                continue
            full_d = os.path.join(dirpath, d)
            rel_d = os.path.join(rel_dir, d) if rel_dir else d
            if os.path.islink(full_d):
                target = os.readlink(full_d)
                symlinks.append(SymlinkEntry(root, rel_d, target, os.path.isabs(target)))
            else:
                real_dirs.append(d)
        dirnames[:] = real_dirs

        for fn in filenames:
            full_f = os.path.join(dirpath, fn)
            rel_f = os.path.join(rel_dir, fn) if rel_dir else fn
            if os.path.islink(full_f):
                target = os.readlink(full_f)
                symlinks.append(SymlinkEntry(root, rel_f, target, os.path.isabs(target)))
            elif os.path.isfile(full_f):
                size = os.stat(full_f, follow_symlinks=False).st_size
                files.append(FileEntry(root=root, rel_path=rel_f, name=fn, size=size))

    return files, symlinks


def validate_paths(path1: Path, path2: Path, path3: Path) -> None:
    if not path1.is_dir():
        sys.exit(f"Error: --path1 does not exist or is not a directory: {path1}")
    if not path2.is_dir():
        sys.exit(f"Error: --path2 does not exist or is not a directory: {path2}")

    p1_res, p2_res, p3_res = path1.resolve(), path2.resolve(), path3.resolve()
    pairs = [("--path1", p1_res), ("--path2", p2_res), ("--path3", p3_res)]
    for i in range(len(pairs)):
        for j in range(i + 1, len(pairs)):
            name_a, a = pairs[i]
            name_b, b = pairs[j]
            if a == b or a in b.parents or b in a.parents:
                sys.exit(f"Error: {name_a} ({a}) and {name_b} ({b}) must not overlap or be nested.")


def plan_and_execute(path1: Path, path2: Path, path3: Path, simulate: bool, strict_hash: bool = False) -> dict:
    staging_prefix = f".rearrange_tmp_{uuid.uuid4().hex[:8]}"

    # Phase 1: Scan trees
    p1_files, p1_links = scan_tree(path1)
    p2_files, p2_links = scan_tree(path2, ignore_prefix=staging_prefix)

    actions: List[Action] = []
    warnings: Dict[str, list] = {
        "duplicates_in_path1": [],
        "missing_from_path1": [],
        "missing_symlink_targets": [],
        "absolute_symlinks_path1": [],
        "absolute_symlinks_path2": [],
    }
    stats: Dict[str, int] = {
        "moved_only": 0,
        "renamed_only": 0,
        "moved_and_renamed": 0,
        "unchanged": 0,
        "duplicates_removed_path2": 0,
        "moved_to_path3": 0,
        "symlinks_created": 0,
        "symlinks_unchanged": 0,
        "symlinks_moved_to_path3": 0,
    }

    # Record absolute symlinks in both trees (Rule 8)
    p1_rel_links: List[SymlinkEntry] = []
    for s in p1_links:
        if s.is_abs:
            warnings["absolute_symlinks_path1"].append({"rel_path": s.rel_path, "target": s.target})
        else:
            p1_rel_links.append(s)

    p2_rel_links: Dict[str, SymlinkEntry] = {}
    for s in p2_links:
        if s.is_abs:
            warnings["absolute_symlinks_path2"].append({"rel_path": s.rel_path, "target": s.target})
        else:
            p2_rel_links[s.rel_path] = s

    # Phase 2A: Report duplicates in path1 by size+hash (Rule 4)
    p1_by_size: Dict[int, List[FileEntry]] = defaultdict(list)
    for f in p1_files:
        p1_by_size[f.size].append(f)

    for size, group in p1_by_size.items():
        if len(group) > 1:
            by_hash: Dict[str, List[FileEntry]] = defaultdict(list)
            for f in group:
                by_hash[f.get_sha256()].append(f)
            for sha, dup_group in by_hash.items():
                if len(dup_group) > 1:
                    warnings["duplicates_in_path1"].append({
                        "size": size,
                        "sha256": sha,
                        "paths": sorted(x.rel_path for x in dup_group),
                    })

    # Phase 2B: Deduplicate path2 by size+hash (Rule 3)
    p1_rel_paths: Set[str] = {f.rel_path for f in p1_files}
    p1_names: Set[str] = {f.name for f in p1_files}

    p2_by_size: Dict[int, List[FileEntry]] = defaultdict(list)
    for f in p2_files:
        p2_by_size[f.size].append(f)

    surviving_p2: List[FileEntry] = []
    files_to_delete: List[FileEntry] = []

    for size, group in p2_by_size.items():
        if len(group) == 1:
            surviving_p2.append(group[0])
            continue

        by_hash: Dict[str, List[FileEntry]] = defaultdict(list)
        for f in group:
            by_hash[f.get_sha256()].append(f)

        for sha, dup_group in by_hash.items():
            if len(dup_group) == 1:
                surviving_p2.append(dup_group[0])
            else:
                # Keep the copy closest to path1's location/name to minimize disk moves
                dup_group.sort(
                    key=lambda x: (
                        0 if x.rel_path in p1_rel_paths else (1 if x.name in p1_names else 2),
                        x.rel_path,
                    )
                )
                keeper = dup_group[0]
                surviving_p2.append(keeper)
                for extra in dup_group[1:]:
                    files_to_delete.append(extra)
                    stats["duplicates_removed_path2"] += 1
                    actions.append(
                        Action(
                            kind="DUPLICATE_REMOVED",
                            src=extra.rel_path,
                            detail=f"duplicate of {keeper.rel_path} (sha256={sha[:12]}...)",
                        )
                    )

    # Phase 3: Two-tier matching (Rule 1.1 name+size, Rule 1.2 size+hash)
    unmatched_p1: Dict[str, FileEntry] = {f.rel_path: f for f in p1_files}
    p1_by_name_size: Dict[Tuple[str, int], List[FileEntry]] = defaultdict(list)
    p1_unmatched_by_size: Dict[int, List[FileEntry]] = defaultdict(list)

    for f in p1_files:
        p1_by_name_size[(f.name, f.size)].append(f)
        p1_unmatched_by_size[f.size].append(f)

    def consume_p1(match: FileEntry) -> None:
        del unmatched_p1[match.rel_path]
        p1_by_name_size[(match.name, match.size)].remove(match)
        p1_unmatched_by_size[match.size].remove(match)

    # Sort surviving_p2 so files already at exact path1 rel_path claim their slot first
    surviving_p2.sort(key=lambda x: (0 if x.rel_path in unmatched_p1 else 1, x.rel_path))

    matched_pairs: List[Tuple[FileEntry, FileEntry]] = []
    unmatched_p2: List[FileEntry] = []

    for f2 in surviving_p2:
        matched_f1: Optional[FileEntry] = None

        # 1.1) Fast match: name + size (skipped when --strict-hash is enabled)
        if not strict_hash:
            candidates_ns = p1_by_name_size.get((f2.name, f2.size), [])
            if len(candidates_ns) == 1:
                matched_f1 = candidates_ns[0]


        # 1.2) Slower fallback: size + hash
        if matched_f1 is None:
            same_size_p1 = p1_unmatched_by_size.get(f2.size, [])
            if same_size_p1:
                h2 = f2.get_sha256()
                for cand in same_size_p1:
                    if cand.get_sha256() == h2:
                        matched_f1 = cand
                        break

        if matched_f1 is not None:
            consume_p1(matched_f1)
            matched_pairs.append((f2, matched_f1))
        else:
            unmatched_p2.append(f2)
            stats["moved_to_path3"] += 1
            actions.append(
                Action(
                    kind="MOVED_TO_PATH3",
                    src=f2.rel_path,
                    dst=str(path3 / f2.rel_path),
                )
            )

    # Classify matched pairs (Rules 9 & 10)
    moves_within_p2: List[Tuple[FileEntry, FileEntry]] = []
    final_p2_paths: Set[str] = set()

    for f2, f1 in matched_pairs:
        final_p2_paths.add(f1.rel_path)
        same_dir = f2.rel_dir == f1.rel_dir
        same_name = f2.name == f1.name

        if same_dir and same_name:
            stats["unchanged"] += 1
        elif not same_dir and same_name:
            stats["moved_only"] += 1
            moves_within_p2.append((f2, f1))
            actions.append(Action(kind="MOVED_ONLY", src=f2.rel_path, dst=f1.rel_path))
        elif same_dir and not same_name:
            stats["renamed_only"] += 1
            moves_within_p2.append((f2, f1))
            actions.append(Action(kind="RENAMED_ONLY", src=f2.rel_path, dst=f1.rel_path))
        else:
            stats["moved_and_renamed"] += 1
            moves_within_p2.append((f2, f1))
            actions.append(Action(kind="MOVED_AND_RENAMED", src=f2.rel_path, dst=f1.rel_path))

    # Report missing path1 files (Rule 6)
    for rel_p in sorted(unmatched_p1.keys()):
        warnings["missing_from_path1"].append(rel_p)

    # Phase 4: Relative Symlink Resolution (Rule 7 + unmatched path2 symlinks -> path3)
    # Iteratively resolve symlinks pointing to matched files or other valid symlinks
    valid_p1_symlinks: Dict[str, SymlinkEntry] = {}
    unresolved_p1_symlinks: List[SymlinkEntry] = list(p1_rel_links)

    while unresolved_p1_symlinks:
        progressed = False
        next_round: List[SymlinkEntry] = []
        for s in unresolved_p1_symlinks:
            base_dir = os.path.dirname(s.rel_path)
            joined = os.path.join(base_dir, s.target) if base_dir else s.target
            norm_target = os.path.normpath(joined)

            # Check if target resolves inside tree to a matched file or valid symlink
            if not norm_target.startswith("..") and norm_target != "." and (
                norm_target in final_p2_paths or norm_target in valid_p1_symlinks
            ):
                valid_p1_symlinks[s.rel_path] = s
                progressed = True
            else:
                next_round.append(s)
        unresolved_p1_symlinks = next_round
        if not progressed:
            break

    # Remaining unresolved symlinks point to missing/unmatched targets -> warning (Rule 7)
    for s in sorted(unresolved_p1_symlinks, key=lambda x: x.rel_path):
        warnings["missing_symlink_targets"].append({"rel_path": s.rel_path, "target": s.target})

    # Determine which existing path2 relative symlinks stay vs move to path3
    symlinks_to_create: List[SymlinkEntry] = []
    symlinks_to_move_p3: List[SymlinkEntry] = []

    for rel_p, s2 in sorted(p2_rel_links.items()):
        s1 = valid_p1_symlinks.get(rel_p)
        if s1 is not None and s1.target == s2.target:
            stats["symlinks_unchanged"] += 1
        else:
            symlinks_to_move_p3.append(s2)
            stats["symlinks_moved_to_path3"] += 1
            actions.append(
                Action(
                    kind="SYMLINK_MOVED_TO_PATH3",
                    src=s2.rel_path,
                    dst=str(path3 / s2.rel_path),
                    detail=f"target={s2.target}",
                )
            )

    for rel_p, s1 in sorted(valid_p1_symlinks.items()):
        s2 = p2_rel_links.get(rel_p)
        if s2 is not None and s2.target == s1.target:
            continue  # Already exists identically in path2
        symlinks_to_create.append(s1)
        stats["symlinks_created"] += 1
        actions.append(
            Action(
                kind="SYMLINK_CREATED",
                src=s1.rel_path,
                detail=f"-> {s1.target}",
            )
        )

    # Phase 5: Execute filesystem changes (unless --simulate)
    if not simulate:
        # 5.1 Delete duplicates in path2
        for extra in files_to_delete:
            extra.abs_path.unlink()

        # 5.2 Move unmatched files and unmatched relative symlinks from path2 to path3
        for f2 in unmatched_p2:
            dst_path = path3 / f2.rel_path
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(f2.abs_path), str(dst_path))

        for s2 in symlinks_to_move_p3:
            dst_path = path3 / s2.rel_path
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(s2.abs_path), str(dst_path))

        # 5.3 Stage and move/rename matched files in path2 (collision-free)
        if moves_within_p2:
            staging_root = path2 / staging_prefix
            staging_root.mkdir(parents=True, exist_ok=True)
            staged_items: List[Tuple[Path, Path]] = []

            for idx, (f2, f1) in enumerate(moves_within_p2):
                staged_file = staging_root / f"{idx}_{f2.name}"
                os.replace(f2.abs_path, staged_file)
                staged_items.append((staged_file, path2 / f1.rel_path))

            for staged_file, final_dst in staged_items:
                final_dst.parent.mkdir(parents=True, exist_ok=True)
                os.replace(staged_file, final_dst)

            staging_root.rmdir()

        # 5.4 Create relative symlinks in path2
        for s1 in symlinks_to_create:
            link_dst = path2 / s1.rel_path
            link_dst.parent.mkdir(parents=True, exist_ok=True)
            if link_dst.is_symlink() or link_dst.exists():
                link_dst.unlink()
            os.symlink(s1.target, link_dst)

        # 5.5 Prune empty directories left behind in path2 (bottom-up)
        for dirpath, dirnames, filenames in os.walk(path2, topdown=False, followlinks=False):
            current = Path(dirpath)
            if current == path2:
                continue
            try:
                if not any(current.iterdir()):
                    current.rmdir()
            except OSError:
                pass

    return {
        "simulate": simulate,
        "strict_hash": strict_hash,
        "paths": {"path1": str(path1), "path2": str(path2), "path3": str(path3)},
        "actions": [
            {k: v for k, v in {"kind": a.kind, "src": a.src, "dst": a.dst, "detail": a.detail}.items() if v is not None}
            for a in actions
        ],
        "summary": stats,
        "warnings": warnings,
    }


def print_human_report(report: dict) -> None:
    mode_banner = "[SIMULATE MODE - NO CHANGES WRITTEN]" if report["simulate"] else "[EXECUTION COMPLETE]"
    if report.get("strict_hash"):
        mode_banner += " [STRICT-HASH]"

    print(f"=== {mode_banner} ===")

    if not report["actions"]:
        print("No filesystem actions required.")
    else:
        for act in report["actions"]:
            kind = f"[{act['kind']}]"
            line = f"{kind:<25} {act['src']}"
            if "dst" in act:
                line += f" -> {act['dst']}"
            if "detail" in act:
                line += f" ({act['detail']})"
            print(line)
        print()

    s = report["summary"]
    print("=== SUMMARY ===")
    print(f"Moved only:                 {s['moved_only']}")
    print(f"Renamed only:               {s['renamed_only']}")
    print(f"Moved and renamed:          {s['moved_and_renamed']}")
    print(f"Unchanged:                  {s['unchanged']}")
    print(f"Duplicates removed (path2): {s['duplicates_removed_path2']}")
    print(f"Moved to path3:             {s['moved_to_path3']}")
    print(f"Symlinks created:           {s['symlinks_created']}")
    print(f"Symlinks unchanged:         {s['symlinks_unchanged']}")
    print(f"Symlinks moved to path3:    {s['symlinks_moved_to_path3']}")

    w = report["warnings"]
    has_warnings = any(bool(v) for v in w.values())
    print("=== WARNINGS ===")
    if not has_warnings:
        print("None.")
        return

    for dup in w["duplicates_in_path1"]:
        print(f"[WARNING: DUPLICATE IN PATH1] size={dup['size']} sha256={dup['sha256'][:12]}... -> {', '.join(dup['paths'])}")

    for missing in w["missing_from_path1"]:
        print(f"[WARNING: MISSING FROM PATH1] {missing}")

    for link in w["missing_symlink_targets"]:
        print(f"[WARNING: MISSING SYMLINK TARGET] {link['rel_path']} -> {link['target']}")

    for link in w["absolute_symlinks_path1"]:
        print(f"[WARNING: ABSOLUTE SYMLINK IN PATH1] {link['rel_path']} -> {link['target']}")

    for link in w["absolute_symlinks_path2"]:
        print(f"[WARNING: ABSOLUTE SYMLINK IN PATH2] {link['rel_path']} -> {link['target']}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Rearrange --path2 to match --path1 structure and move unmatched items to --path3.\nRun %(prog)s --details to see detailed specifications.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--path1", type=Path, help="Reference directory (read-only)")
    parser.add_argument("--path2", type=Path, help="Target directory to rearrange")
    parser.add_argument("--path3", type=Path, help="Destination directory for unmatched files/symlinks")
    parser.add_argument("--strict-hash", action="store_true", help="Bypass name+size fast matching and match all files by size+SHA256")
    parser.add_argument("--simulate", action="store_true", help="Dry-run mode: print planned actions without modifying disk")
    parser.add_argument("--json", action="store_true", dest="json_output", help="Output full report as JSON")
    parser.add_argument("--details", action="store_true", help="Print detailed specification of rules and exit")

    args = parser.parse_args()
    if args.details:
        print(REQUIREMENTS_DETAILS)
        return

    if not args.path1 or not args.path2 or not args.path3:
        parser.error("the following arguments are required: --path1, --path2, --path3")

    validate_paths(args.path1, args.path2, args.path3)
    report = plan_and_execute(args.path1, args.path2, args.path3, simulate=args.simulate, strict_hash=args.strict_hash)


    if args.json_output:
        print(json.dumps(report, indent=2))
    else:
        print_human_report(report)


if __name__ == "__main__":
    main()
