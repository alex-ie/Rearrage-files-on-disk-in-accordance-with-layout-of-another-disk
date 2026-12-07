#!/usr/bin/env python3
"""rearrange.py — reorganize PATH2 in place so that its layout mirrors PATH1.

PATH1 (reference) is strictly read-only — nothing is ever copied from it.
Files are matched between the trees (fast: name+size; fallback: size+hash),
matched files are moved/renamed into PATH1's layout, content duplicates
inside PATH2 are deleted, unmatched files are quarantined into PATH3 at
their same relative paths, relative symlinks are recreated, and a full
action list + summary + warnings are printed.

Run `python3 rearrange.py --help` for the complete specification.
"""

import argparse
import hashlib
import os
import posixpath
import stat
import sys
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor

CHUNK = 1 << 20


# ---------------------------------------------------------------------------
# path helpers (all "rel" paths are POSIX-style, relative, no leading './')
# ---------------------------------------------------------------------------

def join_rel(d, n):
    return d + '/' + n if d else n


def parent_of(rel):
    i = rel.rfind('/')
    return rel[:i] if i >= 0 else ''


def name_of(rel):
    return rel[rel.rfind('/') + 1:]


def ancestors(rel):
    """Parent dirs of rel, nearest first, up to and including '' (root)."""
    d = parent_of(rel)
    while True:
        yield d
        if d == '':
            return
        d = parent_of(d)


def fmt_rel(rel):
    return rel if rel else '<root>'


def norm_rel(cur_dir, target):
    """Normalize a relative symlink target; None if it escapes the tree."""
    p = posixpath.normpath(posixpath.join(cur_dir, target))
    if p == '.':
        p = ''
    if p == '..' or p.startswith('../'):
        return None
    return p


def ensure_ancestors(rel, existing_dirs, planned):
    """Add missing ancestor dirs of rel to `planned` (a mkdir set)."""
    for a in ancestors(rel):
        if a == '':
            return
        if a in existing_dirs or a in planned:
            return
        planned.add(a)


def human_size(n):
    f = float(n)
    for u in ('B', 'KiB', 'MiB', 'GiB', 'TiB'):
        if f < 1024 or u == 'TiB':
            return '%d %s' % (n, u) if u == 'B' else '%.1f %s' % (f, u)
        f /= 1024.0

def join_paths(recs, limit=6):
    rels = [r.rel for r in recs]
    if len(rels) <= limit:
        return ', '.join(rels)
    return ', '.join(rels[:limit]) + ' ... (+%d more)' % (len(rels) - limit)


def die(msg):
    print('ERROR: %s' % msg, file=sys.stderr)
    sys.exit(1)


# ---------------------------------------------------------------------------
# records and report
# ---------------------------------------------------------------------------

class FileRec:
    __slots__ = ('rel', 'dir', 'name', 'size', 'dev', 'ino')

    def __init__(self, rel, size, dev, ino):
        self.rel = rel
        i = rel.rfind('/')
        self.dir = rel[:i] if i >= 0 else ''
        self.name = rel[i + 1:] if i >= 0 else rel
        self.size = size
        self.dev = dev
        self.ino = ino


class LinkRec:
    __slots__ = ('rel', 'dir', 'name', 'target')

    def __init__(self, rel, target):
        self.rel = rel
        i = rel.rfind('/')
        self.dir = rel[:i] if i >= 0 else ''
        self.name = rel[i + 1:] if i >= 0 else rel
        self.target = target


CAT_ORDER = ['missing-path1', 'path1-duplicate', 'potential-duplicate',
             'duplicate-removed', 'slot-contention', 'ambiguous-match',
             'absolute-link', 'link-missing', 'link-external', 'path3-collision',
             'special-file', 'scan-error', 'exec-error']

CAT_TITLES = {
    'missing-path1':    'MISSING: path1 files with no counterpart in path2 (not copied, path1 is read-only)',
    'path1-duplicate':  'path1 DUPLICATES (identical size+hash; reported only, path1 never modified)',
    'potential-duplicate': 'POTENTIAL duplicates (same size; hash verification '
                           'skipped by --match-mode fast; NOT deleted — run full '
                           'mode to confirm and delete)',
    'duplicate-removed': 'DUPLICATES DELETED from path2 (identical size+hash or hardlinked)',
    'slot-contention':  'CONTESTED slots (several path2 files wanted one path1 location; loser quarantined)',
    'ambiguous-match':  'AMBIGUOUS matches (same name+size in several path1 directories; same-folder rule applied)',
    'absolute-link':    'ABSOLUTE symlinks (never recreated)',
    'link-missing':     'MISSING symlink targets (relative links whose target is not matched/present)',
    'link-external':    'relative symlinks escaping path1 (not recreated)',
    'path3-collision':  'path3 name collisions (moved under a suffixed name)',
    'special-file':     'special files (sockets/fifos/devices) ignored',
    'scan-error':       'scan/read errors',
    'exec-error':       'execution errors (file left in place or step skipped)',
}


class Report:
    def __init__(self):
        self.cats = {}

    def warn(self, cat, msg):
        self.cats.setdefault(cat, []).append(msg)

    def count(self):
        return sum(len(v) for v in self.cats.values())


# ---------------------------------------------------------------------------
# scanning
# ---------------------------------------------------------------------------

