"""Starting and stopping the proxy: the session journal, the PAC, and per-simulator attach/detach.

The journal is the authority: one record per user, under one lock, saying which profile holds the
PAC, what was there before, and which simulators are attached. The first `up` starts the proxy and
installs the PAC; a later `up --simulator Y` on the same profile attaches Y to the running proxy.
`down --simulator X` detaches X (leaving other attached simulators running); the last detach — or
`down --all` — restores the previous proxy settings and stops the proxy.

`up` exits 0 only when one final observation says so: this proxy answering on the port, this PAC
routing to it, on the service the default route still carries, and the simulator attached. Anything
less unwinds — a fresh start puts the network back and removes the journal; a failed attach detaches
only the new simulator and leaves existing ones untouched.
"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import subprocess
import time
import urllib.error
from pathlib import Path
from urllib.parse import quote

import click

import api
import config
import netproxy
import ownership
import procs
import session
import simulator as sim
import store
import ui
from ownership import Absent, Configured, Off, Owner, Pac, PacClass, ServiceRef, SessionRecord, Unreadable

MITMDUMP = config.ROOT / ".venv" / "bin" / "mitmdump"
_STARTUP_DEADLINE_SECONDS = 12.0

_DOWN = "run `lyrebird down`"


# MARK: - the session and the owner


def _session() -> session.Session:
    """Every construction in this module goes through here, so the test suite's one patch of
    `session.default_root` reaches all of them."""
    return session.Session()


def _owner() -> Owner:
    """Who this invocation would be. All three fields: a port, a profile and a state directory each
    repeat on their own."""
    return Owner(
        control_port=config.CONTROL_PORT,
        profile_fingerprint=config.PROFILE_FINGERPRINT,
        state_root=str(config.STATE_ROOT),
    )


def _red(message: str) -> None:
    click.echo(f"{ui.RED}✗ {message}{ui.R}")


def _pac_text(pac: Pac) -> str:
    return f"{pac.url or '(none)'} · {'enabled' if pac.enabled else 'disabled'}"


# MARK: - The two recipes
#
# Each resolves nothing itself: the caller resolves the service once per invocation and passes the
# name. Each reads the PAC before it writes and again afterwards, and raises `NetworkSetupError`
# for anything it cannot account for — `networksetup` exits 0 without applying its change, and a
# recipe that trusted the exit code would report a PAC it never installed.


def _install(name: str, port: int, expected: Pac) -> None:
    """Put our PAC on, over exactly the reading `up` decided on.

    The pre-write read must equal `expected` verbatim — disabled Lyrebird residue included, so
    `up → down → up` installs over what `down` leaves — or nothing is written at all
    (test_up_refuses_to_install_over_a_pac_that_changed_since_it_looked).
    """
    ours = ownership.our_url(port)
    found = netproxy.pac_status(name)
    if found != expected:
        raise netproxy.NetworkSetupError(
            f"the PAC changed while this `up` was deciding: expected {_pac_text(expected)}, found {_pac_text(found)}"
        )
    netproxy.write_pac_url(name, ours)
    back = netproxy.pac_status(name)
    if back == Pac(ours, True):
        return
    if back == Pac(ours, False):
        # `-setautoproxyurl` usually switches the PAC on as a side effect; when it did not, the flag
        # is the one command left.
        netproxy.write_pac_state(name, True)
        back = netproxy.pac_status(name)
        if back == Pac(ours, True):
            return
    raise netproxy.NetworkSetupError(f"the PAC on '{name}' did not become ours (now: {_pac_text(back)})")


def _restore(name: str, port: int, baseline: Pac) -> None:
    """Put the baseline back, in as few `networksetup` commands as the target needs.

    A target that is already satisfied costs zero writes and is still a success: `satisfies` is the
    one predicate for "the obligation is met", and it accepts the disabled residue an Off restore
    leaves (test_restore_issues_exactly_the_commands_the_target_needs).
    """
    target = ownership.restore_target(baseline)
    found = netproxy.pac_status(name)
    cls = ownership.classify(found, port, baseline)
    if ownership.satisfies(cls, target):
        return
    if cls is PacClass.RESUMABLE:
        # The URL is already the baseline's and only the flag is wrong — one command.
        netproxy.write_pac_state(name, isinstance(target, Configured) and target.enabled)
    elif cls is PacClass.OURS_ENABLED or cls is PacClass.OURS_DISABLED:
        if isinstance(target, Off):
            # macOS rejects an empty URL, so the only move for "there was no PAC" is the flag.
            netproxy.write_pac_state(name, False)
        else:
            netproxy.write_pac_url(name, target.url)
            if netproxy.pac_status(name).enabled != target.enabled:
                netproxy.write_pac_state(name, target.enabled)
    else:
        raise netproxy.NetworkSetupError(
            f"the PAC on '{name}' is not one this session may restore over (now: {_pac_text(found)})"
        )
    final = netproxy.pac_status(name)
    if not ownership.satisfies(ownership.classify(final, port, baseline), target):
        # `networksetup` exits 0 without applying its change; read back, that is an open obligation
        # kept, never one abandoned — see test_down_keeps_the_journal_when_a_setter_changes_nothing.
        raise netproxy.NetworkSetupError(f"the PAC on '{name}' did not restore (now: {_pac_text(final)})")


# MARK: - `init`


@click.command()
@click.argument("path", type=click.Path(), required=False)
def init(path: str | None) -> None:
    """Create a profile from the bundled examples."""
    target = Path(path).expanduser().resolve() if path else config.PROFILE_DIR
    if (target / "profile.json").exists():
        raise SystemExit(f"{ui.RED}{target}/profile.json already exists — refusing to overwrite{ui.R}")
    target.mkdir(parents=True, exist_ok=True)
    shutil.copytree(config.EXAMPLES_DIR, target, dirs_exist_ok=True)
    click.echo(f"✓ profile created at {ui.BOLD}{target}{ui.R}")
    click.echo(
        f"  Edit {target}/profile.json: set `hosts` to the API your app calls, and\n"
        f"  `simBundleId` to your app's bundle identifier. The examples are a schema\n"
        f"  template, not a runnable demo — api.example.com serves none of these paths."
    )
    click.echo(f"  Then:  lyrebird --profile {target} up")


# MARK: - `up`


class _Unwind(Exception):
    """A fresh acquisition met a failure: everything it did comes back off under the same lock."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _require_profile() -> None:
    """Read the profile, for the one command that needs its contents.

    `up` is where a malformed profile aborts. Every other command — `down` above all — works from
    the session journal and the live API, so a broken profile.json cannot stop you restoring the
    network.
    """
    config.reload_profile()
    if not config.PROFILE.exists:
        raise SystemExit(
            f"{ui.RED}no profile at {config.PROFILE_DIR}{ui.R}\n"
            f"  create one:   lyrebird init {config.PROFILE_DIR}\n"
            f"  or point at an existing one:  lyrebird --profile /path/to/profile ...\n"
            f"  (a profile is a directory containing profile.json and scenarios/)"
        )
    # Refused, not warned about: with no hosts there is nothing `up` could achieve, and it
    # used to trust the CA, install a DIRECT-only PAC, relaunch the app, print INTERCEPT ACTIVE
    # and exit 0 — every step a success, the postcondition not met. The addon still honours an
    # empty list as "intercept nothing"; this is the command named for intercepting declining
    # to claim it did.
    if not config.INTERCEPT_HOSTS:
        raise SystemExit(
            f"{ui.RED}profile at {config.PROFILE_DIR} lists no hosts — nothing would be intercepted{ui.R}\n"
            f"  add the hostname your app calls to `hosts` in {config.PROFILE_FILE}"
        )


