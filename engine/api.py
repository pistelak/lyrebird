"""Calls to the proxy's control API, and the profile scoping every one of them carries."""

from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.request
from typing import Any

import click

import config
import ui

CONTROL = config.CONTROL_ORIGIN
_PROFILE_HEADER = "X-Lyrebird-Profile"  # says which profile this call means; see `_profile_mismatch`
_DEVICE_HEADER = "X-Lyrebird-Device"  # says which attached simulator UDID this call means
_JOURNAL_MANAGED_HEADER = "X-Lyrebird-Journal-Managed"  # set by CLI calls that already hold the session lock
_HEALTH_PATH = "/__mock__/health"

# The one transport. `ProxyHandler({})` because an `http_proxy` in the environment — or a macOS
# proxy setting, ours included — must not route a loopback control request through a proxy whose
# failure would read as "the port is silent": see test_health_ignores_a_configured_http_proxy.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _open(request: urllib.request.Request, timeout: float) -> Any:
    """Every request in this module goes through here — which is also the seam the test suite
    guards, so no test can reach a real control port by accident."""
    return _OPENER.open(request, timeout=timeout)


def _profile_mismatch(running: str) -> str:
    """The one sentence for "the port is held by someone else's proxy", wherever we learn it.

    It names both fingerprints: "a different profile" without them leaves the operator no way to
    tell which one they are looking at.

    It does *not* offer another control port. There is one PAC-owning session per user, so
    `LYREBIRD_CONTROL_PORT=…` only changes the owner this run would request while the journal that
    refused it stays exactly where it is — and the next `up` refuses again, with the operator now
    believing the port was the problem. `lyrebird down` first is the remedy that works.
    """
    return (
        f"{ui.RED}a different profile is already running on port {config.CONTROL_PORT}{ui.R}\n"
        f"  running: {running}   requested: {config.PROFILE_FINGERPRINT}\n"
        f"  stop it first (`lyrebird down`), then start this profile — or point at the profile\n"
        f"  that is running with --profile."
    )


def _error_body(error: urllib.error.HTTPError) -> dict:
    """The API's JSON body, or {} when there is nothing usable to read — never a partial dict."""
    try:
        body = json.loads(error.read().decode())
    except (ValueError, OSError):
        return {}
    return body if isinstance(body, dict) else {}


def _refuse_a_foreign_profile(error: urllib.error.HTTPError, body: dict, unproven_exit: int = 1) -> None:
    """Exits when the API says the request named a profile it is not running.

    The 409 counterpart of `_require_same_profile`, which explains the scoping; shared by both
    callers so a scoped read fails the same way a scoped mutation does. `unproven_exit` is that
    function's, and matters here because this refusal can arrive at any call a command makes,
    including its last.
    """
    if error.code == 409 and body.get("error") == "profile_mismatch":
        click.echo(_profile_mismatch(body.get("running") or "unknown"), err=True)
        raise SystemExit(unproven_exit)


def _request(
    path: str,
    *,
    port: int | None = None,
    method: str = "GET",
    payload: Any = None,
    device: str | None = None,
    profile_fingerprint: str | None = None,
    journal_managed: bool = False,
) -> urllib.request.Request:
    """The one place a control request is built: origin and `Host` from `port` (this profile's
    port when None — the guard answers 421 to any other Host), the profile header on every call,
    the device header when scoped to a simulator, and the JSON content type on one that carries a
    body (415 otherwise).

    The read and the mutation paths used to build these separately and agree by luck; a change to
    one that missed the other failed as a bare 421 on reads, or as a read answered by a proxy
    running somebody else's profile — see test_a_mutation_names_the_profile_it_means and
    test_a_read_names_the_profile_it_means_too, which pin all three on both paths.
    """
    origin = CONTROL if port is None else f"http://{config.CONTROL_HOST}:{port}"
    host = config.CONTROL_HOST_HEADER if port is None else f"{config.CONTROL_HOST}:{port}"
    fingerprint = config.PROFILE_FINGERPRINT if profile_fingerprint is None else profile_fingerprint
    headers = {"Host": host, _PROFILE_HEADER: fingerprint}
    if device is not None:
        headers[_DEVICE_HEADER] = device
    if journal_managed:
        headers[_JOURNAL_MANAGED_HEADER] = "1"
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["content-type"] = "application/json"
    return urllib.request.Request(f"{origin}{path}", data=data, headers=headers, method=method)