def scan_tree(root, rep):
    """Return (files, links, dirs) — dirs is a set of rel dir paths (root excluded)."""
    files, links, dirs = [], [], set()
    stack = ['']
    while stack:
        d = stack.pop()
        ap = os.path.join(root, d) if d else root
        try:
            entries = list(os.scandir(ap))
        except OSError as e:
            rep.warn('scan-error', '%s %s/: %s' % (tag, fmt_rel(d), e))
            continue
        for e in entries:
            r = join_rel(d, e.name)
            try:
                if e.is_symlink():
                    try:
                        t = os.readlink(e.path)
                    except OSError as err:
                        rep.warn('scan-error', '%s %s: cannot read link target: %s' % (tag, r, err))
                        continue
                    links.append(LinkRec(r, t))
                    continue
                st = e.stat(follow_symlinks=False)
                if stat.S_ISDIR(st.st_mode):
                    dirs.add(r)
                    stack.append(r)
                elif stat.S_ISREG(st.st_mode):
                    files.append(FileRec(r, st.st_size, st.st_dev, st.st_ino))
                else:
                    rep.warn('special-file', '%s %s: not a regular file/directory, left untouched' % (tag, r))
            except OSError as err:
                rep.warn('scan-error', '%s %s: %s' % (tag, r, err))
    files.sort(key=lambda f: f.rel)
    links.sort(key=lambda L: L.rel)
    return files, links, dirs


# ---------------------------------------------------------------------------
# hashing
# ---------------------------------------------------------------------------

def hash_file(path, alg):
    try:
        with open(path, 'rb') as f:
            if hasattr(hashlib, 'file_digest'):          # Python 3.11+: optimized path
                return hashlib.file_digest(f, alg).hexdigest()
            h = hashlib.new(alg)
            for b in iter(lambda: f.read(CHUNK), b''):
                h.update(b)
            return h.hexdigest()
    except OSError:
        return None


class Hasher:
    """Content hashes cached per (tree, st_dev, st_ino) — hardlinks hash once."""

    def __init__(self, alg, threads, roots, rep):
        self.alg = alg
        self.threads = max(1, threads)
        self.roots = roots
        self.rep = rep
        self.cache = {}

    def precompute(self, tree, recs):
        jobs = []
        seen = set()
        for rec in recs:
            k = (tree, rec.dev, rec.ino)
            if k in self.cache or k in seen:
                continue
            seen.add(k)
            jobs.append((k, rec, os.path.join(self.roots[tree], rec.rel)))
        if not jobs:
            return
        paths = [j[2] for j in jobs]
        if self.threads > 1 and len(jobs) > 1:
            with ThreadPoolExecutor(max_workers=self.threads) as ex:
                results = list(ex.map(lambda p: hash_file(p, self.alg), paths))
        else:
            results = [hash_file(p, self.alg) for p in paths]
        for (k, rec, _), h in zip(jobs, results):
            self.cache[k] = h
            if h is None:
                self.rep.warn('scan-error', '%s %s: file unreadable, hash skipped' % (tree, rec.rel))

    def get(self, tree, rec):
        k = (tree, rec.dev, rec.ino)
        if k not in self.cache:
            self.cache[k] = hash_file(os.path.join(self.roots[tree], rec.rel), self.alg)
        return self.cache[k]


# ---------------------------------------------------------------------------
# matching / dedup / contention
# ---------------------------------------------------------------------------

def detect_path1_duplicates(p1files, hasher, rep, fast):
    """Requirement 4: duplicates in path1 -> warnings only.
    fast: hardlink sets only (exact); same-size collisions reported as
    potential duplicates, unverified."""
    by_size = defaultdict(list)
    for f in p1files:
        by_size[f.size].append(f)
    if not fast:
        hasher.precompute('p1', [m for ms in by_size.values() if len(ms) > 1 for m in ms])
    groups, member_of = [], {}
    for size in sorted(by_size):
        members = by_size[size]
        if len(members) < 2:
            continue
        by_ino = defaultdict(list)
        for m in members:
            by_ino[(m.dev, m.ino)].append(m)
        if fast:
            for ms in by_ino.values():
                if len(ms) > 1:
                    grp = sorted(ms, key=lambda x: x.rel)
                    idx = len(groups)
                    groups.append((size, None, grp))
                    for r in grp:
                        member_of[r.rel] = idx
                    rep.warn('path1-duplicate',
                             'size=%s [hardlink set, no hashing in fast mode]: %s'
                             % (human_size(size), join_paths(grp)))
            distinct = [ms[0] for ms in by_ino.values()]
            if len(distinct) > 1:
                rep.warn('potential-duplicate',
                         'path1: size=%s shared by %d files (would be hash-verified '
                         'in full mode): %s' % (human_size(size), len(distinct),
                                                join_paths(distinct)))
            continue
        by_hash = defaultdict(list)
        for ino, ms in by_ino.items():
            h = hasher.get('p1', ms[0])
            if h is not None:
                by_hash[h].extend(ms)
        for h, grp in by_hash.items():
            if len(grp) > 1:
                idx = len(groups)
                groups.append((size, h, grp))
                for r in grp:
                    member_of[r.rel] = idx
                rep.warn('path1-duplicate',
                         'size=%s hash=%s: %s' % (human_size(size), h[:16],
                                                  ', '.join(r.rel for r in grp)))
    return groups, member_of


def build_p2_groups(p2files, hasher, rep, fast):
    """Content-identical groups in path2.
    full/strict: size-collision groups verified by hash (+ hardlink shortcut).
    fast: NO hashing - only hardlink (same-inode) groups are exact; groups of
    same-size files with distinct inodes are reported as potential duplicates
    and are NOT deleted."""
    by_size = defaultdict(list)
    for f in p2files:
        by_size[f.size].append(f)
    if not fast:
        hasher.precompute('p2', [m for ms in by_size.values() if len(ms) > 1 for m in ms])
    groups = []
    for size in sorted(by_size):
        members = by_size[size]
        if len(members) < 2:
            continue
        by_ino = defaultdict(list)
        for m in members:
            by_ino[(m.dev, m.ino)].append(m)
        if fast:
            for ms in by_ino.values():                 # hardlinks: proven, no hash
                if len(ms) > 1:
                    groups.append(sorted(ms, key=lambda x: x.rel))
            distinct = [ms[0] for ms in by_ino.values()]
            if len(distinct) > 1:
                rep.warn('potential-duplicate',
                         'path2: size=%s shared by %d files, unverified in fast '
                         'mode and NOT deleted (run full mode to confirm): %s'
                         % (human_size(size), len(distinct), join_paths(distinct)))
            continue
        by_hash = defaultdict(list)
        for ino, ms in by_ino.items():
            h = hasher.get('p2', ms[0])
            if h is not None:
                by_hash[h].extend(ms)
        for h, grp in by_hash.items():
            if len(grp) > 1:
                groups.append(sorted(grp, key=lambda x: x.rel))
    return groups


