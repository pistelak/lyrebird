"""Which simulator to act on, and the two things Lyrebird does to one: trust the CA, relaunch."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import click

import api
import config
import ownership
import session
import ui
from ownership import Simulator

# MARK: - Small helpers


# Bound boot-state queries made under the session lock so a hung CoreSimulator daemon cannot hold
# recovery (`lyrebird down`) indefinitely.
_BOOT_QUERY_TIMEOUT = 5.0


def _run(args: list[str], *, timeout: float | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, check=False, capture_output=True, text=True, timeout=timeout)


def _ca_cert() -> Path:
    return config.mitmproxy_confdir() / "mitmproxy-ca-cert.pem"


class SimulatorError(Exception):
    """No simulator to act on, and why. The message is the sentence the operator reads."""


# One type for a device, defined in the pure core: `resolve_simulator` returns exactly what
# `SessionRecord.simulator` stores, so nothing converts at the journal boundary.
__all__ = ["Simulator"]


def _first_line(result: subprocess.CompletedProcess, fallback: str) -> str:
    """simctl reports failures as several lines of nested domain/code detail; only the first
    carries something a person can act on."""
    text = (result.stderr or result.stdout or "").strip()
    return text.splitlines()[0] if text else fallback


def _simctl_devices(*, timeout: float | None = None) -> list[dict]:
    """Every device `simctl list devices` reports, flattened across runtimes.

    Raises rather than returning `[]` when simctl could not be asked. "There are no simulators"
    and "I could not find out" are different claims, and printing the second as the first sends
    an operator off to boot a device that is already running.

    All of them, in one reading: what is booted is decided from `state` below, so a device cannot
    be called absent by one listing and shut down by another taken a moment later.
    """
    args = ["xcrun", "simctl", "list", "devices", "--json"]
    printable = " ".join(args)
    try:
        result = _run(args) if timeout is None else _run(args, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise SimulatorError(f"`{printable}` did not finish within {timeout:g}s") from None
    except OSError as error:
        raise SimulatorError(f"could not run `{printable}`: {error} — is Xcode installed?") from None
    # One refusal for everything short of a readable listing, carrying what the command said on
    # stderr: a listing that exits 0 with nothing usable on stdout usually said why there.
    stderr = (result.stderr or "").strip()
    if result.returncode != 0:
        raise SimulatorError(f"`{printable}` failed: {stderr or result.stdout.strip() or f'exit {result.returncode}'}")
    try:
        listing = json.loads(result.stdout)["devices"]
        return [device for devices in listing.values() for device in devices]
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        raise SimulatorError(f"could not read `{printable}`: {error}{f' — {stderr}' if stderr else ''}") from None


def _is_named(device: dict, wanted: str) -> bool:
    """The exact UDID or full device name. Never a substring: `--simulator 'iPhone 17'` picking
    an 'iPhone 17 Pro' is the same wrong-device bug this option exists to end."""
    return wanted in (str(device.get("udid", "")), str(device.get("name", "")))


def _listing(devices: list[dict]) -> str:
    return "".join(
        f"\n     · {device.get('name', '?')}  {device.get('udid', '?')}  [{device.get('state', 'unknown')}]"
        for device in devices
    )


def resolve_simulator(selector: str | None) -> Simulator:
    """The booted simulator to trust the CA in and relaunch on, or raise saying why there is none.

    Nothing here is addressed to simctl's `booted` keyword, because that keyword answers a
    question it was never asked: `simctl help` says that "if multiple devices are booted … simctl
    will choose one of them", and it does not report which. A CA trusted on a device nobody chose
    looks exactly like a CA trusted on the right one, right up to the point where the app under
    test rejects the certificate. So: exactly one booted device is unambiguous and stays the
    default, more than one is a question only the caller can answer, and `--simulator` is the
    answer. Selection is by UDID from here on, whichever way the device was picked.

    A device that cannot serve — a watch, or one whose runtime is missing — fails at CA trust or at
    the launch, and either unwinds `up`. It is not sorted out here.

    Device selection binds the CA, the relaunch, and the proxy's per-simulator scenario and run
    evidence to that device's UDID. Traffic from unattached simulators and the Mac itself passes
    through to upstream unmodified.
    """
    devices = _simctl_devices()
    booted = [device for device in devices if device.get("state") == "Booted"]

    if selector is None:
        if not booted:
            raise SimulatorError(
                "no booted simulator — boot one (Simulator.app, or `xcrun simctl boot <udid>`), then run this again"
            )
        if len(booted) > 1:
            raise SimulatorError(
                f"{len(booted)} simulators are booted, and which one you meant is not "
                f"simctl's guess to make:{_listing(booted)}\n"
                f"   name one with `--simulator <udid-or-name>`"
            )
        return _as_simulator(booted[0])

    wanted = selector.strip()
    if not wanted:
        raise SimulatorError("--simulator needs a device UDID or name")
    matches = [device for device in booted if _is_named(device, wanted)]
    if len(matches) > 1:
        raise SimulatorError(
            f"'{wanted}' names {len(matches)} booted simulators:{_listing(matches)}\n"
            f"   name one by UDID with `--simulator <udid>`"
        )
    if matches:
        return _as_simulator(matches[0])

    # Not booted, or not there at all — two different problems with two different answers, so the
    # rest of the same listing is consulted rather than reporting whichever is shorter to say.
    known = [device for device in devices if _is_named(device, wanted)]
    if not known:
        raise SimulatorError(f"no simulator '{wanted}' on this Mac — `xcrun simctl list devices` shows what there is")
    # One name can belong to several devices — the same model on two runtimes — so the UDID to
    # boot is only named when there is one of them to name.
    which = known[0].get("udid", wanted) if len(known) == 1 else "<udid above>"
    raise SimulatorError(f"'{wanted}' is not booted:{_listing(known)}\n   boot it with `xcrun simctl boot {which}`")


def _as_simulator(device: dict) -> Simulator:
    udid = str(device.get("udid") or "")
    if not udid:
        raise SimulatorError("simctl reported a device with no UDID")
    return Simulator(udid, str(device.get("name") or "unnamed simulator"))


def trust_ca_in_sim(simulator: Simulator) -> tuple[bool, str]:
    if not _ca_cert().is_file():
        return False, "CA cert not generated yet (start the proxy first)"
    result = _run(["xcrun", "simctl", "keychain", simulator.udid, "add-root-cert", str(_ca_cert())])
    if result.returncode == 0:
        return True, f"trusted in {simulator}"
    return False, (
        f"could not trust the CA in {simulator}: {_first_line(result, f'simctl exited {result.returncode}')}"
    )


def _relaunch(bundle_id: str, simulator: Simulator) -> tuple[bool, str]:
    """Terminate is allowed to fail — the app may not be running. Launch is not.

    simctl reports failures as several lines of nested domain/code detail. Only the first line
    carries information a person can act on, and the common failure has a much better answer
    than the text simctl produces.
    """
    _run(["xcrun", "simctl", "terminate", simulator.udid, bundle_id])
    result = _run(["xcrun", "simctl", "launch", simulator.udid, bundle_id])
    if result.returncode == 0:
        return True, str(simulator)
    raw = (result.stderr or result.stdout or "launch failed").strip()
    if "failed to launch" in raw or "not find" in raw.lower():
        return False, f"{bundle_id} is not installed in {simulator}"
    return False, raw.splitlines()[0]


def booted_udids(*, timeout: float | None = None) -> set[str] | None:
    """The set of currently booted simulator UDIDs, or None when `simctl` could not be read or
    timed out.

    Returns None rather than `set()` on error or timeout: an unread listing must never look like
    every simulator was shut down (which would make `down` reap live attachments).
    """
    limit = _BOOT_QUERY_TIMEOUT if timeout is None else timeout
    try:
        devices = _simctl_devices(timeout=limit)
    except SimulatorError:
        return None
    return {str(d["udid"]) for d in devices if d.get("state") == "Booted" and d.get("udid")}


def match_recorded_device(selector: str, devices: tuple[Simulator, ...]) -> Simulator:
    """Resolve `selector` (exact UDID or unique exact name) against recorded attached devices."""
    wanted = selector.strip()
    if not wanted:
        raise SimulatorError("--simulator needs a device UDID or name")
    exact_udid = [d for d in devices if d.udid == wanted]
    if exact_udid:
        return exact_udid[0]
    exact_name = [d for d in devices if d.name == wanted]
    if len(exact_name) == 1:
        return exact_name[0]
    if len(exact_name) > 1:
        listing = "".join(f"\n     · {d.name}  {d.udid}" for d in exact_name)
        raise SimulatorError(
            f"'{wanted}' names {len(exact_name)} attached simulators:{listing}\n"
            f"   name one by UDID with `--simulator <udid>`"
        )
    attached = ", ".join(str(d) for d in devices) or "none"
    raise SimulatorError(f"simulator '{wanted}' is not attached to this session (attached: {attached})")


def _bound_simulator(selector: str | None) -> Simulator:
    """The device this session is bound to, or raise saying why there is none.

    `--simulator` (or `LYREBIRD_SIMULATOR`) wins; otherwise it is the sole device `up` recorded,
    because that is the one holding the CA — relaunching the app anywhere else would put it in
    front of a proxy whose certificate it does not trust. With several devices attached, an
    unscoped relaunch refuses rather than guessing. The recorded UDID goes back through
    `resolve_simulator`, so a device that has been shut down since is reported rather than assumed;
    with nothing recorded, the same rule as `up`'s applies (the single booted candidate, or a
    refusal naming them).
    """
    selector = api.effective_simulator(selector)
    journal = session.Session().read()
    if selector is None:
        if isinstance(journal, ownership.Unreadable):
            # Not "nothing recorded": that would resolve to whatever is booted, which may not be
            # the device holding the CA. See test_relaunch_refuses_over_a_journal_it_cannot_read.
            raise SimulatorError(
                f"the device this run trusted is recorded in session.json, which cannot be read "
                f"({journal.reason}) — pass --simulator, or run `lyrebird down`"
            )
        if isinstance(journal, ownership.SessionRecord):
            if len(journal.devices) == 1:
                selector = journal.devices[0].udid
            elif len(journal.devices) > 1:
                listing = "".join(f"\n     · {d.name}  {d.udid}" for d in journal.devices)
                raise SimulatorError(
                    f"{len(journal.devices)} simulators are attached to this session:{listing}\n"
                    f"   name one with `--simulator <udid-or-name>`"
                )
    elif isinstance(journal, ownership.SessionRecord) and journal.devices:
        # While a session is running, relaunching an unattached simulator would launch an app
        # whose traffic passes through unattributed rather than meeting any scenario.
        matched = match_recorded_device(selector, journal.devices)
        selector = matched.udid
    return resolve_simulator(selector)


@click.command(name="relaunch")
@click.argument("bundle_id", metavar="[BUNDLEID]", required=False)
@click.option(
    "--simulator",
    "simulator_selector",
    default=None,
    metavar="UDID-OR-NAME",
    help="Relaunch on this simulator instead of the one `up` recorded.",
)
def relaunch_cmd(bundle_id: str | None, simulator_selector: str | None) -> None:
    """Terminate and relaunch the app on the simulator this run is bound to.

    The device is the one `up` used — the one carrying the CA — not whatever happens to be booted
    when you run this. That is what makes it safe to call from a button: with two simulators
    booted, `xcrun simctl launch booted` would let simctl choose, and half the time it would
    choose the device that never trusted the CA.

    BUNDLEID defaults to `simBundleId` from the profile.
    """
    selector = api.effective_simulator(simulator_selector)
    if not bundle_id:
        config.reload_profile()
    target = bundle_id or config.PROFILE.sim_bundle_id
    if not target:
        click.echo(
            f"{ui.RED}✗ nothing to relaunch: pass a bundle id, or set simBundleId in {config.PROFILE_FILE}{ui.R}"
        )
        raise SystemExit(1)
    try:
        simulator = _bound_simulator(selector)
    except SimulatorError as error:
        click.echo(f"{ui.RED}✗ {error}{ui.R}")
        raise SystemExit(1) from None
    launched, detail = _relaunch(target, simulator)
    click.echo(f"{'✓' if launched else '✗'} relaunch {target}: {detail}")
    if not launched:
        raise SystemExit(1)
