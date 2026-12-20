"""Dataset split: normalized duplicates, whole groups per split, a lock on placed groups, augmentation after the
split only, a leak check and per-source licenses."""

from __future__ import annotations

import json
import random

import pytest

from makepcb import dataset_split as ds


def board(seed: int, pads: int = 30) -> dict:
    rnd = random.Random(seed)
    return {"pads": [[rnd.uniform(0, 50), rnd.uniform(0, 40), rnd.choice([0.6, 1.0, 1.7]), rnd.choice([0.8, 1.2, 1.7])]
                     for _ in range(pads)],
            "outline": [[-2, -2], [52, -2], [52, 42], [-2, 42]], "layers": 2}


def moved(b: dict, fn) -> dict:
    return {**b, "pads": [[*fn(x, y), w, h] for x, y, w, h in b["pads"]],
            "outline": [list(fn(x, y)) for x, y in b["outline"]]}


def rows(n_repos: int, per_repo: int = 2, start: int = 0, license: str = "MIT") -> list[dict]:
    return [{"id": f"r{r}-b{i}", "repo": f"owner/repo{r}", "license": license, "board": board(r * 100 + i)}
            for r in range(start, start + n_repos) for i in range(per_repo)]


def test_signature_is_invariant_to_pose_names_and_order_but_not_to_another_design():
    b = board(1)
    sig = ds.signature(b)
    rotated = moved(b, lambda x, y: (-y, x))
    rotated["pads"] = [[x, y, h, w] for x, y, w, h in rotated["pads"]]   # a turned pad swaps its sides
    variants = [moved(b, lambda x, y: (x + 37.5, y - 12.25)), rotated, moved(b, lambda x, y: (-x, y)),
                moved(moved(b, lambda x, y: (y, x)), lambda x, y: (x + 3, y + 1)),
                {**b, "pads": list(reversed(b["pads"])), "nets": ["GND", "VCC"], "refs": ["U7", "R2"]}]
    assert all(ds.signature(v) == sig for v in variants)
    assert ds.signature(board(2)) != sig and ds.signature({**b, "layers": 4}) != sig
    assert ds.similarity(board(2), b) < ds.NEAR


def test_a_trivially_derived_variant_is_a_near_duplicate():
    b = board(1)
    edited = {**b, "pads": [[b["pads"][0][0] + 3, b["pads"][0][1], *b["pads"][0][2:]], *b["pads"][1:]]}
    assert ds.signature(edited) != ds.signature(b)
    assert ds.similarity(edited, moved(b, lambda x, y: (-y + 9, x - 4))) >= ds.NEAR
    data = [{"id": "a", "board": b}, {"id": "b", "board": edited}, {"id": "c", "board": board(2)}]
    assert [p[:2] for p in ds.near_duplicates(data)] == [("a", "b")]


def _forked() -> list[dict]:
    data = rows(40)
    data.append({"id": "fork", "repo": "other/fork", "license": "MIT", "board": moved(data[0]["board"],
                                                                                     lambda x, y: (x + 5, y))})
    near = data[2]["board"]
    data.append({"id": "near", "repo": "other/near", "license": "MIT",
                 "board": {**near, "pads": [[near["pads"][0][0] + 3, *near["pads"][0][1:]], *near["pads"][1:]]}})
    return data


def test_a_group_never_straddles_splits_and_the_seed_fixes_the_split():
    data = _forked()
    result = ds.split(data, seed=1)
    split_of = {r["id"]: r["split"] for r in result["rows"]}
    by_group: dict[str, set] = {}
    for r in result["rows"]:
        by_group.setdefault(r["group"], set()).add(r["split"])
    assert all(len(s) == 1 for s in by_group.values()) and set(split_of.values()) == {"train", "validation", "test"}
    assert split_of["fork"] == split_of["r0-b0"] == split_of["r0-b1"] and split_of["near"] == split_of["r1-b0"]
    assert ds.leaks(result["rows"]) == {"groups": {}, "signatures": {}, "near_pairs": []}
    assert {r["id"]: r["split"] for r in ds.split(list(reversed(data)), seed=1)["rows"]} == split_of
    assert ds.split(data, seed=2)["rows"] != result["rows"]


