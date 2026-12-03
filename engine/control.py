"""Embedded control server: admin API + PAC file.

Runs on the mitmproxy asyncio loop (started from addon.running), so it shares the Store instance
with the interception hooks without any cross-process contract.

The API is unauthenticated but loopback-only, which alone is not enough: a web page you visit can
send cross-origin requests to 127.0.0.1, and a DNS-rebinding attack can make a hostile origin
*look* same-origin. Three cheap checks close that (see `_guard`): the Host header must be one of
ours, a cross-origin Origin is refused, and any mutating request with a body must declare JSON —
aiohttp's `request.json()` ignores Content-Type, so without that last check a `text/plain` form
post would reach the API with no CORS preflight.

`_guard` also refuses a request that names a profile other than the running one (409). That is not
a security check — it is scoping, and it stops a CLI pointed at profile B from quietly changing the
running state of profile A, which holds the control port.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from aiohttp import web
from aiohttp.typedefs import Handler

import config
import ownership
import rules
import session
from store import (
    DeviceAlreadyAttached,
    DeviceRequired,
    ReloadRefused,
    Store,
    UnknownDevice,
    UnknownScenario,
    UnsafeName,
    scenario_parts,
    validate_inline_scenario,
)

_BODY_METHODS = ("POST", "PUT", "PATCH", "DELETE")

# The header a caller uses to say which profile it means, and the two routes that must answer
# whoever asks. `/__mock__/health` is the discovery endpoint — it is how `down` finds out that some
# *other* profile's proxy holds the port, and that cross-profile recovery is the whole reason `down`
# works after a crash. `/proxy.pac` is fetched by macOS, which knows nothing about profiles.
_PROFILE_HEADER = "X-Lyrebird-Profile"
_DEVICE_HEADER = "X-Lyrebird-Device"
_JOURNAL_MANAGED_HEADER = "X-Lyrebird-Journal-Managed"
_UNSCOPED_PATHS = frozenset({"/__mock__/health", "/proxy.pac"})
_JOURNAL_SYNC_TIMEOUT = 2.0


def _sync_journal_device(action: Literal["attach", "detach"], udid: str, name: str = "") -> str | None:
    """Mirror a direct API device attach/detach into `session.json` when this proxy owns it.

    Skipped when the CLI sets `X-Lyrebird-Journal-Managed: 1` (the CLI already holds the session
    lock and updates `session.json` itself). Returns None on success or when no matching session
    journal exists; returns an error string if our journal could not be locked or written.
    """
    sess = session.Session()
    if not sess.journal_path.exists():
        return None
    try:
        with sess.locked(timeout=_JOURNAL_SYNC_TIMEOUT):
            journal = sess.read()
            if not isinstance(journal, ownership.SessionRecord):
                return None
            if (
                journal.proxy.pid != os.getpid()
                or journal.owner.control_port != config.CONTROL_PORT
                or journal.owner.profile_fingerprint != config.PROFILE_FINGERPRINT
            ):
                return None
            if action == "attach":
                updated = journal.with_device(ownership.Simulator(udid, name))
            else:
                updated = journal.without_devices([udid])
            if updated != journal:
                sess.write(updated)
            return None
    except (session.LockBusy, OSError) as error:
        return str(error)


def _allowed_hosts() -> set[str]:
    return {
        config.CONTROL_HOST_HEADER,
        f"localhost:{config.CONTROL_PORT}",
        f"[::1]:{config.CONTROL_PORT}",
    }


def _allowed_origins() -> set[str]:
    return {f"http://{host}" for host in _allowed_hosts()}


@web.middleware
async def _guard(request: web.Request, handler: Handler) -> web.StreamResponse:
    if (request.headers.get("Host") or "").lower() not in _allowed_hosts():
        return web.json_response({"error": "bad_host"}, status=421)

    origin = request.headers.get("Origin")
    if origin and origin.lower() not in _allowed_origins():
        return web.json_response({"error": "cross_origin_denied"}, status=403)

    # One proxy holds the control port, so a CLI invoked with `--profile B` while profile A is
    # running would otherwise switch A's scenario, reload A's files and reset A's counters — every
    # call reporting success for work done somewhere the operator was not looking. The header is a
    # scoping declaration, not a credential: it is absent from older CLIs and from curl, and those
    # stay unchecked. Fingerprints only — the profile path belongs to whoever wrote it.
    # `is not None`, not truthiness: an empty header is a caller that said *something* and named
    # nobody, and reading it as absent let `X-Lyrebird-Profile:` sail past the check.
    requested = request.headers.get(_PROFILE_HEADER)
    if requested is not None and request.path not in _UNSCOPED_PATHS and requested != config.PROFILE_FINGERPRINT:
        return web.json_response(
            {"error": "profile_mismatch", "running": config.PROFILE_FINGERPRINT, "requested": requested}, status=409
        )

    if request.method in _BODY_METHODS and request.can_read_body:
        content_type = (request.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if content_type != "application/json":
            return web.json_response({"error": "json_content_type_required"}, status=415)

    try:
        response = await handler(request)
    except UnsafeName as error:
        return web.json_response({"error": "invalid_name", "detail": str(error)}, status=400)
    except UnknownDevice as error:
        return web.json_response({"error": "unknown_device", "detail": str(error)}, status=404)
    except DeviceRequired as error:
        return web.json_response({"error": "device_required", "detail": str(error)}, status=409)
    except DeviceAlreadyAttached as error:
        return web.json_response({"error": "device_already_attached", "detail": str(error)}, status=409)
    except UnknownScenario as error:
        return web.json_response({"error": "unknown_scenario", "detail": str(error)}, status=404)
    except ValueError as error:  # rules.ValidationError and friends
        return web.json_response({"error": "invalid_payload", "detail": str(error)}, status=400)

    return response


def _requested_device(request: web.Request) -> str | None:
    """The simulator UDID named by `X-Lyrebird-Device`, or None when omitted.

    An empty header is refused (400) rather than treated as omitted, mirroring `X-Lyrebird-Profile`.
    """
    raw = request.headers.get(_DEVICE_HEADER)
    if raw is None:
        return None
    clean = raw.strip()
    if not clean:
        raise ValueError(f"{_DEVICE_HEADER} header must not be empty")
    return clean


async def _safe_json(request: web.Request) -> dict:
    """Raises on a body that is present but unusable — `_guard` turns that into a 400.

    Returning {} instead would report the *next* problem it causes ("name_required") rather than
    the real one, sending the caller to look in the wrong place.
    """
    if not request.can_read_body:
        return {}
    try:
        payload = await request.json()
    except (json.JSONDecodeError, ValueError):
        raise ValueError("malformed JSON body") from None
    if not isinstance(payload, dict):
        raise ValueError("body must be a JSON object")
    return payload


MetaProvider = Callable[..., Awaitable[dict[str, Any]]]


def _accepts_fresh(provider: MetaProvider) -> bool:
    try:
        return "fresh" in inspect.signature(provider).parameters
    except (TypeError, ValueError):
        return False


def make_app(
    store: Store,
    meta_provider: MetaProvider,
    *,
    on_detach: Callable[[str], None] | None = None,
) -> web.Application:
    app = web.Application(middlewares=[_guard])
    routes = web.RouteTableDef()
    supports_fresh = _accepts_fresh(meta_provider)
    # Serialise device attach/detach across `await asyncio.to_thread(_sync_journal_device, ...)` so
    # concurrent POST/DELETE /__mock__/devices calls cannot interleave journal writes with store edits.
    device_lock = asyncio.Lock()

    # MARK: - PAC

    @routes.get("/proxy.pac")
    async def pac(_request: web.Request) -> web.StreamResponse:
        return web.Response(text=config.pac_contents(), content_type="application/x-ns-proxy-autoconfig")

    # MARK: - Attached devices

    @routes.get("/__mock__/devices")
    async def devices_list(_request: web.Request) -> web.StreamResponse:
        return web.json_response({"devices": list(store.device_summaries().values())})

    @routes.post("/__mock__/devices")
    async def devices_attach(request: web.Request) -> web.StreamResponse:
        body = await _safe_json(request)
        udid = body.get("udid")
        name = body.get("name")
        scenario = body.get("scenario")
        inline_scenario = body.get("inlineScenario")
        if not isinstance(udid, str) or not udid.strip():
            return web.json_response({"error": "udid_required", "detail": "simulator udid is required"}, status=400)
        if not isinstance(name, str) or not name.strip():
            return web.json_response({"error": "name_required", "detail": "simulator name is required"}, status=400)
        if scenario is not None and inline_scenario is not None:
            return web.json_response(
                {"error": "invalid_payload", "detail": "pass either 'scenario' or 'inlineScenario', not both"},
                status=400,
            )
        if scenario is not None and (not isinstance(scenario, str) or not scenario):
            return web.json_response({"error": "name_required", "detail": "scenario name must be a string"}, status=400)
        clean_udid = Store._validate_udid(udid.strip())
        clean_name = name.strip()
        target_scenario = scenario or "default"
        if inline_scenario is not None:
            # Validate before touching the session journal so an invalid inline payload never
            # writes a phantom device record into `session.json`.
            validate_inline_scenario(inline_scenario)
        else:
            scenario_parts(target_scenario)
        journal_managed = request.headers.get(_JOURNAL_MANAGED_HEADER) == "1"
        async with device_lock:
            if clean_udid in store.devices:
                raise DeviceAlreadyAttached(f"simulator '{clean_udid}' is already attached")
            if inline_scenario is None and target_scenario not in store.scenarios:
                raise UnknownScenario(f"no scenario named '{target_scenario}' in this profile")
            if not journal_managed:
                sync_error = await asyncio.to_thread(_sync_journal_device, "attach", clean_udid, clean_name)
                if sync_error is not None:
                    return web.json_response(
                        {"error": "session_busy", "detail": f"could not update session journal: {sync_error}"},
                        status=503,
                    )
            try:
                state = store.attach_device(
                    clean_udid,
                    clean_name,
                    target_scenario,
                    inline_scenario=inline_scenario,
                )
            except UnknownScenario:
                if not journal_managed:
                    await asyncio.to_thread(_sync_journal_device, "detach", clean_udid)
                raise
            response_body: dict[str, Any] = {
                "udid": state.udid,
                "name": state.name,
                "activeScenario": state.active_name,
            }
            if state.inline_scenario is not None:
                response_body["inline"] = True
            return web.json_response(response_body)

    @routes.delete("/__mock__/devices/{udid}")
    async def devices_detach(request: web.Request) -> web.StreamResponse:
        udid = request.match_info["udid"]
        journal_managed = request.headers.get(_JOURNAL_MANAGED_HEADER) == "1"
        async with device_lock:
            if udid not in store.devices:
                raise UnknownDevice(f"simulator '{udid}' is not attached to this proxy")
            if not journal_managed:
                sync_error = await asyncio.to_thread(_sync_journal_device, "detach", udid)
                if sync_error is not None:
                    return web.json_response(
                        {"error": "session_busy", "detail": f"could not update session journal: {sync_error}"},
                        status=503,
                    )
            state = store.detach_device(udid)
            if on_detach is not None:
                on_detach(state.udid)
            return web.json_response({"detached": state.udid, "remaining": list(store.devices.keys())})

    # MARK: - Health / status

    @routes.get("/__mock__/health")
    async def health(request: web.Request) -> web.StreamResponse:
        # Awaited *before* the store is read, not inline below. The provider observes the network
        # off this loop, so it suspends — and a scenario switch landing in that gap would pair
        # counters from the scenario before it with meta from after, a snapshot describing no
        # moment that ever existed. Everything after this line is synchronous.
        fresh = request.query.get("fresh") == "1"
        meta = await (meta_provider(fresh=True) if fresh and supports_fresh else meta_provider())
        requested = _requested_device(request)
        devices = store.device_summaries()
        if requested is not None:
            selected = devices.get(requested)
        elif len(devices) == 1:
            selected = next(iter(devices.values()))
        else:
            selected = None
        return web.json_response(
            {
                "ok": True,
                "activeScenario": None if selected is None else selected["activeScenario"],
                "overrideCount": None if selected is None else selected["overrideCount"],
                "scenarios": list(store.scenarios.keys()),
                # What did *not* load, so a caller can tell "this scenario is here" from "this scenario
                # is here whole". A scenario whose invalid overrides were dropped, and a malformed
                # default.json replaced by an empty in-memory default, both appear in `scenarios`
                # looking exactly like a scenario that loaded — which is how `up --use NAME` would
                # relaunch the app against a scenario that had quietly lost half its rules.
                #
                # Two fields for one set of facts, because they answer different questions.
                # `loadProblems` is the flat list a person reads, one entry per problem. `up --use`
                # asks a narrower one — did *this* scenario load whole — and cannot answer it from
                # those strings: a file named `orders-outage.json: backup.json` produces a line that
                # reads exactly like a problem with `orders-outage`. So the same problems are also
                # sent keyed by the scenario they belong to.
                "loadProblems": store.load_problems,
                "scenariosNotWhole": store.scenarios_not_whole,
                # Files whose metadata changed, or that appeared or vanished, since the proxy read them.
                "staleScenarioFiles": store.stale_files(),
                "sequences": None if selected is None else selected["sequences"],
                # Named for what it holds, not for the objects it describes: `overrides` would read as
                # the rules themselves, which is what GET /overrides returns.
                "answers": None if selected is None else selected["answers"],
                "devices": devices,
                **meta,
            }
        )

    @routes.get("/__mock__/rules")
    async def rules_snapshot(request: web.Request) -> web.StreamResponse:
        """The rules of one scenario, each with the engine's own description of what it answers with
        and the runtime state it has. It exists so a client can show rules without reimplementing
        which rule wins, which step is next or what a patch does.

        `?scenario=NAME` *browses* that scenario instead of the active one, which is what a sidebar
        does when the pointer moves down a list: looking is not switching, and a read that activated
        what it was asked about would repoint the running proxy at every scenario a user glanced at.
        `active` says which of the two a snapshot is, so a window can never present a scenario it is
        merely reading as the one answering requests.

        Nothing is awaited: unlike `health` this needs no meta, and the reads below — the rules,
        their answer counts, their cursors and the problems recorded against the scenario — would
        otherwise be split by a suspension, pairing one scenario's rules with another's counters. The
        handler stays synchronous and every row describes the same moment.
        """
        device = _requested_device(request)
        requested = request.query.get("scenario")
        if requested is not None and not requested:
            # Checked before any lookup: `?scenario=` is a client that meant to name one and
            # sent nothing, not a client asking after a scenario called "".
            return web.json_response({"error": "name_required"}, status=400)

        # Resolve which device's runtime applies: parameterless always needs one (single-device
        # default or explicit `X-Lyrebird-Device`); browsing a named scenario only binds to a
        # device when one was named or when exactly one is attached.
        target_dev = (
            store.resolve_device(device)
            if (requested is None or device is not None or len(store.devices) == 1)
            else None
        )
        matching_inline = (
            requested is not None
            and target_dev is not None
            and target_dev.inline_scenario is not None
            and requested == target_dev.active_name
        )
        if requested is not None and not matching_inline:
            # Validated here rather than left to the membership test: this handler looks the
            # scenario up itself, so without it a name that could never be one — `../x`, three
            # levels deep — reads as a scenario somebody deleted. Every other route validates
            # inside the store method it calls.
            scenario_parts(requested)
            if requested not in store.scenarios:
                # `detail` as well as the slug, the same shape activating an unknown scenario uses.
                return web.json_response(
                    {
                        "error": "unknown_scenario",
                        "name": requested,
                        "detail": f"no scenario named '{requested}' in this profile",
                    },
                    status=404,
                )

        # The active read is also the parameterless one, and it is not routed through a membership
        # test: a store whose active scenario has gone heals itself inside `active_overrides`, and a
        # lookup here would 404 that recovery instead of performing it.
        if target_dev is not None and (requested is None or requested == target_dev.active_name):
            active = True
            sequence_states, answer_states = store.runtime_states(target_dev.udid)
            sequences: dict[str, dict] = {state["id"]: state for state in sequence_states}
            answers: dict[str, dict] = {state["id"]: state for state in answer_states}
            # Read after the healing `active_overrides` may have done, so the name reported is the
            # scenario these rules actually came from.
            overrides = store.active_overrides(target_dev.udid)
            name = target_dev.active_name
        else:
            # Null runtime, not zeroed. Cursors and answer counts belong to the scenario the proxy
            # is serving; a browsed one has no run, and reporting `count: 0` would say it answered
            # nothing when the truth is that nothing has asked it to.
            assert requested is not None
            active = False
            name, overrides = requested, list(store.scenarios[requested].get("overrides") or [])
            sequences, answers = {}, {}

        def advance_on_rule(matcher: dict | None) -> str | None:
            """The id of the rule whose `match` is this trigger, or None when no rule's is.

            Here because it needs the whole scenario, which `describe_rewrite` does not receive.
            Inactive rules count and the first in scenario order wins: this is trigger identity,
            not which rule would answer.
            """
            if matcher is None:
                return None  # `self`: no request advances it, so there is no rule to name
            return next((o["id"] for o in overrides if rules.same_matcher(o.get("match"), matcher)), None)

        def described(override: dict) -> dict:
            rewrite = rules.describe_rewrite(override)
            if rewrite["sequence"] is not None:
                rewrite["sequence"]["advanceOnRule"] = advance_on_rule(rewrite["sequence"]["advanceOn"])
            return rewrite

        return web.json_response(
            {
                "scenario": name,
                "active": active,
                # From the keyed map, never by filtering `load_problems`: a file named
                # `orders-outage.json: backup.json` leaves a line that begins exactly like a problem
                # with `orders-outage`, and a client would blame a scenario that loaded whole.
                "notWhole": list(store.scenarios_not_whole.get(name, [])),
                "rules": [
                    {
                        **override,
                        "rewrite": described(override),
                        "answer": answers.get(override["id"]),
                        # Not "sequence": that key already holds the rule's steps as written, and
                        # overwriting it with the cursor would hand back a payload that claims to
                        # carry the rule as stored while having dropped half of it.
                        "sequenceState": sequences.get(override["id"]),
                    }
                    for override in overrides
                ],
            }
        )

    @routes.get("/__mock__/recent")
    async def recent(request: web.Request) -> web.StreamResponse:
        return web.json_response(store.recent_list(_requested_device(request)))

    @routes.delete("/__mock__/recent")
    async def clear_recent(request: web.Request) -> web.StreamResponse:
        store.clear_recent(_requested_device(request))
        return web.json_response({"ok": True})

    # MARK: - Overrides (read the active scenario)

    @routes.get("/__mock__/overrides")
    async def overrides_list(request: web.Request) -> web.StreamResponse:
        return web.json_response(store.active_overrides(_requested_device(request)))

    # MARK: - Run state

    @routes.post("/__mock__/reset")
    async def runtime_reset(request: web.Request) -> web.StreamResponse:
        """Start a fresh run in the active scenario: rewind sequence cursors and clear answer counts.

        No body resets every rule; {"id": ...} resets one.
        """
        device = _requested_device(request)
        body = await _safe_json(request)
        override_id = body.get("id")
        if override_id is not None and (not isinstance(override_id, str) or not override_id):
            # Checked here rather than left to the store: a non-string would reach a dict lookup and
            # raise TypeError, which `_guard` does not translate — it catches ValueError — so a
            # caller sending {"id": []} would get a 500 describing nothing.
            return web.json_response({"error": "id_must_be_a_non_empty_string"}, status=400)
        result = store.reset_runtime(override_id, device=device)
        if result is None:
            return web.json_response({"error": "unknown_override", "id": override_id}, status=404)
        return web.json_response(result)

    # MARK: - Scenarios

    @routes.get("/__mock__/scenarios")
    async def scenarios_list(request: web.Request) -> web.StreamResponse:
        return web.json_response(store.list_scenarios(_requested_device(request)))

    @routes.put("/__mock__/scenarios/active")
    async def scenarios_activate(request: web.Request) -> web.StreamResponse:
        device = _requested_device(request)
        body = await _safe_json(request)
        name = body.get("name")
        if not isinstance(name, str) or not name:
            return web.json_response({"error": "name_required"}, status=400)
        if not store.set_active(name, device=device):
            # `detail` as well as the slug: the CLI prints `detail` when there is one, and
            # "unknown_scenario" on its own names the category without naming the mistake.
            return web.json_response(
                {"error": "unknown_scenario", "name": name, "detail": f"no scenario named '{name}' in this profile"},
                status=404,
            )
        state = store.resolve_device(device)
        return web.json_response({"active": state.active_name, "simulator": state.udid})

    @routes.put("/__mock__/scenarios/inline")
    async def scenarios_inline(request: web.Request) -> web.StreamResponse:
        """Mount an ephemeral inline scenario on one attached simulator without writing to disk or
        affecting sibling simulators."""
        device = _requested_device(request)
        body = await _safe_json(request)
        return web.json_response(store.set_inline_scenario(body, device=device))

    @routes.post("/__mock__/scenarios/reload")
    async def scenarios_reload(request: web.Request) -> web.StreamResponse:
        device = _requested_device(request)
        body = await _safe_json(request)
        use = body.get("use")
        if use is not None and (not isinstance(use, str) or not use):
            return web.json_response({"error": "name_required"}, status=400)
        try:
            return web.json_response(store.reload_scenarios(use, device=device))
        except ReloadRefused as error:
            # 409 with the problems listed: the profile on disk is not one this engine will serve,
            # and the caller has to fix a file. `detail` is what the CLI prints.
            return web.json_response(
                {"error": "reload_refused", "detail": "; ".join(error.problems), "problems": error.problems},
                status=409,
            )

    app.add_routes(routes)
    return app


async def start(
    store: Store,
    meta_provider: MetaProvider,
    *,
    on_detach: Callable[[str], None] | None = None,
) -> web.AppRunner:
    app = make_app(store, meta_provider, on_detach=on_detach)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, config.CONTROL_HOST, config.CONTROL_PORT)
    await site.start()
    return runner