def _get_json(
    path: str,
    timeout: float = 1.5,
    *,
    port: int | None = None,
    unproven_exit: int = 1,
    device: str | None = None,
    profile_fingerprint: str | None = None,
) -> Any:
    """The proxy's answer, or None for "nothing usable answered".

    Both the URL and the `Host` header follow `port`: the control guard answers 421 to any other
    Host, so a request to another session's port carrying this process's configured header would
    read as unreachable — see test_health_on_a_port_answers_a_real_control_server.
    """
    try:
        with _open(
            _request(path, port=port, device=device, profile_fingerprint=profile_fingerprint), timeout
        ) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as error:
        # A mismatch is an answer, not an outage: returning None would point at a dead port.
        _refuse_a_foreign_profile(error, _error_body(error), unproven_exit)
        return None
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        # 'not reachable', which is the answer. `HTTPException` covers a response cut short
        # (`IncompleteRead`), which is not an `OSError` and used to escape `up`'s final look with the
        # PAC installed. Named rather than a bare `except Exception`: that also swallowed the test
        # suite's transport guard, so a test that reached the network passed quietly — see
        # test_an_unstubbed_health_reading_fails_before_any_network_access.
        return None


def _require_same_profile(health: dict, *, unproven_exit: int = 1) -> None:
    """Exits when a health reading describes a proxy running some other profile.

    `/health` is deliberately unscoped at the API — that is how `down` recovers across profiles —
    so a command that goes on to *interpret* a health reading has to make the comparison itself,
    or it reports another profile's scenarios, counters and traffic as this profile's. A reading
    with no fingerprint is refused too: a proxy that cannot say whose it is predates the guard, and
    reading it as ours let this CLI and the app act on a stranger's profile — see
    test_a_health_reading_without_a_fingerprint_is_refused. Run that engine's own `down` first.

    A command that polls makes the comparison on every reading, not only the first: the proxy that
    answered the first read can be stopped and another profile's started on the port mid-wait, so
    a baseline taken from one store would end up compared against a stranger's.

    `unproven_exit` exists for a caller whose exit codes already separate "I asked and the answer is
    no" from "I could not ask". The port changing hands says nothing about the question that was
    put, so answering it under the code for a failed check would invent a result — and this is the
    one refusal a command cannot see coming, since the reading it is about looks perfectly healthy.
    """
    running = health.get("profileFingerprint")
    if running != config.PROFILE_FINGERPRINT:
        click.echo(_profile_mismatch(running or "none reported"), err=True)
        raise SystemExit(unproven_exit)


def _health(
    port: int | None = None,
    *,
    unproven_exit: int = 1,
    device: str | None = None,
    profile_fingerprint: str | None = None,
    fresh: bool = False,
) -> dict | None:
    """The health payload of the proxy on `port` (this profile's port when None), or None."""
    path = f"{_HEALTH_PATH}?fresh=1" if fresh else _HEALTH_PATH
    payload = _get_json(
        path,
        port=port,
        unproven_exit=unproven_exit,
        device=device,
        profile_fingerprint=profile_fingerprint,
    )
    return payload if isinstance(payload, dict) else None


