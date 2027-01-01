#!/usr/bin/env python3
"""Headless reachability checker using AP's logic engine.

Usage:
    python reachable.py \
        --archipelago /path/to/AP_xxx.archipelago \
        --yamls      /path/to/yamls/ \
        --apsave     /path/to/AP_xxx.apsave \
        --slot       1

Outputs JSON to stdout:
{
  "reachable":  [{"id": 123, "name": "..."}],
  "checked":    [{"id": 123, "name": "..."}],
  "unreachable": [{"id": 123, "name": "..."}],
  "items_received": [{"id": 123, "name": "...", "count": 2, "flags": 1}]
}
"""
from __future__ import annotations

import argparse
import json
import json as _json
import logging
import pathlib
import re
import shutil
import sys
import tempfile
import types
import warnings
import zipfile
import zlib
import os
from collections import Counter
from pathlib import Path

# ---------------------------------------------------------------------------
# Protocol stdout isolation (must run before any AP/apworld import)
# ---------------------------------------------------------------------------
# This script speaks a strict newline-delimited JSON protocol on stdout: in --daemon mode the
# bridge reads exactly one JSON line per message (ready, then one result per request). AP core
# and third-party apworlds print() freely to stdout during world generation (e.g. the Simpsons
# Hit and Run apworld prints "Getting UT slot data."), which would corrupt that protocol. The
# protocol_io module reserves the real stdout for emit()-ed protocol lines and routes every
# other write to stderr, which the bridge's frame demux ignores. See tests/test_protocol_io.py.
from protocol_io import emit as _emit, isolate_stdout  # noqa: E402

isolate_stdout()

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

AP_SRC = "/app/ArchipelagoSrc"
OFFICIAL_APWORLDS = pathlib.Path("/app/Archipelago/Archipelago/lib/worlds")

# Apworld search paths derived from ARCHIPELAGO_OUTPUT_DIR.
# Structure: /workspace/{sessionId}/output  →  /workspace/{sessionId}/apworlds  (session-specific)
#                                           →  /workspace/apworlds               (shared workspace pool)
# Fallback for legacy bind-mount setups where no env var is set:
#   /archipelago/output  →  /apworlds (runner copies per-session apworlds there)
_OUTPUT_DIR_ENV = os.environ.get("ARCHIPELAGO_OUTPUT_DIR", "/archipelago/output")
_SESSION_DIR = pathlib.Path(os.path.dirname(_OUTPUT_DIR_ENV))
_WORKSPACE_DIR = pathlib.Path(os.path.dirname(str(_SESSION_DIR)))
APWORLDS_SESSION = _SESSION_DIR / "apworlds"          # session-specific custom worlds
APWORLDS_POOL = _WORKSPACE_DIR / "apworlds"           # shared workspace pool
APWORLDS_IN = pathlib.Path("/apworlds")               # legacy: bind-mount per-session copy
APWORLDS_DEV = pathlib.Path("/arch_workspace/apworlds")  # dev: workspace volume bind-mount

if AP_SRC not in sys.path:
    sys.path.insert(0, AP_SRC)

# ---------------------------------------------------------------------------
# Pre-stubs (must run before any AP import)
# ---------------------------------------------------------------------------

_mu = types.ModuleType("ModuleUpdate")
_mu.update = lambda *_, **__: None  # type: ignore[attr-defined]
sys.modules["ModuleUpdate"] = _mu

_winapi_stub = types.ModuleType("_winapi")
def _winapi_getattr(name):
    """Answer anything with 0 - except the dunders, which must stay absent.

    `inspect.getmodule` walks `sys.modules`, keeps every module that `hasattr(m, "__file__")`, and
    calls `inspect.getabsfile` on it without a guard. A stub that answers `0` to `__file__` therefore
    passes the check and then raises `TypeError: <module '_winapi' from 0> is a built-in module`,
    breaking any code that inspects the call stack. gtfo does exactly that, through
    `importlib.resources.files()`.

    Raising AttributeError for dunders makes the stub look like the built-in module it stands in for,
    which `getmodule` skips.
    """
    if name.startswith("__") and name.endswith("__"):
        raise AttributeError(name)
    return 0


_winapi_stub.__getattr__ = _winapi_getattr  # type: ignore[method-assign]
sys.modules["_winapi"] = _winapi_stub

# orjson: prefer the real library when the image carries it, and fall back to a json-backed stub.
# The `.orjson` attribute matters - the real package exposes its native extension as a submodule of
# that name, and a world written against it does `from orjson import orjson`.
#
# Kept identical to the three other scripts. This one was the last to still carry the bare stub, and
# it broke the reachability daemon outright for any session holding a Clair Obscur yaml.
try:
    import orjson as _orjson  # noqa: F401
except ImportError:
    _orjson = types.ModuleType("orjson")
    _orjson.loads = _json.loads  # type: ignore[attr-defined]
    _orjson.dumps = lambda obj, **kw: _json.dumps(obj, default=str).encode()  # type: ignore[attr-defined]
    sys.modules["orjson"] = _orjson
if not hasattr(_orjson, "orjson"):
    _orjson.orjson = _orjson  # type: ignore[attr-defined]

# tkinter / _tkinter: GUI toolkit not available in headless containers. The image ships the
# _tkinter extension but not libtk8.6.so, so importing it raises rather than being absent.
# Mirrors generate_multiworld.py: a world whose client UI imports tkinter at module level
# (e.g. minecraft_dig) must load here exactly as it does for generation, or the seed
# generates fine and its reachability then dies with "No world found to handle game X".
_tk_stub = types.ModuleType("tkinter")
def _tk_getattr(name):
    """Answer anything with the stub - except the dunders, which must stay absent.

    Same lesson as `_winapi`: `inspect` reads the `__file__` of every module in `sys.modules`, and a stub
    answering it with itself made `importlib.resources.files()` fail with "'module' object is not
    callable" (gtfo calls it at import).
    """
    if name.startswith("__") and name.endswith("__"):
        raise AttributeError(name)
    return _tk_stub


_tk_stub.__getattr__ = _tk_getattr  # type: ignore[attr-defined]
for _tk_name in ("tkinter", "_tkinter", "tkinter.ttk", "tkinter.font",
                 "tkinter.messagebox", "tkinter.filedialog", "tkinter.colorchooser",
                 "tkinter.simpledialog", "tkinter.constants"):
    sys.modules.setdefault(_tk_name, _tk_stub)