@click.command()
@click.option(
    "--relaunch",
    "bundle_id",
    default=None,
    help="Terminate + relaunch this app bundle id after up (strongly recommended).",
)
@click.option(
    "--no-relaunch",
    is_flag=True,
    default=False,
    help="Launch nothing; the caller starts the app once `up` has exited 0.",
)
@click.option(
    "--use", "use_name", default=None, help="Select this scenario before the app is relaunched, so the launch meets it."
)
@click.option(
    "--use-file",
    "use_file",
    type=click.Path(),
    default=None,
    help="Apply an ephemeral JSON scenario file to this simulator before relaunching, without touching the profile.",
)
@click.option(
    "--simulator",
    "simulator_selector",
    default=None,
    metavar="UDID-OR-NAME",
    help="Which simulator to trust the CA in and relaunch on. Defaults to the booted "
    "one; required when more than one is booted.",
)
def up(
    bundle_id: str | None,
    no_relaunch: bool,
    use_name: str | None,
    use_file: str | None,
    simulator_selector: str | None,
) -> None:
    """Start the proxy (or attach another simulator to a running session on the same profile), trust
    the CA in the simulator, install the host-scoped PAC, and relaunch the app.

    With `--use NAME` (or `--use-file PATH` for an ephemeral per-simulator scenario) the scenario is
    selected — and its sequences rewound — before the app is relaunched, so the app's launch
    requests are answered by that scenario rather than by `default`. That is what a `use` afterwards
    is too late to fix for an app that caches its launch response.

    With `--no-relaunch` nothing is launched: pass it when a UI runner owns the app, and start it
    yourself once `up` has exited 0.

    `--simulator` names the device to attach, trust the CA in, and relaunch on. Each attached
    simulator keeps its own active scenario, sequence cursors, answer counts and run ids; traffic
    from the Mac itself or from unattached simulators passes through to upstream unmodified.
    """
    # Before `_require_profile`, and so before anything is started: "which of these two did you
    # mean" is not a question to ask after the network has been rewired.
    if no_relaunch and bundle_id:
        raise click.UsageError("--relaunch and --no-relaunch contradict each other: pass one.")
    if use_name is not None and use_file is not None:
        raise click.UsageError("--use and --use-file contradict each other: pass one.")
    if use_name is not None and not use_name.strip():
        raise click.UsageError("--use needs a scenario name.")
    if use_file is not None and not use_file.strip():
        raise click.UsageError("--use-file needs a scenario file path.")
    inline_scenario: dict | None = None
    inline_active_name: str | None = None
    if use_file is not None:
        inline_scenario, inline_active_name = _read_use_file(use_file)
    selector = api.effective_simulator(simulator_selector)

    _require_profile()
    sess = _session()
    sess.ensure_root()
    try:
        with sess.locked():
            _up_locked(
                sess,
                bundle_id,
                no_relaunch,
                use_name,
                selector,
                inline_scenario=inline_scenario,
                inline_active_name=inline_active_name,
            )
    except session.LockBusy as error:
        raise SystemExit(f"{ui.RED}{error}{ui.R}") from None


def _read_use_file(path_str: str) -> tuple[dict, str]:
    """Read and validate a `--use-file` inline scenario before touching proxy, CA or PAC."""
    path = Path(path_str).expanduser()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SystemExit(f"{ui.RED}✗ could not read --use-file {path_str}: {error}{ui.R}") from None
    try:
        validated = store.validate_inline_scenario(raw)
    except ValueError as error:
        raise SystemExit(f"{ui.RED}✗ invalid --use-file {path_str}: {error}{ui.R}") from None
    assert isinstance(raw, dict)
    return raw, validated["name"]


def _refuse_foreign_or_unreadable_journal(journal: ownership.Journal, owner: Owner) -> SessionRecord | None:
    """Return an existing same-owner `SessionRecord` for attach, None on `Absent`, or exit.

    A journal that cannot be read is refused hardest: it may still be holding somebody's PAC, and
    `down` is what reads it next (test_up_refuses_over_an_unreadable_journal). A journal owned by a
    different profile/port/state root is also refused without touching `simctl`.
    """
    if isinstance(journal, Unreadable):
        raise SystemExit(
            f"{ui.RED}✗ session.json cannot be read ({journal.reason}) — if the session is yours, move it away and "
            f"{_DOWN}; if another agent's, ask them{ui.R}"
        )
    if isinstance(journal, SessionRecord):
        if journal.owner != owner:
            raise SystemExit(
                f"{ui.RED}✗ a session is up (port {journal.owner.control_port}, profile "
                f"{journal.owner.profile_fingerprint}). If you started it: `lyrebird down` first, or to switch "
                f"scenario `lyrebird use X && lyrebird relaunch`. If another agent did: do not run `down` — "
                f"wait for its `down`, then `up` again{ui.R}"
            )
        return journal
    return None


def _detach_on_proxy(udid: str, port: int, *, profile_fingerprint: str | None = None) -> tuple[bool, str | None]:
    """Detach `udid` on the running proxy, reporting whether the proxy confirmed it is not attached.

    Uses `profile_fingerprint` from the session journal when provided so `down --simulator X`
    works from anywhere without `--profile` while still refusing a foreign profile on the port.

    Returns `(True, None)` on 2xx or 404 `unknown_device` (already absent on the proxy), and
    `(False, reason)` on any transport or unexpected HTTP failure so `down --simulator` never
    drops a live attachment from the journal while the proxy is still mocking it.
    """
    try:
        req = api._request(
            f"/__mock__/devices/{quote(udid, safe='')}",
            port=port,
            method="DELETE",
            profile_fingerprint=profile_fingerprint,
            journal_managed=True,
        )
        with api._open(req, 2.0):
            return True, None
    except urllib.error.HTTPError as error:
        body = api._error_body(error)
        if error.code == 404 and body.get("error") == "unknown_device":
            return True, None
        detail = body.get("detail") or body.get("error") or error.reason
        return False, f"HTTP {error.code}: {detail}"
    except (OSError, http.client.HTTPException) as error:
        return False, str(error)


def _best_effort_detach(udid: str, port: int, *, profile_fingerprint: str | None = None) -> None:
    """Best-effort detach for unwind paths that are already failing and exiting non-zero."""
    _detach_on_proxy(udid, port, profile_fingerprint=profile_fingerprint)


def _attach_device_on_proxy(
    simulator: sim.Simulator,
    use_name: str | None,
    health: dict,
    port: int,
    *,
    inline_scenario: dict | None = None,
    inline_active_name: str | None = None,
) -> str | None:
    """Validate `use_name` (when given) and attach `simulator` on the proxy. Returns failure or None."""
    target = inline_active_name or use_name or "default"
    if use_name is not None:
        problems = _load_problems_for(health, use_name)
        if problems is None:
            click.echo(
                f"{ui.RED}✗ the running proxy is older than this CLI and cannot say whether "
                f"'{use_name}' loaded whole — the app was NOT relaunched against a scenario "
                f"nothing could check.{ui.R}\n"
                f"   restart the proxy: `lyrebird down && lyrebird up --use {use_name}`."
            )
            return f"the running proxy did not report whether '{use_name}' loaded whole"
        if problems:
            detail = "; ".join(problems)
            click.echo(
                f"{ui.RED}✗ scenario '{use_name}' did not load whole: {detail}{ui.R}\n"
                f"   the app was NOT relaunched — fix the file, then "
                f"`lyrebird down && lyrebird up --use {use_name}`."
            )
            return f"scenario '{use_name}' did not load whole: {detail}"

    payload: dict[str, object] = {"udid": simulator.udid, "name": simulator.name}
    if inline_scenario is not None:
        payload["inlineScenario"] = inline_scenario
    else:
        payload["scenario"] = target

    try:
        result = api._control(
            "/__mock__/devices",
            "POST",
            payload,
            port=port,
            journal_managed=True,
        )
    except SystemExit:
        if inline_scenario is not None:
            click.echo(f"{ui.RED}   could not apply inline scenario '{target}' — the app was NOT relaunched.{ui.R}")
            return f"could not apply inline scenario '{target}'"
        if use_name is not None:
            known = [str(scenario) for scenario in (health or {}).get("scenarios") or []]
            listing = f"\n   scenarios in this profile: {', '.join(known)}" if known else ""
            click.echo(f"{ui.RED}   could not select '{use_name}' — the app was NOT relaunched.{ui.R}{listing}")
            return f"could not select scenario '{use_name}'"
        return f"could not attach {simulator} on the running proxy"

    if inline_scenario is not None:
        # Confirm the running proxy actually mounted the inline scenario *before* `_relaunch` runs:
        # an older proxy ignores unknown keys like `inlineScenario` and attaches to `default`,
        # which would otherwise launch the app against the wrong scenario before `_final_look` fails.
        actual = result.get("activeScenario") if isinstance(result, dict) else None
        is_inline = isinstance(result, dict) and result.get("inline") is True
        if not is_inline or actual != target:
            click.echo(
                f"{ui.RED}✗ the running proxy did not mount inline scenario '{target}' "
                f"(answered activeScenario={actual!r}, inline={is_inline}) — it may be older than this CLI; "
                f"the app was NOT relaunched.{ui.R}\n"
                f"   restart the proxy: `lyrebird down --all && lyrebird up --use-file ...`."
            )
            return f"the running proxy does not support inline scenarios (answered {actual!r})"
        click.echo(f"active: {actual}")
    elif use_name is not None:
        active = result.get("activeScenario", target) if isinstance(result, dict) else target
        click.echo(f"active: {active}")
    return None