def test_locked_groups_stay_new_groups_go_to_train_until_extend_lock(tmp_path):
    lock = tmp_path / "split.lock.json"
    first = ds.write_lock(lock, rows(30), seed=3)
    before = {r["id"]: r["split"] for r in first["rows"]}
    with pytest.raises(FileExistsError):
        ds.write_lock(lock, rows(30), seed=3)
    test_repo = next(r["repo"] for r in first["rows"] if r["split"] == "test")
    later = rows(30) + rows(30, start=100) + [{"id": "late", "repo": test_repo, "license": "MIT", "board": board(999)}]
    again = {r["id"]: r["split"] for r in ds.split(later, seed=3, lock=lock)["rows"]}
    assert all(again[i] == s for i, s in before.items())
    assert {again[r["id"]] for r in rows(30, start=100)} == {"train"} and again["late"] == "test"
    extended = {r["id"]: r["split"] for r in ds.extend_lock(lock, later)["rows"]}
    assert all(extended[i] == s for i, s in before.items())
    assert {extended[r["id"]] for r in rows(30, start=100)} == {"train", "validation", "test"}
    assert {r["id"]: r["split"] for r in ds.split(later, seed=99, lock=lock)["rows"]} == extended
    doc = json.loads(lock.read_text())
    doc["splits"][f"repo:{test_repo}"] = "train"                      # a hand edit of the lock
    lock.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match="edited"):
        ds.split(later, seed=3, lock=lock)


def test_moving_a_locked_group_fails(tmp_path):
    lock = tmp_path / "split.lock.json"
    first = ds.write_lock(lock, rows(30), seed=3)
    test_row = next(r for r in first["rows"] if r["split"] == "test")
    train_repo = next(r["repo"] for r in first["rows"] if r["split"] == "train")
    # a copy of a test board found later in a train repository would pull one group into the other
    copy = {"id": "copy", "repo": train_repo, "license": "MIT", "board": moved(test_row["board"], lambda x, y: (y, x))}
    with pytest.raises(ValueError, match="would join locked groups"):
        ds.split(rows(30) + [copy], seed=3, lock=lock)
    with pytest.raises(ValueError, match="would join locked groups"):
        ds.extend_lock(lock, rows(30) + [copy])


def test_augmentation_only_after_the_split_and_variants_keep_their_parents_split():
    data = rows(20)

    def turn(b):
        return moved(b, lambda x, y: (y, -x))

    with pytest.raises(ValueError, match="before the split"):
        ds.augment(data, turn, "rot90")
    split_rows = ds.split(data, seed=5)["rows"]
    variants = ds.augment(split_rows, turn, "rot90")
    parents = {r["id"]: r for r in split_rows}
    assert all(v["split"] == parents[v["parent"]]["split"] and v["group"] == parents[v["parent"]]["group"]
               and v["repo"] == parents[v["parent"]]["repo"] for v in variants)
    assert ds.leaks(split_rows + variants) == {"groups": {}, "signatures": {}, "near_pairs": []}


def test_leak_check_finds_planted_leaks():
    split_rows = ds.split(rows(30), seed=7)["rows"]
    test_row = next(r for r in split_rows if r["split"] == "test")
    val_row = next(r for r in split_rows if r["split"] == "validation")
    train_row = next(r for r in split_rows if r["split"] == "train")
    b = val_row["board"]
    planted = [{**test_row, "id": "copy", "repo": "else/where", "split": "train",
                "board": moved(test_row["board"], lambda x, y: (-x, y))},
               {**val_row, "id": "near", "repo": "else/near", "split": "train",
                "board": {**b, "pads": [[b["pads"][0][0] + 3, *b["pads"][0][1:]], *b["pads"][1:]]}},
               {**train_row, "id": "same-repo", "split": "test", "board": board(12345)}]
    found = ds.leaks(split_rows + planted)
    assert found["signatures"] == {ds.signature(test_row["board"]): ["test", "train"]}
    assert [set(p[:2]) for p in found["near_pairs"]] == [{"near", val_row["id"]}]
    assert len(found["groups"]) == 3


def test_unknown_license_is_excluded_by_default_and_counted():
    data = rows(10) + rows(5, start=50, license="unknown") + rows(2, start=80, license="NOASSERTION")
    result = ds.split(data, seed=1)
    unknown = {r["id"] for r in data if r["license"] != "MIT"}
    assert set(result["excluded"]) == unknown and not unknown & {r["id"] for r in result["rows"]}
    licenses = result["report"]["licenses"]
    assert licenses["unknown"] == {"excluded": 10} and licenses["NOASSERTION"] == {"excluded": 4}
    assert sum(licenses["MIT"].values()) == 20
    assert {r["id"] for r in ds.split(data, seed=1, include_unknown=True)["rows"]} == {r["id"] for r in data}
    with pytest.raises(ValueError, match="license missing"):
        ds.split([{k: v for k, v in data[0].items() if k != "license"}], seed=1)