def do_matching(p2files, p1files, mode, hasher, rep):
    """Matching modes:
      'fast'   - tier 1 only: unique name+size; non-unique -> unmatched (path3).
      'full'   - tier 1 (unique name+size), then tier 2 (size+hash) for
                 anything that does not uniquely match.
      'strict' - tier 2 only (--strict-hash): everything by size+hash.
    Returns (desire: p2rel -> p1rel, fb_files: p2 rels matched by tier 2)."""
    p1_by_ns = defaultdict(list)
    p1_by_size = defaultdict(list)
    for f in p1files:
        p1_by_ns[(f.name, f.size)].append(f)
        p1_by_size[f.size].append(f)
    for lst in p1_by_ns.values():
        lst.sort(key=lambda x: x.rel)
    for lst in p1_by_size.values():
        lst.sort(key=lambda x: x.rel)

    desire, fb_files = {}, set()

    if mode == 'fast':
        need_fb = []                                # no hash tier -> no matching hashes
    elif mode == 'strict':
        need_fb = list(p2files)
    else:                                           # full
        need_fb = [f for f in p2files
                   if len(p1_by_ns.get((f.name, f.size), ())) != 1]
    if need_fb:
        sizes = set(f.size for f in need_fb)
        hasher.precompute('p2', need_fb)
        hasher.precompute('p1', [c for c in p1files if c.size in sizes])

    for f in p2files:
        cands = [] if mode == 'strict' else p1_by_ns.get((f.name, f.size), [])
        if mode == 'full' and len(cands) == 1:      # tier 1: unique name+size
            desire[f.rel] = cands[0].rel
            continue
        if mode == 'fast':
            if len(cands) == 1:
                desire[f.rel] = cands[0].rel
            elif len(cands) > 1:
                rep.warn('ambiguous-match',
                         '%s: %d name+size candidates in path1; no hash tier in '
                         '--match-mode fast, file goes to path3' % (f.rel, len(cands)))
            continue
        # tier 2 ('full' for 0/several candidates, 'strict' always)
        h = hasher.get('p2', f)
        if h is None:
            continue                                # unreadable -> unmatched
        cands = [c for c in p1_by_size.get(f.size, [])
                 if hasher.get('p1', c) == h]
        if not cands:
            continue
        fb_files.add(f.rel)
        if len(cands) > 1:                          # genuine path1 duplicates
            rep.warn('ambiguous-match',
                     '%s: %d identical (size+hash) candidates in path1, chose %s'
                     % (f.rel, len(cands), cands[0].rel))
        same = [c for c in cands if c.dir == f.dir]
        desire[f.rel] = min(same or cands, key=lambda c: c.rel).rel
    return desire, fb_files


def dedup(groups, desire, rep):
    """Requirement 3 + hardlink policy: keep best copy, delete the rest."""
    deleted = {}                                  # rel -> (kept_rel, size, note)

    def quality(rel):
        t = desire.get(rel)
        if t is None:
            return (5, rel)
        if t == rel:
            return (0, rel)                       # in place
        if parent_of(t) == parent_of(rel):
            return (1, rel)                       # renamed only
        if name_of(t) == name_of(rel):
            return (2, rel)                       # moved only
        return (3, rel)

    for grp in groups:
        keep = min((r.rel for r in grp), key=quality)
        inos = set((r.dev, r.ino) for r in grp)
        note = ' [hardlink set: %d paths, %d inode(s)]' % (len(grp), len(inos)) \
            if len(inos) < len(grp) else ''
        for r in grp:
            if r.rel == keep:
                continue
            deleted[r.rel] = (keep, r.size, note)
            desire.pop(r.rel, None)
            rep.warn('duplicate-removed',
                     '%s — identical content to %s%s; deleted' % (r.rel, keep, note))
    return deleted


def resolve_contention(desire, rep):
    claims = defaultdict(list)
    for fr, t in desire.items():
        claims[t].append(fr)
    matches = {}
    for t in sorted(claims):
        frs = sorted(claims[t])
        if len(frs) == 1:
            matches[frs[0]] = t
            continue
        tdir = parent_of(t)
        same = [fr for fr in frs if parent_of(fr) == tdir]
        winner = min(same or frs)
        matches[winner] = t
        rep.warn('slot-contention',
                 'path1 %s claimed by %s; kept %s, the rest go to path3'
                 % (t, ', '.join(frs), winner))
    return matches


# ---------------------------------------------------------------------------
# plan
# ---------------------------------------------------------------------------

class MoveOp:
    __slots__ = ('src', 'cur_src', 'dst2', 'label')

    def __init__(self, src, dst2, label):
        self.src = src
        self.cur_src = src
        self.dst2 = dst2
        self.label = label


class QuarOp:
    __slots__ = ('src', 'cur_src', 'dst3')

    def __init__(self, src, dst3):
        self.src = src
        self.cur_src = src          # execution may stage/rename the path; src stays original
        self.dst3 = dst3


class Plan:
    def __init__(self):
        self.deletes = []        # (rel, kept_ref, size, note)
        self.link_deletes = []   # (rel, target)
        self.mkdirs2 = set()
        self.mkdirs3 = set()
        self.moves = []          # [MoveOp]
        self.in_place = []       # (rel, p1rel)
        self.quarantines = []    # [QuarOp]
        self.link_ops = []       # (rel, 'create'|'replace', newtarget, oldtarget|None)
        self.link_kept = []      # (rel, target)
        self.rmdirs = []         # empty dirs to remove, deepest first


