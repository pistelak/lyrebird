"""Checking a scenario without changing anything: `validate` and `explain-match`.

`validate` and `explain-match --scenario` read scenario files and never touch the proxy;
`explain-match` without `--scenario` reads the running proxy's rule list through `api`, and only
reads it. Nothing here starts a process, writes a file or changes network settings.
"""

from __future__ import annotations

import json
import urllib.parse
from pathlib import Path
from typing import Any

import click

import api
import config
import rules
import store
import supervisor
import ui

# MARK: - Offline inspection
#
# The file-reading path. Nothing here starts a process, touches network settings or constructs a
# `Store` — a store reads the whole profile and synthesises a `default` scenario, neither of which an
# inspection of one file should do.
# `store.load_scenario_file` is the same function startup loads with, so what these commands
# report is what the proxy would do, not a second opinion about it. (`explain_match` without
# `--scenario` is the one call to the control API in this module, and it only reads.)


def _resolve_scenario(name: str) -> tuple[Path | None, list[str]]:
    """The file holding the saved scenario called `name`, or why there is not one.

    A name that names nothing is an error, never an empty scenario: a typo and a scenario with no
    rules in it need completely different fixes, and only one of them is worth a hint listing the
    names that *do* exist. Shared by both commands so a name is looked up, and refused, one way.

    Resolved against the identities discovery found, not by asking whether a path `is_file()`: a
    file discovery *skipped* used to validate cleanly under a name nothing serves — see
    test_validate_refuses_a_name_nested_too_deep.
    """
    try:
        store.scenario_parts(name)
        files, discovery = store.scenario_files()
    except store.UnsafeName as error:
        return None, [str(error)]
    # The non-throwing form: `scenario_files` returns every file worth explaining, including ones
    # whose name could never be an identity (`.hidden.json`). Calling the throwing one here turned
    # an unrelated file in the directory into a traceback out of `validate NAME` — see
    # test_an_unnameable_file_does_not_break_a_lookup_by_name.
    identities = {identity: file for file in files if (identity := store._owner(file)) is not None}
    if name not in identities:
        known = ", ".join(sorted(identities)) or "none"
        # The problems recorded against this identity travel with the refusal: a file discovery
        # skipped is why the name is not here, and reporting only "not found" would send someone
        # looking for a file that is sitting right there.
        blamed = [problem for owner, problem in discovery if owner == name]
        return None, [f"no scenario {name!r} in {config.SCENARIOS_DIR} (found: {known})", *blamed]
    return identities[name], []


def _offline_scenario(name: str) -> tuple[dict | None, list[str]]:
    """Load the saved scenario called `name` from its file: `(scenario, problems)`."""
    path, problems = _resolve_scenario(name)
    if path is None:
        return None, problems
    scenario, file_problems = store.load_scenario_file(path)
    return scenario, [*problems, *file_problems]


def _no_scenario_files() -> str:
    """The one sentence for a profile with nothing in `scenarios/`, shared by `validate` and
    `scenario show` so an empty directory is never a reasonless failure in either."""
    return (
        f"no scenario files in {config.SCENARIOS_DIR} — check --profile, or create "
        f"a profile with `lyrebird init {config.PROFILE_DIR}`"
    )


def _described_rules(overrides: list[dict]) -> list[dict]:
    """The rows `GET /__mock__/rules?scenario=NAME` sends for a scenario that is browsed, not
    served: the rule as stored, the engine's description of what it answers with, and a null
    runtime — a file has no run, and `count: 0` would say it answered nothing when nothing has asked.
    Pinned field for field against the route by test_scenario_show_describes_rules_as_the_browsed_route_does."""

    def advance_on_rule(matcher: dict | None) -> str | None:
        # Trigger identity, not which rule would answer: inactive rules count and the first in
        # scenario order wins, as in the route.
        if matcher is None:
            return None
        return next((o["id"] for o in overrides if rules.same_matcher(o.get("match"), matcher)), None)

    rows = []
    for override in overrides:
        rewrite = rules.describe_rewrite(override)
        if rewrite["sequence"] is not None:
            rewrite["sequence"]["advanceOnRule"] = advance_on_rule(rewrite["sequence"]["advanceOn"])
        rows.append({**override, "rewrite": rewrite, "answer": None, "sequenceState": None})
    return rows


