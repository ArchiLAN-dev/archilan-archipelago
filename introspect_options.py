#!/usr/bin/env python3
"""
Introspect Archipelago apworld option types + location names and emit JSON to stdout.

Output: {"options": {"option_key": {"type": "range|choice|toggle|text|weights|dict",
                                    "defaultWeights": {key: int}}},
         "locations": ["Location Name", ...],
         "items": ["Item Name", ...],
         "itemGroups": {"Group": ["Item Name", ...]}}

"defaults", "validKeys" and "keys" are only present for "dict" (OptionDict) options.
"keys" maps a sub-setting to the values it accepts, and is emitted ONLY from a `schema`
declared by the option class - never guessed from a docstring or from the defaults.
"locations" is the STATIC location list (the World class's location_name_to_id keys) -
options-dependent locations are not reflected, so consumers treat it as a hint.
"items" and "itemGroups" (story 9.58) are the same kind of static hint for the options that take item
names (start_hints, start_inventory, local_items...): item_name_to_id keys, item_name_groups without the
implicit "Everything" group.
"""
import argparse
import dataclasses
import importlib
import json
import os
import pathlib
import re
import sys
import traceback
import types
import typing
import zipfile

# Story 38.31: stdout carries the JSON and nothing else. An apworld that prints at import ("C compression module
# not found") would otherwise sit in front of it, and the orchestrator, which stores stdout as-is, could no longer
# read the locations. Everything written until the end goes to stderr; only the final JSON reaches the real stdout.
# The redirect is on file descriptor 1, not only `sys.stdout`: worlds also write through `sys.__stdout__`, straight
# to the descriptor, or from a subprocess (Cookie Clicker, Dolphin-based worlds, vendored zips).
from generation_setup import reserve_stdout_for_json  # noqa: E402

_JSON_OUT = reserve_stdout_for_json()

# Kivy: suppress its argument parser and env-var hooks.
os.environ.setdefault("KIVY_NO_ARGS", "1")
os.environ.setdefault("KIVY_NO_ENV_CONFIG", "1")

ARCH_SRC = "/app/ArchipelagoSrc"

# ─── Specific pre-stubs ───────────────────────────────────────────────────────

_mu = types.ModuleType("ModuleUpdate")
_mu.update = lambda *a, **kw: None  # type: ignore[attr-defined]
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
# that name, and a world written against it does `from orjson import orjson`. A stub without it
# turns a missing optional dependency into an unimportable world.
#
# Kept identical to generate_multiworld.py on purpose: a world that generates must also introspect.
# The two drifted apart here, and clair_obscur generated fine for months while its option types were
# never introspected at all - silently, because introspection runs in the background at upload.
import json as _json  # noqa: E402 - block kept identical to generate_multiworld.py, see above
try:
    import orjson as _orjson  # noqa: F401
except ImportError:
    _orjson = types.ModuleType("orjson")
    _orjson.loads = _json.loads  # type: ignore[attr-defined]
    _orjson.dumps = lambda obj, **kw: _json.dumps(obj, default=str).encode()  # type: ignore[attr-defined]
    sys.modules["orjson"] = _orjson
if not hasattr(_orjson, "orjson"):
    _orjson.orjson = _orjson  # type: ignore[attr-defined]

# tkinter / _tkinter: GUI toolkit not available in headless containers (the extension ships
# without its libtk8.6.so). Mirrors generate_multiworld.py, so a world whose client UI
# imports tkinter at module level introspects here exactly as it generates.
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

try:
    import pkg_resources  # noqa: F401
except ImportError:
    from pip._vendor import pkg_resources as _pr  # type: ignore[no-redef]
    sys.modules["pkg_resources"] = _pr

# ─── Worlds stub + source tree ────────────────────────────────────────────────

_worlds_stub = types.ModuleType("worlds")
_worlds_stub.__path__ = [f"{ARCH_SRC}/worlds"]
_worlds_stub.__package__ = "worlds"
# Point at the real worlds/__init__.py so apworlds that resolve files relative to
# `worlds.__file__` work (e.g. yugiohgx: os.path.dirname(worlds.__file__)/_bizhawk.apworld).
_worlds_stub.__file__ = f"{ARCH_SRC}/worlds/__init__.py"
sys.modules["worlds"] = _worlds_stub
sys.path.insert(0, ARCH_SRC)

parser = argparse.ArgumentParser()
parser.add_argument("--world_directory", required=True)
args = parser.parse_args()

from worlds.AutoWorld import AutoWorldRegister, World  # noqa: E402
from Utils import local_path, user_path  # noqa: E402