def _rollback_attach(
    sess: session.Session,
    journal: SessionRecord,
    simulator: sim.Simulator,
    port: int,
    *,
    attach_attempted: bool,
    journal_updated: bool,
) -> None:
    """Undo a failed second-device attach without stranding a device the proxy may still hold.

    Only reverts the journal when the proxy confirms the device is detached (2xx or 404). When
    cleanup cannot be confirmed — whether `POST /__mock__/devices` succeeded or its response was
    lost in transit — the simulator is kept in the journal so a later `down --simulator <udid>`
    can complete cleanup without disturbing sibling simulators.
    """
    if not attach_attempted:
        return
    detached, reason = _detach_on_proxy(
        simulator.udid,
        port,
        profile_fingerprint=journal.owner.profile_fingerprint,
    )
    if detached:
        if journal_updated:
            try:
                sess.write(journal)
            except OSError as error:
                _red(f"could not restore the previous session journal ({error})")
        return

    recorded = journal.with_device(ownership.Simulator(simulator.udid, simulator.name))
    if not journal_updated:
        try:
            sess.write(recorded)
        except OSError as error:
            _red(
                f"incomplete cleanup: could not detach {simulator} on the proxy ({reason}), and could not "
                f"record it in the session journal ({error}) — retry with `lyrebird down --simulator {simulator.udid}`"
            )
            return
    _red(
        f"incomplete cleanup: could not detach {simulator} on the proxy ({reason}) — "
        f"kept in the session journal; retry with `lyrebird down --simulator {simulator.udid}`"
    )


def _merged_devices(journal: SessionRecord, live: tuple[ownership.Simulator, ...] | None) -> SessionRecord:
    """Combine journalled devices with any additional live attachments (e.g. direct API POSTs)."""
    if not live:
        return journal
    merged = journal
    for device in live:
        if not merged.has_device(device.udid):
            merged = merged.with_device(device)
    return merged


def _attach_locked(
    sess: session.Session,
    journal: SessionRecord,
    bundle_id: str | None,
    no_relaunch: bool,
    use_name: str | None,
    simulator_selector: str | None,
    *,
    inline_scenario: dict | None = None,
    inline_active_name: str | None = None,
) -> None:
    """Attach another simulator to an already-running session for this same owner.

    Never touches the PAC or existing attached simulators: any failure unwinds only the newly
    attached device and leaves the existing session intact.
    """
    port = journal.owner.control_port
    health = api._health(port)
    if health is None or health.get("pid") != journal.proxy.pid:
        raise SystemExit(
            f"{ui.RED}✗ a session is up (port {port}, profile {journal.owner.profile_fingerprint}), "
            f"but its proxy (pid {journal.proxy.pid}) is not answering. If you started it: "
            f"`lyrebird down --all` first, or to switch scenario `lyrebird use X && lyrebird relaunch`. "
            f"If another agent did: do not run `down` — wait for its `down`, then `up` again{ui.R}"
        )
    if health.get("profileFingerprint") != journal.owner.profile_fingerprint:
        raise SystemExit(
            f"{ui.RED}✗ the proxy on port {port} runs profile "
            f"{health.get('profileFingerprint') or 'none reported'}, not {journal.owner.profile_fingerprint}{ui.R}"
        )
    running_hosts = health.get("hostsFingerprint")
    if running_hosts is not None and running_hosts != config.hosts_fingerprint():
        raise SystemExit(
            f"{ui.RED}✗ profile hosts in {config.PROFILE_FILE} changed since the running proxy started — "
            f"its PAC still serves the startup host list.{ui.R}\n"
            f"   existing simulators keep their routing; restart the session (`lyrebird down --all && lyrebird up`) "
            f"when ready to apply the new hosts."
        )
    try:
        service_name = netproxy.resolve(journal.service)
        pac = netproxy.pac_status(service_name)
        route = netproxy.active_service()
    except netproxy.NetworkSetupError as error:
        raise SystemExit(f"{ui.RED}✗ could not verify the running session's network state: {error}{ui.R}") from None
    if pac != Pac(ownership.our_url(port), True) or route is None or route.device != journal.service.device:
        raise SystemExit(
            f"{ui.RED}✗ the running session's PAC or default route on '{service_name}' is no longer active — "
            f"run `lyrebird down --all && lyrebird up`{ui.R}"
        )

    try:
        simulator = sim.resolve_simulator(simulator_selector)
    except sim.SimulatorError as error:
        _red(f"simulator: {error}")
        click.echo("   the CA was NOT trusted and nothing was relaunched.")
        raise SystemExit(1) from None

    raw_devices = health.get("devices")
    live_devices = raw_devices if isinstance(raw_devices, dict) else {}
    if journal.has_device(simulator.udid) or simulator.udid in live_devices:
        raise SystemExit(
            f"{ui.RED}✗ {simulator} is already attached to this session (port {port}, profile "
            f"{journal.owner.profile_fingerprint}). If you started it: to switch scenario "
            f"`lyrebird --simulator {simulator.udid} use X && lyrebird --simulator {simulator.udid} relaunch`, "
            f"or `lyrebird down --simulator {simulator.udid}` first. If another agent did: do not run `down` — "
            f"pick another simulator with `--simulator <udid>`{ui.R}"
        )

    # Validate `--use` (both existence and load-whole) before trusting the CA or mutating the proxy.
    if use_name is not None:
        problems = _load_problems_for(health, use_name)
        if problems is None:
            click.echo(
                f"{ui.RED}✗ the running proxy is older than this CLI and cannot say whether "
                f"'{use_name}' loaded whole — the app was NOT relaunched against a scenario "
                f"nothing could check.{ui.R}\n"
                f"   restart the proxy: `lyrebird down --all && lyrebird up --use {use_name}`."
            )
            raise SystemExit(1)
        if problems:
            detail = "; ".join(problems)
            click.echo(
                f"{ui.RED}✗ scenario '{use_name}' did not load whole: {detail}{ui.R}\n"
                f"   the app was NOT relaunched — fix the file, then "
                f"`lyrebird scenario reload` or `lyrebird down --all && lyrebird up --use {use_name}`."
            )
            raise SystemExit(1)
        known_scenarios = health.get("scenarios")
        if isinstance(known_scenarios, list) and use_name not in known_scenarios:
            listing = (
                f"\n   scenarios in this profile: {', '.join(str(scenario) for scenario in known_scenarios)}"
                if known_scenarios
                else ""
            )
            click.echo(
                f"{ui.RED}✗ no scenario named '{use_name}' in this profile — "
                f"the CA was NOT trusted and the app was NOT relaunched.{ui.R}{listing}"
            )
            raise SystemExit(1)

    ca_ok, message = sim.trust_ca_in_sim(simulator)
    click.echo(f"{'✓' if ca_ok else '✗'} CA: {message}")
    if not ca_ok:
        raise SystemExit(1)

    base_journal = _merged_devices(
        journal,
        tuple(
            ownership.Simulator(udid, str(info.get("name") or udid))
            for udid, info in live_devices.items()
            if isinstance(udid, str) and udid and isinstance(info, dict)
        ),
    )

    failures: list[str] = []
    # Set *before* POST /__mock__/devices: if the proxy mutates `Store.devices` and the HTTP
    # response is lost in transit, unwind still sends DELETE so an unjournalled simulator is never
    # left actively mocked behind the running proxy.
    attach_attempted = False
    journal_updated = False
    try:
        attach_attempted = True
        refused = _attach_device_on_proxy(
            simulator,
            use_name,
            health,
            port,
            inline_scenario=inline_scenario,
            inline_active_name=inline_active_name,
        )
        if refused:
            raise _Unwind(refused)

        updated = base_journal.with_device(ownership.Simulator(simulator.udid, simulator.name))
        try:
            sess.write(updated)
        except OSError as error:
            raise _Unwind(f"the attached simulator could not be recorded ({error})") from None
        journal_updated = True

        _relaunch(simulator, bundle_id, no_relaunch, failures)
        _final_look(
            updated,
            health,
            failures,
            attached_device=simulator,
            selected_scenario=inline_active_name or use_name or "default",
        )
    except _Unwind as unwound:
        _red(unwound.reason)
        _rollback_attach(
            sess,
            base_journal,
            simulator,
            port,
            attach_attempted=attach_attempted,
            journal_updated=journal_updated,
        )
        raise SystemExit(1) from None
    except BaseException:
        _red(f"attach of {simulator} did not finish; detaching it while keeping the rest of the session")
        _rollback_attach(
            sess,
            base_journal,
            simulator,
            port,
            attach_attempted=attach_attempted,
            journal_updated=journal_updated,
        )
        raise

    if failures:
        _rollback_attach(
            sess,
            base_journal,
            simulator,
            port,
            attach_attempted=attach_attempted,
            journal_updated=journal_updated,
        )
        raise SystemExit(1)