def quarantine_dst(p3root, f, hasher, rep, verify=True):
    dst = f.rel
    while True:
        ap = os.path.join(p3root, dst)
        if not os.path.lexists(ap):
            return dst, 'move'
        try:
            st = os.stat(ap)
        except OSError:
            st = None
        if verify and st is not None and stat.S_ISREG(st.st_mode) \
                and st.st_size == f.size:
            h3 = hash_file(ap, hasher.alg)
            h2 = hasher.get('p2', f)
            if h3 is not None and h2 is not None and h3 == h2:
                rep.warn('duplicate-removed',
                         '%s — identical file already in path3 as %s; deleted'
                         % (f.rel, dst))
                return dst, 'delete-dup'
        d = parent_of(f.rel)
        stem, ext = os.path.splitext(name_of(f.rel))
        n = 1
        while True:
            cand = join_rel(d, '%s (%d)%s' % (stem, n, ext))
            if not os.path.lexists(os.path.join(p3root, cand)):
                rep.warn('path3-collision',
                         '%s -> %s (name already occupied in path3)' % (f.rel, cand))
                return cand, 'move'
            n += 1


def link_pass(plan, p1links, p2links, p2dirs, p1files_by_rel, matched_targets,
              args, rep):
    """Decide which relative symlinks of path1 are recreated in path2 and
    which path2 symlinks are deleted.  Returns set of dir-link target dirs
    that must be exempt from empty-dir pruning."""
    p1links_by_rel = {L.rel: L for L in p1links}
    p2links_by_rel = {L.rel: L for L in p2links}
    memo = {}
    exempt = set()

    def dir_exists(d):
        return d == '' or d in p2dirs or d in plan.mkdirs2

    def resolve(L0):
        chain, seen, cur = [], set(), L0
        term = None                            # (ok, kind, reason, final)
        while True:
            if cur.rel in memo:
                term = memo[cur.rel]
                break
            chain.append(cur)
            if cur.rel in seen:
                term = (False, None, 'symlink loop at %s' % fmt_rel(cur.rel), None)
                break
            seen.add(cur.rel)
            t = cur.target
            if t.startswith('/'):
                term = (False, 'abs', 'absolute target', t)
                break
            n = norm_rel(cur.dir, t)
            if n is None:
                term = (False, 'external', 'relative target %r escapes path1' % t, None)
                break
            nxt = p1links_by_rel.get(n)
            if nxt is not None:
                if nxt is cur:
                    term = (False, None, 'symlink loop at %s' % fmt_rel(n), None)
                    break
                cur = nxt
                continue
            if n in p1files_by_rel:
                term = ((True, 'file', '', n) if n in matched_targets else
                        (False, None, 'target file %s has no matched file in path2'
                         % fmt_rel(n), None))
                break
            if dir_exists(n):
                term = (True, 'dir', '', n)
                break
            term = (False, None, 'target %s does not exist in path2' % fmt_rel(n), None)
            break
        if term[0]:
            for m in chain:
                memo[m.rel] = term
        else:
            for m in chain[:-1]:
                memo[m.rel] = (False, None,
                               'chain broken (%s: %s)' % (chain[-1].rel, term[2]), None)
            if chain:
                memo[chain[-1].rel] = term

    # fixpoint: creating links may create dirs that other dir-links need
    for _ in range(16):
        before = len(plan.mkdirs2)
        memo.clear()
        for L in p1links:
            if L.rel not in memo:
                resolve(L)
        for L in p1links:
            st = memo.get(L.rel)
            if st and st[0]:
                ensure_ancestors(L.rel, p2dirs, plan.mkdirs2)
        if len(plan.mkdirs2) == before:
            break

    for L in p1links:
        st = memo[L.rel]
        if st[0]:
            if L.rel in p2links_by_rel:
                old = p2links_by_rel[L.rel].target
                if old == L.target:
                    plan.link_kept.append((L.rel, L.target))
                else:
                    plan.link_ops.append((L.rel, 'replace', L.target, old))
            else:
                plan.link_ops.append((L.rel, 'create', L.target, None))
            if st[1] == 'dir':
                exempt.add(st[3])              # keep target dir even if empty
        elif st[1] == 'abs':
            rep.warn('absolute-link', 'path1 %s -> %s' % (L.rel, st[3]))
        elif st[1] == 'external':
            rep.warn('link-external', 'path1 %s: %s' % (L.rel, st[2]))
        else:
            rep.warn('link-missing', 'path1 %s: %s' % (L.rel, st[2]))

    # path2 symlinks: keep/replaced where path1 has a counterpart (handled
    # above); relative strays deleted; absolute strays kept and warned (req 8)
    # unless their path is required by the path1 layout.
    needed = set(op.dst2 for op in plan.moves) | set(plan.mkdirs2)
    for L2 in p2links:
        if L2.target.startswith('/'):
            rep.warn('absolute-link', 'path2 %s -> %s' % (L2.rel, L2.target))
            if L2.rel in needed:
                rep.warn('absolute-link',
                         'path2 %s -> %s [DELETED: its path is required by the '
                         'path1 layout (matched-file destination or needed '
                         'directory)]' % (L2.rel, L2.target))
                plan.link_deletes.append((L2.rel, L2.target))
            # otherwise: kept in place, warning only
        elif L2.rel not in p1links_by_rel:
            plan.link_deletes.append((L2.rel, L2.target))
        # else: relative link with a path1 counterpart -> kept/replaced above

    return exempt