def _control(
    path: str,
    method: str = "GET",
    payload: Any = None,
    timeout: float = 3.0,
    *,
    device: str | None = None,
    port: int | None = None,
    unproven_exit: int = 1,
    journal_managed: bool = False,
) -> Any:
    """Call the control API, or exit with its error message.

    Exists so nothing outside this function has to remember the loopback Host header, the profile
    this call means, the simulator device header, or the JSON content-type the API requires — the
    first and last of which otherwise fail as a bare 421 or 415, and the middle of which would act
    on a stranger's running state.
    """
    try:
        with _open(
            _request(
                path,
                port=port,
                method=method,
                payload=payload,
                device=device,
                journal_managed=journal_managed,
            ),
            timeout,
        ) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as error:
        body = _error_body(error)
        # Before the generic path: a mismatch carries no `detail`, so it would print a bare slug.
        _refuse_a_foreign_profile(error, body, unproven_exit)
        # `detail` first: the API sends the sentence that names the problem ("match: unknown
        # field 'kind' — a matcher may only carry method, path, query, bodyContains") and
        # `error` only a slug for it. Printing the slug throws away the half that tells you
        # what to do, which is how a supported matcher field ends up looking unsupported.
        detail = body.get("detail") or body.get("error") or error.reason
        click.echo(f"{ui.RED}✗ {detail}{ui.R}")
        raise SystemExit(unproven_exit) from None
    except (OSError, http.client.HTTPException):
        click.echo(f"{ui.RED}✗ proxy not reachable — is it running? (`lyrebird up`){ui.R}")
        raise SystemExit(unproven_exit) from None
    except ValueError:
        click.echo(f"{ui.RED}✗ control API returned a malformed response{ui.R}")
        raise SystemExit(unproven_exit) from None


def effective_simulator(selector: str | None) -> str | None:
    """The simulator selector for a command: explicit subcommand option, else top-level/env config.

    An explicit empty or whitespace-only `--simulator` option is refused as a usage error rather
    than silently falling back to an unscoped command.
    """
    if selector is not None:
        stripped = selector.strip()
        if not stripped:
            raise click.UsageError("--simulator needs a device UDID or name.")
        return stripped
    return config.SIMULATOR


def match_device_udid(selector: str, devices: dict[str, dict]) -> tuple[str | None, str | None]:
    """Resolve `selector` (exact UDID or unique exact device name) against a proxy `devices` map.

    Returns `(udid, None)` on a unique match, or `(None, reason)` on a miss or ambiguity.
    """
    wanted = selector.strip()
    if not wanted:
        return None, "--simulator needs a device UDID or name"
    if wanted in devices:
        return wanted, None
    named = [udid for udid, info in devices.items() if isinstance(info, dict) and info.get("name") == wanted]
    if len(named) == 1:
        return named[0], None
    if len(named) > 1:
        listing = ", ".join(named)
        return None, f"'{wanted}' names {len(named)} attached simulators ({listing}) — pass the UDID instead"
    attached = ", ".join(f"{info.get('name', '?')} ({u})" for u, info in devices.items()) or "none"
    return None, f"simulator '{wanted}' is not attached to this proxy (attached: {attached})"


def resolve_device_in_health(health: dict, selector: str | None, *, unproven_exit: int = 1) -> tuple[str | None, dict]:
    """Return `(udid, view)` where `view` carries `activeScenario`, `sequences` and `answers`.

    Handles both multi-device engines (which report `devices: {udid: {...}}`) and older engines
    (which omit `devices` and put fields at the top level): when `devices` is present, a named
    selector must match an attached device and an omitted selector requires a single attached one.
    """
    devices = health.get("devices")
    if not isinstance(devices, dict):
        if selector is not None:
            click.echo(
                f"{ui.RED}✗ this proxy does not support per-simulator state — restart it "
                f"(`lyrebird down && lyrebird up`) to pick up the current engine.{ui.R}"
            )
            raise SystemExit(unproven_exit)
        return None, health

    if selector is not None:
        udid, problem = match_device_udid(selector, devices)
        if problem is not None or udid is None:
            click.echo(f"{ui.RED}✗ {problem}{ui.R}")
            raise SystemExit(unproven_exit)
        return udid, devices[udid]

    if len(devices) == 1:
        udid = next(iter(devices))
        return udid, devices[udid]
    if not devices:
        click.echo(f"{ui.RED}✗ no simulator is attached to this proxy — run `lyrebird up`{ui.R}")
        raise SystemExit(unproven_exit)
    attached = ", ".join(f"{info.get('name', '?')} ({u})" for u, info in devices.items())
    click.echo(f"{ui.RED}✗ {len(devices)} simulators are attached ({attached}); pass --simulator <udid>{ui.R}")
    raise SystemExit(unproven_exit)