def _acquire_baseline() -> tuple[ServiceRef, Pac, Pac]:
    """The service this `up` would take, the PAC it found there, and the baseline it would record.

    An *enabled* Lyrebird PAC with no journal is somebody's unowned session, and installing over it
    would strand it with nothing left describing what to put back — see
    test_up_refuses_an_enabled_unowned_lyrebird_pac.
    """
    try:
        service = netproxy.active_service()
    except netproxy.NetworkSetupError as error:
        raise SystemExit(f"{ui.RED}✗ {error}{ui.R}") from None
    if service is None:
        raise SystemExit(f"{ui.RED}✗ could not detect the active network service{ui.R}")
    try:
        observed = netproxy.pac_status(service.name)
    except netproxy.NetworkSetupError as error:
        raise SystemExit(f"{ui.RED}✗ {error}{ui.R}") from None
    cls = ownership.classify_unowned(observed)
    if cls is ownership.UnownedClass.LYREBIRD_ENABLED:
        raise SystemExit(
            f"{ui.RED}✗ an enabled Lyrebird PAC on '{service.name}' that no session owns — "
            f"`networksetup -setautoproxystate '{service.name}' off`, then `lyrebird up`{ui.R}"
        )
    # EMPTY and disabled Lyrebird residue both mean "there was nothing here": one canonical
    # baseline, so the Off target cannot be read back as RESUMABLE forever.
    empty = cls in (ownership.UnownedClass.EMPTY, ownership.UnownedClass.LYREBIRD_DISABLED)
    return service, observed, Pac("", False) if empty else observed


def _up_locked(
    sess: session.Session,
    bundle_id: str | None,
    no_relaunch: bool,
    use_name: str | None,
    simulator_selector: str | None,
    *,
    inline_scenario: dict | None = None,
    inline_active_name: str | None = None,
) -> None:
    owner = _owner()
    port = owner.control_port
    # Nothing else is observed first: `sim._run` has no timeout, and an `up` refused on the journal
    # alone must not hold the session lock for the length of a hanging `simctl` — see
    # test_up_refuses_on_the_journal_without_touching_simctl.
    existing = _refuse_foreign_or_unreadable_journal(sess.read(), owner)
    if existing is not None:
        _attach_locked(
            sess,
            existing,
            bundle_id,
            no_relaunch,
            use_name,
            simulator_selector,
            inline_scenario=inline_scenario,
            inline_active_name=inline_active_name,
        )
        return

    service, observed, baseline = _acquire_baseline()

    failures: list[str] = []
    try:
        simulator: sim.Simulator | None = sim.resolve_simulator(simulator_selector)
    except sim.SimulatorError as error:
        simulator = None
        _red(f"simulator: {error}")
        click.echo("   the CA was NOT trusted and nothing was relaunched.")
        failures.append(f"no simulator to work on: {str(error).splitlines()[0]}")

    proc, ref = _start_proxy()
    record = SessionRecord(
        version=ownership.SESSION_VERSION,
        owner=owner,
        service=service,
        baseline=baseline,
        proxy=ref,
        devices=(),
    )
    try:
        sess.write(record)
    except OSError as error:
        # Nothing is installed and the journal is not there to unwind from, so the child this run
        # started is stopped here — see test_up_stops_the_child_when_the_journal_cannot_be_written.
        _report_stop(ref, port)
        raise SystemExit(
            f"{ui.RED}✗ could not write the session journal ({error}); nothing was installed{ui.R}"
        ) from None

    # From here every failure unwinds: the network goes back and the journal goes away.
    try:
        health = _wait_for_startup(proc, ref, port)
        try:
            _install(service.name, port, observed)
        except netproxy.NetworkSetupError as error:
            raise _Unwind(f"could not install the PAC on '{service.name}': {error}") from None
        click.echo(f"✓ PAC installed on '{service.name}' (configured hosts → proxy, everything else DIRECT)")
        record = _trust_ca(sess, record, simulator, failures)
        attached = False
        if simulator is not None and record.has_device(simulator.udid):
            refused = _attach_device_on_proxy(
                simulator,
                use_name,
                health,
                port,
                inline_scenario=inline_scenario,
                inline_active_name=inline_active_name,
            )
            if refused:
                failures.append(refused)
            else:
                attached = True
        elif use_name is not None:
            refused = _select_before_relaunch(use_name, health)
            if refused:
                failures.append(refused)
        if attached or (simulator is None and not failures):
            _relaunch(simulator, bundle_id, no_relaunch, failures)
        _final_look(
            record,
            health,
            failures,
            attached_device=simulator if attached else None,
            selected_scenario=inline_active_name or use_name or "default",
        )
    except _Unwind as unwound:
        _red(unwound.reason)
        _teardown(sess, record)
        raise SystemExit(1) from None
    except BaseException:
        # Any failure unwinds — a Ctrl-C in the startup wait or a transport error nobody named
        # included. Without this the PAC stayed installed at a port whose proxy this run had just
        # abandoned — see test_up_unwinds_when_something_unexpected_raises_after_the_install.
        _red("up did not finish; putting the network back")
        _teardown(sess, record)
        raise

    if failures:
        # Any failure unwinds: an acquisition that could not achieve its postcondition puts the
        # network back rather than leaving a proxy the operator must remember to stop.
        _teardown(sess, record)
        raise SystemExit(1)


def _start_proxy() -> tuple[subprocess.Popen, ownership.Ref]:
    """Start the proxy and mint the `Ref` the journal will name. Nothing is installed yet, so both
    failures here exit outright rather than unwinding."""
    _start_fresh_log()
    try:
        with open(config.LOG_FILE, "a", encoding="utf-8") as log:
            proc = subprocess.Popen(
                _proxy_argv(),
                cwd=str(config.ROOT),
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=_child_env(),
            )
    except OSError as error:
        raise SystemExit(f"{ui.RED}✗ the proxy could not be started ({error}); nothing was installed{ui.R}") from None
    try:
        return proc, procs.ref_of(proc.pid)
    except procs.ProcessCheckError as error:
        click.echo(f"{ui.RED}proxy exited on startup — last log lines:{ui.R}\n{ui._tail_log(20)}")
        raise SystemExit(f"{ui.RED}✗ the proxy this run started could not be inspected ({error}){ui.R}") from None


def _wait_for_startup(proc: subprocess.Popen, ref: ownership.Ref, port: int) -> dict:
    """Wait for *this* proxy to answer on the port. A reading from another pid is the startup port
    race, and adopting it would install a PAC for a proxy this run did not start."""
    deadline = time.time() + _STARTUP_DEADLINE_SECONDS
    while True:
        health = api._health(port)
        if health is not None:
            if health.get("pid") == ref.pid:
                return health
            raise _Unwind(
                f"another proxy (pid {health.get('pid')}) answered on port {port} while this one was starting"
            )
        if proc.poll() is not None:
            click.echo(f"{ui.RED}proxy exited on startup — last log lines:{ui.R}\n{ui._tail_log(20)}")
            raise _Unwind("the proxy exited on startup")
        if time.time() >= deadline:
            click.echo(
                f"{ui.RED}proxy did not become healthy in time — last log lines:{ui.R}\n"
                f"{ui._tail_log(20)}\n   full log: {config.LOG_FILE}"
            )
            raise _Unwind("the proxy did not become healthy in time")
        time.sleep(0.3)


def _trust_ca(
    sess: session.Session, record: SessionRecord, simulator: sim.Simulator | None, failures: list[str]
) -> SessionRecord:
    if simulator is None:
        return record
    ca_ok, message = sim.trust_ca_in_sim(simulator)
    click.echo(f"{'✓' if ca_ok else '✗'} CA: {message}")
    if not ca_ok:
        failures.append(f"CA not trusted in the simulator: {message}")
        return record
    # Only now: the journal's `devices` means "the devices holding the CA", and a failed trust must
    # not leave the session bound to a device without one — see
    # test_up_records_the_simulator_only_after_trusting_it.
    trusted = record.with_device(ownership.Simulator(simulator.udid, simulator.name))
    try:
        sess.write(trusted)
    except OSError as error:
        # `relaunch` and `status` read the device from here, so a write that failed leaves them
        # naming the wrong device while `up` reports success.
        raise _Unwind(f"the trusted simulator could not be recorded ({error})") from None
    return trusted


