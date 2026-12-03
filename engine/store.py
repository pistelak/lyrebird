"""In-memory scenario/override store, read from JSON under the active profile.

Nothing here writes into a profile: scenario files are written by whoever authors them, and
`reload_scenarios` is the one way an edited file reaches a running proxy. A file that does not load
whole refuses the whole reload, which is why validation lives at load and nowhere else.

Single-loop safety: mitmproxy runs one asyncio loop, and the aiohttp control server runs on that
same loop, so flow-hook reads and control-API calls are serialised — no locking required.

Every name that becomes a path component (a scenario name) is validated and the resolved path is
checked for containment before any read or listing. These names arrive from an unauthenticated
local HTTP API, so they are treated as untrusted input.
"""

from __future__ import annotations

import json
import re
import secrets
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import config
import rules

# Deliberately strict: a path component, never a path.
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class UnsafeName(ValueError):
    pass


class ReloadRefused(RuntimeError):
    """A reload that published nothing. `problems` is why, one line each."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


class UnknownDevice(LookupError):
    """The named simulator UDID is not attached to this proxy."""


class DeviceRequired(RuntimeError):
    """An unscoped device operation was attempted with zero or multiple simulators attached."""


class DeviceAlreadyAttached(RuntimeError):
    """That simulator UDID is already attached to this proxy."""


class UnknownScenario(LookupError):
    """The named scenario is not loaded in this profile."""


@dataclass
class DeviceState:
    """Per-simulator runtime state: which scenario it runs, its own cursors/answer counters, and its
    own bounded recent-traffic ring buffer.

    `attachment_id` is minted per attachment so an in-flight delay or patch started before detach
    cannot apply after the same UDID is detached and reattached.
    """

    udid: str
    name: str
    active_name: str = "default"
    runtime: dict[str, dict] = field(default_factory=dict)
    attachment_id: str = field(default_factory=lambda: secrets.token_hex(8))
    inline_scenario: dict | None = None
    recent: deque[tuple[int, dict]] = field(default_factory=lambda: deque(maxlen=config.RECENT_CAP))


def safe_component(name: object, kind: str = "name") -> str:
    value = str(name or "")
    if not _SAFE_NAME.match(value):
        raise UnsafeName(
            f"invalid {kind} {value!r} — use letters, digits, dot, dash or underscore "
            f"(max 64 characters, no path separators)"
        )
    return value


def _contained(parent: Path, *parts: str) -> Path:
    """Resolve `parent/parts...` and refuse anything that escapes it, belt-and-braces on top of
    `safe_component`.

    Containment is checked against the **profile root** as well as the immediate parent: proving
    only that a path sits under `scenarios/` is not enough if `scenarios/` is itself a symlink
    pointing somewhere else.
    """
    candidate = parent.joinpath(*parts)
    try:
        resolved = candidate.resolve()
        roots = [parent.resolve(), config.PROFILE_DIR.resolve()]
    except (OSError, RuntimeError) as error:
        # RuntimeError as well as OSError: `Path.resolve()` raises `RuntimeError("Symlink loop
        # from …")` for a link that points at itself, and it is not an OSError. Startup reads every
        # scenario file through here, so an uncaught one is a self-referencing file in `scenarios/`
        # stopping the proxy from starting at all — and an offline command dying on a traceback
        # instead of the JSON diagnostics it promises. "I could not resolve it" is the honest
        # verdict for both, and it is a refusal, not a pass.
        raise UnsafeName(f"cannot resolve path: {error}") from None
    for root in roots:
        if not resolved.is_relative_to(root):
            raise UnsafeName(f"path escapes {root}")
    # The resolved path, not the candidate: the loader reads what passed the check, so a link
    # retargeted outside the profile between this check and the read is not what gets read — see
    # test_the_loader_reads_the_path_that_passed_containment.
    return resolved


def scenario_parts(name: object) -> tuple[str, str]:
    """Split a scenario identity into `(group, leaf)`, validating both as path components.

    Scenarios nest exactly one level: `orders-outage` is `("", "orders-outage")` and
    `checkout/orders-outage` is `("checkout", "orders-outage")`. Every component still goes through
    `safe_component`; the separator is never handed to it, because loosening that pattern to accept
    one would loosen it for every other caller too.

    The depth refusal keeps the words "invalid scenario name": `../../etc/passwd` reaches this
    branch rather than `safe_component`, and the CLI tests assert that wording — see
    test_qualified_names_refuse_traversal_separators_and_depth.
    """
    value = str(name or "")
    group, separator, leaf = value.partition("/")
    if not separator:
        return "", safe_component(value, "scenario name")
    if "/" in leaf:
        raise UnsafeName(f"invalid scenario name {value!r} — scenarios nest one level deep (group/name)")
    return safe_component(group, "scenario group"), safe_component(leaf, "scenario name")


def scenario_group(name: object) -> str:
    """The group a scenario identity names, or `""` for one at the root of `scenarios/`."""
    return scenario_parts(name)[0]


def scenario_path(name: str) -> Path:
    """Where the scenario called `name` lives. Resolves only — it creates nothing."""
    group, leaf = scenario_parts(name)
    if not group:
        return _contained(config.SCENARIOS_DIR, f"{leaf}.json")
    return _contained(config.SCENARIOS_DIR, group, f"{leaf}.json")


def scenario_identity(file: Path) -> str:
    """The identity a discovered file carries: `name`, or `group/name` one level down.

    Raises `UnsafeName` for anything else — a third level, or a component that could not be one.
    """
    parent = file.parent
    if parent == config.SCENARIOS_DIR:
        return scenario_parts(file.stem)[1]
    if parent.parent == config.SCENARIOS_DIR:
        group, leaf = scenario_parts(f"{parent.name}/{file.stem}")
        return f"{group}/{leaf}"
    raise UnsafeName(f"invalid scenario name {file.stem!r} — scenarios nest one level deep (group/name)")


def _relative_label(file: Path) -> str:
    """How a problem line names a file: `broken.json`, or `checkout/broken.json` inside a group.

    Never raises, because it labels the files that could *not* be identified as well as the ones
    that could — a `.hidden.json` has to produce a verdict, not a traceback. Root labels are
    unchanged, so the existing `skipped broken.json:` assertions still hold.
    """
    try:
        return file.relative_to(config.SCENARIOS_DIR).as_posix()
    except ValueError:
        return file.name


def _entries(directory: Path) -> tuple[list[Path], str | None]:
    """What is in `directory`, or the message saying it could not be read.

    A directory that cannot be listed is a reported problem, never an empty one: "there is nothing
    here" is a different claim from "I could not look" — see
    test_an_unreadable_group_is_a_reported_problem_not_an_empty_group.
    """
    try:
        return list(directory.iterdir()), None
    except OSError as error:
        return [], f"cannot read {_relative_label(directory)}/: {error}"


def _classify(entries: list[Path]) -> tuple[list[Path], list[Path], list[tuple[str | None, str]]]:
    """Sort one directory's entries into `(files, directories, problems)`.

    Every entry a person could have meant as a scenario is accounted for. Three shapes are easy to
    drop silently, and each of them was:

    - a `.json` entry that answers False to `is_file()` — a self-referencing or dangling link — is
      still a candidate file, because the loader has a verdict for it and an operator hand-editing
      this directory needs to read it (test_a_scenario_file_that_points_at_itself_does_not_stop_the_proxy_starting);
    - a *directory* named `default.json` is not a group, whatever `safe_component` makes of the
      name: treated as one it would have been scanned for scenarios inside, and an empty one would
      have produced no problem at all while `up --use default` served a synthesised default and
      called it whole;
    - an entry that is neither a file nor a directory is a dangling symlink. It matched no branch
      and disappeared.
    """
    files: list[Path] = []
    directories: list[Path] = []
    problems: list[tuple[str | None, str]] = []
    for entry in sorted(entries):
        if entry.is_dir():
            if entry.suffix == ".json":
                problems.append((_owner(entry), f"skipped {_relative_label(entry)}: a directory, not a scenario file"))
            else:
                directories.append(entry)
        elif entry.suffix == ".json":
            files.append(entry)
        elif entry.is_symlink():
            problems.append((None, f"skipped {_relative_label(entry)}: a symlink pointing at nothing"))
    return files, directories, problems


def _owner(file: Path) -> str | None:
    """The identity a problem about `file` belongs to, or None when it could not have one.

    The non-throwing half of `scenario_identity`, and the only one diagnostics may use: a file that
    could never name a scenario still has to produce a problem line rather than an exception.
    """
    try:
        return scenario_identity(file)
    except UnsafeName:
        return None


def _group_files(directory: Path, problems: list[tuple[str | None, str]]) -> list[Path]:
    """The scenario files one group holds, appending whatever stopped one from being read."""
    label = directory.name
    try:
        safe_component(label, "scenario group")
    except UnsafeName as error:
        problems.append((None, f"skipped {label}/: {error}"))
        return []

    entries, failure = _entries(directory)
    if failure is not None:
        problems.append((None, failure))
        return []

    group_files, nested_directories, classification = _classify(entries)
    problems.extend(classification)
    for nested in nested_directories:
        problems.append((None, f"skipped {label}/{nested.name}/: scenarios nest one level deep (group/name)"))

    return group_files


def scenario_files() -> tuple[list[Path], list[tuple[str | None, str]]]:
    """Every scenario file in the profile, and what could not be read, in startup's order.

    Returns `(files, problems)`. Each problem carries the identity it belongs to, or None when it
    belongs to no single scenario: `up --use NAME` reads `scenariosNotWhole[NAME]` to decide whether
    the scenario it was asked for loaded whole, so a problem filed under no name would let a
    synthesised `default` pass as whole while its own file was being skipped — see
    test_health_reports_a_scenario_that_did_not_load_whole.

    Shared with the offline commands so "which files are a profile's scenarios" has one answer:
    a file the loader would read but an inspection command would not is a file whose problems
    only ever surface as a proxy that behaves oddly.
    """
    entries, failure = _entries(config.SCENARIOS_DIR)
    if failure is not None:
        # Filed under `default`, the one scenario that will exist when nothing was read: under no
        # name, the synthesised default read as whole and `up --use default` relaunched the app
        # against a scenario invented from a directory it could not list — see
        # test_an_unreadable_scenarios_directory_makes_default_not_whole.
        return [], [("default", failure)]

    files, directories, problems = _classify(entries)

    for directory in directories:
        files.extend(_group_files(directory, problems))
    return files, problems


Stamp = tuple[int, int] | None


def _stamp_files(files: list[Path]) -> dict[str, Stamp]:
    """`{label: (mtime_ns, size)}` for every discovered file, `None` for one that cannot be stat'ed.

    Every label is kept, stamp or not, so a dangling link still counts as appeared or vanished — see
    test_a_file_that_cannot_be_stated_still_counts_as_appeared_or_vanished.
    """
    stamps: dict[str, Stamp] = {}
    for file in files:
        try:
            info = file.stat()
        except OSError:
            stamps[_relative_label(file)] = None
            continue
        stamps[_relative_label(file)] = (info.st_mtime_ns, info.st_size)
    return stamps


def load_scenario_file(file: Path) -> tuple[dict | None, list[str]]:
    """Read one scenario file the way startup does: `(scenario, problems)`.

    `scenario` is None when nothing could be kept — an unsafe name, an unreadable or malformed file,
    a payload that is not an object, a `schemaVersion` this engine does not read — and `problems`
    then holds the one `skipped <file>: …` line saying so. Otherwise it is the normalised scenario
    and `problems` lists the rules that were reported-and-dropped, each prefixed with the file name.
    The two are distinguishable on purpose: "this scenario is not loaded" and "this scenario is
    loaded without the rule you are looking for" send an operator to different places.

    A module-level function rather than a `Store` method, so a command can ask "what would the proxy
    make of this file?" without constructing a store — which synthesises a `default` scenario and
    reads the whole profile, neither of which an inspection of one file should do.
    `Store._load` is a loop around this function, so an offline answer cannot drift from startup's.
    """
    label = _relative_label(file)
    try:
        name = scenario_identity(file)
        # Containment on the file about to be read, resolved through `scenario_path` so one identity
        # cannot get two verdicts: a scenario file symlinked out of `scenarios/` loaded into the
        # proxy while `scenario_path` refused that very scenario by name, and the permissive verdict
        # was the one that ran. Checking `file.parent` would only prove the file sits in its own
        # directory, which says nothing about where that directory is — see
        # test_the_loader_holds_a_file_to_the_containment_scenario_path_applies.
        target = scenario_path(name)
    except UnsafeName as error:
        return None, [f"skipped {label}: {error}"]
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError, OSError) as error:
        # UnicodeDecodeError is a ValueError and not a JSONDecodeError — it is raised by the decode,
        # before json sees anything — so without it a file of binary junk escaped all three arms and
        # took the proxy down at startup, from the one directory operators are told to hand-edit.
        return None, [f"skipped {label}: {error}"]
    try:
        scenario = rules.normalise_scenario(raw, name)
    except rules.ValidationError as error:
        return None, [f"skipped {label}: {error}"]
    problems = [f"{label}: {problem}" for problem in scenario.pop("_problems", [])]
    # A `bodyFile` is read at this boundary and kept on the scenario, never on the override, so a
    # missing file drops its rule like a malformed one and `/rules` cannot leak bytes — see
    # test_a_body_file_is_read_beside_its_scenario_when_it_loads.
    kept, files = [], {}
    for override in scenario["overrides"]:
        body_file = override.get("bodyFile")
        try:
            if body_file is not None:
                files[override["id"]] = _body_file_bytes(target, body_file)
        except (UnsafeName, OSError) as error:
            problems.append(f"{label}: override {override['id']!r}: bodyFile {body_file!r} — {error}")
            continue
        kept.append(override)
    scenario["overrides"] = kept
    scenario["_files"] = files
    return scenario, problems


def _body_file_bytes(scenario_file: Path, name: str) -> bytes:
    """The bytes a `bodyFile` names: one safe component, resolved beside the scenario file and inside
    the profile, and a regular file — a FIFO would block the read, and a directory is not a body."""
    path = _contained(scenario_file.parent, safe_component(name, "bodyFile"))
    if not path.is_file():
        raise FileNotFoundError(f"not a file beside {scenario_file.name}")
    return path.read_bytes()


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _scenario_content_key(scenario: dict) -> tuple[str, dict[str, bytes]]:
    """Canonical wire-behaviour fingerprint of a loaded scenario: overrides + bodyFile bytes.

    Used by `reload_scenarios` to tell whether a device's active scenario actually changed on disk,
    so reloading after adding or editing another file does not wipe unaffected simulators' run ids,
    answer counts or sequence cursors.
    """
    overrides_json = json.dumps(scenario.get("overrides") or [], sort_keys=True, separators=(",", ":"))
    files = dict(scenario.get("_files") or {})
    return overrides_json, files


def validate_inline_scenario(raw: object) -> dict:
    """Validate and normalise an ephemeral per-simulator scenario payload (all-or-nothing).

    Inline scenarios live only in memory on one `DeviceState`: they never write to the profile and
    never read host files (`bodyFile` is refused so an unauthenticated loopback API cannot read
    arbitrary paths). Any validation problem raises `ValueError` rather than silently dropping rules.
    """
    if not isinstance(raw, dict):
        raise ValueError("scenario must be a JSON object")
    raw_name = raw.get("name")
    if raw_name is None:
        display_name = "inline"
    elif isinstance(raw_name, str) and raw_name.strip():
        display_name = f"inline:{safe_component(raw_name.strip(), 'scenario name')}"
    else:
        raise ValueError("inline scenario name must be a non-empty string when provided")

    scenario = rules.normalise_scenario(raw, display_name)
    problems = scenario.pop("_problems", [])
    if problems:
        raise ValueError("; ".join(problems))
    for override in scenario["overrides"]:
        if override.get("bodyFile") is not None:
            raise ValueError(
                f"override {override['id']!r}: bodyFile is not supported in inline scenarios; "
                f"use an inline body or a profile scenario file"
            )
    scenario["_files"] = {}
    return scenario


def _empty_scenario(name: str) -> dict:
    return {
        "schemaVersion": 1,
        "name": name,
        "notes": "",
        "verified": False,
        "overrides": [],
        "createdAt": _now_iso(),
    }


# MARK: - Rule runtime
#
# Per-rule state that must never reach a profile: sequence cursors, and the count of requests each
# rule has answered. Held per attached simulator inside `DeviceState.runtime` rather than on the
# scenario dict itself, so two simulators running the same scenario keep independent cursors,
# answer counts and run ids.


def _new_run_id(previous: str | None = None) -> str:
    """A fresh run token, guaranteed different from the one it replaces.

    This token is what stops a retained event from an earlier run satisfying a `sequence wait`. The
    explicit inequality makes "a reset always changes the run" a guarantee instead of a probability.
    """
    while True:
        candidate = secrets.token_hex(8)
        if candidate != previous:
            return candidate


def _new_slot(previous: str | None = None) -> dict:
    """A rule's runtime state at the start of a run, under a token that is not `previous`.

    `runId` is opaque and reissued whenever the cursor is reset, so a caller can tell "this event
    belongs to the run I asked about" from "this is left over from a previous one". Deliberately not
    an ordered counter: those collide across a proxy restart, which looks like continuity.

    `overrunSeen` is sticky. It cannot be derived from the cursor, because a rule with an explicit
    `advanceOn` does not move when it answers — so it can serve an exhausted response any number of
    times while the cursor sits still, and live state would keep reporting no overrun while
    `/recent` recorded one.

    `serves` counts how many times each step (1-based) has been served this run, for the same
    reason `overrunSeen` exists: for an `advanceOn` rule the cursor cannot record that a step was
    served, and `/recent` is a bounded window, so under enough traffic the only durable evidence
    that a serve happened is a counter kept where the serve happens.

    `answers` is that same argument for rules of every kind, sequenced or not: how many requests this
    rule has answered since the run began. It is what lets a test assert that its mock was actually
    in play, rather than inferring it from a screen the un-mocked backend would have produced too.
    """
    return {"cursor": 0, "runId": _new_run_id(previous), "overrunSeen": False, "serves": {}, "answers": 0}


def _rule_runtime(device_state: DeviceState, override_id: str) -> dict:
    """This rule's slot on `device_state`, created on first use."""
    entry = device_state.runtime.get(override_id)
    if entry is None:
        entry = _new_slot()
        device_state.runtime[override_id] = entry
    return entry