_worlds_stub.AutoWorldRegister = AutoWorldRegister
_worlds_stub.World = World
_worlds_stub.local_folder = f"{ARCH_SRC}/worlds"
_user_folder = user_path("worlds") if user_path() != local_path() else user_path("custom_worlds")
try:
    os.makedirs(_user_folder, exist_ok=True)
except OSError:
    _user_folder = None
_worlds_stub.user_folder = _user_folder
_worlds_stub.failed_world_loads = {}  # dict since AP 0.6.8 (game name -> reason); Generate calls .keys()
_worlds_stub.world_sources = []  # filled with the apworlds to load, before any is imported (story 38.21)


def _worlds_getattr(name):
    """Resolve `worlds.<name>` as a sub-module on first attribute access.

    Apworlds that write `worlds.Files.APDeltaPatch` - attribute access instead of an explicit
    `import worlds.Files` - hit this path. A full generation happens to work without it, because a
    neighbouring world in the catalogue imported the sub-module first; a script that loads one world
    in isolation has no such neighbour.

    Copied from generate_template.py, which has had it all along. Strictly failure-reducing: it only
    fires where the stub would otherwise raise AttributeError.
    """
    # Dunder attributes are never sub-modules; behave like a normal module and let the standard
    # machinery handle them instead of attempting a bogus `worlds.__x__` import.
    if name.startswith("__") and name.endswith("__"):
        raise AttributeError(f"module 'worlds' has no attribute {name!r}")
    full = f"worlds.{name}"
    if full in sys.modules:
        mod = sys.modules[full]
    else:
        try:
            mod = importlib.import_module(full)
        except ImportError:
            raise AttributeError(f"module 'worlds' has no attribute {name!r}")
    setattr(_worlds_stub, name, mod)
    return mod


_worlds_stub.__getattr__ = _worlds_getattr  # type: ignore[attr-defined]

# Archipelago reserves "random" as a Choice keyword; some apworlds define `option_random` anyway and
# the metaclass asserts. On that assertion we strip the offending members and retry, so the world
# still loads - rune4, smash64 and untitled_goose_game all need this.
#
# Shared with every script that loads apworlds (generation_setup.py, story 9.55): a world whose
# template generates has to be loadable here too.
from generation_setup import apworld_extract_dir, apworld_sources, declared_required_files, install_permissive_choice_meta  # noqa: E402
install_permissive_choice_meta()

# ─── World imports: honest first, stub only what is truly missing ────────────
# See apworld_import.py: a world that ships its own fallback for a missing dependency
# takes it, and only a module proven missing gets stubbed.
from apworld_import import import_world  # noqa: E402
from option_schema import schema_sub_values  # noqa: E402
from world_names import item_groups, static_items, static_locations  # noqa: E402

# ── Load custom apworld ───────────────────────────────────────────────────────

def _sanitize_pkg_name(name: str) -> str:
    """A Python-importable name for an apworld folder that is not one (e.g. "Twilight Princess")."""
    sanitized = re.sub(r"[^A-Za-z0-9_]", "_", name)
    if sanitized and sanitized[0].isdigit():
        sanitized = "_" + sanitized
    return sanitized