# pkg_resources: setuptools 71+ no longer ships it as a standalone top-level package. Pre-populate
# sys.modules from pip's vendored copy so apworlds that call pkg_resources.resource_listdir()
# (e.g. pokemon_emerald, to enumerate its data/regions/*.json) get the real implementation. With a
# stub instead, resource_listdir() yields zero region files and the world crashes at import with
# KeyError: 'POKEDEX_REWARD_001'. Mirrors generate_template.py / introspect_options.py.
try:
    import pkg_resources  # noqa: F401 - real implementation when setuptools < 71
except ImportError:
    from pip._vendor import pkg_resources as _pr  # type: ignore[no-redef]
    sys.modules["pkg_resources"] = _pr

# ---------------------------------------------------------------------------
# World imports (mirrors generate_multiworld.py)
# ---------------------------------------------------------------------------

# Honest first, stub only what is truly missing - see apworld_import.py. Keeping the same
# loader as the generator matters: a world that loads for generation must load here too,
# or its reachability goes silently missing.
from apworld_import import import_world  # noqa: E402

# ---------------------------------------------------------------------------
# AP imports (after stubs and sys.path setup)
# ---------------------------------------------------------------------------

warnings.filterwarnings("ignore")  # silence _speedups warning

# The same preparation as generate_multiworld.py (story 9.55): Generate runs on every yaml of the
# session here, so a world that loads or a player option that generates there must do so here too,
# or the run generates and then has no reachability at all. Armed before any world is imported.
from generation_setup import allow_as_dict_of_every_option, apworld_extract_dir, apply_host_gates, disable_file_dialogs, install_permissive_choice_meta, required_file_record, soften_accessibility_check  # noqa: E402
install_permissive_choice_meta()

from BaseClasses import CollectionState, LocationProgressType, MultiWorld  # noqa: E402
from worlds import AutoWorld  # noqa: E402
import worlds as _worlds_pkg  # noqa: E402
from worlds.generic.Rules import exclusion_rules  # noqa: E402

logging.basicConfig(level=logging.ERROR)  # suppress AP generator noise

# ---------------------------------------------------------------------------
# Apworld loading (mirrors generate_multiworld.py)
# ---------------------------------------------------------------------------

def _sanitize_pkg_name(name: str) -> str:
    """A Python-importable name for an apworld folder that is not one (e.g. "Twilight Princess")."""
    sanitized = re.sub(r"[^A-Za-z0-9_]", "_", name)
    if sanitized and sanitized[0].isdigit():
        sanitized = "_" + sanitized
    return sanitized


def _detect_pkg(entries: list[str]) -> tuple[str, str] | None:
    """The apworld's package folder, and the archive directory that holds it.

    Returns `(package name, path of its parent relative to the archive root)`.

    Kept identical to introspect_options.py. Only an `__init__.py` exactly one level down used to
    count, and the archive root was assumed to be the directory to expose; a package nested deeper
    is now found with the directory that holds it. Entry names are read with `\\` as a separator
    (archives zipped on Windows, story 38.19).
    """
    best: tuple[int, list[str], str] | None = None
    for entry in entries:
        parts = entry.replace("\\", "/").split("/")
        if len(parts) >= 2 and parts[-1] == "__init__.py" and parts[-2]:
            if best is None or len(parts) < best[0]:
                best = (len(parts), parts[:-2], parts[-2])

    if best is not None:
        return best[2], "/".join(best[1])

    # No __init__.py anywhere: keep the old guess rather than skipping the archive outright.
    for entry in entries:
        root = entry.replace("\\", "/").split("/")[0]
        if root:
            return root, ""
    return None


def _load_apworlds_from(apworld_dir: pathlib.Path, ahead: bool = True) -> None:
    if not apworld_dir.is_dir():
        return
    for apw in sorted(apworld_dir.glob("*.apworld")):
        try:
            with zipfile.ZipFile(str(apw)) as zf:
                entries = zf.namelist()
            detected = _detect_pkg(entries)
        except Exception as e:
            print(f"Warning: could not inspect {apw.name}: {e}", file=sys.stderr)
            continue
        if detected is None:
            print(f"Warning: skipping {apw.name}: could not detect package name", file=sys.stderr)
            continue

        raw_pkg, pkg_parent = detected

        # An apworld may ship its sources under a display-name folder that is not a valid Python
        # identifier ("Twilight Princess"). Such a package cannot be zipimported under that name, so
        # extract it and rename the folder - exactly what generate_multiworld.py does. Skipping it
        # instead (the previous behaviour) silently left the world unregistered, and the reachability
        # pass then died with "No world found to handle game Twilight Princess" while generation,
        # which does sanitize, worked fine (issue #278).
        pkg = raw_pkg if raw_pkg.isidentifier() else _sanitize_pkg_name(raw_pkg)
        if not pkg or not pkg.isidentifier():
            print(f"Warning: skipping {apw.name}: invalid package name '{raw_pkg}'", file=sys.stderr)
            continue
        mod = f"worlds.{pkg}"
        if mod in sys.modules:
            continue

        tmp_dir = apworld_extract_dir()
        try:
            with zipfile.ZipFile(str(apw)) as zf:
                for member in zf.infolist():
                    member.filename = member.filename.replace("\\", "/")
                    zf.extract(member, tmp_dir)
            # What holds the package is the archive root only when the package sits directly
            # under it.
            pkg_root = os.path.join(tmp_dir, *pkg_parent.split("/")) if pkg_parent else tmp_dir

            if raw_pkg != pkg:
                raw_dir = os.path.join(pkg_root, raw_pkg)
                if os.path.isdir(raw_dir):
                    os.rename(raw_dir, os.path.join(pkg_root, pkg))
            # Bundled top-level deps sit at the zip root, so expose it on sys.path too.
            sys.path.insert(0, tmp_dir)
            # A custom apworld goes ahead of the release's own worlds folder, an official one behind
            # (its bytecode is for the release's Python), as at generation (story 38.29).
            if ahead:
                _worlds_pkg.__path__.insert(0, pkg_root)
            else:
                _worlds_pkg.__path__.append(pkg_root)
            import_world(
                mod,
                on_stub=lambda name, a=apw.name: print(
                    f"Note: stubbed missing module '{name}' for {a}", file=sys.stderr),
            )
        except Exception as e:
            for _p in {pkg_root, tmp_dir}:
                if _p in _worlds_pkg.__path__:
                    _worlds_pkg.__path__.remove(_p)
            if tmp_dir in sys.path:
                sys.path.remove(tmp_dir)
            print(f"Warning: failed to load {apw.name} ({pkg}): {e}", file=sys.stderr)