def credit(slot: dict) -> None:
    """Record that the rule owning `slot` answered a request.

    A free function taking the slot, not a `Store` method taking an id, because the two answer paths
    learn the truth at different moments. A `replace` answers inside the request hook and can credit
    at once; a `patch` is only an answer once it has merged into a real upstream response, one hook
    and a network round trip later — and by then the scenario may have been switched, the device
    detached or the rule replaced.

    Holding the slot rather than the id is what makes that safe. `_activate` clears the device's
    runtime container, `reload_scenarios` clears every device's runtime, `detach_device` drops the
    device, and `reset_runtime` replaces the entry, so a slot captured before any of those is
    orphaned: crediting it mutates a dict nothing can reach. A patch that lands after a scenario
    switch therefore credits nobody, instead of crediting whatever rule in the new scenario happens
    to share its id.
    """
    slot["answers"] += 1  # `_new_slot` is the only maker of a slot, and it always seeds this


class Store:
    def __init__(self) -> None:
        self.scenarios: dict[str, dict] = {}
        self.devices: dict[str, DeviceState] = {}
        # Unattributed traffic (Mac host tools, unattached simulators, or entries recorded without
        # an attached device). Each attached simulator holds its own bounded `RECENT_CAP` deque on
        # `DeviceState.recent` so parallel simulators cannot evict each other's diagnostics.
        self._unattributed_recent: deque[tuple[int, dict]] = deque(maxlen=config.RECENT_CAP)
        # Numbers every recent entry across devices and unattributed traffic so each one has a
        # stable identity (`evt-N`) and unscoped merges sort in exact arrival order. Not persisted
        # and deliberately not unique across runs: the list itself lives and dies with the proxy
        # process, and an id that outlived it would be a promise this store cannot keep.
        self._recent_seq = 0
        self.load_problems: list[str] = []
        # The same problems, keyed by the scenario each belongs to. A diagnostic string cannot be
        # matched back to its scenario: a file may be named `orders-outage.json: backup.json`, and
        # the `skipped <file>: <error>` line it produces then reads exactly like one about
        # `orders-outage`. A caller deciding whether to run against a scenario — `up --use` does —
        # needs the answer, not a resemblance to it.
        #
        # A file whose *name* was rejected is deliberately absent: it could never have become a
        # scenario, so there is no scenario for it to be reported against.
        self.scenarios_not_whole: dict[str, list[str]] = {}
        # Which identities actually came from a file. `scenarios` alone cannot say: it holds a
        # synthesised `default` whether or not one was ever written.
        self._disk_names: set[str] = set()
        # What each scenario file looked like when it was read — `stale_files` compares against it.
        self._stamps: dict[str, Stamp] = {}
        self._load()

    # MARK: - Loading / persistence

    @staticmethod
    def _read_snapshot() -> tuple[dict[str, dict], list[tuple[str | None, str]], set[str], dict[str, Stamp]]:
        """Read every scenario file: `(scenarios, problems, on_disk, stamps)`. Publishes nothing.

        `on_disk` is the set of identities that came from a file, which is not the same as the keys
        of `scenarios`: `default` is synthesised when no file provides it, and `reload_scenarios`
        has to tell "the file is gone" from "there never was one" — see
        test_reload_keeps_serving_a_virtual_default_that_was_never_on_disk.

        `stamps` is `{file label: (mtime_ns, size)}` for every file discovered, read whole or not,
        taken *before* the file is read: an edit landing between the two leaves an old stamp beside
        new contents, which reads as stale on the next check rather than as fresh.

        A static reader rather than part of `_load`, so a reload can build a candidate snapshot and
        throw it away without any of it having been visible.
        """
        scenarios: dict[str, dict] = {}
        files, problems = scenario_files()
        problems = list(problems)
        on_disk: set[str] = set()
        stamps = _stamp_files(files)
        for file in files:
            scenario, file_problems = load_scenario_file(file)
            # Which scenario these problems belong to. `load_scenario_file` reports the *file*,
            # because that is what an offline command is looking at; a running proxy is asked
            # about scenarios instead — `up --use NAME` has to know whether NAME loaded whole.
            #
            # A file that yielded nothing still names one, when its name would have been a legal
            # scenario: the scenario the operator asked for is the one that is missing, and
            # answering "no problems with NAME" because NAME never loaded is the failure this
            # whole map exists to prevent. Only a file that could not have named a scenario at all
            # is recorded against none.
            owner = scenario["name"] if scenario else _owner(file)
            problems.extend((owner, problem) for problem in file_problems)
            if scenario is None:
                continue
            scenarios[scenario["name"]] = scenario
            on_disk.add(scenario["name"])
        return scenarios, problems, on_disk, stamps

    def stale_files(self) -> list[str]:
        """Scenario files whose size or modification time differs from when they were read, plus
        files that appeared or vanished since — by label, sorted.

        Metadata only: an edit that keeps both is not seen, a `touch` is, and a directory that cannot
        be listed discovers nothing, so every file read from it is reported. The remedy is
        `scenario reload`; this exists so the reader learns it is needed — see
        test_a_scenario_file_edited_after_load_is_reported_stale.
        """
        files, _problems = scenario_files()
        now = _stamp_files(files)
        absent = object()  # distinct from `None`, which is a discovered file that could not be stat'ed
        return sorted(
            label for label in set(self._stamps) | set(now) if self._stamps.get(label, absent) != now.get(label, absent)
        )

    def _load(self) -> None:
        self.scenarios, problems, self._disk_names, self._stamps = self._read_snapshot()
        for owner, problem in problems:
            self._problem(problem, owner)

        if "default" not in self.scenarios:
            # In memory only. Writing it would dirty a profile kept in git the first time the
            # proxy started, which is exactly what the profile/state split exists to prevent.
            self.scenarios["default"] = _empty_scenario("default")

        # Scenarios are NOT rewritten on startup: a profile kept in git must stay clean until
        # something actually changes.

    def _problem(self, message: str, scenario: str | None = None) -> None:
        """Record a problem, and — when it belongs to one — the scenario it stopped loading whole.

        Recorded only; addon.running re-emits these through the logger once it is up, and the
        control API exposes them. Printing here would double-report into the same log file.
        """
        self.load_problems.append(message)
        if scenario is not None:
            self.scenarios_not_whole.setdefault(scenario, []).append(message)

    # MARK: - Attached devices

    @staticmethod
    def _validate_udid(udid: object) -> str:
        if not isinstance(udid, str) or not udid or udid.strip() != udid or len(udid) > 128:
            raise ValueError("simulator udid must be a non-empty string without surrounding whitespace")
        if any(ord(ch) < 32 or ch in "/\\" for ch in udid):
            raise ValueError(f"invalid simulator udid {udid!r}")
        return udid

    def attach_device(
        self,
        udid: str,
        name: str,
        scenario: str = "default",
        *,
        inline_scenario: object | None = None,
    ) -> DeviceState:
        """Attach a simulator to this proxy with its own active scenario and runtime state."""
        clean_udid = self._validate_udid(udid)
        if not isinstance(name, str) or not name.strip():
            raise ValueError("simulator name must be a non-empty string")
        if clean_udid in self.devices:
            raise DeviceAlreadyAttached(f"simulator '{clean_udid}' is already attached")
        if inline_scenario is not None:
            validated = validate_inline_scenario(inline_scenario)
            state = DeviceState(
                udid=clean_udid,
                name=name.strip(),
                active_name=validated["name"],
                inline_scenario=validated,
            )
            self.devices[clean_udid] = state
            return state
        scenario_parts(scenario)
        if scenario not in self.scenarios:
            raise UnknownScenario(f"no scenario named '{scenario}' in this profile")
        state = DeviceState(udid=clean_udid, name=name.strip(), active_name=scenario)
        self.devices[clean_udid] = state
        return state

    def detach_device(self, udid: str) -> DeviceState:
        """Detach a simulator, dropping its runtime state without touching other devices."""
        state = self.devices.pop(udid, None)
        if state is None:
            raise UnknownDevice(self._unknown_device_detail(udid))
        return state

    def _attached_listing(self) -> str:
        if not self.devices:
            return "none"
        return ", ".join(f"{d.name} ({d.udid})" for d in self.devices.values())

    def _unknown_device_detail(self, udid: str) -> str:
        return f"simulator '{udid}' is not attached to this proxy (attached: {self._attached_listing()})"

    def resolve_device(self, device: str | None = None) -> DeviceState:
        """The attached simulator this operation targets.

        An explicit `device` must match an attached UDID — never falling back to another device.
        When `device` is omitted, a single attached simulator is unambiguous; zero or several
        refuse so an unscoped call never guesses which device to mutate or read.
        """
        if device is not None:
            state = self.devices.get(device)
            if state is None:
                raise UnknownDevice(self._unknown_device_detail(device))
            return state
        if len(self.devices) == 1:
            return next(iter(self.devices.values()))
        if not self.devices:
            raise DeviceRequired("no simulator is attached to this proxy — run `lyrebird up`")
        raise DeviceRequired(
            f"{len(self.devices)} simulators are attached ({self._attached_listing()}); pass --simulator <udid>"
        )

    @property
    def active_name(self) -> str | None:
        """The active scenario name when exactly one device is attached, or None otherwise."""
        if len(self.devices) == 1:
            return next(iter(self.devices.values())).active_name
        return None

    def _activate(self, device_state: DeviceState, name: str) -> None:
        """The one place a device's `active_name` changes to a profile scenario.

        Switching scenarios clears any inline scenario and replaces the device's runtime map, so a
        scenario always begins at its first step and any patch slot captured before the switch is
        orphaned — see `credit`.
        """
        device_state.inline_scenario = None
        device_state.active_name = name
        device_state.runtime = {}

    def set_inline_scenario(self, raw: object, *, device: str | None = None) -> dict:
        """Mount an ephemeral inline scenario on one attached simulator without touching disk or
        sibling simulators. Validates completely before mutating state."""
        state = self.resolve_device(device)
        validated = validate_inline_scenario(raw)
        state.inline_scenario = validated
        state.active_name = validated["name"]
        state.runtime = {}
        overrides = validated["overrides"]
        return {
            "active": state.active_name,
            "simulator": state.udid,
            "inline": True,
            "overrideCount": len(overrides),
            "ruleIds": [override["id"] for override in overrides],
        }

    # MARK: - Active scenario / overrides

    def active_scenario(self, device: str | None = None) -> dict:
        state = self.resolve_device(device)
        if state.inline_scenario is not None:
            return state.inline_scenario
        if state.active_name not in self.scenarios:
            self.scenarios.setdefault("default", _empty_scenario("default"))
            self._activate(state, "default")
        return self.scenarios[state.active_name]

    def active_overrides(self, device: str | None = None) -> list[dict]:
        return self.active_scenario(device).setdefault("overrides", [])

    def file_body(self, rule_id: str, device: str | None = None) -> bytes:
        """The bytes a `bodyFile` rule in the device's active scenario answers with, read when it loaded."""
        return self.active_scenario(device)["_files"][rule_id]

    def find_override(
        self,
        method: str,
        pathname: str,
        query: dict[str, str],
        body_text: str,
        *,
        device: str | None = None,
    ) -> dict | None:
        return rules.find_override(self.active_overrides(device), method, pathname, query, body_text)

    # MARK: - Sequences

    def sequenced_overrides(self, device: str | None = None) -> list[dict]:
        """Active sequenced rules in the device's active scenario.

        Excludes `active: false`, matching what `find_override` already does — a disabled rule that
        still advanced on the wire would be a rule doing something while switched off.
        """
        return [
            override
            for override in self.active_overrides(device)
            if rules.is_active(override) and rules.sequence_steps(override) is not None
        ]

    def resolve_override(self, override: dict, *, device: str | None = None) -> tuple[str, dict | None, dict | None]:
        """What a matched rule should do for this request. Reads the cursor; never moves it.

        Returns (action, effective override or None, progress or None). Progress is None for an
        ordinary rule, so a caller can tell "no sequence here" from "a sequence that selected
        nothing".
        """
        steps = rules.sequence_steps(override)
        if steps is None:
            return rules.APPLY, dict(override), None

        state = self.resolve_device(device)
        entry = _rule_runtime(state, override["id"])
        cursor, count = entry["cursor"], len(steps)
        action, view = rules.resolve_step(override, cursor)
        if cursor >= count:
            entry["overrunSeen"] = True  # sticky: the cursor alone cannot record this
        else:
            # Counted here and not in `bump_selected`, because this is the only path a winning
            # rule takes regardless of trigger — an `advanceOn` rule serves without ever bumping.
            entry["serves"][cursor + 1] = entry["serves"].get(cursor + 1, 0) + 1
        progress = {
            "sequenceId": override["id"],
            "runId": entry["runId"],
            "selectedStep": (cursor + 1) if cursor < count else None,
            "stepCount": count,
            "advanceEvents": cursor,  # for the exhaustion message; not recorded in /recent
            # This request went past the planned steps — an event, distinct from the live
            # `hasOverrun` below, which says one has happened at some point.
            "overrun": cursor >= count,
        }
        return action, view, progress

    def answer_slot(self, override_id: str, *, device: str | None = None) -> dict:
        """The runtime entry to credit when this rule answers. See `credit`."""
        return _rule_runtime(self.resolve_device(device), override_id)

    def answer_states(self, device: str | None = None) -> list[dict]:
        """How many requests each rule in the device's active scenario has answered, and in which run.

        `runId` is the same token `reset` hands back and `sequence_states` reports, so a caller can
        demand that the count belong to the boundary it drew rather than to whatever run happens to
        be current when it reads. Without it a count is only ever "some run's", and a reset, a rule
        replaced under the same id, or a scenario switch silently substitutes another run's evidence.

        `None` means this rule has no run at all — never reset, never near a request, or its runtime
        dropped by a scenario switch or a replacement. That is a different fact from a count of zero
        ("this run happened and the rule answered nothing") and must not be read as one.
        """
        state = self.resolve_device(device)
        overrides = self.active_overrides(state.udid)
        states = []
        for override in overrides:
            # Read, never create: asking how many answers a rule has must not mint runtime state
            # for a rule that has never been near a request. One lookup feeds both fields, so a
            # count can never be reported under a run id it was not counted in.
            entry = state.runtime.get(override["id"]) or {}
            states.append(
                {
                    "id": override["id"],
                    "active": rules.is_active(override),
                    "count": entry.get("answers", 0),
                    "runId": entry.get("runId"),
                }
            )
        return states

    def bump_selected(self, override: dict, *, device: str | None = None) -> None:
        """Advance a rule whose trigger is `self`: it answered, so it moves.

        A rule with an explicit `advanceOn` is untouched here — it moves only when its own matcher
        sees a request, which is what makes repeated fetches idempotent.
        """
        steps = rules.sequence_steps(override)
        if steps is None or rules.advance_matcher(override) is not None:
            return
        entry = _rule_runtime(self.resolve_device(device), override["id"])
        entry["cursor"] = rules.bumped(entry["cursor"], len(steps))

    def advance_matching(
        self,
        method: str,
        pathname: str,
        query: dict[str, str],
        body_text: str,
        *,
        device: str | None = None,
    ) -> list[str]:
        """Advance every rule whose explicit `advanceOn` fits this request; return the ids moved."""
        state = self.resolve_device(device)
        advanced = []
        for override in self.sequenced_overrides(state.udid):
            matcher = rules.advance_matcher(override)
            if matcher is None:
                continue
            if not rules.matches_matcher(matcher, method, pathname, query, body_text):
                continue
            steps = rules.sequence_steps(override) or []
            entry = _rule_runtime(state, override["id"])
            entry["cursor"] = rules.bumped(entry["cursor"], len(steps))
            advanced.append(override["id"])
        return advanced

    def sequence_states(self, device: str | None = None) -> list[dict]:
        """Live state: what the next request would do, not what previous ones did."""
        state = self.resolve_device(device)
        states = []
        for override in self.sequenced_overrides(state.udid):
            count = len(rules.sequence_steps(override) or [])
            entry = _rule_runtime(state, override["id"])
            cursor = entry["cursor"]
            states.append(
                {
                    "id": override["id"],
                    "runId": entry["runId"],
                    "advanceOn": "self" if rules.advance_matcher(override) is None else "match",
                    "nextStep": (cursor + 1) if cursor < count else None,
                    "stepCount": count,
                    "exhausted": cursor >= count,  # no planned step remains
                    "hasOverrun": entry["overrunSeen"],  # a request was actually served past it
                    # String keys, matching what any JSON round-trip would force anyway — a consumer
                    # must not need to know whether the payload came straight from the store.
                    "serves": {str(step): n for step, n in entry["serves"].items()},
                }
            )
        return states

    def runtime_states(self, device: str | None = None) -> tuple[list[dict], list[dict]]:
        """Both views of a device's active scenario runtime — `(sequences, answers)` — in the one
        order that is right.

        Reading the sequences mints a sequenced rule's slot, so its run id exists before its first
        request and `sequence wait` has a token to hold; reading the answers only looks. Taken
        separately in the other order, the first snapshot after an activation showed a null answer
        run id beside a live sequence run id for one rule — two run ids for one run — and the order
        lived in a comment at each call site. Here it lives once — see
        test_runtime_states_gives_a_fresh_sequenced_rule_one_run_id.
        """
        state = self.resolve_device(device)
        sequences = self.sequence_states(state.udid)
        return sequences, self.answer_states(state.udid)

    def device_summaries(self) -> dict[str, dict]:
        """Live state per attached simulator, keyed by UDID."""
        summaries: dict[str, dict] = {}
        for udid, state in self.devices.items():
            sequences, answers = self.runtime_states(udid)
            summaries[udid] = {
                "udid": state.udid,
                "name": state.name,
                "activeScenario": state.active_name,
                "inline": state.inline_scenario is not None,
                "overrideCount": len(self.active_overrides(udid)),
                "sequences": sequences,
                "answers": answers,
            }
        return summaries

    def reset_runtime(self, override_id: str | None = None, *, device: str | None = None) -> dict | None:
        """Start a fresh run on one device: rewind sequence cursors and clear answer counts. None
        if `override_id` names no rule in that device's active scenario.

        None rather than an empty result: "I reset nothing" and "there is no such rule" are
        different answers, and a caller that cannot tell them apart will believe a typo worked.

        Scoped to every rule, not just sequenced ones, because every rule now carries runtime state.
        Refusing to reset a plain rule would leave the one boundary a test can draw — reset, trigger,
        assert — unavailable to exactly the rules that need it most.
        """
        state = self.resolve_device(device)
        known = {override["id"] for override in self.active_overrides(state.udid)}
        if override_id is not None:
            if override_id not in known:
                return None
            targets = [override_id]
        else:
            targets = sorted(known)

        reset = {}
        for target in targets:
            previous = (state.runtime.get(target) or {}).get("runId")
            state.runtime[target] = _new_slot(previous)  # replaced, not cleared: a slot captured before
            reset[target] = state.runtime[target]["runId"]  # the reset credits nobody — see `credit`
        return {"scenario": state.active_name, "simulator": state.udid, "reset": reset}

    # MARK: - Scenarios

    def list_scenarios(self, device: str | None = None) -> dict:
        if device is not None:
            active: str | None = self.resolve_device(device).active_name
        else:
            active = self.active_name
        return {
            "active": active,
            "scenarios": [
                {
                    "name": scenario["name"],
                    # Derived from the name, never stored: the folder a file sits in *is* the group,
                    # and a second copy in the JSON would be one a hand-moved file could contradict.
                    "group": scenario_group(scenario["name"]),
                    "overrideCount": len(scenario.get("overrides", [])),
                    "verified": scenario.get("verified", False),
                    "notes": scenario.get("notes", ""),
                }
                for scenario in self.scenarios.values()
            ],
        }

    def set_active(self, name: str, *, device: str | None = None) -> bool:
        # Validated before the membership test, so a name that could never be one is a refusal the
        # caller can act on rather than "not found" — see
        # test_activating_an_unsafe_qualified_name_is_a_400.
        scenario_parts(name)
        state = self.resolve_device(device)
        if name not in self.scenarios:
            return False
        self._activate(state, name)
        return True

    def reload_scenarios(self, use: str | None = None, *, device: str | None = None) -> dict:
        """Re-read every scenario file, all or nothing.

        The engine serves a snapshot, so a file added or moved by hand is invisible until this runs.
        Refuses on *any* discovery or load problem and publishes nothing: a reload that silently
        dropped the one scenario somebody had just edited would be indistinguishable from one that
        worked. Startup stays lenient by contrast — it has no earlier state to keep, and refusing
        there would mean a profile with one bad file could not be served at all.

        Run evidence is reset only for devices whose active scenario changed on disk or was
        explicitly switched via `use`: sibling simulators serving an unchanged profile scenario or
        an ephemeral inline scenario keep their run ids, answer counts and sequence cursors.
        """
        scenarios, problems, on_disk, stamps = self._read_snapshot()
        if problems:
            raise ReloadRefused([problem for _owner, problem in problems])

        normalized_use = None if use is None else "/".join(p for p in scenario_parts(use) if p)
        target_device: DeviceState | None = None
        if normalized_use is not None or device is not None:
            target_device = self.resolve_device(device)

        # Devices running an ephemeral inline scenario stay on it unless explicitly switched via `use`.
        targets: dict[str, str | None] = {
            udid: (None if state.inline_scenario is not None else state.active_name)
            for udid, state in self.devices.items()
        }
        if target_device is not None and normalized_use is not None:
            targets[target_device.udid] = normalized_use

        # Checked against what is on disk *before* the virtual `default` is put back, so a
        # `default.json` that was there and is now gone is a refusal rather than a silent fallback
        # to an empty scenario. A `default` that was never on disk is the ordinary case — the
        # bundled examples ship no `default.json` — and stays reloadable.
        for udid, target in targets.items():
            if target is None:
                continue
            if target not in on_disk and not (target == "default" and "default" not in self._disk_names):
                who = f" (active on {self.devices[udid].name})" if len(self.devices) > 1 else ""
                raise ReloadRefused(
                    [
                        f"scenario {target!r}{who} is not in this profile any more — "
                        f"`lyrebird scenario reload --use NAME` selects the replacement"
                    ]
                )
        if "default" not in scenarios:
            scenarios["default"] = _empty_scenario("default")

        old_scenarios = self.scenarios
        self.scenarios = scenarios
        self._disk_names = on_disk
        # Here and not earlier: a refused reload keeps serving the old snapshot, so the old stamps
        # must stay beside it — see test_a_refused_reload_keeps_the_old_stamps.
        self._stamps = stamps
        self.load_problems = []
        self.scenarios_not_whole = {}

        reset_devices: list[str] = []
        for udid, target in targets.items():
            if target is None:
                continue
            state = self.devices[udid]
            switched = target_device is not None and target_device.udid == udid and normalized_use is not None
            old_scenario = old_scenarios.get(state.active_name) if state.inline_scenario is None else None
            new_scenario = scenarios.get(target)
            content_changed = (
                old_scenario is None
                or new_scenario is None
                or _scenario_content_key(old_scenario) != _scenario_content_key(new_scenario)
            )
            if switched or content_changed:
                self._activate(state, target)
                reset_devices.append(udid)
            else:
                state.active_name = target

        active = target_device.active_name if target_device is not None else self.active_name
        return {
            "active": active,
            "reloaded": len(self.scenarios),
            "resetDevices": reset_devices,
            "scenarios": self.list_scenarios(device)["scenarios"],
        }

    # MARK: - Recent

    def record_recent(self, entry: dict) -> None:
        """Record one request, under an id this store gives it.

        The id is an identity of the engine's own making, because the alternatives are not
        identities: a client polls this list, and a selection keyed by position follows the row that
        slid into it while one keyed by content follows whichever repeat of the same request came
        last. Both quietly select something other than what the user clicked.

        Assigned, never defaulted: a caller's own `evt-2` would collide with the counter and a
        `{"id": None}` would leave a row nothing can select at all — one list with two rows under
        one name is worse than no id — see test_a_recent_id_replaces_whatever_the_caller_supplied.
        Onto a copy, so an id is not written back into a dict the caller still holds.

        Entries attributed to an attached simulator go into that simulator's own `RECENT_CAP` deque
        so parallel simulators cannot evict each other's traffic history.
        """
        self._recent_seq += 1
        seq = self._recent_seq
        recorded = {"time": _now_iso(), **entry, "id": f"evt-{seq}"}
        sim_udid = entry.get("simulator")
        if isinstance(sim_udid, str) and sim_udid in self.devices:
            self.devices[sim_udid].recent.appendleft((seq, recorded))
        else:
            self._unattributed_recent.appendleft((seq, recorded))

    def clear_recent(self, device: str | None = None) -> None:
        if device is not None:
            self.resolve_device(device).recent.clear()
            return
        if len(self.devices) > 1:
            raise DeviceRequired(
                f"{len(self.devices)} simulators are attached ({self._attached_listing()}); pass --simulator <udid>"
            )
        for state in self.devices.values():
            state.recent.clear()
        self._unattributed_recent.clear()

    def recent_list(self, device: str | None = None) -> list[dict]:
        if device is not None:
            return [entry for _seq, entry in self.resolve_device(device).recent]
        merged: list[tuple[int, dict]] = list(self._unattributed_recent)
        for state in self.devices.values():
            merged.extend(state.recent)
        merged.sort(key=lambda item: item[0], reverse=True)
        return [entry for _seq, entry in merged]
