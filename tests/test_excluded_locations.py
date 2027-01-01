"""The tracking lists the slot's excluded locations (story 9.63).

The site sets them aside once: they only hold filler. `_excluded_locations` is compiled straight from
reachable.py, whose module imports Archipelago (only present inside the image); LocationProgressType is
stubbed with the same members.
"""
from __future__ import annotations

import ast
import enum
import os
from types import SimpleNamespace

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SOURCE = open(os.path.join(_REPO_ROOT, "reachable.py"), encoding="utf-8").read()


class LocationProgressType(enum.IntEnum):
    DEFAULT = 1
    PRIORITY = 2
    EXCLUDED = 3


def _load():
    tree = ast.parse(_SOURCE)
    body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_excluded_locations"]
    assert body, "_excluded_locations not found in reachable.py"
    namespace: dict = {"LocationProgressType": LocationProgressType}
    exec(compile(ast.Module(body=body, type_ignores=[]), "reachable.py", "exec"), namespace)
    return namespace["_excluded_locations"]


def _loc(address, name, progress=LocationProgressType.DEFAULT):
    return SimpleNamespace(address=address, name=name, progress_type=progress)


excluded_locations = _load()


def test_only_the_excluded_locations_of_the_seed_are_listed_by_name():
    locations = [
        _loc(3, "Zora Shop", LocationProgressType.EXCLUDED),
        _loc(1, "Chest", LocationProgressType.DEFAULT),
        _loc(2, "Attic", LocationProgressType.EXCLUDED),
        _loc(4, "Priority Pit", LocationProgressType.PRIORITY),
        _loc(None, "Victory", LocationProgressType.EXCLUDED),
        _loc(9, "Not in the seed", LocationProgressType.EXCLUDED),
    ]

    result = excluded_locations(locations, {3: "Zora Shop Item 1"}, {1: (), 2: (), 3: (), 4: ()})

    assert result == [{"id": 2, "name": "Attic"}, {"id": 3, "name": "Zora Shop Item 1"}]


def test_nothing_excluded_is_an_empty_list():
    assert excluded_locations([_loc(1, "Chest")], {}, {1: ()}) == []


def test_the_result_carries_the_list_in_both_paths():
    # Computed once in _SlotTracker.__init__, which both the exact and the fallback path build.
    tree = ast.parse(_SOURCE)
    tracker = next(n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == "_SlotTracker")
    init = next(n for n in tracker.body if isinstance(n, ast.FunctionDef) and n.name == "__init__")
    compute = next(n for n in tracker.body if isinstance(n, ast.FunctionDef) and n.name == "compute")
    assert "_excluded_locations" in ast.unparse(init)
    keys = {
        k.value
        for node in ast.walk(compute) if isinstance(node, ast.Dict)
        for k in node.keys if isinstance(k, ast.Constant)
    }
    assert "excluded_locations" in keys