def compute_prune(plan, p2files, p2links, p2dirs, exempt):
    """Empty dirs left in path2 are removed (root and link-target dirs kept)."""
    occ = defaultdict(int)
    for f in p2files:
        occ[parent_of(f.rel)] += 1
    for L in p2links:
        occ[parent_of(L.rel)] += 1
    for d in p2dirs:
        occ[parent_of(d)] += 1
    for rel, _k, _s, _n in plan.deletes:
        occ[parent_of(rel)] -= 1
    for rel, _t in plan.link_deletes:
        occ[parent_of(rel)] -= 1
    for q in plan.quarantines:
        occ[parent_of(q.src)] -= 1
    for op in plan.moves:
        occ[parent_of(op.src)] -= 1
        occ[parent_of(op.dst2)] += 1
    for rel, kind, _n, _o in plan.link_ops:
        if kind == 'create':
            occ[parent_of(rel)] += 1
    for d in plan.mkdirs2:
        occ[parent_of(d)] += 1

    alldirs = p2dirs | set(plan.mkdirs2)
    children = defaultdict(list)
    for d in alldirs:
        if d:
            children[parent_of(d)].append(d)
    survive = set()
    for d in sorted(alldirs, key=lambda x: (x.count('/'), x), reverse=True):
        if d == '' or d in exempt or occ.get(d, 0) > 0 \
                or any(c in survive for c in children[d]):
            survive.add(d)
    plan.rmdirs = sorted((d for d in alldirs if d not in survive),
                         key=lambda x: (x.count('/'), x), reverse=True)


# ---------------------------------------------------------------------------
# printing
# ---------------------------------------------------------------------------

def print_plan(plan):
    print('--- actions (simulation — nothing was modified) ' + '-' * 26)
    for d in sorted(plan.mkdirs2):
        print('  [mkdir]        path2:%s' % fmt_rel(d))
    for d in sorted(plan.mkdirs3):
        print('  [mkdir]        path3:%s' % fmt_rel(d))
    for rel, kept, _s, note in plan.deletes:
        print('  [delete]       %s (duplicate of %s)%s' % (rel, kept, note))
    for rel, t in plan.link_deletes:
        print('  [delete-link]  %s -> %s (not part of the path1 symlink layout)' % (rel, t))
    for op in plan.moves:
        print('  [%s] %s -> %s' % (op.label.replace(' ', '-'), op.src, op.dst2))
    for rel, t in plan.in_place:
        print('  [in-place]     %s (already at its path1 location)' % rel)
    for q in plan.quarantines:
        print('  [quarantine]   %s -> path3:%s' % (q.src, q.dst3))
    for rel, kind, newt, oldt in plan.link_ops:
        extra = ' (was %s)' % oldt if oldt else ''
        print('  [link-%s]   %s -> %s%s' % (kind, rel, newt, extra))
    for rel, t in plan.link_kept:
        print('  [link-keep]    %s -> %s (already identical)' % (rel, t))
    for d in plan.rmdirs:
        print('  [rmdir]        path2:%s (left empty)' % fmt_rel(d))


def print_summary(args, p1files, p2files, matches, fb_files, plan, rep, freed):
    mo = sum(1 for op in plan.moves if op.label == 'moved only')
    rn = sum(1 for op in plan.moves if op.label == 'renamed only')
    mr = sum(1 for op in plan.moves if op.label == 'moved and renamed')
    fb = len(set(matches) & fb_files)
    print('--- summary ' + '-' * 62)
    missing = len(rep.cats.get('missing-path1', []))
    print('  path1 files            : %d  (matched %d, missing %d)'
          % (len(p1files), len(matches), missing))
    print('  path2 files            : %d' % len(p2files))
    print('    matched              : %d  (by name+size: %d, by size+hash: %d)'
          % (len(matches), len(matches) - fb, fb))
    print('      moved only         : %d' % mo)
    print('      renamed only       : %d' % rn)
    print('      moved and renamed  : %d' % mr)
    print('      in place           : %d' % len(plan.in_place))
    print('    duplicates deleted   : %d  (%s freed)'
          % (len(plan.deletes), human_size(freed)))
    if args.match_mode == 'fast':
        print('    potential duplicates : %d group(s) reported (fast mode: unverified)'
              % len(rep.cats.get('potential-duplicate', [])))
    print('    quarantined to path3 : %d' % len(plan.quarantines))
    print('  symlinks               : created %d, replaced %d, kept %d, removed %d'
          % (sum(1 for o in plan.link_ops if o[1] == 'create'),
             sum(1 for o in plan.link_ops if o[1] == 'replace'),
             len(plan.link_kept), len(plan.link_deletes)))
    print('  directories            : created %d, pruned %d'
          % (len(plan.mkdirs2), len(plan.rmdirs)))
    print('  warnings               : %d' % rep.count())


def print_warnings(rep):
    if not rep.cats:
        return
    print('--- warnings ' + '-' * 62)
    cats = [c for c in CAT_ORDER if c in rep.cats] + \
           [c for c in rep.cats if c not in CAT_ORDER]
    for c in cats:
        msgs = rep.cats[c]
        print('  [%s] %s' % (c, CAT_TITLES.get(c, c)))
        for m in msgs:
            print('    - %s' % m)


# ---------------------------------------------------------------------------
# execution (real mode)
# ---------------------------------------------------------------------------