def _detect_pkg(entries: list[str]) -> tuple[str, str] | None:
    """The apworld's package folder, and the archive directory that holds it.

    Returns `(package name, path of its parent relative to the archive root)`.

    The parent used to be assumed to be the archive root, and only an `__init__.py` sitting exactly
    one level down counted. A package nested deeper (`worlds/<name>/__init__.py`) is now found too,
    with the directory that holds it.

    The shallowest `__init__.py` wins, so a world that also ships sub-packages still resolves to its
    own root rather than to one of them.

    Entry names are read with `\\` as a separator: archives zipped on Windows carry them. fez,
    dungeon_clawler and nrftw were once blamed on a nested layout; they are flat, Windows-zipped
    archives, and what failed was the extraction (see `_extract_apworld`, story 38.19).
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


def _print_layout(apworld: str, entries: list[str], pkg: str, parent: str, pkg_root: str) -> None:
    """What the archive actually looks like, printed next to the failure it explains.

    A load failure used to say only which module was missing, which is not enough to tell a bad
    archive layout from a bad import inside the world. Three worlds were "fixed" on a wrong guess
    about their layout because nobody could see it; this makes the next one answerable from the log.
    """
    print(f"Layout of {apworld}: package={pkg!r} parent={parent!r}", file=sys.stderr)
    try:
        expected = os.path.join(pkg_root, pkg, "__init__.py")
        print(f"  {expected} exists: {os.path.isfile(expected)}", file=sys.stderr)
        print(f"  extracted root holds: {sorted(os.listdir(pkg_root))[:12]}", file=sys.stderr)
    except OSError as err:
        print(f"  could not inspect the extracted tree: {err}", file=sys.stderr)
    print(f"  archive entries ({len(entries)}): {entries[:12]}", file=sys.stderr)


def _extract_apworld(apworld: str, dest: str) -> None:
    """Extract an apworld, reading `\\` in its entry names as a directory separator.

    An archive zipped on Windows names its entries `fez\\__init__.py`. On Linux `extractall` only
    converts `os.sep`, so it wrote flat files literally named `fez\\__init__.py` at the root of the
    temp directory, no `fez/` package, and `import worlds.fez` failed (fez, dungeon_clawler and
    nrftw, story 38.19). The generation, template and reachability scripts already normalized each
    member; this one used `extractall` and did not.

    `ZipFile.extract` still sanitizes the normalized name (no absolute path, no `..`), so an entry
    cannot land outside `dest`.
    """
    with zipfile.ZipFile(apworld) as zf:
        for member in zf.infolist():
            member.filename = member.filename.replace("\\", "/")
            zf.extract(member, dest)


_loaded_pkg_names: list[str] = []

_worlds_stub.world_sources.extend(apworld_sources(args.world_directory))
for _apw in sorted(pathlib.Path(args.world_directory).glob("*.apworld")):
    try:
        with zipfile.ZipFile(str(_apw)) as zf:
            entries = zf.namelist()
        if not entries:
            continue
        detected = _detect_pkg(entries)
    except Exception as exc:
        print(f"Warning: could not inspect {_apw.name}: {exc}", file=sys.stderr)
        continue

    if detected is None:
        print(f"Warning: skipping {_apw.name}: could not detect package name", file=sys.stderr)
        continue

    raw_pkg_name, pkg_parent = detected

    # An apworld may ship its sources under a display-name folder that is not a valid Python
    # identifier ("Twilight Princess"). Sanitize and rename it below instead of skipping, so its
    # option types and location list are introspected like any other world (issue #278).
    pkg_name = raw_pkg_name if raw_pkg_name.isidentifier() else _sanitize_pkg_name(raw_pkg_name)
    if not pkg_name or not pkg_name.isidentifier():
        print(f"Warning: skipping {_apw.name}: invalid package name '{raw_pkg_name}'", file=sys.stderr)
        continue

    world_mod_name = f"worlds.{pkg_name}"
    if world_mod_name in sys.modules:
        continue

    _tmp_dir = apworld_extract_dir()
    _extract_apworld(str(_apw), _tmp_dir)

    # What goes on the import path is the directory *containing* the package, which is the archive
    # root only when the package sits directly under it.
    _pkg_root = os.path.join(_tmp_dir, *pkg_parent.split("/")) if pkg_parent else _tmp_dir

    if raw_pkg_name != pkg_name:
        _raw_dir = os.path.join(_pkg_root, raw_pkg_name)
        if os.path.isdir(_raw_dir):
            os.rename(_raw_dir, os.path.join(_pkg_root, pkg_name))

    _worlds_stub.__path__.insert(0, _pkg_root)
    try:
        import_world(
            world_mod_name,
            on_stub=lambda name, apw=_apw.name: print(
                f"Note: stubbed missing module '{name}' for {apw}", file=sys.stderr),
        )
        _loaded_pkg_names.append(pkg_name)
    except Exception as exc:
        _worlds_stub.__path__.remove(_pkg_root)
        print(f"Warning: failed to load {_apw.name} ({pkg_name}): {exc}", file=sys.stderr)
        _print_layout(_apw.name, entries, pkg_name, pkg_parent, _pkg_root)
        traceback.print_exc(file=sys.stderr)

# ── Find registered game ──────────────────────────────────────────────────────

_apworld_prefixes = tuple(f"worlds.{p}" for p in _loaded_pkg_names)
apworld_games = [
    g for g, cls in AutoWorldRegister.world_types.items()
    if getattr(cls, "__module__", "").startswith(_apworld_prefixes)
]
if not apworld_games:
    print("No game registered from the apworld(s) in --world_directory", file=sys.stderr)
    sys.exit(1)

game = apworld_games[0]
world_cls = AutoWorldRegister.world_types[game]

# ── Classify option types ─────────────────────────────────────────────────────

# Import base option classes; gracefully skip any that don't exist in this AP version.
def _try_import(name: str):
    try:
        mod = importlib.import_module("Options")
        return getattr(mod, name, None)
    except Exception:
        return None

_OptionDict = _try_import("OptionDict")
_Toggle     = _try_import("Toggle")
_Choice     = _try_import("Choice")
_Range      = _try_import("Range")
_OptionList = _try_import("OptionList")
_FreeText   = _try_import("FreeText")


def classify(field_type: type) -> str | None:
    """Map a Python option class to our TemplateOptionType string."""
    if not isinstance(field_type, type):
        return None
    try:
        # OptionDict before Choice - OptionDict may not inherit from Choice but
        # check order matters if a future version changes the hierarchy.
        if _OptionDict and issubclass(field_type, _OptionDict):
            return "dict"
        # Toggle before Choice - Toggle subclasses Choice in some AP versions.
        if _Toggle and issubclass(field_type, _Toggle):
            return "toggle"
        if _Choice and issubclass(field_type, _Choice):
            return "choice"
        if _Range and issubclass(field_type, _Range):
            return "range"
        if _OptionList and issubclass(field_type, _OptionList):
            return "text"
        if _FreeText and issubclass(field_type, _FreeText):
            return "text"
    except TypeError:
        pass
    return None


# ── Inspect options_dataclass ─────────────────────────────────────────────────

result: dict[str, dict] = {}

if hasattr(world_cls, "options_dataclass") and world_cls.options_dataclass is not None:
    try:
        hints = typing.get_type_hints(world_cls.options_dataclass)
    except Exception:
        hints = {}

    for field in dataclasses.fields(world_cls.options_dataclass):
        # Prefer resolved hint; fall back to raw field.type if it's not a string annotation.
        field_type = hints.get(field.name)
        if field_type is None and not isinstance(field.type, str):
            field_type = field.type
        if field_type is None:
            continue

        typ = classify(field_type)
        if typ is None:
            continue

        entry: dict = {"type": typ}

        if typ == "dict":
            # An OptionDict maps a setting name to what that setting is worth - a string, a
            # number, a bool, or a nested block. It used to be reported as "weights", whose
            # serializer coerces every value with int(): "player_name" raised, the bare except
            # swallowed it, and the option reached the editor typed wrong AND with no defaults.
            try:
                default = field_type.default
                if isinstance(default, dict):
                    entry["defaults"] = {str(k): v for k, v in default.items()}
            except Exception:
                pass
            try:
                valid_keys = getattr(field_type, "valid_keys", None)
                if valid_keys:
                    entry["validKeys"] = sorted(str(k) for k in valid_keys)
            except Exception:
                pass
            # Story 9.51: what each sub-setting accepts, when - and only when - the world
            # declared a Schema saying so. Absent for every world that did not; see
            # option_schema.py for why nothing is inferred in that case.
            try:
                sub_values = schema_sub_values(field_type)
                if sub_values:
                    entry["keys"] = sub_values
            except Exception:
                pass

        if typ == "range":
            # Authoritative bounds + default from the Range option class
            # (range_start / range_end / default), so consumers don't have to
            # scrape template comments or guess.
            try:
                range_start = getattr(field_type, "range_start", None)
                range_end = getattr(field_type, "range_end", None)
                range_default = getattr(field_type, "default", None)
                # bool is an int subclass; ranges never use it - exclude defensively.
                if isinstance(range_start, int) and not isinstance(range_start, bool):
                    entry["min"] = range_start
                if isinstance(range_end, int) and not isinstance(range_end, bool):
                    entry["max"] = range_end
                if isinstance(range_default, int) and not isinstance(range_default, bool):
                    entry["default"] = range_default
            except Exception:
                pass

        result[field.name] = entry

# ── Extract location names (static list from the World class) ──────────────────
# location_name_to_id maps every network-addressable check to its id; its keys are
# the canonical location names used by priority_locations / exclude_locations /
# start_location_hints. This is the *static* list: options-dependent checks are not
# reflected here, so consumers must treat it as a suggestion hint, not a source of truth.
locations = static_locations(world_cls)
# Story 9.58: the item names and groups, for the options that take items.
items = static_items(world_cls)
groups = item_groups(world_cls)

# Story 44.3: the files this world declares (a ROM...), so the launcher can be asked for one.
required_files = declared_required_files(world_cls)

print(json.dumps({"options": result, "locations": locations, "items": items, "itemGroups": groups, "requiredFiles": required_files}), file=_JSON_OUT)
_JSON_OUT.flush()