def _relaunch(
    simulator: sim.Simulator | None,
    bundle_id: str | None,
    no_relaunch: bool,
    failures: list[str],
) -> None:
    if no_relaunch:
        click.echo("↷ relaunch skipped (--no-relaunch): the caller launches the app")
    elif simulator is not None and (target := (bundle_id or config.PROFILE.sim_bundle_id)):
        launched, detail = sim._relaunch(target, simulator)
        click.echo(f"{'✓' if launched else '✗'} relaunch {target}: {detail}")
        if not launched:
            failures.append(f"could not relaunch {target}: {detail}")
    elif simulator is not None:
        click.echo(
            f"{ui.BOLD}{ui.YELLOW}⚠ RELAUNCH THE APP NOW{ui.R} — URLSession caches the proxy config, so an "
            f"already-running app won't use the PAC until it's relaunched.\n"
            f"   lyrebird relaunch <bundleid>   # on {simulator}, the device this run used\n"
            f"   (or set simBundleId in profile.json and it happens here)"
        )


def _final_look(
    record: SessionRecord,
    startup: dict,
    failures: list[str],
    *,
    attached_device: sim.Simulator | None = None,
    selected_scenario: str | None = None,
) -> None:
    """The postcondition itself — this proxy answering, this PAC routing to it, on the service the
    route still carries — observed once, at the end. A step that succeeded a moment ago is no
    defence if the observation says otherwise now."""
    port = record.owner.control_port
    # `fresh=True` bypasses the proxy's healthy observation TTL cache so journal corruption, a
    # disabled PAC or a moved route written during `up` cannot be masked by an earlier poll.
    health = api._health(port, device=attached_device.udid if attached_device else None, fresh=True)
    if health is None:
        _red(f"the proxy stopped answering on port {port} during startup")
        failures.append("the proxy stopped answering during startup")
    else:
        if health.get("pid") != record.proxy.pid:
            _red(f"the proxy answering on port {port} is now pid {health.get('pid')}, not {record.proxy.pid}")
            failures.append(f"the port changed hands during startup (pid {record.proxy.pid} → {health.get('pid')})")
        if health.get("journalError"):
            # The proxy reads the journal too, and it saying the journal is broken means the `down`
            # this `up` promises cannot restore from it.
            _red(f"the proxy reports the session journal unreadable: {health['journalError']}")
            failures.append("the session journal is unreadable")
        running = health.get("profileFingerprint")
        if running != record.owner.profile_fingerprint:
            _red(
                f"the proxy on port {port} runs profile {running or 'none reported'}, "
                f"not {record.owner.profile_fingerprint}"
            )
            failures.append("another profile answers on the control port")
        live_devices = health.get("devices")
        if attached_device is not None and isinstance(live_devices, dict):
            live_entry = live_devices.get(attached_device.udid)
            if not isinstance(live_entry, dict):
                _red(f"simulator {attached_device} is not attached on the running proxy")
                failures.append(f"simulator {attached_device.udid} is not attached on the running proxy")
            elif selected_scenario is not None and live_entry.get("activeScenario") != selected_scenario:
                actual = live_entry.get("activeScenario")
                _red(f"simulator {attached_device} is serving scenario '{actual}', not '{selected_scenario}'")
                failures.append(f"simulator {attached_device.udid} serves '{actual}' instead of '{selected_scenario}'")
    try:
        service_name = netproxy.resolve(record.service)
        pac: Pac | None = netproxy.pac_status(service_name)
    except netproxy.NetworkSetupError as error:
        service_name = record.service.name
        pac = None
        _red(f"the PAC on '{service_name}' could not be read: {error}")
    if pac != Pac(ownership.our_url(port), True):
        _red(f"the PAC on '{service_name}' is not routing to this proxy")
        failures.append(f"PAC on '{service_name}' is not routing to the proxy")
    try:
        route = netproxy.active_service()
    except netproxy.NetworkSetupError as error:
        route = None
        _red(f"the active network service could not be confirmed: {error}")
    if route is None:
        _red("the active network service could not be confirmed")
        failures.append("the active network service could not be confirmed")
    elif route.device != record.service.device:
        _red(f"the default route moved to '{route.name}' during startup")
        failures.append("the default route moved during startup")
    if not failures:
        banner_health = dict(health or startup)
        live_devices = banner_health.get("devices")
        if attached_device is not None and isinstance(live_devices, dict):
            entry = live_devices.get(attached_device.udid)
            if isinstance(entry, dict):
                banner_health["activeScenario"] = entry.get("activeScenario")
                banner_health["overrideCount"] = entry.get("overrideCount", 0)
        ui._banner(banner_health, service_name, True)
        if attached_device is not None and len(record.devices) > 1:
            click.echo(f"  attached: {attached_device} ({len(record.devices)} simulators active)")


# MARK: - `down`


@click.command()
@click.option(
    "--simulator",
    "simulator_selector",
    default=None,
    metavar="UDID-OR-NAME",
    help="Detach only this simulator; stop the proxy and restore the PAC when the last one detaches.",
)
@click.option(
    "--all",
    "all_devices",
    is_flag=True,
    default=False,
    help="Stop the proxy and restore proxy settings even when several simulators are attached.",
)
def down(simulator_selector: str | None, all_devices: bool) -> None:
    """Detach a simulator, or stop the proxy and restore the previous proxy settings.

    From anywhere: no profile, no port and no state directory are needed, because the session
    journal is the authority and there is one per user.

    With one simulator attached (or `--all`), stops the proxy and restores the previous PAC. With
    several booted simulators attached, pass `--simulator <udid>` to detach yours (leaving the others
    intercepting) or `--all` to tear down the whole session.
    """
    if all_devices and (simulator_selector is not None or config.SIMULATOR_FROM_FLAG):
        raise click.UsageError("--simulator and --all contradict each other: pass one.")
    selector = None if all_devices else api.effective_simulator(simulator_selector)
    sess = _session()
    sess.ensure_root()
    try:
        with sess.locked():
            journal = sess.read()
            if isinstance(journal, Absent):
                click.echo(f"{ui.DIM}no session: nothing to stop{ui.R}")
                return
            if isinstance(journal, Unreadable):
                raise SystemExit(
                    f"{ui.RED}✗ session.json cannot be read ({journal.reason}) — nothing was changed; move it "
                    f"away, put the PAC back by hand (`networksetup -setautoproxystate <service> off`), then "
                    f"`lyrebird down`{ui.R}"
                )
            if all_devices:
                code = _teardown(sess, journal)
            else:
                code = _down_locked(sess, journal, selector)
    except session.LockBusy as error:
        raise SystemExit(f"{ui.RED}{error}{ui.R}") from None
    if code:
        raise SystemExit(code)


def _proxy_proven_dead(journal: SessionRecord) -> bool:
    return procs.liveness(journal.proxy, journal.owner.control_port) is procs.Liveness.PROVEN_DEAD


def _reap_shutdown_devices(journal: SessionRecord, *, proxy_dead: bool = False) -> SessionRecord:
    """Drop attached simulators that `simctl` cleanly proves are no longer booted.

    When `simctl` fails (`booted is None`), nothing is reaped — doubt never detaches a live device.
    When the proxy is still alive, a shut-down simulator is only removed from the journal if the
    proxy confirms the detach, so the journal never drops an entry the proxy still holds.
    """
    if not journal.devices:
        return journal
    booted = sim.booted_udids()
    if booted is None:
        return journal
    stale = [device for device in journal.devices if device.udid not in booted]
    if not stale:
        return journal
    port = journal.owner.control_port
    fingerprint = journal.owner.profile_fingerprint
    reaped: list[str] = []
    for device in stale:
        if not proxy_dead:
            ok, reason = _detach_on_proxy(device.udid, port, profile_fingerprint=fingerprint)
            if not ok:
                click.echo(f"⚠ could not detach shut-down simulator {device} on the proxy ({reason}); keeping it")
                continue
        reaped.append(device.udid)
        click.echo(f"↷ reaped shut-down simulator {device}")
    return journal.without_devices(reaped)


