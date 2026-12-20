"""Leak-free dataset splits for learned placers and route policies (roadmap M4 item 2).

A board is the neutral dict {"pads": [[x, y, w, h], ...] mm, "outline": [[x, y], ...] mm, "layers": int}: geometry
only, so net and part names and file formatting cannot change it. A dataset row is {"id", "repo" (project or
repository id), "license" (SPDX id, or "unknown"), "board"}, plus "split" and "group" once split.

Rows are joined into one group when they share a repository, an exact geometric signature, or are near duplicates;
whole groups go to train / validation / test by a hash of the seed and the group id, so a group never straddles
splits. The lock file pins every repository and signature already placed (train too: a train repository later
bridged into test would leak the other way). Later boards join their locked group or go to train; only
`extend_lock` places new groups in validation or test. Augmentation needs split rows and inherits split and group.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Callable

from .bench_runner import SPLITS

LOCK_SCHEMA = "makepcb.split_lock.v1"
GRID = 0.01         # mm: coordinates are compared on this grid, which absorbs float noise from translation
FRACTIONS = {"test": 0.1, "validation": 0.1}    # the rest is train
NEAR = 0.9          # share of coinciding pads at or above which two boards are near duplicates
TOL = 0.2           # mm: pad centres this close coincide
UNKNOWN = {"unknown", "NOASSERTION"}            # GitHub reports an unrecognised license as NOASSERTION
# The 8 symmetries of the square: rotations by 90 degrees, with and without mirroring.
_D4 = [lambda x, y: (x, y), lambda x, y: (-y, x), lambda x, y: (-x, -y), lambda x, y: (y, -x),
       lambda x, y: (-x, y), lambda x, y: (y, x), lambda x, y: (x, -y), lambda x, y: (-y, -x)]


def _centred(board: dict[str, Any]) -> tuple[list[tuple[float, float, float, float]], list[tuple[float, float]]]:
    pads = [tuple(map(float, p)) for p in board["pads"]]
    outline = [tuple(map(float, p)) for p in board["outline"]]
    points = [(x, y) for x, y, _, _ in pads] or outline or [(0.0, 0.0)]
    cx, cy = sum(x for x, _ in points) / len(points), sum(y for _, y in points) / len(points)
    return [(x - cx, y - cy, min(w, h), max(w, h)) for x, y, w, h in pads], [(x - cx, y - cy) for x, y in outline]


def signature(board: dict[str, Any]) -> str:
    """sha256 of the board in its canonical pose: pads and outline relative to the pad centroid, under the one of
    the 8 rotations/mirrors that sorts first. Pad sizes are (short, long) side, so a 90 degree turn keeps them."""
    pads, outline = _centred(board)

    def q(v: float) -> int:
        return round(v / GRID)

    poses = []
    for t in _D4:
        poses.append(json.dumps([int(board["layers"]),
                                 sorted((q(a), q(b), q(w), q(h)) for x, y, w, h in pads for a, b in [t(x, y)]),
                                 sorted((q(a), q(b)) for x, y in outline for a, b in [t(x, y)])]))
    return hashlib.sha256(min(poses).encode()).hexdigest()


def features(board: dict[str, Any]) -> Counter:
    """The near-duplicate feature vector: pad count per (layer count, short side, long side in 0.1 mm). Free of pose
    and names; shared counts bound the similarity, so it rules out most pairs before any geometry is compared."""
    return Counter((int(board["layers"]), *size) for *_, size in map(_pad, board["pads"]))


def _pad(p: list[float]) -> tuple[float, float, tuple[float, float]]:
    x, y, w, h = map(float, p)
    return x, y, (round(min(w, h), 1), round(max(w, h), 1))


def similarity(a: dict[str, Any], b: dict[str, Any]) -> float:
    """Share of pads that coincide (same size, centres within TOL mm) under the best of the 8 rotations/mirrors and
    the translation that lays one of a's rarest-size pads on a b pad of that size; 0.0 for other layer counts or
    no pads. Over the larger pad count, so an added or removed part lowers it as much as a moved one."""
    pa, pb = [_pad(p) for p in a["pads"]], [_pad(p) for p in b["pads"]]
    if not pa or not pb or int(a["layers"]) != int(b["layers"]):
        return 0.0
    grid, by_size = defaultdict(list), defaultdict(list)
    for x, y, size in pb:
        grid[size, round(x / TOL), round(y / TOL)].append((x, y))
        by_size[size].append((x, y))
    sizes = Counter(size for *_, size in pa)
    # a few pads of the rarest shared sizes pin the translation; three, in case one of them was moved
    anchors = sorted((i for i, (*_, size) in enumerate(pa) if size in by_size), key=lambda i: (sizes[pa[i][2]], i))[:3]

    def hit(x: float, y: float, size: tuple[float, float]) -> bool:
        i, j = round(x / TOL), round(y / TOL)
        return any(math.dist(q, (x, y)) <= TOL for di in (-1, 0, 1) for dj in (-1, 0, 1)
                   for q in grid.get((size, i + di, j + dj), ()))

    best = 0
    for t in _D4:
        turned = [(*t(x, y), size) for x, y, size in pa]
        for k in anchors:
            ax, ay, size = turned[k]
            for bx, by in by_size[size]:
                best = max(best, sum(hit(x + bx - ax, y + by - ay, s) for x, y, s in turned))
    return best / max(len(pa), len(pb))


def near_duplicates(rows: list[dict[str, Any]], threshold: float = NEAR) -> list[tuple[str, str, float]]:
    """Every pair of rows with different signatures whose similarity is at least `threshold`."""
    items = sorted(((sum(f.values()), r["id"], signature(r["board"]), f, r["board"])
                    for r in rows for f in [features(r["board"])]), key=lambda i: i[:2])
    pairs = []
    # Coinciding pads share a size, so shared feature counts over the larger pad count bound the similarity.
    # shortcut: still quadratic inside a window of similar pad counts; block by a coarse hash past ~1e5 rows.
    for i, (n, a, sig_a, fa, ba) in enumerate(items):
        for m, b, sig_b, fb, bb in items[i + 1:]:
            if m * threshold > n:
                break
            if sig_a != sig_b and sum((fa & fb).values()) >= threshold * m \
                    and (s := similarity(ba, bb)) >= threshold:
                pairs.append((a, b, round(s, 4)))
    return pairs


def groups(rows: list[dict[str, Any]], threshold: float = NEAR) -> dict[str, list[str]]:
    """Row id -> the sorted keys ("repo:...", "sig:...") of its group: rows sharing a repository or a signature,
    or near duplicates, are one group. The group id is the first key."""
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        parent[find(a)] = find(b)

    for r in rows:
        union("row:" + r["id"], "repo:" + r["repo"])
        union("row:" + r["id"], "sig:" + signature(r["board"]))
    for a, b, _ in near_duplicates(rows, threshold):
        union("row:" + a, "row:" + b)
    members = defaultdict(list)
    for key in list(parent):
        if not key.startswith("row:"):
            members[find(key)].append(key)
    return {r["id"]: sorted(members[find("row:" + r["id"])]) for r in rows}


def _bucket(seed: int, group_id: str) -> str:
    u = int.from_bytes(hashlib.sha256(f"{seed}:{group_id}".encode()).digest()[:8], "big") / 2**64
    return "test" if u < FRACTIONS["test"] else "validation" if u < FRACTIONS["test"] + FRACTIONS["validation"] \
        else "train"


def _check_rows(rows: list[dict[str, Any]]) -> None:
    ids = [r.get("id") for r in rows]
    if len(set(ids)) != len(ids) or not all(isinstance(i, str) and i for i in ids):
        raise ValueError("rows: every row needs a unique string id")
    for r in rows:
        if not isinstance(r.get("repo"), str) or not r["repo"]:
            raise ValueError(f"row {r['id']}: repo (project or repository id) missing")
        if not isinstance(r.get("license"), str) or not r["license"]:
            raise ValueError(f"row {r['id']}: license missing (an SPDX id, or 'unknown')")


def read_lock(path: Path) -> dict[str, Any]:
    lock = json.loads(Path(path).read_text(encoding="utf-8"))
    if lock.get("schema") != LOCK_SCHEMA or lock.get("sha256") != _digest(lock.get("splits")):
        raise ValueError(f"{path}: not a split lock, or its splits were edited")
    return lock


def _digest(splits: Any) -> str:
    return hashlib.sha256(json.dumps(splits, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _assign(rows: list[dict[str, Any]], seed: int, locked: dict[str, str], new: Callable[[str], str],
            include_unknown: bool) -> dict[str, Any]:
    _check_rows(rows)
    keys_of = groups(rows)
    out, excluded, licenses = [], [], defaultdict(Counter)
    for r in rows:
        keys = keys_of[r["id"]]
        pinned = {locked[k] for k in keys if k in locked}
        if len(pinned) > 1:
            raise ValueError(f"row {r['id']} would join locked groups of {sorted(pinned)}: "
                             f"{', '.join(k for k in keys if k in locked)}")
        split = pinned.pop() if pinned else new(keys[0])
        if r["license"] in UNKNOWN and not include_unknown:
            excluded.append(r["id"])
            licenses[r["license"]]["excluded"] += 1
            continue
        out.append({**r, "split": split, "group": keys[0]})
        licenses[r["license"]][split] += 1
    return {"seed": seed, "rows": out, "excluded": excluded,
            "report": {"rows": dict(Counter(r["split"] for r in out)),
                       "groups": {s: len({r["group"] for r in out if r["split"] == s}) for s in SPLITS},
                       "licenses": {k: dict(v) for k, v in sorted(licenses.items())}}}


def split(rows: list[dict[str, Any]], seed: int, lock: Path | None = None,
          include_unknown: bool = False) -> dict[str, Any]:
    """Assign every group to a split. With a lock, locked groups keep their split, new groups go to train, and a
    row that would join locked groups of two splits fails. Rows of unknown license are grouped (so they cannot
    leak) but left out and listed under `excluded` unless `include_unknown`."""
    if lock is None:
        return _assign(rows, seed, {}, lambda g: _bucket(seed, g), include_unknown)
    return _assign(rows, seed, read_lock(lock)["splits"], lambda g: "train", include_unknown)


def _keys(result: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, str]:
    by_id = {r["id"]: r["split"] for r in result["rows"]}     # unknown licenses included: they are pinned too
    keys_of = groups(rows)
    return {k: by_id[r["id"]] for r in rows for k in keys_of[r["id"]]}


def write_lock(path: Path, rows: list[dict[str, Any]], seed: int) -> dict[str, Any]:
    """Split the rows and pin the result; refuse when a lock already exists (use split or extend_lock)."""
    result = split(rows, seed, include_unknown=True)
    splits = _keys(result, rows)
    with open(path, "x", encoding="utf-8") as f:
        json.dump({"schema": LOCK_SCHEMA, "seed": seed, "splits": splits, "sha256": _digest(splits)}, f, indent=1,
                  sort_keys=True)
    return result


def extend_lock(path: Path, rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Place groups the lock does not know yet by the lock's seed, validation and test included, and pin them."""
    lock = read_lock(path)
    result = _assign(rows, lock["seed"], lock["splits"], lambda g: _bucket(lock["seed"], g), True)
    splits = {**_keys(result, rows), **lock["splits"]}
    tmp = Path(f"{path}.tmp")
    tmp.write_text(json.dumps({"schema": LOCK_SCHEMA, "seed": lock["seed"], "splits": splits,
                               "sha256": _digest(splits)}, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)
    return result


def augment(rows: list[dict[str, Any]], transform: Callable[[dict[str, Any]], dict[str, Any]],
            name: str) -> list[dict[str, Any]]:
    """One variant per row, `transform` applied to its board; the variant keeps the row's repo, license, split and
    group. Refused unless every row is already split: augmenting first would spread variants over splits."""
    if not all(r.get("split") in SPLITS and r.get("group") for r in rows):
        raise ValueError("augmentation before the split: split the rows first")
    return [{**r, "id": f"{r['id']}/{name}", "parent": r["id"], "board": transform(r["board"])} for r in rows]


def leaks(rows: list[dict[str, Any]], threshold: float = NEAR) -> dict[str, Any]:
    """Every group, exact signature and near-duplicate pair found in more than one split of a split listing."""
    split_of = {r["id"]: r["split"] for r in rows}
    by_group, by_sig = defaultdict(set), defaultdict(set)
    keys_of = groups(rows, threshold)
    for r in rows:
        by_group[keys_of[r["id"]][0]].add(r["split"])
        by_sig[signature(r["board"])].add(r["split"])
    return {"groups": {g: sorted(s) for g, s in by_group.items() if len(s) > 1},
            "signatures": {g: sorted(s) for g, s in by_sig.items() if len(s) > 1},
            "near_pairs": [[a, b, s] for a, b, s in near_duplicates(rows, threshold) if split_of[a] != split_of[b]]}