# Load official apworlds, then custom apworlds (dev + prod + session-specific).
_load_apworlds_from(OFFICIAL_APWORLDS, ahead=False)
_load_apworlds_from(APWORLDS_DEV)
_load_apworlds_from(APWORLDS_IN)
_load_apworlds_from(APWORLDS_POOL)
_load_apworlds_from(APWORLDS_SESSION)
# AP_WORLDS_DIR overrides the derived session path (set by bridge docker runtime adapter)
_AP_WORLDS_DIR_ENV = os.environ.get("AP_WORLDS_DIR")
if _AP_WORLDS_DIR_ENV:
    _load_apworlds_from(pathlib.Path(_AP_WORLDS_DIR_ENV))

# Rebuild network_data_package to include late-loaded worlds
_worlds_pkg.network_data_package["games"].update({
    cls.game: cls.get_data_package_data()
    for cls in _worlds_pkg.AutoWorldRegister.world_types.values()
})

# Host permission gates of every loaded world, as generate_multiworld.py opens them before Generate:
# without them a player option behind a gate makes Generate raise, on both reachability paths.
try:
    apply_host_gates(_worlds_pkg.AutoWorldRegister.world_types)
except Exception as _gate_exc:
    print(f"Warning: host-gate derivation skipped: {_gate_exc}", file=sys.stderr)

# Story 38.12: the generation this replays passed an unmet accessibility check with a warning, as the
# Launcher does; replaying it must not fail on that check either.
soften_accessibility_check()

# Story 38.25: a world reading all its options with as_dict() generated there, so it must here too.
allow_as_dict_of_every_option()

# Story 44.1: a world that needs a file fails with its name; reachability then falls back to the player alone.
disable_file_dialogs()

# ---------------------------------------------------------------------------
# Save helpers (same as bridge)
# ---------------------------------------------------------------------------

def _slot_map(mapping: dict) -> dict:
    """Normalize AP save keys: (team, slot[, remote_items]) tuples to a slot int (team 0 only).

    `received_items` uses 3-element keys (team, slot, remote_items). AP appends every item a
    slot receives to the `remote_items=True` list, and only the items coming from *other*
    players to the `False` one (MultiServer.send_items_to), so `True` is a superset of
    `False`, never a disjoint half. Concatenating the two counted every item twice, which
    inflated count-based logic in the reachability pass (`state.has(item, player, n)`: a
    single Progressive Bow read as two, unlocking fire/ice arrows) and doubled the reported
    "items received". Keep the `True` list; fall back to `False` when it is missing.
    """
    result: dict = {}
    for key, val in mapping.items():
        if isinstance(key, int):
            result[key] = val
            continue
        if not (isinstance(key, tuple) and len(key) >= 2 and key[0] == 0):
            continue
        slot = int(key[1])
        if len(key) >= 3:
            # (team, slot, remote_items): the remote_items=True list wins, whatever the order.
            if key[2] or slot not in result:
                result[slot] = val
            continue
        existing = result.get(slot)
        if isinstance(existing, (set, frozenset)) and isinstance(val, (set, frozenset)):
            result[slot] = existing | val
        else:
            result[slot] = val
    return result


def _restricted_loads(data: bytes) -> dict:
    """Both files can come from an imported archive: never plain pickle, it runs code on load."""
    from Utils import restricted_loads  # noqa: PLC0415 - only importable inside the AP image

    return restricted_loads(data)


def load_apsave(path: str) -> dict:
    with open(path, "rb") as f:
        return _restricted_loads(zlib.decompress(f.read()))


def load_archipelago(path: str) -> dict:
    with open(path, "rb") as f:
        data = f.read()
    if path.endswith(".zip"):
        with zipfile.ZipFile(__import__("io").BytesIO(data)) as zf:
            arch_name = next((n for n in zf.namelist() if n.endswith(".archipelago")), None)
            data = zf.read(arch_name if arch_name else zf.namelist()[0])
    return _restricted_loads(zlib.decompress(data[1:]))


# ---------------------------------------------------------------------------
# Exact regeneration from the generation seed
# ---------------------------------------------------------------------------
# AP's generation is deterministic: same yamls, same apworlds, same AP version and the same seed give
# the same multiworld, down to every roll (shop slots, prices, random-range options, world-internal
# draws). The seed is on the first line of the spoiler written next to the multidata. Rebuilding the
# whole multiworld with it reproduced a real 10-player run exactly, so when it is available the pass
# answers on the real world instead of a single player rebuilt with a fresh seed. A guard compares the
# rebuilt world with the multidata before trusting it: an AP upgrade or a re-uploaded apworld breaks
# the reproduction, and the pass then falls back on the single-player rebuild (build_multiworld).

_SEED_LINE = re.compile(r"Seed:\s*(\d+)")


def _read_generation_seed(arch_path: str) -> int | None:
    """The seed the multiworld was generated with, from the spoiler next to (or zipped with) the
    multidata. None for a seed generated without a spoiler (race) or imported from elsewhere."""
    path = Path(arch_path)
    head = ""
    try:
        if path.suffix == ".zip":
            with zipfile.ZipFile(path) as zf:
                name = next((n for n in zf.namelist() if n.endswith("_Spoiler.txt")), None)
                if name is not None:
                    head = zf.read(name)[:512].decode("utf-8-sig", errors="replace")
        else:
            spoiler = path.with_name(f"{path.stem}_Spoiler.txt")
            if spoiler.is_file():
                with open(spoiler, encoding="utf-8-sig", errors="replace") as handle:
                    head = handle.read(512)
    except (OSError, zipfile.BadZipFile):
        return None
    match = _SEED_LINE.search(head)
    return int(match.group(1)) if match else None


def _exact_mismatches(locations: dict, precollected: dict, arch: dict) -> dict[int, str]:
    """The slots whose rebuilt world is not the one the multidata describes, each with the reason.

    locations: slot -> set of location ids of the rebuilt world; precollected: slot -> list of the
    ids it precollected.

    Judged slot by slot (story 17.31). A world draws from its own random, seeded once for every world
    before any of them generates, so one world that rolls differently - Pokemon Battle Revolution draws
    its starting colosseums from a `set`, whose order changes with every Python process - leaves the
    others' rolls alone. Throwing the whole rebuild away for it sent every slot of the session to the
    single-player fallback, which rolls each world again with a fresh seed."""
    mismatches: dict[int, str] = {}
    arch_locations = arch.get("locations", {})
    for slot, slot_locations in arch_locations.items():
        if locations.get(slot) != set(slot_locations):
            mismatches[slot] = "locations differ"
    for slot, arch_items in arch.get("precollected_items", {}).items():
        if slot in arch_locations and slot not in mismatches and list(precollected.get(slot, [])) != list(arch_items):
            mismatches[slot] = "starting inventory differs"
    return mismatches