def execute_plan(plan, args, p2files, p2links, hasher, rep, counts):
    p2, p3 = args.path2, args.path3
    recs = {f.rel: f for f in p2files}

    def P2(rel):
        return os.path.join(p2, rel) if rel else p2

    def P3(rel):
        return os.path.join(p3, rel) if rel else p3

    def act(kind, text):
        if not args.quiet:
            print('  [%s] %s' % (kind, text))

    # 1. deletions (duplicates, hardlink extras, stale path2 symlinks)
    for rel, kept, size, note in plan.deletes:
        try:
            os.unlink(P2(rel))
            counts['freed'] += size
            act('delete', '%s (duplicate of %s)%s' % (rel, kept, note))
        except OSError as e:
            rep.warn('exec-error', 'delete %s: %s' % (rel, e))
    for rel, t in plan.link_deletes:
        try:
            os.unlink(P2(rel))
            act('delete-link', '%s -> %s (not part of the path1 symlink layout)' % (rel, t))
        except OSError as e:
            rep.warn('exec-error', 'delete link %s: %s' % (rel, e))

    # 2. directories
    os.makedirs(p3, exist_ok=True)
    for d in sorted(plan.mkdirs2):
        try:
            os.makedirs(P2(d), exist_ok=True)
            act('mkdir', 'path2:%s' % fmt_rel(d))
        except OSError as e:
            rep.warn('exec-error', 'mkdir path2:%s: %s' % (fmt_rel(d), e))
    for d in sorted(plan.mkdirs3):
        try:
            os.makedirs(P3(d), exist_ok=True)
        except OSError as e:
            rep.warn('exec-error', 'mkdir path3:%s: %s' % (fmt_rel(d), e))

    # 3. moves (topological order; cycle -> stage through a temp name)
    occ = set(f.rel for f in p2files) | set(L.rel for L in p2links)
    occ -= set(d[0] for d in plan.deletes)
    occ -= set(d[0] for d in plan.link_deletes)
    pending = deque(list(plan.moves) + list(plan.quarantines))
    limit = len(pending) + 5
    staged = 0
    while pending:
        progressed = False
        for op in list(pending):
            if isinstance(op, QuarOp):
                dst_rel, action = quarantine_dst(p3, recs[op.src], hasher, rep, verify=(args.match_mode != 'fast'))
                if action == 'delete-dup':
                    try:
                        os.unlink(P2(op.cur_src))
                        counts['freed'] += recs[op.src].size
                        act('delete', '%s (identical file already in path3 as %s)'
                            % (op.src, dst_rel))
                    except OSError as e:
                        rep.warn('exec-error', 'delete %s: %s' % (op.src, e))
                else:
                    try:
                        os.rename(P2(op.cur_src), P3(dst_rel))
                        act('quarantine', '%s -> path3:%s' % (op.src, dst_rel))
                    except OSError as e:
                        rep.warn('exec-error', 'quarantine %s: %s' % (op.src, e))
                occ.discard(op.cur_src)
                pending.remove(op)
                progressed = True
                continue
            if op.dst2 in occ:
                continue                       # wait: occupant moves away first
            if os.path.lexists(P2(op.dst2)):
                rep.warn('exec-error',
                         'move %s -> %s: destination unexpectedly occupied; left at %s'
                         % (op.src, op.dst2, op.cur_src))
                pending.remove(op)
                progressed = True
                continue
            try:
                os.rename(P2(op.cur_src), P2(op.dst2))
                act(op.label, '%s -> %s' % (op.src, op.dst2))
                occ.discard(op.cur_src)
                occ.add(op.dst2)
            except OSError as e:
                rep.warn('exec-error', 'move %s -> %s: %s (left at %s)'
                         % (op.src, op.dst2, e, op.cur_src))
            pending.remove(op)
            progressed = True
        if pending and not progressed:         # cycle: stage one file aside
            op = pending[0]
            n = 0
            while True:
                cand = '%s.rearrange-tmp%d' % (op.cur_src, n)
                if cand not in occ and not os.path.lexists(P2(cand)):
                    break
                n += 1
            try:
                os.rename(P2(op.cur_src), P2(cand))
                occ.discard(op.cur_src)
                occ.add(cand)
                op.cur_src = cand
                staged += 1
                if staged > limit:
                    rep.warn('exec-error',
                             'move ordering did not converge; %d file(s) left staged'
                             % len(pending))
                    break
            except OSError as e:
                rep.warn('exec-error', 'staging %s: %s' % (op.cur_src, e))
                pending.remove(op)

    # 4. symlinks
    for rel, kind, newt, oldt in plan.link_ops:
        try:
            if kind == 'replace':
                os.unlink(P2(rel))
            os.symlink(newt, P2(rel))
            act('link', '%s -> %s (%s)' % (rel, newt,
                'replaced %s' % oldt if oldt else 'created'))
        except OSError as e:
            rep.warn('exec-error', 'symlink %s -> %s: %s' % (rel, newt, e))

    # 5. prune empty directories (deepest first)
    for d in plan.rmdirs:
        try:
            os.rmdir(P2(d))
            act('rmdir', 'path2:%s (left empty)' % fmt_rel(d))
        except OSError as e:
            rep.warn('exec-error', 'rmdir %s: %s' % (fmt_rel(d), e))


# ---------------------------------------------------------------------------
# validation and CLI
# ---------------------------------------------------------------------------

def validate(args):
    for p, what in ((args.path1, 'path1'), (args.path2, 'path2')):
        if not os.path.isdir(p):
            die('%s (%s) does not exist or is not a directory' % (what, p))
    r1, r2, r3 = (os.path.realpath(args.path1), os.path.realpath(args.path2),
                  os.path.realpath(args.path3))
    if r1 == r2:
        die('path1 and path2 must be different directories')

    def under(a, b):
        return b == a or b.startswith(a + os.sep)

    if under(r1, r2) or under(r2, r1):
        die('path1 and path2 must not be nested inside each other')
    if under(r1, r3) or under(r3, r1):
        die('path3 must be outside path1 (path1 is read-only)')
    if under(r2, r3) or under(r3, r2):
        die('path3 must be outside path2')
    if os.path.exists(r3) and not os.path.isdir(r3):
        die('path3 (%s) exists and is not a directory' % args.path3)
    if os.path.exists(r3):
        probe = r3
    else:
        probe = os.path.dirname(r3)
        while probe != os.path.dirname(probe) and not os.path.exists(probe):
            probe = os.path.dirname(probe)
        print('NOTE: path3 %s does not exist yet; it will be created '
              '(filesystem of %s)' % (args.path3, probe))
    dev2, dev3 = os.stat(r2).st_dev, os.stat(probe).st_dev
    if dev2 != dev3:
        die('path2 and path3 are on different filesystems (st_dev %s vs %s); '
            'this tool only performs same-filesystem renames' % (dev2, dev3))