@click.command(name="show")
def scenario_show() -> None:
    """Every scenario in this profile as the proxy would load it, as JSON — without starting anything.

    The menu-bar app's file preview reads this while the proxy is down. The list carries the same
    fields as `GET /__mock__/scenarios`, each scenario's `rules` the same rows as browsing it through
    `GET /__mock__/rules?scenario=NAME`, so what is previewed is what the proxy would serve. There is
    no `active` and no runtime state: a file has no run.

    `problems` holds what could not be shown: a file that loaded nothing, a directory that could not
    be read, a profile with no scenario files at all. A rule dropped from a scenario that did load is
    under that scenario's `notWhole`, as it is live. Exits 1 when `problems` is non-empty, with the
    JSON printed either way — the reason is in the payload, not the exit code.
    """
    # The static reader, not a `Store`: it publishes nothing and synthesises no `default`, so the
    # payload names only files. `on_disk` and `stamps` are startup's concerns.
    scenarios, discovery, _on_disk, _stamps = store.Store._read_snapshot()
    problems: list[str] = []
    not_whole: dict[str, list[str]] = {name: [] for name in scenarios}
    for owner, problem in discovery:
        # An owner with no loaded scenario has no `rules` entry to file its problem under — a
        # malformed `broken.json` beside a good file used to vanish from the payload entirely, see
        # test_scenario_show_names_a_file_that_loaded_nothing_beside_the_ones_that_did.
        (not_whole[owner] if owner in not_whole else problems).append(problem)
    if not scenarios and not problems:
        problems.append(_no_scenario_files())

    payload = {
        "problems": problems,
        "scenarios": [
            {
                "name": scenario["name"],
                "group": store.scenario_group(scenario["name"]),
                "overrideCount": len(scenario.get("overrides", [])),
                "verified": scenario.get("verified", False),
                "notes": scenario.get("notes", ""),
            }
            for scenario in scenarios.values()
        ],
        "rules": {
            name: {
                "scenario": name,
                "notWhole": not_whole[name],
                "rules": _described_rules(list(scenario.get("overrides") or [])),
            }
            for name, scenario in scenarios.items()
        },
    }
    click.echo(json.dumps(payload, indent=2))
    raise SystemExit(1 if problems else 0)


def _validation_report(file: Path) -> dict:
    """One file's verdict. `loaded` and `ok` are separate answers on purpose: a scenario can load
    and still be missing the rule you came for, and `problems` says which."""
    scenario, problems = store.load_scenario_file(file)
    return {
        # The identity, not the stem: two groups may each hold a `retry.json`, and a report that
        # called both `retry` would name neither. `_relative_label` never raises, so a file that
        # could not be an identity at all still gets a verdict rather than a traceback — see
        # test_validate_reports_a_dotfile_as_a_verdict_not_a_traceback.
        "name": store._relative_label(file).removesuffix(".json"),
        "file": str(file),
        "loaded": scenario is not None,
        "ok": scenario is not None and not problems,
        # None, not 0: a file that was refused whole has no rule count, and reporting zero would
        # read as a scenario that loaded and happens to be empty.
        "overrideCount": len(scenario.get("overrides", [])) if scenario else None,
        "problems": problems,
    }


