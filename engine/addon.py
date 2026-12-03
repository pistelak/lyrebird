"""mitmproxy addon: applies the active scenario's overrides on the wire and hosts the control server.

Loaded via `mitmdump -s addon.py`. Only the hosts configured in the active profile are intercepted
(mitmproxy `allow_hosts`); everything else is blind-tunnelled. Server-sent-event streams always
pass through un-buffered, and mitmproxy's own `stream_large_bodies` cap (STREAM_LARGE_BODIES)
streams anything bigger, so a long-poll or a large download never stalls behind us.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import UTC, datetime

from mitmproxy import connection, ctx, http, tls
from mitmproxy.addonmanager import Loader

import attribution
import config
import netproxy
import ownership
import rules
import session
from store import Store, credit

# The service name, whether it intercepts, the PAC read's failure and the journal's — one tuple,
# because it is one worker-thread observation.
_Observation = tuple[str | None, bool, str | None, str | None]

# mitmproxy's ctx.log is deprecated (it warns and delegates); mitmproxy 12 routes stdlib logging
# into its own event log, so this reaches the same place without polluting the log with warnings.
_log = logging.getLogger("lyrebird")

# How long `/health` waits for the PAC observation before answering without it. Well under the
# CLI's 1.5s read timeout (`api._get_json`), because the CLI reads a silent health as a dead proxy —
# so health answering late is the same failure as health not answering.
_OBSERVE_DEADLINE = 1.0
# Healthy (`intercepting=True`, error-free) OS observations are reused for this many seconds so
# parallel simulators and the menu bar polling `/health` share one `networksetup`/`route` probe
# instead of spawning subprocesses on every poll. Unhealthy or unproven observations are never
# cached, so `up` sees PAC installation and journal recovery immediately.
_OBSERVE_TTL = 1.5
# How long `client_connected` waits for socket-to-simulator attribution before failing safe to
# unattributed passthrough.
_ATTRIBUTION_TIMEOUT = 2.0
# mitmproxy's stream_large_bodies option is a size *string* ("Understands k/m/g"), not an int.
STREAM_LARGE_BODIES = "512k"


def proxy_options() -> dict:
    """The mitmproxy options Lyrebird sets at startup.

    Separated so it can be type-checked against mitmproxy's own option manager in tests: these are
    applied inside the `running` hook, where a wrong type kills the proxy at startup rather than
    failing anywhere a unit test would normally look.
    """
    return {
        "allow_hosts": config.allow_hosts_regexes(),
        # Bodies above the cap stream instead of buffering; this is the mechanism that keeps
        # "buffer so we can patch" from becoming "buffer without limit".
        "stream_large_bodies": STREAM_LARGE_BODIES,
        # mitmproxy defaults to "eager", opening the upstream connection before our request hook
        # runs. A `replace` override never needs the upstream, but under eager the whole flow still
        # fails with 502 when the host is unreachable or does not resolve — so mocking an endpoint
        # that does not exist yet, or working offline/off-VPN, would not work at all.
        "connection_strategy": "lazy",
    }


class Lyrebird:
    def __init__(self, attributor: attribution.Attributor | None = None) -> None:
        # The addon is what intercepts, so it is what needs the hosts. Loud on a malformed
        # profile: the SystemExit kills mitmdump at startup, which `up` reports with the log's
        # last lines rather than starting a proxy that intercepts nothing.
        config.reload_profile()
        self.store = Store()
        self.attributor = attributor if attributor is not None else attribution.Attributor()
        self._conn_attribution: dict[str, attribution.Attribution] = {}
        self.started_at = datetime.now(UTC).isoformat()
        self._control_started = False
        # The observation in flight, if any, and the last service it named. `_last_service` is what
        # health reports when the observation overruns: the service is discovered once and rarely
        # changes, so the last known name is a better answer than None — and None is what a fresh
        # proxy honestly has.
        self._observation: asyncio.Future[_Observation] | None = None
        self._cached_observation: tuple[float, _Observation] | None = None
        self._last_service: str | None = None

    # MARK: - Lifecycle

    def load(self, loader: Loader) -> None:
        # Not read by anything: the option exists so `up` can pass `--set lyrebird_control_port=N`
        # and the port appears in the process table, which is how `procs.is_proxy_on` tells a
        # Lyrebird proxy — and which session's — from anything else. The port itself still arrives
        # by environment.
        loader.add_option("lyrebird_control_port", int, 0, "the control port this proxy was started for")

    async def running(self) -> None:
        if self._control_started:
            return
        self._control_started = True
        ctx.options.update(**proxy_options())

        import control  # local import so `import addon` (tests) doesn't require aiohttp

        await control.start(self.store, self._meta, on_detach=self.attributor.forget_device)
        _log.info(
            "control http://%s:%s | proxy :%s | %d scenario(s) loaded",
            config.CONTROL_HOST,
            config.CONTROL_PORT,
            config.PROXY_PORT,
            len(self.store.scenarios),
        )
        for problem in self.store.load_problems:
            _log.warning("%s", problem)

    async def _meta(self, *, fresh: bool = False) -> dict:
        """The health fields that describe the machine, read off the event loop and bounded.

        `_observe` shells out to `networksetup` (and possibly `route`), which mitmproxy's loop also
        uses to serve traffic — so it runs in a worker thread, and health waits on it for at most
        `_OBSERVE_DEADLINE`. Both bounds exist for the same reason: the CLI reads "no health" as
        "no proxy", so a `/health` that blocks is a live proxy reported as dead. An observation
        that overruns is reported as a `pacError`, which is what any other unreadable PAC looks
        like.

        Pass `fresh=True` (surfaced by `GET /__mock__/health?fresh=1`, used by `up`'s final
        postcondition check) to bypass both `_OBSERVE_TTL` and any pre-existing in-flight
        observation so journal or PAC changes written just before the check are never masked.
        """
        cached = None if fresh else self._cached_observation
        if cached is not None and (time.monotonic() - cached[0]) < _OBSERVE_TTL:
            service, intercepting, pac_error, journal_error = cached[1]
        else:
            if fresh:
                observation: asyncio.Future[_Observation] = asyncio.ensure_future(asyncio.to_thread(self._observe))
            else:
                existing = self._observation
                if existing is None or existing.done():
                    # One at a time: ten polls against a stuck `networksetup` join the one
                    # observation already in flight rather than each stranding a worker thread.
                    existing = asyncio.ensure_future(asyncio.to_thread(self._observe))
                    self._observation = existing
                    existing.add_done_callback(self._forget_observation)
                observation = existing
            try:
                # Shielded: the deadline gives up on *this* answer, not on the observation — cancelling
                # it would leave the next poll starting another thread against the same stuck command.
                service, intercepting, pac_error, journal_error = await asyncio.wait_for(
                    asyncio.shield(observation), timeout=_OBSERVE_DEADLINE
                )
            except TimeoutError:
                service, intercepting, journal_error = self._last_service, False, None
                pac_error = f"PAC read did not finish within {_OBSERVE_DEADLINE}s"
            else:
                self._last_service = service
                if intercepting and pac_error is None and journal_error is None:
                    self._cached_observation = (time.monotonic(), (service, intercepting, pac_error, journal_error))
                else:
                    self._cached_observation = None
        meta = {
            "proxyUp": True,
            "intercepting": intercepting,  # PAC enabled AND pointing at us — not merely "process alive"
            "pacEnabled": intercepting,
            "service": service,
            "proxyPort": config.PROXY_PORT,
            "controlPort": config.CONTROL_PORT,
            # The configured host list is deliberately NOT exposed: no client needs it, and it is
            # private data belonging to whoever wrote the profile. A digest suffices for `up` to
            # detect when `profile.json` hosts changed since this proxy started.
            "profileFingerprint": config.PROFILE_FINGERPRINT,
            "hostsFingerprint": config.hosts_fingerprint(),
            "simBundleId": config.PROFILE.sim_bundle_id,
            "pid": os.getpid(),
            "startedAt": self.started_at,
        }
        if pac_error:
            meta["pacError"] = pac_error
        if journal_error:
            meta["journalError"] = journal_error
        return meta

    def _forget_observation(self, task: asyncio.Future) -> None:
        if self._observation is task:
            self._observation = None

    def _observe(self) -> _Observation:
        """Everything in `_meta` that touches the OS, run on a worker thread: the service, whether
        it intercepts, the PAC read's failure if any, and the session journal's if any.

        Touches no `Store`: the store is only safe on the loop, and nothing here needs it.
        Discovery is inside the `try` too — `_service` may shell out to `route` and `networksetup`
        via `netproxy.resolve`/`netproxy.active_service`, so it can time out exactly as the PAC read
        can, and a failure there is the same unproven answer.
        """
        service = self._last_service  # kept if discovery itself is what fails
        journal = session.Session().read()
        journal_error = journal.reason if isinstance(journal, ownership.Unreadable) else None
        try:
            # Unproven, not off: a service that could not be resolved raises, and is reported as
            # the same `pacError` a failed PAC read makes — see
            # test_health_reports_an_unreadable_journal_without_denying_the_route.
            service = self._service(journal)
            intercepting = netproxy.intercepting(service, config.CONTROL_PORT)
            if intercepting and isinstance(journal, ownership.SessionRecord):
                # Our PAC on the journalled service routes nothing once the default route has moved
                # to another one; `intercepting: true` there sent the app's reader looking at the
                # wrong screen — see test_health_stops_claiming_interception_when_the_route_moved.
                route = netproxy.active_service()
                if route is None or route.device != journal.service.device:
                    where = f"'{route.name}'" if route is not None else "no service"
                    return (
                        service,
                        False,
                        f"the default route moved to {where}; `lyrebird down && lyrebird up`",
                        journal_error,
                    )
            return service, intercepting, None, journal_error
        except netproxy.NetworkSetupError as error:
            # Health must keep answering. The CLI reads "no health" as "no proxy": `up` would start
            # a second proxy. So a PAC that could not be read is reported as such, next to an
            # `intercepting` that is false because it is unproven — not because the PAC was seen
            # to be off.
            return service, False, str(error), journal_error
        except OSError as error:
            # `networksetup` or `route` could not be launched at all. Same claim as above — the
            # PAC is unread, not off — and the same field says so.
            return service, False, f"could not run networksetup: {error}", journal_error

    @staticmethod
    def _service(journal: ownership.Journal) -> str | None:
        """The service whose PAC this proxy's interception is judged on: the journal's, resolved by
        *device* — a renamed Wi-Fi must not have its state read off whatever now carries the old
        name (test_health_reads_the_journals_service_by_device_not_by_its_old_name) — and the
        route's only when no record names one.
        """
        if isinstance(journal, ownership.SessionRecord):
            return netproxy.resolve(journal.service)
        found = netproxy.active_service()
        return None if found is None else found.name

    # MARK: - Connection attribution & TLS passthrough

    async def client_connected(self, client: connection.Client) -> None:
        """Attribute a client TCP connection to an attached simulator before TLS or HTTP begins.

        Running here — before reading CONNECT/ClientHello — guarantees the client socket is still
        ESTABLISHED, avoiding the short-lived connection race. Runs off the event loop and bounded
        so a slow process scan never stalls serving traffic.
        """
        attached = tuple(self.store.devices.keys())
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(self.attributor.resolve, client.peername, client.sockname, attached),
                timeout=_ATTRIBUTION_TIMEOUT,
            )
        except TimeoutError:
            result = attribution.Attribution(None, reason="lookup_timeout")
        except Exception as error:
            _log.warning("connection attribution failed; passing through untouched: %s", error)
            result = attribution.Attribution(None, reason="lookup_error")
        self._conn_attribution[client.id] = result

    def client_disconnected(self, client: connection.Client) -> None:
        self._conn_attribution.pop(client.id, None)

    def _attribution_for(self, client: connection.Client) -> attribution.Attribution:
        cached = self._conn_attribution.get(client.id)
        if cached is not None:
            return cached
        try:
            result = self.attributor.resolve(client.peername, client.sockname, tuple(self.store.devices.keys()))
        except Exception as error:
            _log.warning("connection attribution failed; passing through untouched: %s", error)
            result = attribution.Attribution(None, reason="lookup_error")
        self._conn_attribution[client.id] = result
        return result

    def tls_clienthello(self, data: tls.ClientHelloData) -> None:
        """Blind-tunnel HTTPS for any client that is not an attached simulator.

        Lyrebird trusts its CA only inside attached simulators — never in macOS Keychain — so
        decrypting and passing through would break Mac tools and unattached simulators with TLS
        certificate errors instead of proxying them upstream unmodified.
        """
        attr = self._attribution_for(data.context.client)
        if attr.udid is not None and attr.udid in self.store.devices:
            return
        data.ignore_connection = True
        sni = data.client_hello.sni
        if sni and config.is_intercepted_host(sni):
            self.store.record_recent(
                {
                    "method": "CONNECT",
                    "host": sni,
                    "path": "",
                    "status": 0,
                    "matched": None,
                    "simulator": None,
                    "unattributed": attr.reason or "detached",
                }
            )

    # MARK: - Interception

    async def request(self, flow: http.HTTPFlow) -> None:
        if not config.is_intercepted_host(flow.request.pretty_host):
            return

        attr = self._attribution_for(flow.client_conn)
        device_state = self.store.devices.get(attr.udid) if attr.udid is not None else None
        udid = device_state.udid if device_state is not None else None
        flow.metadata["mock_simulator"] = udid
        if device_state is None or udid is None:
            # Never answer an unattributed client from somebody's scenario: pass through to
            # upstream untouched and tag the entry in `recent` so a missing answer can be diagnosed.
            flow.metadata["mock_unattributed"] = attr.reason or "detached"
            return
        attachment_id = device_state.attachment_id
        flow.metadata["mock_attachment_id"] = attachment_id

        pathname = flow.request.path.split("?", 1)[0]
        query = dict(flow.request.query)
        body_text = flow.request.get_text(strict=False) or ""
        override = self.store.find_override(flow.request.method, pathname, query, body_text, device=udid)

        # Capped by `rules.effective_delay_ms`, which is also what `describe_rewrite` reports — so a
        # rule cannot be described as waiting two minutes and then answer after one.
        delay_ms = rules.effective_delay_ms(override) if override else None
        if delay_ms:
            flow.metadata["mock_delay_ms"] = delay_ms  # await sleeps only this flow; other flows keep serving
            # Awaited *before* the step is chosen. Selection and the response it produces are then
            # one synchronous block, so nothing can interleave between picking a step and committing
            # it — which is why sequences need no generation or staleness tracking. A per-step delay
            # would break this, because you would have to pick the step first.
            await asyncio.sleep(delay_ms / 1000)
            live_state = self.store.devices.get(udid)
            if live_state is None or live_state.attachment_id != attachment_id:
                # Detached (or detached and reattached under a new attachment) while we slept: pass
                # through untouched rather than serving a stale attachment.
                flow.metadata["mock_simulator"] = None
                flow.metadata["mock_unattributed"] = "detached"
                return
            # The rules can move while we sleep: replaced, removed, or the whole scenario switched.
            # Re-select so the answer comes from what is live when it is produced — the same instant
            # the cursor is read. Holding the rule we captured before the sleep would serve the old
            # definition and then advance the new one, so the replacement's first step never runs.
            # The new rule's delay is deliberately not applied again: one request waits once.
            override = self.store.find_override(flow.request.method, pathname, query, body_text, device=udid)

        if override is not None:
            action, resolved, progress = self.store.resolve_override(override, device=udid)
            if progress is not None:
                flow.metadata["mock_sequence"] = progress
            self._answer(flow, action, resolved, override, udid)
            # Cursors move only after the response is chosen, so a request is answered from the
            # state it arrived in — you never see your own write reflected in its own response.
            self.store.bump_selected(override, device=udid)

        # Unconditional, and deliberately outside the block above: a request that no override
        # answered — a DELETE going straight to the real backend — must still advance a rule that
        # is watching for it. That is the whole point of an explicit `advanceOn`.
        advanced = self.store.advance_matching(flow.request.method, pathname, query, body_text, device=udid)
        if advanced:
            flow.metadata["mock_advanced"] = advanced

    def _answer(self, flow: http.HTTPFlow, action: str, resolved: dict | None, override: dict, udid: str) -> None:
        """Produce the answer, and record that this rule gave it.

        Crediting happens here rather than at `_record`, because this is the only place that knows
        an answer was actually produced. `_record` runs a hook later, by which time a scenario switch
        or a reload may have replaced the rule this id names — and a flow that dies before its
        response hook never reaches `_record` at all, though the override certainly answered it.
        """
        if action == rules.EXHAUSTED_ERROR:
            flow.response = self._exhausted_response(flow, override)
            flow.metadata["mock_matched"] = override["id"]  # an override did answer, with a 500
            credit(self.store.answer_slot(override["id"], device=udid))
            return
        if resolved is None:
            return

        if resolved.get("mode") == "replace":
            # Status, headers and body come from `rules.wire_response`, which is also what
            # `describe_rewrite` reports — so what a client is shown and what the app receives
            # cannot drift. Only the encoding is done here.
            wire = rules.wire_response(resolved)
            status, body = wire["status"], wire["body"]
            if resolved.get("bodyFile") and status not in rules.BODYLESS_STATUSES:
                # Headers and bytes set apart from `make`'s content setter, which encodes per
                # Content-Encoding and drops encodings it cannot produce — see
                # test_a_body_file_is_served_byte_for_byte.
                response = http.Response.make(status)
                # Wholesale, so the constructor's `content-length: 0` does not survive beside a
                # Transfer-Encoding the rule wrote.
                response.headers = http.Headers([(k.encode(), v.encode()) for k, v in wire["headers"].items()])
                response.raw_content = self.store.file_body(resolved["id"], device=udid)
                if "transfer-encoding" not in response.headers:
                    response.headers["content-length"] = str(len(response.raw_content))
            else:
                payload = b"" if body is None else (body if isinstance(body, str) else json.dumps(body)).encode("utf-8")
                response = http.Response.make(status, payload, wire["headers"])
            if status in rules.BODYLESS_STATUSES:
                # Still needed after `wire_response` drops the body: `Response.make` sets
                # `content-length: 0` for the empty payload, and encodes it into a gzip stream when
                # the rule carries a Content-Encoding header; a 204 carrying either is malformed —
                # see the bodyless row of test_the_wire_answer_matches_what_is_described.
                response.raw_content = b""
                response.headers.pop("content-length", None)
            flow.response = response
            flow.metadata["mock_matched"] = resolved["id"]
            credit(self.store.answer_slot(resolved["id"], device=udid))
        elif resolved.get("mode") == "patch":
            flow.metadata["mock_patch"] = resolved
            # Not credited yet: a patch has answered nothing until it merges into a real upstream
            # response, which `response()` decides. The *slot* is captured now rather than looked up
            # then, so a patch that lands after the scenario was switched credits the rule that was
            # actually consulted — see `store.credit`.
            flow.metadata["mock_answer_slot"] = self.store.answer_slot(resolved["id"], device=udid)

    @staticmethod
    def _exhausted_response(flow: http.HTTPFlow, override: dict) -> http.Response:
        """The `error` exhaustion policy: say so loudly rather than serve a plausible answer.

        A repeat of the last step would let an unplanned extra request pass for a successful one,
        which is the failure mode this project exists to avoid. The body carries the numbers, so the
        first question anyone asks ("why a 500?") is answered by the 500 itself.
        """
        progress = flow.metadata.get("mock_sequence") or {}
        steps = len(rules.sequence_steps(override) or [])
        body = {
            "error": {
                "code": "SEQUENCE_EXHAUSTED",
                "message": (
                    f"Lyrebird: sequence '{override['id']}' defines {steps} step(s) and has seen "
                    f"{progress.get('advanceEvents', steps)} advance event(s). Set "
                    f"sequence.onExhausted to 'repeatLast' if more requests are expected."
                ),
            }
        }
        return http.Response.make(500, json.dumps(body).encode("utf-8"), {"Content-Type": "application/json"})

    def responseheaders(self, flow: http.HTTPFlow) -> None:
        response = flow.response
        if response is None:
            return

        content_type = response.headers.get("content-type", "").lower()
        pending = flow.metadata.get("mock_patch")

        # Only a semantic stream is force-streamed. Merely lacking a Content-Length (ordinary
        # HTTP/2, or chunked framing) does not mean the body is unbounded — mitmproxy's
        # stream_large_bodies cap handles the genuinely large ones.
        if "text/event-stream" in content_type:
            if pending:
                flow.metadata["mock_patch"] = None
                flow.metadata["mock_patch_skipped"] = "event_stream"
            response.stream = True
            return

        if pending and "json" not in content_type:
            flow.metadata["mock_patch"] = None
            flow.metadata["mock_patch_skipped"] = "not_json"

    def response(self, flow: http.HTTPFlow) -> None:
        if not config.is_intercepted_host(flow.request.pretty_host):
            return

        pending = flow.metadata.get("mock_patch")
        matched = flow.metadata.get("mock_matched")
        status = flow.response.status_code if flow.response else 0

        if pending and flow.response is not None:
            udid = flow.metadata.get("mock_simulator")
            attachment_id = flow.metadata.get("mock_attachment_id")
            live_state = self.store.devices.get(udid) if udid is not None else None
            if live_state is None or live_state.attachment_id != attachment_id:
                # The device was detached (or reattached under a new attachment) while upstream was
                # in flight: leave the real response untouched.
                flow.metadata["mock_patch_skipped"] = "detached"
            elif self._apply_patch(flow.response, pending):
                matched = pending["id"]
                status = flow.response.status_code
                slot = flow.metadata.get("mock_answer_slot")
                if slot is not None:
                    credit(slot)  # now, and only now, has the patch answered anything
            else:
                flow.metadata["mock_patch_skipped"] = "body_unavailable_or_not_json"

        self._record(flow, status, matched)
        # mitmproxy runs `error` after `response` for a flow that dies on its way to the client; a
        # flow recorded here is not recorded again there — see
        # test_a_flow_that_errors_after_its_response_is_recorded_once.
        flow.metadata["mock_recorded"] = True

    def error(self, flow: http.HTTPFlow) -> None:
        """Record a sequence flow that failed before there was any response to record.

        `_record` is otherwise reachable only from `response()`, so a request that never got one
        leaves no trace. Without this a request that moved a sequence and then died upstream would
        be invisible in `/recent`, and the operator would be looking for a rule that appeared
        never to fire.

        Scoped to flows Lyrebird did something to. Recording *every* failed flow is a worthwhile
        change, but a separate one: it would alter what `/recent` means for everybody.
        """
        # `mock_matched` is here so that `/recent` and the answer counts cannot disagree: a `replace`
        # is credited the moment it produces a response, so a flow that dies on the way back to the
        # client would otherwise show a rule with answers and no traffic to account for them.
        # `mock_advanced` counts too: a request no override answered can still have moved a
        # sequence, and if its upstream then fails the cursor has changed with nothing in /recent
        # to explain why.
        if flow.metadata.get("mock_recorded"):
            return
        pending = flow.metadata.get("mock_patch")
        if not (
            flow.metadata.get("mock_sequence")
            or flow.metadata.get("mock_advanced")
            or flow.metadata.get("mock_matched")
            or flow.metadata.get("mock_unattributed")
            or pending
        ):
            return
        if not config.is_intercepted_host(flow.request.pretty_host):
            return
        if pending:
            # A patch was selected and its upstream never answered: nothing was applied and nothing
            # is credited, but the request happened, and without this entry it looked like one that
            # never arrived — see test_a_patch_whose_upstream_fails_leaves_an_entry_with_the_reason.
            flow.metadata["mock_patch_skipped"] = "upstream_failed"
        # 0 is already how `response` reports "no status". `matched` is read from metadata the same
        # way `response` reads it: an override that set a response before the flow died (a client
        # that hung up mid-write) did answer, and recording None here would say nothing did.
        self._record(flow, 0, flow.metadata.get("mock_matched"))

    # MARK: - Helpers

    @staticmethod
    def _apply_patch(response: http.Response, override: dict) -> bool:
        try:
            response.decode()
            payload = json.loads(response.get_text(strict=False) or "null")
        except (ValueError, UnicodeDecodeError):
            return False
        if payload is None:
            return False

        status = override.get("status")
        if status and int(status) in rules.BODYLESS_STATUSES:
            response.status_code = int(status)
            response.set_content(b"")
            response.headers.pop("content-length", None)
            response.headers.pop("content-type", None)
            return True

        merged = rules.deep_merge(payload, override.get("patch") or {}, override.get("patchStrategy"))
        response.set_text(json.dumps(merged))
        response.headers["content-type"] = "application/json"
        if status:
            response.status_code = int(status)
        return True

    def _record(self, flow: http.HTTPFlow, status: int, matched: str | None) -> None:
        pathname = flow.request.path.split("?", 1)[0]
        entry = {
            "time": datetime.now(UTC).isoformat(),
            "method": flow.request.method,
            "host": flow.request.pretty_host,
            "path": pathname,
            "status": status,
            "matched": matched,
            "simulator": flow.metadata.get("mock_simulator"),
        }
        unattributed = flow.metadata.get("mock_unattributed")
        if unattributed:
            entry["unattributed"] = unattributed
        delay_ms = flow.metadata.get("mock_delay_ms")
        if delay_ms:
            entry["delayMs"] = delay_ms
        skipped = flow.metadata.get("mock_patch_skipped")
        if skipped:
            entry["patchSkipped"] = skipped  # so a dropped patch never looks like "didn't match"

        sequence = flow.metadata.get("mock_sequence")
        if sequence:
            # `sequenceId` is kept separate from `matched`, which means "an override answered this
            # request": a request that only advanced a cursor has one and not the other.
            entry["sequenceId"] = sequence["sequenceId"]
            entry["runId"] = sequence["runId"]
            entry["selectedStep"] = sequence["selectedStep"]
            entry["stepCount"] = sequence["stepCount"]
            if sequence["overrun"]:
                entry["overrun"] = True
        advanced = flow.metadata.get("mock_advanced")
        if advanced:
            entry["advanced"] = advanced

        self.store.record_recent(entry)


addons = [Lyrebird()]