SPEC = '''
SPECIFICATION
  PATH1 is the reference tree and is strictly READ-ONLY: nothing is ever
  copied from it or written to it.  PATH2 is restructured in place to mirror
  PATH1's layout.  PATH3 receives PATH2 files that have no counterpart in
  PATH1 (quarantine), at the same relative paths they had in PATH2.

  Matching (--match-mode fast | full/slow [default] | --strict-hash)
    * full (default), two tiers:
        tier 1 (fast): a PATH2 file matches when exactly ONE PATH1 file has
          the same name+size.  A non-unique name+size result is not resolved
          by preference — it falls through to tier 2 so content decides.
        tier 2 (fallback): size+content-hash against all PATH1 files of the
          same size.
    * fast, one tier: unique name+size only, no hashing for matching.
      Non-unique name+size hits are NOT resolved by preference (content
      cannot be checked) — they are reported and quarantined to PATH3.
      Duplicate detection (size+hash, req 3/4) still runs as always.
    * --strict-hash, one tier: everything is matched by size+content-hash;
      the name+size tier is skipped entirely.  Slot contention cannot occur
      in this mode (equal content is collapsed as duplicates first).
    * --strict-hash combined with --match-mode fast is an error.
    * several identical (size+hash) PATH1 candidates (full/strict) are PATH1
      duplicates: the same-directory candidate wins, else first (sorted);
      an 'ambiguous-match' warning is emitted.
    * several PATH2 files claiming one PATH1 slot (default mode: same
      name+size but different content): same-directory rule, then first
      (sorted); losers are quarantined to PATH3.

  Duplicates
    * PATH2 files with identical size+hash (or shared inode / hardlinks) are
      collapsed: the best copy is kept (matched > in place > same dir >
      first sorted), the rest are DELETED and reported as warnings.
    * PATH1 duplicates (size+hash, hardlinks) are reported as warnings only.
    * --match-mode fast performs NO hash computation at all: duplicates are
      detected only via shared inodes (hardlinks — exact, extras deleted);
      same-size files with distinct inodes are reported as
      'potential-duplicate' warnings and are NOT deleted; an identical file
      already in path3 is not hash-compared (treated as a name collision).
      Fast mode is a preview: run full/strict for verified duplicate
      deletion.  Warnings still report every would-be collision/deletion.

  Files
    * matched PATH2 files are moved/renamed to the PATH1 relative location
      and name; reported as "moved only" / "renamed only" / "moved and
      renamed" / "in place".
    * PATH1 files with no PATH2 counterpart are reported as "missing"
      warnings; they are never copied.
    * unmatched PATH2 files are moved to PATH3 at their same relative path
      (name collisions in PATH3 get " (n)" suffixes; if PATH3 already holds
      an identical file, the PATH2 copy is deleted as a duplicate).
    * empty directories left in PATH2 are deleted at the end.  PATH1's
      directory skeleton is NOT recreated; directories are created only
      where matched files or recreated symlinks need them.  Directories
      that are targets of recreated directory symlinks are kept even when
      empty.

  Symlinks
    * relative symlinks in PATH1 are recreated in PATH2 at the same relative
      path with the same target string, provided the link chain resolves to
      a MATCHED file, or to a directory that exists in PATH2 after the
      rearrangement.  Otherwise they are reported as "missing" warnings.
    * symlink chains are recreated when the whole chain resolves.
    * absolute symlinks in PATH1 and PATH2 are reported as warnings and are
      never recreated.  Relative links escaping PATH1 are also reported.
    * relative symlinks in PATH2 that have no counterpart in PATH1 are
      deleted; absolute symlinks in PATH2 are KEPT in place and reported as
      warnings (req 8) — unless their path is required by PATH1's layout
      (matched-file destination or a directory that must exist), in which
      case they are removed and the warning states why.

  Hard links
    * hardlink groups inside PATH2 count as duplicates: one copy is kept,
      extras deleted, the group reported as a warning.

  Safety
    * path1, path2, path3 must be distinct and non-nested.
    * path2 and path3 must be on the same filesystem (verified before any
      change; all moves are plain renames — no data is copied or re-read
      except for hashing).
    * real mode asks for confirmation unless --yes; non-interactive runs
      require --yes.
    * --simulate prints every action and the summary without touching disk.

  Exit codes: 0 = success without warnings, 2 = success with warnings,
              1 = fatal error (nothing was modified).

EXAMPLES
  python3 rearrange_tree.py --path1 /ref --path2 /work --path3 /q --simulate
  python3 rearrange_tree.py --path1 /ref --path2 /work --path3 /q -n --match-mode fast
  python3 rearrange_tree.py --path1 /ref --path2 /work --path3 /q -n --strict-hash
  python3 rearrange_tree.py --path1 /ref --path2 /work --path3 /q --yes
'''