def build_exact_multiworld(yaml_dir: str, seed: int) -> MultiWorld:
    """Replay Main.main up to (not including) the fill, with the generation's own seed."""
    from Fill import parse_planned_blocks
    from Generate import main as GMain, mystery_argparse
    from Options import StartInventoryPool
    from worlds.generic.Rules import locality_rules

    sys.argv = [sys.argv[0]]
    args = mystery_argparse()
    args.player_files_path = yaml_dir
    args.seed = seed
    args.skip_output = True
    args.log_level = "error"
    g_args, g_seed = GMain(args)

    mw = MultiWorld(g_args.multi)
    mw.set_seed(g_seed, g_args.race, str(g_args.outputname) if g_args.outputname else None)
    mw.plando_options = g_args.plando
    mw.game = g_args.game.copy()
    mw.player_name = g_args.name.copy()
    mw.sprite = g_args.sprite.copy()
    mw.sprite_pool = g_args.sprite_pool.copy()
    mw.set_options(g_args)
    mw.set_item_links()
    mw.state = CollectionState(mw)

    AutoWorld.call_all(mw, "generate_early")

    # Same starting inventory handling as Main.main, in the same order: it creates items, and worlds
    # are free to draw from their random while doing so.
    for player in mw.player_ids:
        options = mw.worlds[player].options
        for item_name, count in options.start_inventory.value.items():
            for _ in range(count):
                mw.push_precollected(mw.create_item(item_name, player))
        for item_name, count in getattr(options, "start_inventory_from_pool", StartInventoryPool({})).value.items():
            for _ in range(count):
                mw.push_precollected(mw.create_item(item_name, player))
            early = mw.early_items[player].get(item_name, 0)
            if early:
                mw.early_items[player][item_name] = max(0, early - count)
                remaining_count = count - early
                if remaining_count > 0:
                    local_early = mw.local_early_items[player].get(item_name, 0)
                    if local_early:
                        mw.early_items[player][item_name] = max(0, local_early - remaining_count)
        options.non_local_items.value -= options.local_items.value
        options.non_local_items.value -= set(mw.local_early_items[player])
    if mw.players == 1:
        mw.worlds[1].options.non_local_items.value = set()
        mw.worlds[1].options.local_items.value = set()

    AutoWorld.call_all(mw, "create_regions")
    AutoWorld.call_all(mw, "create_items")
    AutoWorld.call_all(mw, "set_rules")

    for player in mw.player_ids:
        options = mw.worlds[player].options
        exclusion_rules(mw, player, options.exclude_locations.value)
        options.priority_locations.value -= options.exclude_locations.value
        for location_name in list(options.priority_locations.value):
            try:
                location = mw.get_location(location_name, player)
            except KeyError:
                continue
            if location.progress_type != LocationProgressType.EXCLUDED:
                location.progress_type = LocationProgressType.PRIORITY
            else:
                options.priority_locations.value.discard(location_name)
    if mw.players > 1:
        locality_rules(mw)
    mw.plando_item_blocks = parse_planned_blocks(mw)

    AutoWorld.call_all(mw, "connect_entrances")
    AutoWorld.call_all(mw, "generate_basic")
    return mw


def _load_exact_multiworld(arch_path: str, yaml_dir: str, arch: dict) -> tuple[MultiWorld, dict[int, str]] | None:
    """The real multiworld, rebuilt and checked against the multidata, with the slots it does not
    reproduce (those fall back on their own); None when no slot can use it."""
    seed = _read_generation_seed(arch_path)
    if seed is None:
        print("exact regeneration: no seed (no spoiler), falling back", file=sys.stderr)
        return None
    try:
        mw = build_exact_multiworld(yaml_dir, seed)
    except Exception as exc:
        print(f"exact regeneration failed, falling back: {exc}", file=sys.stderr)
        return None
    locations = {
        player: {loc.address for loc in mw.get_locations(player) if isinstance(loc.address, int)}
        for player in mw.player_ids
    }
    precollected = {
        player: [item.code for item in mw.precollected_items[player] if type(item.code) is int]
        for player in mw.player_ids
    }
    mismatches = _exact_mismatches(locations, precollected, arch)
    for slot, reason in sorted(mismatches.items()):
        print(f"exact regeneration diverges from the multidata (slot {slot}: {reason}), that slot falls back", file=sys.stderr)
    if mismatches and set(mismatches) >= set(arch.get("locations", {})):
        return None
    return mw, mismatches


# ---------------------------------------------------------------------------
# Replaying a world's own rolls from its slot_data
# ---------------------------------------------------------------------------
# The regeneration below rolls everything again with a fresh seed. A UT-aware world gets the seed's
# values back through interpret_slot_data / re_gen_passthrough; a world without that hook but whose
# fill_slot_data writes its rolls out can still be replayed here, stage by stage, at the point where
# the world reads each value.

def _hk_replay(stage: str, world, slot_data: dict) -> None:
    """Hollow Knight rolls its shop slot counts (options drawn from a random range), the price of
    every shop location and the charm notch costs - all of which logic reads. fill_slot_data writes
    them back as `options`, `location_costs`, `notch_costs` and `grub_count`."""
    if stage == "before_generate_early":
        # Shop slot counts decide which shop locations exist; create_items reads them.
        for name, value in (slot_data.get("options") or {}).items():
            option = getattr(world.options, name, None)
            if option is not None:
                option.value = value
    elif stage == "after_generate_early":
        # generate_early rolls both; logic reads them afterwards.
        if slot_data.get("notch_costs"):
            world.charm_costs = list(slot_data["notch_costs"])
        if "grub_count" in slot_data:
            world.grub_count = slot_data["grub_count"]
            world.grub_player_count = {world.player: slot_data["grub_count"]}
    elif stage == "after_create_items":
        # create_items spreads ExtraShopSlots over the shops at random, so even with the seed's slot
        # options each shop ends up with its own count. Every shop location has a price, so the
        # seed's location_costs says how many each shop really has: trim the extra slots (the last
        # ones created) and create the missing ones, which HK numbers in sequence.
        costs = slot_data.get("location_costs") or {}
        if costs:
            region = world.multiworld.get_region("Menu", world.player)
            for shop, shop_locations in world.created_multi_locations.items():
                wanted = sum(
                    1 for name in costs
                    if name.rsplit("_", 1)[0] == shop and name.rsplit("_", 1)[-1].isdigit()
                )
                while len(shop_locations) > wanted:
                    region.locations.remove(shop_locations.pop())
                while len(shop_locations) < wanted:
                    world.create_location(shop)
    elif stage == "before_set_rules":
        # set_rules captures each cost in a closure: the seed's prices must be in place first.
        costs = slot_data.get("location_costs") or {}
        for location in world.multiworld.get_locations(world.player):
            if location.name in costs:
                location.costs = dict(costs[location.name])