@click.command()
@click.argument("name", metavar="[SCENARIO]", required=False)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
def validate(name: str | None, as_json: bool) -> None:
    """Check saved scenario files the way the proxy reads them — without starting anything.

    With no SCENARIO, checks every file in `<profile>/scenarios/`.

    Exits non-zero unless every scenario named can be accepted whole. That is the point: startup
    reports a malformed rule and carries on with the rest of the file, so a scenario can be live
    and quietly missing the one rule you are relying on. This is where that shows up, before a
    build and a walk through the app blames the app.

    Nothing here starts a proxy, changes network settings, or writes to the profile.
    """
    # `problems` holds what went wrong with the *request* rather than with a file — a name that
    # names nothing, a name that could not be one, a profile with no scenarios in it. Kept separate
    # from the per-file verdicts, and reported through the same two outputs, so that every way this
    # command can fail is still the shape `--json` promises. Printing a bare sentence on these
    # paths, as this first did, hands a parsing caller something it cannot read on exactly the
    # failures it most needs to act on.
    files: list[Path]
    if name is not None:
        path, problems = _resolve_scenario(name)
        files = [path] if path is not None else []
    else:
        files, discovery = store.scenario_files()
        # Discovery problems are the run's problems: a subtree that could not be read means this
        # command checked fewer scenarios than the profile holds. Dropping them would let
        # `validate` report "ok" for a profile it could not see.
        problems = [problem for _owner, problem in discovery]
        if not files and not problems:
            # Not a green "nothing wrong": a command named for checking scenarios that checked
            # none has not validated anything, and the usual cause is the wrong --profile. Only
            # when discovery itself had nothing to say — a profile whose every file was skipped
            # has already been told why, and adding "no scenario files" would send the reader
            # to --profile over files that are sitting right there.
            problems = [_no_scenario_files()]

    reports = [_validation_report(file) for file in files]
    ok = not problems and all(report["ok"] for report in reports)

    if as_json:
        click.echo(json.dumps({"ok": ok, "problems": problems, "scenarios": reports}, indent=2))
        raise SystemExit(0 if ok else 1)

    for problem in problems:
        click.echo(f"{ui.RED}✗ {problem}{ui.R}")

    for report in reports:
        count = report["overrideCount"]
        # A trailing space as well as the padding: a scenario name may be longer than the column,
        # and without it a long name runs straight into its rule count.
        label = f"{report['name']:<24} "
        if report["ok"]:
            summary = f"{ui.GREEN}✓{ui.R} {label}{ui.DIM}{count} rule(s){ui.R}"
        elif report["loaded"]:
            summary = f"{ui.RED}✗{ui.R} {label}{ui.DIM}{count} rule(s) kept, {len(report['problems'])} dropped{ui.R}"
        else:
            summary = f"{ui.RED}✗{ui.R} {label}{ui.DIM}not loaded at all{ui.R}"
        click.echo(summary)
        for problem in report["problems"]:
            click.echo(f"    {ui.DIM}{problem}{ui.R}")

    if not ok:
        if reports:
            click.echo(
                f"{ui.RED}✗ {sum(1 for r in reports if not r['ok'])} of {len(reports)} "
                f"scenario(s) cannot be accepted whole{ui.R}"
            )
        raise SystemExit(1)
    click.echo(f"{ui.GREEN}✓ {len(reports)} scenario(s) load whole{ui.R}")