def _down_locked(sess: session.Session, journal: SessionRecord, selector: str | None) -> int:
    port = journal.owner.control_port
    fingerprint = journal.owner.profile_fingerprint
    proxy_dead = _proxy_proven_dead(journal)

    # When process identity proves the recorded proxy is gone, no simulator is being mocked and
    # the PAC is pointing at a dead port: restore the Mac's previous settings instead of keeping
    # sibling entries "attached" to a dead process.
    if proxy_dead:
        if selector is not None:
            try:
                sim.match_recorded_device(selector, journal.devices)
            except sim.SimulatorError as error:
                _red(str(error))
                return 1
        click.echo(f"↷ recorded proxy (pid {journal.proxy.pid}) is no longer running — restoring proxy settings")
        return _teardown(sess, journal)

    if selector is not None:
        try:
            target = sim.match_recorded_device(selector, journal.devices)
        except sim.SimulatorError as error:
            _red(str(error))
            return 1
        # Reap shut-down siblings first so we know whether this detach will keep the proxy running
        # or tear down the entire session.
        other_devices = journal.without_devices([target.udid])
        remaining = _reap_shutdown_devices(other_devices, proxy_dead=False)
        if remaining.devices:
            detached, reason = _detach_on_proxy(target.udid, port, profile_fingerprint=fingerprint)
            if not detached:
                if len(remaining.devices) < len(other_devices.devices):
                    try:
                        sess.write(remaining.with_device(target))
                    except OSError as error:
                        _red(f"reaped shut-down simulator(s), but could not update the session journal ({error})")
                _red(
                    f"could not detach {target} on the running proxy ({reason}) — "
                    f"the journal was kept; retry or run `lyrebird down --all`"
                )
                return 1
            try:
                sess.write(remaining)
            except OSError as error:
                _red(f"detached {target} on the proxy, but could not update the session journal ({error})")
                return 1
            others = ", ".join(str(d) for d in remaining.devices)
            click.echo(f"✓ detached {target} ({len(remaining.devices)} simulator(s) still attached: {others})")
            return 0
        _best_effort_detach(target.udid, port, profile_fingerprint=fingerprint)
        click.echo(f"✓ detached {target} (last attached simulator)")
        return _teardown(sess, journal)

    if len(journal.devices) <= 1:
        return _teardown(sess, journal)

    # Several devices recorded: reap shut-down ones first; if 2+ remain live (or simctl could not
    # be read to prove any shut down), persist any reaping that already succeeded on the proxy and
    # refuse so one agent cannot tear down another's session.
    live = _reap_shutdown_devices(journal, proxy_dead=False)
    if len(live.devices) <= 1:
        return _teardown(sess, journal)
    if live.devices != journal.devices:
        try:
            sess.write(live)
        except OSError as error:
            _red(f"reaped shut-down simulator(s), but could not update the session journal ({error})")
    listing = "".join(f"\n     · {d.name}  {d.udid}" for d in live.devices)
    _red(
        f"{len(live.devices)} simulators are attached to this session:{listing}\n"
        f"   detach yours with `lyrebird down --simulator <udid>`, or stop the whole session with `lyrebird down --all`"
    )
    return 1


def _teardown(sess: session.Session, journal: SessionRecord) -> int:
    """Put the recorded settings back, release the journal, stop the proxy — in that order.

    The order is the point. A journal kept after a successful restore let a later `down` read a
    baseline the user had since enabled by hand as RESUMABLE and disable it again; with the journal
    gone the second `down` says "no session" and touches nothing — see
    test_down_never_touches_the_pac_after_a_restore_whose_stop_failed.
    """
    port = journal.owner.control_port
    baseline = journal.baseline
    try:
        name = netproxy.resolve(journal.service)
    except netproxy.NetworkSetupError as error:
        _red(f"{error} — the settings recorded at `up` were {_pac_text(baseline)}; the journal is kept")
        return 1
    try:
        found = netproxy.pac_status(name)
    except netproxy.NetworkSetupError as error:
        _red(f"the PAC on '{name}' could not be read ({error}) — nothing was changed; the journal is kept")
        return 1
    if ownership.classify(found, port, baseline) is PacClass.FOREIGN:
        # A hand-set PAC is never written over. The proxy still goes, so nothing keeps routing to
        # it, and the journal stays: it is the only durable record of what the operator has to put
        # back, and a `down` after they have is what releases it — see
        # test_down_over_a_foreign_pac_prints_the_baseline_and_keeps_the_journal.
        _report_stop(journal.proxy, port)
        _red(
            f"the PAC on '{name}' is not this session's any more (now: {_pac_text(found)}); the settings "
            f"recorded at `up` were {_pac_text(baseline)} — not restored. Put them back by hand, then "
            f"`lyrebird down` again; or, to keep the PAC you set, delete {sess.journal_path}."
        )
        return 1
    try:
        _restore(name, port, baseline)
    except netproxy.NetworkSetupError as error:
        _red(
            f"could not restore the previous settings on '{name}': {error} — the journal is kept, `lyrebird down` again"
        )
        return 1
    target = ownership.restore_target(baseline)
    if isinstance(target, Off):
        click.echo(f"✓ PAC removed from '{name}' — direct networking restored")
    else:
        click.echo(f"✓ restored the previous PAC on '{name}': {target.url}")
    try:
        sess.unlink()
    except OSError as error:
        _red(
            f"the previous settings are back, but the journal could not be removed ({error}) — delete "
            f"{sess.journal_path} by hand"
        )
        return 1
    failure = _stop_failure(journal.proxy, port)
    if failure is not None:
        _red(f"the previous settings are back; {failure}")
        return 1
    click.echo(f"{ui.GREEN}stopped{ui.R}")
    return 0


def _stop_failure(ref: ownership.Ref, port: int) -> str | None:
    """Stop the recorded proxy, or say why it could not be proven stopped.

    A pid alone is never enough: after a clock step the create time no longer matches and the
    identity is unproven, which is a refusal to signal rather than a licence to — see
    test_down_refuses_to_signal_a_pid_it_cannot_prove_is_this_sessions.
    """
    try:
        outcome = procs.terminate(ref, port)
    except procs.ProcessCheckError as error:
        return (
            f"the proxy (pid {ref.pid}) could not be proved to be this session's ({error}) — stop it by hand "
            f"(`kill -9 {ref.pid}`)"
        )
    if outcome is procs.Termination.STILL_RUNNING:
        return f"the proxy (pid {ref.pid}) is still running — `kill -9 {ref.pid}`"
    return None


def _report_stop(ref: ownership.Ref, port: int) -> None:
    failure = _stop_failure(ref, port)
    if failure is not None:
        _red(failure)


# MARK: - children


def _child_env() -> dict:
    return {**os.environ, "LYREBIRD_PROFILE": str(config.PROFILE_DIR)}


def _proxy_argv() -> list[str]:
    return [
        str(MITMDUMP),
        "--set",
        f"lyrebird_control_port={config.CONTROL_PORT}",  # adjacent tokens: see `procs.is_proxy_on`
        "--listen-host",
        config.PROXY_LISTEN_HOST,
        "--listen-port",
        str(config.PROXY_PORT),
        "--set",
        f"confdir={config.mitmproxy_confdir()}",
        "-s",
        str(config.ROOT / "addon.py"),
    ]


def _start_fresh_log() -> None:
    """Begin each run on a new inode rather than truncating the old one.

    The log names every host and path that came through, so it is 0600 — but a log left by an
    older version may be 0644, and `chmod` cannot revoke a descriptor somebody already holds.
    Truncating in place keeps that inode, so a reader who opened it while it was readable goes on
    seeing new traffic. Renaming a fresh private file over it leaves them holding the old one.
    """
    config.LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    config.atomic_write(config.LOG_FILE, "")


# MARK: - scenario selection, shared by `use` and `up --use`


def _resolve_device_for_command(selector: str | None, *, unproven_exit: int = 1) -> str | None:
    """Resolve an explicit `--simulator` (or `LYREBIRD_SIMULATOR`) against the live proxy before
    sending any device-scoped mutation or read.

    Unscoped commands return `None` without a preflight health read so legacy proxies and single-
    device callers keep working unchanged. Scoped commands verify the proxy supports per-simulator
    state (`devices` in `/__mock__/health`) so a legacy proxy that ignores `X-Lyrebird-Device` is
    refused *before* mutating global scenario or run state.
    """
    effective = api.effective_simulator(selector)
    if effective is None:
        return None
    health = api._health(unproven_exit=unproven_exit)
    if health is None:
        click.echo(f"{ui.RED}✗ proxy not reachable — is it running? (`lyrebird up`){ui.R}")
        raise SystemExit(unproven_exit)
    api._require_same_profile(health, unproven_exit=unproven_exit)
    udid, _view = api.resolve_device_in_health(health, effective, unproven_exit=unproven_exit)
    return udid