def _pikmin2_replay(stage: str, world, slot_data: dict) -> None:
    """Pikmin 2 rolls the onion each area starts with (which Pikmin colour the player begins with, when
    onions are shuffled), which cave sits behind each entrance and the order of each cave's sublevels,
    all in create_regions, and logic reads all three. fill_slot_data writes them back as
    `onion_locations`, `caves` and `sublevels`. The apworld has no Universal Tracker hook, so its rolls
    are put back here (story 17.31): a fresh seed gave a blue start one pass out of three, and every
    blue-only location of the Valley of Repose read as reachable without the Blue Onion."""
    if stage != "before_generate_early":
        return
    onions = slot_data.get("onion_locations")
    caves = slot_data.get("caves")
    sublevels = slot_data.get("sublevels")
    # create_regions calls the three rolls; the instance attributes answer with the seed's values.
    if isinstance(onions, dict) and onions:
        world.onion_rando = lambda: dict(onions)
    if isinstance(caves, dict) and caves:
        world.cave_rando = lambda: dict(caves)
    if isinstance(sublevels, dict) and sublevels:
        world.sublevel_rando = lambda: {cave: list(order) for cave, order in sublevels.items()}


_SLOT_DATA_REPLAY = {"Hollow Knight": _hk_replay, "Pikmin 2": _pikmin2_replay}


def _replay_slot_data(stage: str, world, slot_data: dict) -> None:
    replay = _SLOT_DATA_REPLAY.get(world.game)
    if replay is not None and slot_data:
        replay(stage, world, slot_data)


# ---------------------------------------------------------------------------
# Fake AP generation (fallback: one player, fresh seed)
# ---------------------------------------------------------------------------

_NO_WORLD_MARKER = "No world found to handle game"
_YAML_NAME_LINE = re.compile(r"^name:\s*(?P<q>['\"]?)(?P<name>.+?)(?P=q)\s*(?:#.*)?$", re.MULTILINE)


def _slot_yaml(yamls_dir: str, player_name: str) -> Path | None:
    """The YAML holding this player: `{name}.yaml`, else the file whose top-level `name:` is the player's."""
    folder = Path(yamls_dir)
    direct = folder / f"{player_name}.yaml"
    if direct.is_file():
        return direct
    for candidate in sorted([*folder.glob("*.yaml"), *folder.glob("*.yml")]):
        try:
            text = candidate.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            continue
        if any(match.group("name") == player_name for match in _YAML_NAME_LINE.finditer(text)):
            return candidate
    return None


def build_multiworld(game: str, player_name: str, yaml_path: str, slot_data: dict) -> tuple[MultiWorld, int]:
    """Regenerate a minimal MultiWorld (rules only, no item placement)."""
    from Generate import main as GMain, mystery_argparse

    sys.argv = [sys.argv[0]]
    args = mystery_argparse()
    args.skip_output = True
    args.multi = 0
    args.log_level = "error"

    # Story 17.36: Generate reads every YAML of its folder, and one it cannot read (a world missing from
    # this container) failed the fallback of every slot. Only this slot's file is rolled.
    with tempfile.TemporaryDirectory(prefix="reachable-yaml-") as alone:
        shutil.copy(yaml_path, alone)
        args.player_files_path = alone
        g_args, seed = GMain(args)

    # Find our slot in the generated args
    player_id = next((p for p, n in g_args.name.items() if n == player_name), 1)

    g_args.multi = 1
    g_args.game = {1: game}
    g_args.name = {1: player_name}
    g_args.player_ids = {1}

    # Copy the player's options onto slot 1
    for attr in vars(g_args):
        val = getattr(g_args, attr)
        if isinstance(val, dict) and player_id in val and player_id != 1:
            val[1] = val[player_id]

    gen_steps = [s for s in (
        "generate_early", "create_regions", "create_items",
        "set_rules", "connect_entrances", "generate_basic",
    ) if hasattr(AutoWorld.World, s)]

    mw = MultiWorld(1)
    mw.generation_is_fake = True
    # Universal Tracker does not expose the raw network slot_data as re_gen_passthrough:
    # it first runs the world's interpret_slot_data() hook, which rebuilds structures the
    # network serialization flattened (e.g. Mirror's Edge stores target_times keyed by the
    # MirrorsEdgeLevels enum, but fill_slot_data serializes those keys as plain strings).
    # generate_early() of such worlds then assumes the enum keys are back. Our fake-gen
    # harness must emulate UT here too; otherwise interpret-dependent worlds crash during
    # the reachability pass (AttributeError: 'str' object has no attribute 'value').
    passthrough = slot_data
    if slot_data:
        world_cls = AutoWorld.AutoWorldRegister.world_types.get(game)
        interpret = getattr(world_cls, "interpret_slot_data", None) if world_cls else None
        if interpret is not None:
            try:
                # process_slot_data mutates in place, so hand it a defensive copy.
                result = interpret(dict(slot_data))
                if result:  # UT only overrides re_gen_passthrough when interpret returns truthy.
                    passthrough = result
            except Exception:
                pass  # fall back to the raw slot_data
    mw.re_gen_passthrough = {game: passthrough} if passthrough else {}
    # Universal Tracker sets this attribute on the multiworld; UT-aware worlds (e.g. pokepark)
    # read it when generation_is_fake is True. Our fake-gen harness must emulate UT here too:
    # default to "off" (no deferred-connection enforcement) so those worlds don't crash on a
    # missing attribute during a static reachability pass.
    mw.enforce_deferred_connections = "off"
    mw.set_seed(seed, g_args.race, str(g_args.outputname) if g_args.outputname else None)
    mw.game = {1: game}
    mw.player_name = {1: player_name}
    mw.set_options(g_args)
    mw.state = CollectionState(mw)
    world = mw.worlds[1]

    _replay_slot_data("before_generate_early", world, slot_data)
    for step in gen_steps:
        if step == "set_rules":
            _replay_slot_data("before_set_rules", world, slot_data)
        AutoWorld.call_all(mw, step)
        if step == "generate_early":
            _replay_slot_data("after_generate_early", world, slot_data)
        if step == "create_items":
            _replay_slot_data("after_create_items", world, slot_data)
        if step == "set_rules":
            exclusion_rules(mw, 1, mw.worlds[1].options.exclude_locations.value)
        if step == "generate_basic":
            break

    # mw.precollected_items[1] is left as create_items() filled it, and main() then replaces it
    # with the seed's own starting inventory - see _seed_precollected_items. Starting items are
    # precollected at generation time and are NOT sent via the AP received_items protocol, so
    # dropping them entirely would lose them. CollectionState(mw) auto-collects whatever is in
    # there with event=False (updates reachable_regions); received_items are collected on top -
    # double-collecting a progression item is harmless for boolean has() checks.

    return mw, 1