@click.command(name="explain-match")
@click.argument("method")
@click.argument("path")
@click.option("--body", default="", help="Request body text, for rules using bodyContains.")
@click.option(
    "--scenario",
    "scenario_name",
    default=None,
    metavar="NAME",
    help="Explain against this saved scenario file instead of the running proxy.",
)
@click.option(
    "--simulator",
    "simulator_selector",
    default=None,
    metavar="UDID-OR-NAME",
    help="Explain against this attached simulator's active scenario (live mode only).",
)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
def explain_match(
    method: str,
    path: str,
    body: str,
    scenario_name: str | None,
    simulator_selector: str | None,
    as_json: bool,
) -> None:
    """Which rule a request would select, and why each of the others would not.

    Answers at the keyboard what otherwise costs a cold launch and a walk through the app. It also
    separates the two things "no match" collapses together: a rule this says would be selected, that
    then never fires, means the app did not make the request you assumed it did.

    PATH may carry a query string: `lyrebird explain-match GET '/api/items?kind=alpha'`.

    With --scenario it reads a saved scenario file instead of the running proxy: no proxy, no network
    change, and nothing written. The verdict comes from the same matching code the engine runs, and
    the scenario is read by the same loader startup uses, so a rule the proxy would drop is dropped
    here too — and reported, with a non-zero exit, rather than silently absent from the ranking.

    It reports what would be *selected*, never what would be returned. A `patch` answers only if the
    upstream response turns out to be JSON, and which step a sequence would serve depends on run
    state this deliberately neither reads nor touches.
    """
    split = urllib.parse.urlsplit(path)
    # First value wins for a repeated key, as it does on the wire: the addon builds its query from
    # mitmproxy's MultiDict, whose lookup returns the first. `dict(parse_qsl(...))` keeps the last,
    # and for `?kind=alpha&kind=beta` this command then explained a selection the proxy never made.
    query: dict[str, str] = {}
    for key, value in urllib.parse.parse_qsl(split.query, keep_blank_values=True):
        query.setdefault(key, value)

    problems: list[str] = []
    if scenario_name is not None:
        if simulator_selector is not None:
            api.effective_simulator(simulator_selector)
        scenario, problems = _offline_scenario(scenario_name)
        if scenario is None:
            # No ranking to show and no honest way to imply one — every rule in the file is absent,
            # not out-ranked, and "nothing would be selected" is the same sentence an empty scenario
            # produces. Say which file could not be read instead.
            if as_json:
                click.echo(json.dumps({"selected": None, "candidates": [], "problems": problems}, indent=2))
            else:
                for problem in problems:
                    click.echo(f"{ui.RED}✗ {problem}{ui.R}")
            raise SystemExit(1)
        overrides = list(scenario.get("overrides", []))
    else:
        device = supervisor._resolve_device_for_command(simulator_selector)
        overrides = api._control("/__mock__/overrides", device=device) or []
    selected = rules.find_override(overrides, method, split.path, query, body)

    report = []
    for override in overrides:
        reason = rules.explain_matcher(override.get("match") or {}, method, split.path, query, body)
        report.append(
            {
                "id": override.get("id"),
                "active": rules.is_active(override),
                "matched": reason is None,
                "reason": reason,
                "selected": override is selected,
                "match": override.get("match") or {},
                "sequenced": rules.sequence_steps(override) is not None,
            }
        )

    # A rule the loader dropped is not in the ranking, so a ranking presented without saying so
    # answers "which rule wins" while hiding that the rule you asked about was never a candidate.
    # Non-zero for the same reason. The proxy would drop them too, so the winner named here is the
    # one it would pick — what is not true is that this ranking covers the rules in the file, and
    # "my rule was never loaded" is the question people run this command to answer.
    whole = not problems

    if as_json:
        payload: dict[str, Any] = {"selected": (selected or {}).get("id"), "candidates": report}
        if scenario_name is not None:
            # Only with --scenario: there is a file whose problems we actually read. Reporting `[]`
            # for the live proxy would claim its scenario loaded whole, which this never checked.
            payload["problems"] = problems
        click.echo(json.dumps(payload, indent=2))
        raise SystemExit(0 if selected and whole else 1)

    if selected is None:
        click.echo(f"{ui.RED}✗ no active rule would be selected for {method.upper()} {path}{ui.R}")
    else:
        sequenced = next(c["sequenced"] for c in report if c["selected"])
        click.echo(
            f"→ {ui.BOLD}{selected['id']}{ui.R} is selected  "
            f"{ui.DIM}({'sequence' if sequenced else selected.get('mode')}){ui.R}"
        )
        if selected.get("mode") == "patch":
            click.echo(f"  {ui.DIM}a patch answers only if the upstream response is JSON{ui.R}")
        elif sequenced:
            click.echo(f"  {ui.DIM}which step it serves depends on run state, not read here{ui.R}")

    # The over-match, made visible before it silently answers for a screen nobody is testing.
    ui._section(
        "also matched, ranked lower",
        [(c["id"], json.dumps(c["match"])) for c in report if c["matched"] and c["active"] and not c["selected"]],
    )
    ui._section("did not match", [(c["id"], c["reason"]) for c in report if not c["matched"] and c["active"]])
    ui._section(
        "inactive",
        [(c["id"], "would have matched" if c["matched"] else c["reason"]) for c in report if not c["active"]],
    )
    if problems:
        # Last, and not one of the `_section` blocks above: these rules are not ranked lower or
        # inactive, they are absent — the ranking above was computed without them.
        click.echo(f"  {ui.RED}dropped at load, so not in the ranking above:{ui.R}")
        for problem in problems:
            click.echo(f"    {ui.DIM}{problem}{ui.R}")

    raise SystemExit(0 if selected and whole else 1)