def _activate_scenario(name: str, *, device: str | None = None) -> None:
    """Make `name` the active scenario, and print what is active now.

    Shared by `use` and `up --use` so the two cannot drift into describing the same switch
    differently. Activation is also what rewinds the scenario's sequences, so the scenario starts
    from its first step rather than resuming where the last run left it — which is why `--use` on
    the scenario that is already active is not a no-op.
    """
    resolved = _resolve_device_for_command(device)
    result = api._control("/__mock__/scenarios/active", "PUT", {"name": name}, device=resolved)
    click.echo(f"active: {result['active']}")


def _load_problems_for(health: dict | None, name: str) -> list[str] | None:
    """What stopped scenario `name` loading whole, or None if nobody could say.

    None is not an empty list. A proxy older than this CLI does not report the field at all, and
    reading that silence as "there were none" would let `up --use` relaunch the app against a
    scenario it never checked, while printing what it prints when the scenario is whole.

    The answer comes from `scenariosNotWhole`, which the proxy keys by scenario, rather than from
    the `loadProblems` strings beside it. Those cannot be matched back: a file named
    `orders-outage.json: backup.json` produces `"skipped orders-outage.json: backup.json: …"`,
    which begins exactly like a problem with `orders-outage` — and refusing to launch a scenario
    because a *differently named file* is broken is the same wrong answer in the other direction.
    """
    reported = (health or {}).get("scenariosNotWhole")
    if not isinstance(reported, dict):
        return None
    return [str(problem) for problem in reported.get(name) or []]


def _select_before_relaunch(name: str, health: dict | None) -> str | None:
    """Select `name`, or return the failure that means the app must not be relaunched.

    Three refusals, each of which would otherwise put the app in front of a scenario that is not
    the one the caller named:

    * the running proxy cannot report what loaded — it predates the field. Unchecked is not the
      same as whole, and this is the one refusal a restart fixes outright.
    * the scenario is there but did not load whole — overrides dropped for failing validation, or a
      malformed `default.json` replaced by an empty in-memory `default`. Neither is visible in the
      scenario list and both activate happily, so the PUT is not what can tell you.
    * the PUT was refused — no such scenario, or the proxy stopped answering. `_control` has
      already printed the API's own sentence and turned it into a `SystemExit`.

    Health is the reading `up` already has rather than a fresh one: what a scenario failed to load
    is settled while the store is built and nothing afterwards adds to it, so asking again would
    only widen the window in which the rest of the reading moves under us.
    """
    problems = _load_problems_for(health, name)
    if problems is None:
        click.echo(
            f"{ui.RED}✗ the running proxy is older than this CLI and cannot say whether "
            f"'{name}' loaded whole — the app was NOT relaunched against a scenario "
            f"nothing could check.{ui.R}\n"
            f"   restart the proxy: `lyrebird down && lyrebird up --use {name}`."
        )
        return f"the running proxy did not report whether '{name}' loaded whole"
    if problems:
        detail = "; ".join(problems)
        click.echo(
            f"{ui.RED}✗ scenario '{name}' did not load whole: {detail}{ui.R}\n"
            f"   the app was NOT relaunched — fix the file, then "
            f"`lyrebird down && lyrebird up --use {name}`."
        )
        return f"scenario '{name}' did not load whole: {detail}"

    try:
        _activate_scenario(name)
    except SystemExit:
        # `_control` has already printed why on its way out. What it could not know is what the
        # failure costs here: the relaunch is off, because launching now would put the app in
        # front of some scenario other than the one the caller named.
        known = [str(scenario) for scenario in (health or {}).get("scenarios") or []]
        listing = f"\n   scenarios in this profile: {', '.join(known)}" if known else ""
        click.echo(f"{ui.RED}   could not select '{name}' — the app was NOT relaunched.{ui.R}{listing}")
        return f"could not select scenario '{name}'"
    return None


# MARK: - `status`