def _seed_precollected_items(mw, player_id, arch, slot, item_id_to_name) -> None:
    """Replace the regenerated starting inventory with the one the seed actually handed out.

    push_precollected() runs during create_items, and a world is free to draw its starting items
    at random: Sayonara Wild Hearts picks the level you begin with via world.random.choice. Our
    fake generation rolls its own seed, so it hands out a *different* start on every run - three
    consecutive reachability passes on the same save answered Laser Love, Hate Skulls and Forest
    Dub. Reachability was effectively random for those worlds, wrong in both directions: it opened
    a level the player never got and hid the one they did.

    The multidata records what was really precollected (Main.py serializes
    multiworld.precollected_items), so it is the authority. Replace rather than merge: anything the
    regeneration rolled is by definition not what the player started with.

    Except events. Main.py only serializes items with an int id, so a precollected event never reaches
    the multidata - and some worlds start from one: Hollow Knight pushes its start location
    (`Tutorial_01`) as an event in generate_early. Dropping it left the player with no start region and
    nothing ever in logic. Events are the world's own bookkeeping, not a random roll, so the ones the
    regeneration pushed are kept.
    """
    precollected_ids = arch.get("precollected_items", {}).get(slot, [])

    events = [item for item in mw.precollected_items.get(player_id, []) if getattr(item, "code", None) is None]

    items = []
    for item_id in precollected_ids:
        name = item_id_to_name.get(item_id)
        if name is None:
            print(f"Warning: precollected item #{item_id} is not in the datapackage, skipped",
                  file=sys.stderr)
            continue
        try:
            items.append(mw.create_item(name, player_id))
        except Exception as exc:
            # A world updated since the seed was rolled may no longer know the name. Losing one
            # starting item skews the answer; taking down the whole pass would remove it entirely.
            print(f"Warning: could not recreate precollected item '{name}': {exc}", file=sys.stderr)

    mw.precollected_items[player_id] = events + items


# ---------------------------------------------------------------------------
# Trackers, daemon and main
# ---------------------------------------------------------------------------

def _entry_flags(entry: object) -> int:
    """The AP flags of a received item: a NetworkItem's `flags`, the 4th element of a list, 0 when absent."""
    if hasattr(entry, "flags"):
        flags = getattr(entry, "flags")
    elif isinstance(entry, (list, tuple)) and len(entry) > 3:
        flags = entry[3]
    else:
        flags = 0
    try:
        return int(flags or 0)
    except (TypeError, ValueError):
        return 0


_PROGRESSION_OR_USEFUL = 0b011


def _excluded_locations(locations, id_to_name: dict, seed_locations: dict) -> list[dict]:
    """The slot's locations the generation excluded (story 9.63): `exclude_locations` of the player's YAML,
    groups resolved by the world, and whatever the world excludes by its own options. The site sets them aside.

    Only real locations of the seed, named as in its datapackage, sorted by name. The generic fill keeps progression
    and useful items out of an excluded location, but a world may still lock one there itself: the seed's placement
    (`(item, receiving slot, flags)`) decides, and only a location holding filler or a trap is listed."""
    excluded: dict[int, str] = {}
    for loc in locations:
        address = loc.address
        if not isinstance(address, int) or address not in seed_locations:
            continue
        if loc.progress_type != LocationProgressType.EXCLUDED:
            continue
        placed = seed_locations[address]
        flags = placed[2] if isinstance(placed, (list, tuple)) and len(placed) > 2 else 0
        if isinstance(flags, int) and flags & _PROGRESSION_OR_USEFUL:
            continue
        excluded[address] = id_to_name.get(address, loc.name)
    return [{"id": address, "name": name} for address, name in sorted(excluded.items(), key=lambda e: (e[1], e[0]))]