def parse_args(argv):
    p = argparse.ArgumentParser(
        prog='rearrange.py',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description='Rearrange PATH2 in place so its layout mirrors PATH1 '
                    '(matched by name+size, optionally by size+hash). '
                    'See SPECIFICATION below.',
        epilog=SPEC)


    p.add_argument('--path1', required=True, metavar='PATH',
                   help='reference tree (read-only; defines the target layout)')
    p.add_argument('--path2', required=True, metavar='PATH',
                   help='tree to be rearranged in place')
    p.add_argument('--path3', required=True, metavar='PATH',
                   help='quarantine dir for unmatched path2 files '
                        '(same filesystem as path2)')
    p.add_argument('--match-mode', choices=('fast', 'full', 'slow'), default='full',
                   help='fast = unique name+size only and NO hashing at all '
                        '(duplicates only via hardlinks; same-size collisions are '
                        'reported as potential and NOT deleted; non-unique name+size '
                        'goes to path3); full/slow = two-tier with size+hash '
                        '(default: %(default)s)')
    p.add_argument('--strict-hash', action='store_true',
                   help='size+content-hash matching only; the name+size tier is '
                        'skipped entirely (incompatible with --match-mode fast)')
    p.add_argument('-n', '--simulate', '--dry-run', dest='simulate',
                   action='store_true',
                   help='print all actions and the summary without touching disk')
    p.add_argument('--hash-alg', choices=('sha256', 'blake2b', 'sha1', 'md5'),
                   default='sha256', help='hash algorithm for duplicate/hash matching (default: %(default)s))')
    p.add_argument('--threads', type=int, default=min(8, os.cpu_count() or 1),
                   help='parallel hashing threads (default: min(8, cpus))')
    p.add_argument('-y', '--yes', action='store_true',
                   help='real mode: skip the confirmation prompt (required when '
                        'stdin is not a terminal)')
    p.add_argument('-q', '--quiet', action='store_true',
                   help='suppress the action list (summary and warnings still print)')
    a = p.parse_args(argv)
    a.match_mode = 'full' if a.match_mode in ('full', 'slow') else 'fast'

    if a.strict_hash:
        if a.match_mode == 'fast':
            die('--strict-hash is incompatible with --match-mode fast: '
                    'fast has no hash tier, strict-hash has no name tier')
        a.match_mode = 'strict'
    else:
        a.match_mode = 'full' if a.match_mode == 'slow' else a.match_mode
 
    return a


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def main(argv=None):
    args = parse_args(argv)
    rep = Report()
    validate(args)

    p1files, p1links, p1dirs = scan_tree(args.path1, rep)
    p2files, p2links, p2dirs = scan_tree(args.path2, rep)
    hasher = Hasher(args.hash_alg, args.threads,
                    {'p1': args.path1, 'p2': args.path2}, rep)


    fast = args.match_mode == 'fast'                                   # near the top
    p1_dup_groups, _dup_member = detect_path1_duplicates(p1files, hasher, rep, fast)
    groups = build_p2_groups(p2files, hasher, rep, fast)

    desire, fb_files = do_matching(p2files, p1files, args.match_mode,
                                   hasher, rep)            # req 1
    deleted = dedup(groups, desire, rep)                   # req 3 + hardlinks
    matches = resolve_contention(desire, rep)              # req 6 lives below

    # requirement 6: path1 files with no counterpart -> "missing" warnings
    matched_targets = set(matches.values())
    suppressed = set()
    for _size, _h, grp in p1_dup_groups:
        # if one copy of a path1 duplicate group got filled, don't also report
        # its identical siblings as "missing" — the path1-duplicate warning
        # already covers them
        if any(r.rel in matched_targets for r in grp):
            suppressed.update(r.rel for r in grp if r.rel not in matched_targets)
    for f in p1files:
        if f.rel not in matched_targets and f.rel not in suppressed:
            rep.warn('missing-path1',
                     '%s (%s) — no counterpart in path2; not copied (path1 is read-only)'
                     % (f.rel, human_size(f.size)))

    plan = Plan()
    # moves (req 9/10), labels, quarantine list (req 5)
    for fr in sorted(matches):
        t = matches[fr]
        if fr == t:
            plan.in_place.append((fr, t))
            continue
        if parent_of(fr) == parent_of(t):
            label = 'renamed only'
        elif name_of(fr) == name_of(t):
            label = 'moved only'
        else:
            label = 'moved and renamed'
        plan.moves.append(MoveOp(fr, t, label))
        ensure_ancestors(t, p2dirs, plan.mkdirs2)
    for f in p2files:
        if f.rel in matches or f.rel in deleted:
            continue
        if args.simulate:
            dst, action = quarantine_dst(args.path3, f, hasher, rep, verify=not fast)
            if action == 'delete-dup':
                plan.deletes.append((f.rel, 'path3:' + dst, f.size,
                                     ' [identical file already in path3]'))
                continue
        else:
            dst = f.rel
        plan.quarantines.append(QuarOp(f.rel, dst))
        ensure_ancestors(dst, set(), plan.mkdirs3)

    p2rec = {f.rel: f for f in p2files}                    # build once
    for rel, (kept, size, note) in sorted(deleted.items()):
        rec = p2rec[rel]
        plan.deletes.append((rel, kept, rec.size, note))
    # symlinks (req 7/8) + empty-dir pruning
    p1files_by_rel = set(f.rel for f in p1files)
    matched_targets = set(matches.values())
    exempt = link_pass(plan, p1links, p2links, p2dirs, p1files_by_rel,
                       matched_targets, args, rep)
    compute_prune(plan, p2files, p2links, p2dirs, exempt)

    freed = sum(d[2] for d in plan.deletes)
    counts = {'freed': 0}

    if args.simulate:
        if not args.quiet:
            print_plan(plan)
        print_summary(args, p1files, p2files, matches, fb_files, plan, rep, freed)
        print_warnings(rep)
        return 2 if rep.count() else 0

    # real mode: confirm unless --yes
    if not args.yes:
        if not sys.stdin.isatty():
            die('refusing to modify files non-interactively without --yes '
                '(use --simulate to preview)')
        print('About to modify %s: delete %d file(s), move/rename %d, '
              'quarantine %d to %s, symlink ops %d, prune %d dir(s).'
              % (args.path2, len(plan.deletes), len(plan.moves),
                 len(plan.quarantines), args.path3,
                 len(plan.link_ops) + len(plan.link_deletes), len(plan.rmdirs)))
        ans = input('Type "yes" to proceed: ').strip().lower()
        if ans not in ('y', 'yes'):
            die('aborted by user')
    print('--- executing ' + '-' * 62)
    execute_plan(plan, args, p2files, p2links, hasher, rep, counts)
    print_summary(args, p1files, p2files, matches, fb_files, plan, rep,
                  freed + counts['freed'])
    print_warnings(rep)
    return 2 if rep.count() else 0


if __name__ == '__main__':
    sys.exit(main())