@click.command()
@click.option("--json", "as_json", is_flag=True, help="Machine-readable state on stdout.")
@click.option(
    "--simulator",
    "simulator_selector",
    default=None,
    metavar="UDID-OR-NAME",
    help="Report state scoped to this attached simulator.",
)
def status(as_json: bool, simulator_selector: str | None) -> None:
    """Show intercept state (honest about whether the PAC is actually enabled).

    The exit code reports the state, not the formatting: 0 only when the proxy is up *and*
    intercepting *this* profile, whichever way you asked. `--json` changes what is printed and
    never what it means — a flag that decides how output is rendered must not also decide what
    success is, or `lyrebird status && …` silently proceeds against a proxy that is mocking
    nothing.

    It answers for the *requested* owner — this profile, this port — and reports the journal
    beside it: a closed control port is exit 1 whatever the journal says, which is what the CI
    launcher check and the subprocess test both depend on.
    """
    selector = api.effective_simulator(simulator_selector)

    # Lock-free: `status` writes nothing, and waiting on the lock behind a slow `up` would turn a
    # question into a hang.
    journal = _session().read()
    # One reading. A status taken from one and fields printed from another can disagree about which
    # proxy answered — see test_status_output_and_exit_code_come_from_one_reading.
    raw = api._health(config.CONTROL_PORT)
    running = (raw or {}).get("profileFingerprint")
    # A proxy that reports no fingerprint is not ours either: it predates the guard, and reading it
    # as ours had the app mutate a stranger's profile — see test_status_treats_a_proxy_without_a_fingerprint_as_foreign.
    foreign = raw is not None and running != config.PROFILE_FINGERPRINT

    journal_error: str | None = journal.reason if isinstance(journal, Unreadable) else None
    if journal_error is None and not foreign and raw and isinstance(raw.get("journalError"), str):
        journal_error = raw["journalError"]

    route, route_error = _active_service()
    service, pac_error = _status_service(journal, route, route_error)
    pac: Pac | None = None
    if service is not None and pac_error is None:
        try:
            pac = netproxy.pac_status(service)
        except netproxy.NetworkSetupError as error:
            # Unproven, which is different from seen to be off — the exit code is the same, the
            # explanation is not, and a person reading "DISABLED" would go and switch it on.
            pac_error = str(error)
    ours = pac is not None and pac.url == ownership.our_url(config.CONTROL_PORT)
    # The route is part of "intercepting": our PAC on the journalled service routes nothing once the
    # default route has moved to another one, and a banner saying ACTIVE beside exit 1 sent people
    # the wrong way — see test_status_exits_1_when_the_route_moved_off_the_journalled_device.
    on_route = route is not None and (not isinstance(journal, SessionRecord) or route.device == journal.service.device)
    # And the proxy answering must be the one the journal names: a stranger on the port behind our
    # PAC printed INTERCEPT ACTIVE beside exit 1 — see test_status_exits_1_when_the_recorded_proxy_is_not_what_answers.
    recorded = not isinstance(journal, SessionRecord) or (raw or {}).get("pid") == journal.proxy.pid
    intercepting = pac is not None and pac.enabled and ours and not foreign and on_route and recorded
    reasons = _status_reasons(journal, raw, route, route_error, pac, ours, foreign, journal_error, pac_error)

    mine = {} if foreign else (raw or {})
    live_devices = mine.get("devices") if isinstance(mine.get("devices"), dict) else None

    # Build the combined list of attached devices from the journal enriched with live per-device
    # state from the proxy, including any direct API attachments (`POST /__mock__/devices`).
    device_rows: list[dict] = []
    seen_udids: set[str] = set()
    if isinstance(journal, SessionRecord):
        for device in journal.devices:
            seen_udids.add(device.udid)
            live = (live_devices or {}).get(device.udid)
            row: dict[str, object] = {"udid": device.udid, "name": device.name}
            if isinstance(live, dict):
                row["activeScenario"] = live.get("activeScenario")
                row["overrideCount"] = live.get("overrideCount")
            elif not foreign and live_devices is not None and raw is not None and recorded:
                reasons.append(f"recorded simulator {device} is not attached on the running proxy")
                intercepting = False
            device_rows.append(row)
        if not foreign and live_devices is not None and raw is not None and recorded:
            for udid, live in live_devices.items():
                if udid not in seen_udids and isinstance(live, dict):
                    seen_udids.add(udid)
                    device_rows.append(
                        {
                            "udid": udid,
                            "name": live.get("name"),
                            "activeScenario": live.get("activeScenario"),
                            "overrideCount": live.get("overrideCount"),
                        }
                    )
    elif live_devices:
        for udid, live in live_devices.items():
            if isinstance(live, dict):
                device_rows.append(
                    {
                        "udid": udid,
                        "name": live.get("name"),
                        "activeScenario": live.get("activeScenario"),
                        "overrideCount": live.get("overrideCount"),
                    }
                )

    # A current engine reporting `devices: {}` passes all traffic through unattributed, so
    # readiness must fail even when the PAC and proxy process are healthy. Legacy engines omit
    # `devices` (`live_devices is None`) and keep their single-session readiness semantics.
    if not foreign and live_devices is not None and not live_devices and raw is not None and recorded:
        reasons.append("no simulator is attached to this proxy — run `lyrebird up`")
        intercepting = False

    selected_udid: str | None = None
    selected_view: dict = mine
    simulator: dict | None = None
    if selector is not None:
        if live_devices is not None:
            matched, problem = api.match_device_udid(selector, live_devices)
            if problem is not None or matched is None:
                reasons.append(problem or f"simulator '{selector}' is not attached")
                intercepting = False
                selected_view = {}
            else:
                selected_udid = matched
                selected_view = live_devices[matched]
                simulator = {"udid": matched, "name": selected_view.get("name")}
        elif isinstance(journal, SessionRecord):
            try:
                matched_sim = sim.match_recorded_device(selector, journal.devices)
                selected_udid = matched_sim.udid
                simulator = {"udid": matched_sim.udid, "name": matched_sim.name}
            except sim.SimulatorError as error:
                reasons.append(str(error))
                intercepting = False
                selected_view = {}
        else:
            reasons.append(f"simulator '{selector}' is not attached")
            intercepting = False
            selected_view = {}
    else:
        if len(device_rows) == 1:
            sole = device_rows[0]
            sole_udid = sole.get("udid")
            if isinstance(sole_udid, str):
                selected_udid = sole_udid
                simulator = {"udid": sole_udid, "name": sole.get("name")}
        elif isinstance(journal, SessionRecord) and journal.simulator is not None and not device_rows:
            simulator = {"udid": journal.simulator.udid, "name": journal.simulator.name}
            selected_udid = journal.simulator.udid
        if live_devices is not None and selected_udid is not None and selected_udid in live_devices:
            selected_view = live_devices[selected_udid]

    if as_json:
        # Every field that describes a profile's state is whatever the proxy that answered said;
        # when that proxy is running another profile, none of it is this profile's, so it is
        # reported as unknown rather than handed over under this profile's name.
        click.echo(
            json.dumps(
                {
                    "proxyUp": raw is not None,
                    "intercepting": intercepting,
                    "profileMismatch": foreign,
                    "profileFingerprint": config.PROFILE_FINGERPRINT,
                    "runningProfileFingerprint": running,
                    "pacError": pac_error,
                    # Renamed from `runtimeError`: the per-port record it named is gone, and this is
                    # the session journal — reported from the local read *and* from the proxy's own.
                    "journalError": journal_error,
                    "activeScenario": selected_view.get("activeScenario"),
                    "overrideCount": selected_view.get("overrideCount"),
                    "scenarios": None if foreign else (raw or {}).get("scenarios", []),
                    # `null` when the running engine did not supply the field, never `[]`. A current
                    # engine always sends both, with one entry per rule — so `[]` is a real state ("no
                    # rules here") and a missing key is a capability signal ("this proxy cannot tell
                    # you"). Defaulting to `[]` collapsed those into the claim that nothing has answered.
                    "sequences": selected_view.get("sequences"),
                    "answers": selected_view.get("answers"),
                    "staleScenarioFiles": mine.get("staleScenarioFiles"),
                    "simBundleId": mine.get("simBundleId"),
                    "profile": str(config.PROFILE_DIR),
                    "service": service,
                    # `{"udid": …, "name": …}`, or null when no single simulator is selected/attached.
                    "simulator": simulator,
                    "devices": device_rows,
                    "pac": {"url": pac.url, "enabled": pac.enabled, "ours": ours} if pac else None,
                },
                indent=2,
            )
        )
    else:
        click.echo(f"{ui.DIM}profile: {config.PROFILE_DIR}{ui.R}")
        if foreign:
            # Not the banner: "PAC is disabled/not ours" would send the operator to `lyrebird up`,
            # which refuses this exact situation.
            click.echo(
                f"{ui.BOLD}{ui.YELLOW}🟠 PROXY UP, ANOTHER PROFILE{ui.R} — nothing is intercepting for this profile."
            )
            click.echo(api._profile_mismatch(str(running)))
        elif pac_error and raw is not None:
            where = f" on '{service}'" if service else ""
            click.echo(
                f"{ui.BOLD}{ui.YELLOW}🟠 PROXY UP, PAC UNREADABLE{ui.R} — could not read the PAC{where}: {pac_error}"
            )
        else:
            banner_data = (
                {
                    **mine,
                    "activeScenario": selected_view.get("activeScenario"),
                    "overrideCount": selected_view.get("overrideCount"),
                }
                if raw is not None
                else None
            )
            ui._banner(banner_data, service, intercepting)
            if not foreign and len(device_rows) > 1:
                for row in device_rows:
                    scen = row.get("activeScenario") or "?"
                    click.echo(
                        f"  · {row.get('name', '?')}  {ui.DIM}{row['udid']}{ui.R}  scenario {ui.BOLD}{scen}{ui.R}"
                    )
        # A warning, not a reason, and printed whatever the banner said about the PAC: the proxy's
        # files changed under it either way — see test_status_warns_about_scenario_files_changed_since_load.
        if not foreign and (stale := (raw or {}).get("staleScenarioFiles")):
            click.echo(
                f"  {ui.YELLOW}⚠ changed since the proxy read them: {', '.join(stale)} — "
                f"run `lyrebird scenario reload` to apply them "
                f"(reloading resets run evidence for changed scenarios){ui.R}"
            )
        for reason in reasons:
            click.echo(f"  {ui.RED}✗ {reason}{ui.R}")

    raise SystemExit(1 if reasons else 0)


def _active_service() -> tuple[ServiceRef | None, str | None]:
    try:
        return netproxy.active_service(), None
    except netproxy.NetworkSetupError as error:
        return None, str(error)


def _status_service(
    journal: ownership.Journal, route: ServiceRef | None, route_error: str | None
) -> tuple[str | None, str | None]:
    """Which service `status` reports on: the journal's, resolved by device, or — with no session —
    whichever carries the default route."""
    if isinstance(journal, SessionRecord):
        try:
            return netproxy.resolve(journal.service), None
        except netproxy.NetworkSetupError as error:
            return journal.service.name, str(error)
    if route is not None:
        return route.name, None
    return None, route_error


def _status_reasons(
    journal: ownership.Journal,
    raw: dict | None,
    route: ServiceRef | None,
    route_error: str | None,
    pac: Pac | None,
    ours: bool,
    foreign: bool,
    journal_error: str | None,
    pac_error: str | None,
) -> list[str]:
    """Every reason this `status` is not exit 0, in the order a person would act on them."""
    reasons: list[str] = []
    if foreign:
        reasons.append(f"another profile answers on port {config.CONTROL_PORT}")
    if journal_error:
        reasons.append(f"session journal: {journal_error} — `down` cannot restore from it")
    if not isinstance(journal, SessionRecord):
        reasons.append("no session holds the PAC — `lyrebird up`")
        return reasons
    if journal.owner != _owner():
        reasons.append(
            f"another session owns the PAC: port {journal.owner.control_port}, "
            f"profile {journal.owner.profile_fingerprint}"
        )
        return reasons
    port = journal.owner.control_port
    if raw is None or raw.get("pid") != journal.proxy.pid:
        reasons.append(f"the recorded proxy (pid {journal.proxy.pid}) is not what answers on port {port}")
    if pac_error is not None:
        reasons.append(f"the PAC on '{journal.service.name}' could not be read: {pac_error}")
    elif pac is None or not ours or not pac.enabled:
        reasons.append(f"the PAC on '{journal.service.name}' is not routing to this session")
    if route is None:
        reasons.append(f"the active network service could not be confirmed{f': {route_error}' if route_error else ''}")
    elif route.device != journal.service.device:
        reasons.append(f"route moved to {route.device} — the session's owner: `lyrebird down && lyrebird up`")
    return reasons