class _SlotTracker:
    """One slot's reachability over a loaded world: the slot's static data, then one fresh
    CollectionState per request, so a request never leaks into the next one."""

    def __init__(self, arch: dict, slot: int, mw: MultiWorld, player_id: int, exact: bool) -> None:
        slot_info = arch["slot_info"]
        net_slot = slot_info[slot]
        self.slot = slot
        self.mw = mw
        self.player_id = player_id
        self.game: str = net_slot.game
        self.player_name: str = net_slot.name

        self.dp = arch.get("datapackage", {}).get(self.game, {})
        self.id_to_loc = {v: k for k, v in self.dp.get("location_name_to_id", {}).items()}
        # Item ids are only unique within a game: two games of a multiworld may share one (Minecraft and a
        # custom apworld). A single table of every game gave an item the name of another game's item, so
        # a name is always read in the game of the slot that receives the item.
        self.items_by_game: dict[str, dict[int, str]] = {
            _game: {_iid: _iname for _iname, _iid in _gdata.get("item_name_to_id", {}).items()}
            for _game, _gdata in arch.get("datapackage", {}).items()
        }
        self.slot_games: dict[int, str] = {s: ns.game for s, ns in slot_info.items()}
        self.slot_names: dict[int, str] = {s: ns.name for s, ns in slot_info.items()}
        self.arch_locs: dict[int, tuple] = arch.get("locations", {}).get(slot, {})

        # Items expected for this slot - static, computed once from seed
        self.expected_counter: Counter = Counter()
        for _slot_locs in arch.get("locations", {}).values():
            for _item_id, _recv_slot, _flags in _slot_locs.values():
                if _recv_slot == slot and _item_id > 0:
                    self.expected_counter[self.item_name(_item_id, slot)] += 1

        self.raw_spheres = arch.get("spheres", [])

        # Prefer the session's own datapackage for ID→name resolution: it matches the IDs
        # in received_items exactly (same generation). The rebuilt world's item_id_to_name
        # can diverge if the apworld was updated after the session was created.
        _arch_id_to_name: dict[int, str] = {
            v: k for k, v in self.dp.get("item_name_to_id", {}).items()
        }
        _world_id_to_name: dict[int, str] = mw.worlds[player_id].item_id_to_name
        self.item_id_to_name: dict[int, str] = {**_world_id_to_name, **_arch_id_to_name}
        if not exact:
            _seed_precollected_items(mw, player_id, arch, slot, self.item_id_to_name)
        self.event_locations = [loc for loc in mw.get_locations(player_id) if not loc.address]
        # Static: the exclusions are set at generation, not by the state of the game.
        self.excluded_locations = _excluded_locations(mw.get_locations(player_id), self.id_to_loc, self.arch_locs)

    def item_name(self, item_id: int, recv_slot: int) -> str:
        """The item's name in the game of the slot that receives it."""
        return self.items_by_game.get(self.slot_games.get(recv_slot, ""), {}).get(item_id, f"#{item_id}")

    # ── Per-request computation (fast once multiworld is loaded) ──────────────

    def compute(self, checked_ids: set[int], received_items: list) -> dict:
        """Compute reachability from in-memory state.

        checked_ids: set of checked location IDs for this slot.
        received_items: list of [item_id, sender_slot, location_id(, flags)] tuples/lists, or NetworkItems.
        The AP flags (progression, useful, trap) are optional: an older bridge sends three elements.
        """
        mw, player_id, slot = self.mw, self.player_id, self.slot
        arch_locs, id_to_loc, slot_names = self.arch_locs, self.id_to_loc, self.slot_names
        dp, item_id_to_name = self.dp, self.item_id_to_name
        missing_ids = set(arch_locs.keys()) - checked_ids

        cs = CollectionState(mw)
        item_counts: Counter = Counter()
        item_flags: dict[str, int] = {}
        for entry in received_items:
            item_id = entry[0] if isinstance(entry, (list, tuple)) else (entry.item if hasattr(entry, "item") else 0)
            if item_id <= 0 or item_id not in item_id_to_name:
                continue
            name = item_id_to_name[item_id]
            item_flags[name] = item_flags.get(name, 0) | _entry_flags(entry)
            world_item = mw.create_item(name, player_id)
            # prevent_sweep: collect() otherwise runs a full sweep_for_advancements as soon as an
            # item changes the state. The rebuilt world is not filled, so that sweep picks up the
            # locked items (MM's starting Hero's Shield and Kokiri Sword...), which received_items
            # already holds once their location is checked: they counted twice and count-based
            # logic read one Progressive Shield as the Mirror Shield. Only the event sweep below.
            cs.collect(world_item, prevent_sweep=True)
            item_counts[name] += 1

        cs.sweep_for_advancements(locations=self.event_locations)

        reachable_ids: set[int] = {
            loc.address
            for loc in mw.get_reachable_locations(cs, player_id)
            if loc.address is not None and not isinstance(loc.address, list)
        }

        def loc_entry(loc_id: int) -> dict:
            name = id_to_loc.get(loc_id, f"#{loc_id}")
            item_id_l, recv_slot, flags = arch_locs.get(loc_id, (0, slot, 0))
            return {
                "id": loc_id,
                "name": name,
                "item": {
                    "id": item_id_l,
                    "name": self.item_name(item_id_l, recv_slot),
                    "flags": flags,
                    "slot": recv_slot,
                    "slot_name": slot_names.get(recv_slot, f"Slot {recv_slot}"),
                },
            }

        reachable_unchecked = [loc_entry(i) for i in reachable_ids if i in missing_ids]
        reachable_checked   = [loc_entry(i) for i in reachable_ids if i in checked_ids]
        unreachable         = [loc_entry(i) for i in missing_ids if i not in reachable_ids]
        checked_not_reach   = [loc_entry(i) for i in checked_ids if i not in reachable_ids]

        items_out = [
            {"id": dp.get("item_name_to_id", {}).get(name, 0), "name": name, "count": count, "flags": item_flags.get(name, 0)}
            for name, count in item_counts.most_common()
        ]

        not_received_counter = self.expected_counter - item_counts
        items_not_received_out = [
            {"id": dp.get("item_name_to_id", {}).get(name, 0), "name": name, "count": count}
            for name, count in not_received_counter.most_common()
        ]

        def sphere_loc_entry(loc_id: int) -> dict:
            entry = loc_entry(loc_id)
            if loc_id in checked_ids:
                entry["check_status"] = "checked"
            elif loc_id in reachable_ids:
                entry["check_status"] = "reachable"
            else:
                entry["check_status"] = "blocked"
            return entry

        spheres_out = []
        for _i, _sphere in enumerate(self.raw_spheres):
            _ids = sorted(_sphere.get(slot, set()))
            if not _ids:
                continue
            _s_checked = [_l for _l in _ids if _l in checked_ids]
            _s_reach   = [_l for _l in _ids if _l in reachable_ids and _l not in checked_ids]
            _s_future  = [_l for _l in _ids if _l not in checked_ids and _l not in reachable_ids]
            if len(_s_checked) == len(_ids):
                _status = "past"
            elif _s_reach:
                _status = "current"
            else:
                _status = "future"
            spheres_out.append({
                "index": _i,
                "status": _status,
                "counts": {
                    "total": len(_ids),
                    "checked": len(_s_checked),
                    "reachable": len(_s_reach),
                    "blocked": len(_s_future),
                },
                "locations": [sphere_loc_entry(_l) for _l in _ids],
            })

        return {
            "game": self.game,
            "player": self.player_name,
            "reachable_unchecked": reachable_unchecked,
            "reachable_checked": reachable_checked,
            "unreachable_unchecked": unreachable,
            "checked_unreachable": checked_not_reach,
            "items_received": items_out,
            "items_not_received": items_not_received_out,
            "spheres": spheres_out,
            "excluded_locations": self.excluded_locations,
            "counts": {
                "checked": len(checked_ids),
                "total": len(arch_locs),
                "reachable_now": len(reachable_unchecked),
            },
        }


class _SessionTrackers:
    """Every slot of a session over one loaded world (story 17.28).

    The exact path rebuilds the whole multiworld - every player's world - so one rebuild serves all
    slots: one daemon per session instead of one per slot cuts the startup CPU and the memory by the
    number of slots. A slot the exact path cannot serve (no spoiler, divergence) gets its own
    single-player rebuild, built the first time it is asked for - and only that slot: the others keep
    the real world (story 17.31). A slot that cannot be built keeps
    its error: it is answered again without another try, and the other slots keep working.
    """

    def __init__(self, arch_path: str, yamls_dir: str) -> None:
        self.arch_path = arch_path
        self.yamls_dir = yamls_dir
        self.arch = load_archipelago(arch_path)
        self._exact: MultiWorld | None = None
        self._exact_diverging: dict[int, str] = {}
        self._exact_tried = False
        self._trackers: dict[int, _SlotTracker] = {}
        self._failures: dict[int, ValueError] = {}

    def load_exact(self) -> None:
        """Rebuild the real multiworld once (the expensive part), or settle on the fallback."""
        if not self._exact_tried:
            self._exact_tried = True
            loaded = _load_exact_multiworld(self.arch_path, self.yamls_dir, self.arch)
            if loaded is not None:
                self._exact, self._exact_diverging = loaded

    def tracker(self, slot: int) -> _SlotTracker:
        """The slot's tracker, built on first use; raises ValueError with the reason it cannot be."""
        if slot in self._trackers:
            return self._trackers[slot]
        if slot in self._failures:
            raise self._failures[slot]
        try:
            tracker = self._build(slot)
        except RequiredFileUnavailable as exc:
            self._failures[slot] = exc
            raise
        except Exception as exc:
            self._failures[slot] = ValueError(str(exc))
            raise ValueError(str(exc)) from exc
        self._trackers[slot] = tracker
        return tracker

    def _build(self, slot: int) -> _SlotTracker:
        net_slot = self.arch["slot_info"].get(slot)
        if net_slot is None:
            raise ValueError(f"slot {slot} not found")
        self.load_exact()
        if self._exact is not None and slot not in self._exact_diverging:
            # The real world: slot numbers are the generation's, the starting inventory is the one
            # handed out, every roll is the seed's.
            return _SlotTracker(self.arch, slot, self._exact, slot, exact=True)

        game: str = net_slot.game
        # Story 17.36: the slot's own YAML, never another player's (the first file of the folder
        # used to stand in when the file name did not match the slot name).
        yaml_path = _slot_yaml(self.yamls_dir, net_slot.name)
        if yaml_path is None:
            raise ValueError(f"no yaml found for slot {slot} ({net_slot.name}) in {self.yamls_dir}")
        try:
            mw, player_id = build_multiworld(game, net_slot.name, str(yaml_path), self.arch.get("slot_data", {}).get(slot, {}))
        except Exception as exc:
            # Story 44.4: a world that reads the player's file (a ROM) while building its logic cannot be
            # tracked without it, and ArchiLAN never keeps it. Said in words, with the file named.
            required = required_file_record(exc, AutoWorld.AutoWorldRegister.world_types)
            if required is not None:
                raise RequiredFileUnavailable(required) from exc
            # Story 17.36: generation had this world, the session's container does not.
            if _NO_WORLD_MARKER in str(exc):
                raise ValueError(
                    f"Le suivi de ce jeu n'est pas disponible : le monde « {game} » n'est pas installé "
                    "sur le serveur de la partie."
                ) from exc
            # A single world that fails to fake-generate (e.g. a buggy apworld whose generate_early
            # raises) must not take down the whole daemon: the bridge gets a structured error for
            # this slot and the other slots keep working.
            raise ValueError(f"reachability generation failed for {game}: {exc}") from exc
        return _SlotTracker(self.arch, slot, mw, player_id, exact=False)

    def compute(self, slot: int, checked_ids: set[int], received_items: list) -> dict:
        return self.tracker(slot).compute(checked_ids, received_items)


class RequiredFileUnavailable(ValueError):
    """The slot's world reads the player's file while building its logic (story 44.4): no tracking without it."""

    def __init__(self, record: dict):
        self.record = record
        name = record.get("description") or record.get("file") or record.get("setting")
        super().__init__(
            f"Le suivi de ce jeu n'est pas disponible : il a besoin du fichier « {name} », "
            "qu'ArchiLAN ne conserve pas après la génération."
        )


def _error_payload(exc: Exception) -> dict:
    """The error line the bridge relays; it names the missing file when that is the reason."""
    payload = {"error": str(exc)}
    record = getattr(exc, "record", None)
    if record is None and isinstance(exc.__cause__, RequiredFileUnavailable):
        record = exc.__cause__.record
    if record is not None:
        payload["requiredFile"] = record
    return payload


def _serve(session: _SessionTrackers, default_slot: int | None) -> None:
    """Daemon loop: one JSON request line in, one JSON result line out.

    Request: {"slot": N, "checked_locations": [...], "received_items": [[id,sender,loc], ...]}
    (`slot` may be left out by a per-slot daemon, which answers for its own slot).
    """
    _emit({"ready": True})
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            slot = req.get("slot", default_slot)
            if slot is None:
                _emit({"error": "request without a slot"})
                continue
            _emit(session.compute(int(slot), set(req.get("checked_locations", [])), req.get("received_items", [])))
        except Exception as exc:
            _emit(_error_payload(exc))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--archipelago", required=True)
    parser.add_argument("--yamls", required=True)
    parser.add_argument("--apsave", required=False, default=None)
    parser.add_argument("--slot", type=int, default=1)
    parser.add_argument(
        "--daemon", action="store_true",
        help="Persistent mode: read JSON requests from stdin, write JSON results to stdout",
    )
    parser.add_argument(
        "--session", action="store_true",
        help="With --daemon: one daemon for every slot of the session, each request naming its slot",
    )
    args = parser.parse_args()

    # ── One-time setup (expensive) ────────────────────────────────────────────

    session = _SessionTrackers(args.archipelago, args.yamls)

    if args.daemon and args.session:
        # Story 17.28: the world is rebuilt once, before ready; each slot's tracker on first request.
        session.load_exact()
        _serve(session, default_slot=None)
        return

    slot = args.slot
    try:
        session.tracker(slot)
    except ValueError as exc:
        # In daemon mode the bridge reads it as a non-ready line and reports it; in one-shot mode
        # the bridge extracts {"error": ...} from stdout. Either way the other slots keep working.
        _emit(_error_payload(exc))
        sys.exit(1)

    if args.daemon:
        _serve(session, default_slot=slot)
        return

    # One-shot mode: read state from env var, stdin, or fall back to --apsave.
    checked_ids: set[int] = set()
    received_items: list = []
    state_from_stdin = False
    state_env = os.environ.get("REACHABLE_STATE_JSON")
    if state_env:
        try:
            req = json.loads(state_env)
            checked_ids = set(req.get("checked_locations", []))
            received_items = req.get("received_items", [])
            state_from_stdin = True
        except (json.JSONDecodeError, Exception):
            pass
    if not state_from_stdin and not sys.stdin.isatty():
        line = sys.stdin.readline().strip()
        if line:
            try:
                req = json.loads(line)
                checked_ids = set(req.get("checked_locations", []))
                received_items = req.get("received_items", [])
                state_from_stdin = True
            except (json.JSONDecodeError, Exception):
                pass
    if not state_from_stdin and args.apsave and os.path.isfile(args.apsave):
        save = load_apsave(args.apsave)
        loc_checks = _slot_map(save.get("location_checks", {}))
        checked_ids = set(loc_checks.get(slot, set()))
        ri_map = _slot_map(save.get("received_items", {}))
        received_items = ri_map.get(slot, [])
    _emit(session.compute(slot, checked_ids, received_items))


if __name__ == "__main__":
    main()
