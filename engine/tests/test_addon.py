"""Addon-level behaviour that only fails at runtime.

The options below are applied inside mitmproxy's `running` hook. A wrong type there kills the
proxy at startup with a traceback in a log file — not somewhere a normal unit test would look —
so they are validated here against mitmproxy's own option manager.
"""

import asyncio
import json
import threading
import time

import pytest
from aiohttp.test_utils import TestClient, TestServer
from mitmproxy.addons import proxyserver
from mitmproxy.test import taddons, tflow, tutils

import addon
import attribution
import config
import netproxy
import ownership
import rules
import session


class _StubAttributor(attribution.Attributor):
    """Deterministic attributor for addon unit tests: maps client peername (or every flow) to a UDID."""

    def __init__(self, mapping):
        super().__init__()
        self._mapping = mapping

    def resolve(self, client_addr, proxy_addr, attached_udids):
        if callable(self._mapping):
            udid = self._mapping(client_addr, proxy_addr, attached_udids)
        elif isinstance(self._mapping, dict):
            udid = self._mapping.get(client_addr)
        else:
            udid = self._mapping
        if udid is None:
            return attribution.Attribution(None, reason="not_attached_simulator")
        return attribution.Attribution(udid=udid, pid=12345)


def scenario_file(profile, name, overrides):
    """Write a scenario file, which is the only way a rule reaches the proxy.

    Nothing in the engine writes into a profile, so a test that needs rules in play puts them
    where an agent would and lets the loader read them — at construction, or through
    `reload_scenarios` for a change the proxy has to pick up while it runs.
    """
    path = profile / "scenarios" / f"{name}.json"
    path.write_text(json.dumps({"name": name, "overrides": [dict(o) for o in overrides]}), encoding="utf-8")
    return path


def subject_with(profile, *overrides):
    """An addon whose store loaded these rules from the profile's `default` scenario, with one
    attached simulator that every test flow is attributed to."""
    scenario_file(profile, "default", overrides)
    subject = addon.Lyrebird(attributor=_StubAttributor("SIM-1"))
    subject.store.attach_device("SIM-1", "iPhone 17 Pro")
    return subject


def test_proxy_options_are_accepted_by_mitmproxy(hosts):
    """Regression: stream_large_bodies is Optional[str] ("understands k/m/g"), not an int.
    Passing an int raised TypeError inside `running` and the proxy exited on startup."""
    with taddons.context(proxyserver.Proxyserver()) as tctx:
        tctx.options.update(**addon.proxy_options())
        assert tctx.options.stream_large_bodies == addon.STREAM_LARGE_BODIES
        assert tctx.options.allow_hosts == config_allow_hosts()


def config_allow_hosts():
    import config

    return config.allow_hosts_regexes()


def test_connection_strategy_is_lazy(hosts):
    """Regression: under mitmproxy's default "eager" strategy the upstream connection is opened
    before the request hook runs, so a `replace` override — which never needs the upstream — still
    failed with 502 for a host that does not resolve. Mocking an endpoint the backend does not
    implement yet, or working off-VPN, depends on this."""
    with taddons.context(proxyserver.Proxyserver()) as tctx:
        tctx.options.update(**addon.proxy_options())
        assert tctx.options.connection_strategy == "lazy"


# MARK: - Response construction
#
# How an answer is *shaped* — the 200 default, a bodyless status, the Content-Type — moved to
# `rules.wire_response`, so that a client can be told what a rule answers with without a second
# implementation of it. Its own tests are in test_rules.py; what stays here is the wire itself: the
# bytes the refactor must not have changed.


def test_the_wire_answer_for_a_json_rule_is_unchanged(hosts, profile):
    """Pins the produced response field by field, because `_answer` now composes it from
    `rules.wire_response` instead of deciding the status, the body and the header itself. A refactor
    that changed any of the three would still look like a rule that matched."""
    subject = subject_with(
        profile,
        {
            "id": "o",
            "mode": "replace",
            "status": 503,
            "match": {"path": "/api/v1/orders/*"},
            "body": {"error": "mocked"},
        },
    )
    flow = _flow()
    run_request(subject, flow)
    assert flow.response.status_code == 503
    assert flow.response.headers["content-type"] == "application/json"
    assert flow.response.raw_content == b'{"error": "mocked"}'


# What a `replace` puts on the wire, case by case, against literals rather than against a "before"
# that no longer exists anywhere to be compared with. `rules.wire_response` decides the status, the
# headers and the body; `Response.make` encodes them and sets the true Content-Length. Each row is
# one decision, and the header set is asserted whole so a header that appears from nowhere fails.
@pytest.mark.parametrize(
    "rule,status,headers,body",
    [
        pytest.param(
            {"status": 200, "headers": {"Content-Length": "999"}, "body": {"a": 1}},
            200,
            {"content-type": "application/json", "content-length": "8"},
            b'{"a": 1}',
            id="a stored Content-Length is replaced by the real one",
        ),
        pytest.param(
            {"status": 304, "body": {"a": 1}},
            304,
            {},
            b"",
            id="a bodyless status sends neither the body nor a length",
        ),
        pytest.param(
            {"status": 200, "body": 0},
            200,
            {"content-type": "application/json", "content-length": "1"},
            b"0",
            id="a falsy number is a body, not an absent one",
        ),
        pytest.param(
            {"status": 200, "body": False},
            200,
            {"content-type": "application/json", "content-length": "5"},
            b"false",
            id="so is false",
        ),
        pytest.param(
            {"status": 200, "body": ""},
            200,
            {"content-type": "application/json", "content-length": "0"},
            b"",
            id="and so is the empty string",
        ),
        pytest.param(
            {"status": None, "body": {"a": 1}},
            200,
            {"content-type": "application/json", "content-length": "8"},
            b'{"a": 1}',
            id="a rule naming no status answers 200",
        ),
        pytest.param(
            {"status": 200, "headers": {"content-type": "text/plain"}, "body": {"a": 1}},
            200,
            {"content-type": "text/plain", "content-length": "8"},
            b'{"a": 1}',
            id="a lowercase content-type is not duplicated",
        ),
        pytest.param(
            {"status": 200, "body": "plain text"},
            200,
            {"content-type": "application/json", "content-length": "10"},
            b"plain text",
            id="a string body is sent verbatim, with the header the wire has always added",
        ),
    ],
)
def test_the_wire_answer_matches_what_is_described(hosts, profile, rule, status, headers, body):
    subject = subject_with(profile, {"id": "o", "mode": "replace", "match": {"path": "/api/v1/orders/*"}, **rule})
    flow = _flow()
    run_request(subject, flow)
    assert flow.response.status_code == status
    assert {key.lower(): value for key, value in flow.response.headers.items()} == headers
    assert (flow.response.raw_content or b"") == body


def test_the_wire_answer_for_a_bodyless_rule_is_unchanged(hosts, profile):
    """The other half of the same pin. A 204 that acquired a body or a Content-Length in the
    refactor is a malformed response, and clients do notice."""
    subject = subject_with(
        profile,
        {"id": "d", "mode": "replace", "status": 204, "match": {"path": "/api/v1/orders/*"}, "body": {"ignored": True}},
    )
    flow = _flow()
    run_request(subject, flow)
    assert flow.response.status_code == 204
    assert flow.response.raw_content in (b"", None)
    assert "content-length" not in {key.lower() for key in flow.response.headers}
    assert "content-type" not in {key.lower() for key in flow.response.headers}


def test_a_content_encoding_is_applied_after_the_described_size(hosts, profile):
    """`bodyBytes` is the payload before encoding, and the contract says so.

    A rule that sets `Content-Encoding: gzip` is compressed by mitmproxy when its content is set, so
    the wire carries more bytes than the payload and a Content-Length to match. Reporting the encoded
    size would mean compressing every body once per description; reporting the payload size is
    cheap and true as long as it is named as such — which is what this pins, from both ends.
    """
    import gzip

    import rules

    override = {
        "id": "z",
        "mode": "replace",
        "match": {"path": "/api/v1/orders/*"},
        "headers": {"Content-Encoding": "gzip"},
        "body": "hello",
    }
    subject = subject_with(profile, override)
    flow = _flow()
    run_request(subject, flow)
    assert gzip.decompress(flow.response.raw_content) == b"hello"
    assert int(flow.response.headers["content-length"]) == len(flow.response.raw_content) > 5
    assert rules.describe_rewrite(subject.store.active_overrides()[0])["bodyBytes"] == 5


# MARK: - The wire behaviour, exercised through mitmproxy's own flow objects
#
# The request/response hooks are where a silent regression hurts most: a dropped patch or a
# malformed bodyless response looks exactly like "the rule didn't match".


def _flow(method="GET", path="/api/v1/orders/1", host="api.example.com"):
    flow = tflow.tflow(req=tutils.treq(method=method.encode(), path=path.encode(), host=host))
    flow.request.headers["Host"] = host
    return flow


def run_request(subject, flow):
    asyncio.run(subject.request(flow))


def test_replace_short_circuits_without_an_upstream(hosts, profile):
    subject = subject_with(
        profile,
        {
            "id": "o",
            "mode": "replace",
            "status": 503,
            "match": {"method": "GET", "path": "/api/v1/orders/*"},
            "body": {"error": "mocked"},
        },
    )
    flow = _flow()
    run_request(subject, flow)
    assert flow.response is not None
    assert flow.response.status_code == 503
    assert flow.metadata["mock_matched"] == "o"
    assert json.loads(flow.response.get_text()) == {"error": "mocked"}


def test_a_body_file_is_served_byte_for_byte(hosts, profile):
    """An asset the backend does not serve yet has to come from somewhere the simulator trusts over
    https, and the proxy is the one such host on the machine (issue #69): the bytes beside the
    scenario go out as they are, under the rule's own content type."""
    png = b"\x89PNG\r\n\x1a\n" + bytes(range(256))
    (profile / "scenarios" / "banner.png").write_bytes(png)
    rule = {
        "id": "banner",
        "mode": "replace",
        "match": {"method": "GET", "path": "/mock-assets/banner.png"},
        "bodyFile": "banner.png",
        "headers": {"Content-Type": "image/png"},
    }
    subject = subject_with(
        profile,
        rule,
        {
            **rule,
            "id": "unmodified",
            "status": 304,
            "match": {"path": "/mock-assets/cached.png"},
            "headers": {"Content-Type": "image/png", "Content-Encoding": "gzip"},
        },
        {
            **rule,
            "id": "packed",
            "match": {"path": "/mock-assets/packed.png"},
            "headers": {"Content-Type": "image/png", "Content-Encoding": "gzip, br"},
        },
        {
            **rule,
            "id": "chunked",
            "match": {"path": "/mock-assets/chunked.png"},
            "headers": {"Content-Type": "image/png", "Transfer-Encoding": "chunked"},
        },
    )

    flow = _flow(path="/mock-assets/banner.png")
    run_request(subject, flow)
    assert flow.response.status_code == 200
    assert flow.response.raw_content == png
    assert flow.response.headers["content-type"] == "image/png"
    assert flow.response.headers["content-length"] == str(len(png))
    assert flow.metadata["mock_matched"] == "banner"

    cached = _flow(path="/mock-assets/cached.png")
    run_request(subject, cached)
    assert cached.response.status_code == 304
    assert cached.response.raw_content in (b"", None), "a bodyless status drops the file, encoding header or not"
    assert "content-length" not in {key.lower() for key in cached.response.headers}

    # A Content-Encoding header describes the file: `Response.make` would have gzipped it again, and
    # dropped a stack it cannot produce.
    packed = _flow(path="/mock-assets/packed.png")
    run_request(subject, packed)
    assert packed.response.raw_content == png
    assert packed.response.headers["content-encoding"] == "gzip, br"
    assert packed.response.headers["content-length"] == str(len(png))

    # Framing is the rule's too: no constructor-made Content-Length beside a Transfer-Encoding.
    chunked = _flow(path="/mock-assets/chunked.png")
    run_request(subject, chunked)
    assert chunked.response.raw_content == png
    assert {key.lower(): value for key, value in chunked.response.headers.items()} == {
        "content-type": "image/png",
        "transfer-encoding": "chunked",
    }


def test_bodyless_status_carries_no_body_or_length(hosts, profile):
    """204 with a Content-Length is malformed, and clients do notice."""
    subject = subject_with(
        profile,
        {"id": "d", "mode": "replace", "status": 204, "match": {"method": "DELETE", "path": "/api/v1/orders/*"}},
    )
    flow = _flow(method="DELETE")
    run_request(subject, flow)
    assert flow.response.status_code == 204
    assert flow.response.raw_content in (b"", None)
    assert "content-length" not in {k.lower() for k in flow.response.headers}


def test_a_non_intercepted_host_is_left_alone(hosts, profile):
    subject = subject_with(
        profile, {"id": "o", "mode": "replace", "status": 503, "match": {"path": "/api/v1/orders/*"}}
    )
    flow = _flow(host="elsewhere.example.com")
    run_request(subject, flow)
    assert flow.response is None, "only hosts listed in the profile may be touched"


def test_patch_defers_to_the_response_hook(hosts, profile):
    subject = subject_with(
        profile, {"id": "p", "mode": "patch", "match": {"path": "/api/v1/orders/*"}, "patch": {"extra": True}}
    )
    flow = _flow()
    run_request(subject, flow)
    assert flow.response is None, "patch needs the upstream response, so it must not short-circuit"
    assert flow.metadata["mock_patch"]["id"] == "p"


def test_a_server_sent_event_stream_is_never_patched(hosts, profile):
    """Patching a stream would mean buffering it, which is what stalls long-poll flows."""
    subject = addon.Lyrebird()
    flow = _flow()
    flow.response = tutils.tresp(headers=((b"content-type", b"text/event-stream"),))
    flow.metadata["mock_patch"] = {"id": "p", "patch": {}}
    subject.responseheaders(flow)
    assert flow.metadata["mock_patch"] is None
    assert flow.metadata["mock_patch_skipped"] == "event_stream"
    assert flow.response.stream is True


def test_a_non_json_response_is_never_patched(hosts, profile):
    subject = addon.Lyrebird()
    flow = _flow()
    flow.response = tutils.tresp(headers=((b"content-type", b"text/html"),))
    flow.metadata["mock_patch"] = {"id": "p", "patch": {}}
    subject.responseheaders(flow)
    assert flow.metadata["mock_patch_skipped"] == "not_json"


# MARK: - Sequences
#
# These go through real flow objects because the ordering inside `request()` is the whole design:
# select, then answer, then advance. A unit test of the store cannot catch getting that wrong.


def _body(flow):
    return json.loads(flow.response.get_text()) if flow.response else None


LIST_RULES = [
    {
        "id": "ovr_list",
        "mode": "replace",
        "match": {"method": "GET", "path": "/api/v1/items"},
        "sequence": {
            "advanceOn": {"method": "DELETE", "path": "/api/v1/items/*"},
            "steps": [{"body": {"items": ["a", "b", "c"]}}, {"body": {"items": ["a", "c"]}}],
        },
    },
    {"id": "ovr_del", "mode": "replace", "status": 204, "match": {"method": "DELETE", "path": "/api/v1/items/*"}},
]


def test_repeated_fetches_do_not_advance_but_a_delete_does(hosts, profile):
    """The delete-then-refresh scenario end to end. The screen may fetch the list twice on appear —
    a prefetch, a re-render — and that must not move the sequence; only the DELETE may."""
    subject = subject_with(profile, *LIST_RULES)

    first, second = _flow(path="/api/v1/items"), _flow(path="/api/v1/items")
    run_request(subject, first)
    run_request(subject, second)
    assert _body(first) == _body(second) == {"items": ["a", "b", "c"]}

    deletion = _flow(method="DELETE", path="/api/v1/items/b")
    run_request(subject, deletion)
    assert deletion.response.status_code == 204
    assert deletion.metadata["mock_advanced"] == ["ovr_list"]

    third = _flow(path="/api/v1/items")
    run_request(subject, third)
    assert _body(third) == {"items": ["a", "c"]}


def test_a_request_no_override_answers_still_advances_a_sequence(hosts, profile):
    """The advance scan sits outside the 'an override matched' branch on purpose: a DELETE going
    straight to the real backend must still move a rule that is watching for it."""
    subject = subject_with(profile, LIST_RULES[0])  # the list rule only — nothing answers DELETE

    deletion = _flow(method="DELETE", path="/api/v1/items/b")
    run_request(subject, deletion)
    assert deletion.response is None, "nothing should have answered it"
    assert deletion.metadata["mock_advanced"] == ["ovr_list"]

    after = _flow(path="/api/v1/items")
    run_request(subject, after)
    assert _body(after) == {"items": ["a", "c"]}


def _retry_subject(profile, policy=None):
    sequence = {"steps": [{"status": 503}, {"status": 201}]}
    if policy:
        sequence["onExhausted"] = policy
    return subject_with(
        profile,
        {
            "id": "ovr_retry",
            "mode": "replace",
            "match": {"method": "GET", "path": "/api/v1/orders/*"},
            "sequence": sequence,
        },
    )


def test_a_self_triggered_sequence_answers_each_call_differently(hosts, profile):
    subject = _retry_subject(profile)
    statuses = []
    for _ in range(2):
        flow = _flow()
        run_request(subject, flow)
        statuses.append(flow.response.status_code)
    assert statuses == [503, 201]


def test_exhaustion_defaults_to_a_loud_error(hosts, profile):
    """Repeating the last step would let an unplanned extra request pass for a successful one."""
    subject = _retry_subject(profile)
    for _ in range(2):
        run_request(subject, _flow())

    overrun = _flow()
    run_request(subject, overrun)
    assert overrun.response.status_code == 500
    message = _body(overrun)["error"]["message"]
    assert "ovr_retry" in message and "2 step(s)" in message
    assert overrun.metadata["mock_sequence"]["overrun"] is True


def test_repeat_last_serves_the_final_step_but_is_still_marked_overrun(hosts, profile):
    subject = _retry_subject(profile, "repeatLast")
    for _ in range(2):
        run_request(subject, _flow())

    overrun = _flow()
    run_request(subject, overrun)
    assert overrun.response.status_code == 201, "the last step answers again"
    assert overrun.metadata["mock_sequence"]["overrun"] is True, "but it is not pretending to be step 2"


# MARK: - The delay boundary
#
# `delayMs` is parent-level only, so the sleep happens BEFORE the step is chosen. That is what makes
# selection and response construction one synchronous block, and it is why sequences need no
# generation counter or staleness tracking. Both tests below fail if the order is reversed.


def _delayed_subject(profile):
    return subject_with(
        profile,
        {
            "id": "ovr_slow",
            "mode": "replace",
            "delayMs": 60,
            "match": {"method": "GET", "path": "/api/v1/orders/*"},
            "sequence": {"steps": [{"status": 201}, {"status": 202}]},
        },
    )


@pytest.mark.parametrize(
    "configured,applied",
    [
        (250, 250),
        (rules.MAX_DELAY_MS, rules.MAX_DELAY_MS),
        (rules.MAX_DELAY_MS + 1, rules.MAX_DELAY_MS),
        (120_000, rules.MAX_DELAY_MS),
    ],
)
def test_the_proxy_waits_for_the_capped_delay(hosts, profile, monkeypatch, configured, applied):
    """The cap is the proxy's, and `describe_rewrite` reports the same number through
    `rules.effective_delay_ms` — a rule described as waiting two minutes and answering after one is
    a description nobody can check against the wire. The sleep is recorded rather than taken,
    because the point is the duration and the longest of these is a minute."""
    slept = []

    async def record(seconds):
        slept.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", record)
    subject = subject_with(
        profile,
        {"id": "o", "mode": "replace", "status": 200, "match": {"path": "/api/v1/orders/*"}, "delayMs": configured},
    )
    flow = _flow()
    run_request(subject, flow)
    assert slept == [applied / 1000]
    assert flow.metadata["mock_delay_ms"] == applied, "and /recent reports what was waited, not what was written"


def test_a_reset_during_the_delay_is_honoured(hosts, profile):
    """An operator who rewinds while a delayed flow is in the air gets the rewind they asked for,
    not the step that was current when the request arrived."""
    subject = _delayed_subject(profile)
    subject.store.bump_selected(subject.store.find_override("GET", "/api/v1/orders/1", {}, ""))
    assert subject.store.sequence_states()[0]["nextStep"] == 2

    async def reset_mid_flight():
        flow = _flow()
        task = asyncio.create_task(subject.request(flow))
        await asyncio.sleep(0.01)  # let it reach the sleep
        subject.store.reset_runtime()
        await task
        return flow

    flow = asyncio.run(reset_mid_flight())
    assert flow.response.status_code == 201, "the step was chosen after the delay, so the reset won"


def test_two_concurrent_delayed_flows_take_different_steps(hosts, profile):
    """Each continuation selects and advances synchronously on waking, so they cannot both read the
    same cursor."""
    subject = _delayed_subject(profile)

    async def both():
        first, second = _flow(), _flow()
        await asyncio.gather(subject.request(first), subject.request(second))
        return first, second

    first, second = asyncio.run(both())
    assert sorted([first.response.status_code, second.response.status_code]) == [201, 202]


# MARK: - The error hook


def test_a_mock_answered_flow_that_errors_keeps_its_matched_id(hosts, profile):
    """A client that hangs up mid-write reaches `error` with the override's response already made.
    Recording `matched: null` there would say nothing answered — the same signal as a rule that
    never fired, which is the collision this codebase keeps having to fix."""
    subject = subject_with(
        profile,
        {"id": "s", "mode": "replace", "match": {"path": "/api/v1/orders/*"}, "sequence": {"steps": [{"status": 201}]}},
    )
    flow = _flow()
    run_request(subject, flow)
    assert flow.response.status_code == 201

    subject.error(flow)
    entry = subject.store.recent_list()[0]
    assert entry["matched"] == "s", "an override did answer, and the record must keep saying so"
    assert entry["sequenceId"] == "s"
    assert entry["status"] == 0


def test_the_error_hook_ignores_flows_with_no_sequence(hosts, profile):
    """Recording every failed flow would change what /recent means; that is a separate change."""
    subject = addon.Lyrebird()
    subject.error(_flow())
    assert subject.store.recent_list() == []


def test_a_flow_that_errors_after_its_response_is_recorded_once(hosts, profile):
    """mitmproxy runs `error` after `response` for a flow that dies on its way to the client. The
    patch was applied and credited in `response`; a second entry from `error`, uncredited and marked
    `upstream_failed`, would be a request that happened once shown twice with two verdicts."""
    subject = subject_with(
        profile, {"id": "p", "mode": "patch", "match": {"path": "/api/v1/orders/*"}, "patch": {"a": 1}}
    )
    flow = _flow()
    run_request(subject, flow)
    flow.response = tutils.tresp(headers=((b"content-type", b"application/json"),), content=b'{"b": 2}')
    subject.response(flow)

    subject.error(flow)

    (entry,) = subject.store.recent_list()
    assert entry["matched"] == "p" and "patchSkipped" not in entry
    assert subject.store.answer_states()[0]["count"] == 1


def test_a_patch_whose_upstream_fails_leaves_an_entry_with_the_reason(hosts, profile):
    """A patch was selected and the connection died before any response: nothing applied, nothing
    credited — and, until now, nothing in /recent either, which read as "the request never
    arrived" when it had."""
    subject = subject_with(
        profile, {"id": "p", "mode": "patch", "match": {"path": "/api/v1/orders/*"}, "patch": {"a": 1}}
    )
    flow = _flow()
    run_request(subject, flow)
    assert flow.metadata.get("mock_patch"), "the patch was selected"

    subject.error(flow)

    (entry,) = subject.store.recent_list()
    assert entry["matched"] is None and entry["patchSkipped"] == "upstream_failed"
    assert subject.store.answer_states()[0]["count"] == 0, "and it is not credited"


# MARK: - The rules can move while a delayed request sleeps
#
# The delay is awaited before the step is chosen, which keeps selection and the response one
# synchronous block. But the *rule* was chosen before the sleep, so it has to be re-selected
# afterwards or a delayed flow answers from a definition that is no longer live.


def _replaceable(statuses):
    return {
        "id": "s",
        "mode": "replace",
        "delayMs": 60,
        "match": {"path": "/api/v1/orders/*"},
        "sequence": {"steps": [{"status": status} for status in statuses]},
    }


def _reload_with(subject, profile, *overrides):
    """Rewrite the active scenario's file and make the proxy read it — the only way a live rule
    changes now that nothing writes into a profile."""
    scenario_file(profile, "default", overrides)
    subject.store.reload_scenarios()


def _mid_flight(subject, disturb):
    async def scenario():
        flow = _flow()
        task = asyncio.create_task(subject.request(flow))
        await asyncio.sleep(0.01)  # let it reach the sleep
        disturb()
        await task
        return flow

    return asyncio.run(scenario())


def test_replacing_a_rule_during_its_delay_serves_the_replacement(hosts, profile):
    """Held across the sleep, the old rule answered 201 and then advanced the new rule's cursor, so
    the replacement's first step was never served at all."""
    subject = subject_with(profile, _replaceable([201, 202]))

    flow = _mid_flight(subject, lambda: _reload_with(subject, profile, _replaceable([501, 502])))
    assert flow.response.status_code == 501, "the live rule's first step"

    after = _flow()
    run_request(subject, after)
    assert after.response.status_code == 502


def test_removing_a_rule_during_its_delay_stops_it_answering(hosts, profile):
    subject = subject_with(profile, _replaceable([201, 202]))
    flow = _mid_flight(subject, lambda: _reload_with(subject, profile))
    assert flow.response is None, "a rule that no longer exists must not answer"


def test_switching_scenarios_during_a_delay_uses_the_new_scenario(hosts, profile):
    scenario_file(profile, "empty", [])
    subject = subject_with(profile, _replaceable([201, 202]))
    flow = _mid_flight(subject, lambda: subject.store.set_active("empty"))
    assert flow.response is None


def test_a_failed_advance_only_request_still_reaches_recent(hosts, profile):
    """A request no override answered can still move a sequence. If its upstream then fails, the
    cursor has changed with nothing in /recent to explain why."""
    subject = subject_with(profile, LIST_RULES[0])  # nothing answers the DELETE

    deletion = _flow(method="DELETE", path="/api/v1/items/b")
    run_request(subject, deletion)
    assert deletion.response is None
    subject.error(deletion)

    entry = subject.store.recent_list()[0]
    assert entry["advanced"] == ["ovr_list"]
    assert entry["status"] == 0


# MARK: - Crediting the rule that answered
#
# Counted where the answer is produced, not where it is recorded. Everything below is a case where
# recording-time counting gave the wrong answer: a rule credited for a response it never produced,
# or a response produced and never credited.


def _answers(subject):
    return {state["id"]: state["count"] for state in subject.store.answer_states()}


def test_a_replace_is_credited_once(hosts, profile):
    subject = subject_with(
        profile, {"id": "o", "mode": "replace", "status": 200, "match": {"path": "/api/v1/orders/*"}}
    )
    run_request(subject, _flow())
    assert _answers(subject) == {"o": 1}


def test_a_rule_that_matched_but_lost_is_never_credited(hosts, profile):
    """`find_override` returns only the most specific match, so a rule whose matcher fits the
    request may not be the rule that answered it."""
    subject = subject_with(
        profile,
        {"id": "broad", "mode": "replace", "status": 200, "match": {"path": "/api/v1/*"}},
        {"id": "narrow", "mode": "replace", "status": 201, "match": {"path": "/api/v1/orders/1"}},
    )
    run_request(subject, _flow())
    assert _answers(subject) == {"broad": 0, "narrow": 1}


def test_a_patch_is_not_credited_until_it_has_actually_merged(hosts, profile):
    """A patch that is selected has answered nothing yet — the upstream may turn out to be a
    stream, or not JSON, in which case the request is served by the real backend."""
    subject = subject_with(
        profile, {"id": "p", "mode": "patch", "match": {"path": "/api/v1/orders/*"}, "patch": {"extra": True}}
    )
    flow = _flow()
    run_request(subject, flow)
    assert _answers(subject) == {"p": 0}, "selected is not answered"

    flow.response = tutils.tresp(headers=((b"content-type", b"application/json"),), content=b'{"a": 1}')
    subject.response(flow)
    assert _answers(subject) == {"p": 1}
    assert _body(flow) == {"a": 1, "extra": True}


def test_a_skipped_patch_is_never_credited(hosts, profile):
    """`patchSkipped` means the real backend answered. Crediting it would report a mock in play for
    a screen that was served live — the precise thing an assertion exists to rule out."""
    subject = subject_with(
        profile, {"id": "p", "mode": "patch", "match": {"path": "/api/v1/orders/*"}, "patch": {"extra": True}}
    )
    flow = _flow()
    run_request(subject, flow)
    flow.response = tutils.tresp(headers=((b"content-type", b"text/html"),), content=b"<html>")
    subject.responseheaders(flow)
    subject.response(flow)
    assert flow.metadata["mock_patch_skipped"] == "not_json"
    assert _answers(subject) == {"p": 0}


def test_an_exhausted_error_is_credited_because_it_did_answer(hosts, profile):
    """Lyrebird's own 500 is still an answer from that rule, and the test that gets it should be
    told the mock was in play — it explains the 500."""
    subject = subject_with(
        profile,
        {
            "id": "seq",
            "mode": "replace",
            "match": {"path": "/api/v1/orders/*"},
            "sequence": {"steps": [{"status": 200}]},
        },
    )
    run_request(subject, _flow())
    overrun = _flow()
    run_request(subject, overrun)
    assert overrun.response.status_code == 500
    assert _answers(subject) == {"seq": 2}


def test_a_replace_whose_flow_dies_is_credited_and_recorded(hosts, profile):
    """The override produced the response; the client hanging up does not un-answer it. It must
    also reach /recent, or a rule shows answers with no traffic to account for them."""
    subject = subject_with(
        profile, {"id": "o", "mode": "replace", "status": 200, "match": {"path": "/api/v1/orders/*"}}
    )
    flow = _flow()
    run_request(subject, flow)
    subject.error(flow)
    assert _answers(subject) == {"o": 1}
    assert [entry["matched"] for entry in subject.store.recent_list()] == ["o"]


def test_a_replacement_installed_during_a_delay_is_the_rule_credited(hosts, profile):
    """The delayed path re-selects after the sleep. Crediting a slot captured before it would
    report an answer for the rule that was displaced and never served."""
    subject = subject_with(profile, _replaceable([201, 202]))
    flow = _mid_flight(subject, lambda: _reload_with(subject, profile, _replaceable([501, 502])))
    assert flow.response.status_code == 501
    assert _answers(subject) == {"s": 1}, "credited once, to the definition that actually answered"


def test_a_patch_landing_after_a_scenario_switch_credits_nobody(hosts, profile):
    """The whole reason the slot is captured rather than looked up by id: scenario B has its own
    rule under the same id, and it never saw this request."""
    shared = {"id": "shared", "mode": "patch", "match": {"path": "/api/v1/orders/*"}, "patch": {"a": 1}}
    scenario_file(profile, "other", [shared])
    subject = subject_with(profile, shared)
    flow = _flow()
    run_request(subject, flow)

    subject.store.set_active("other")

    flow.response = tutils.tresp(headers=((b"content-type", b"application/json"),), content=b'{"b": 2}')
    subject.response(flow)
    assert _answers(subject) == {"shared": 0}, "scenario B's rule never answered this request"


def test_a_patch_landing_after_its_rule_is_replaced_credits_nobody(hosts, profile):
    subject = subject_with(
        profile, {"id": "r", "mode": "patch", "match": {"path": "/api/v1/orders/*"}, "patch": {"a": 1}}
    )
    flow = _flow()
    run_request(subject, flow)
    _reload_with(
        subject, profile, {"id": "r", "mode": "patch", "match": {"path": "/api/v1/orders/*"}, "patch": {"a": 2}}
    )
    flow.response = tutils.tresp(headers=((b"content-type", b"application/json"),), content=b'{"b": 2}')
    subject.response(flow)
    assert _answers(subject) == {"r": 0}


def test_a_repeated_last_step_is_credited_like_any_other_answer(hosts, profile):
    """`repeatLast` answers from the rule, so each repeat is an answer — a test asserting the mock
    was in play must not stop counting the moment the sequence runs out of planned steps."""
    subject = _retry_subject(profile, "repeatLast")
    for _ in range(4):  # two planned steps, then two repeats of the last
        run_request(subject, _flow())
    assert _answers(subject) == {"ovr_retry": 4}


# MARK: - Health under a PAC that cannot be read


def test_health_reports_an_unreadable_pac_instead_of_dying(profile, monkeypatch):
    """The CLI reads "no health" as "no proxy": `up` would start a second proxy over a live
    proxy and `up` would start a second one. So `/health` must answer, saying the PAC is unproven
    rather than off."""
    import netproxy

    def boom(service):
        raise netproxy.NetworkSetupError("`networksetup -getautoproxyurl Wi-Fi` failed: 1")

    monkeypatch.setattr(netproxy, "active_service", lambda: ownership.ServiceRef("Wi-Fi", "en0"))
    monkeypatch.setattr(netproxy, "pac_status", boom)
    meta = asyncio.run(addon.Lyrebird()._meta())
    assert meta["proxyUp"] is True
    assert meta["intercepting"] is False
    assert "networksetup" in meta["pacError"]
    assert meta["service"] == "Wi-Fi"  # discovery succeeded; only the PAC read did not


def test_health_reports_a_pac_read_that_could_not_be_launched(profile, monkeypatch):
    """An OSError from the exec itself is the same claim as a failed one — the PAC is unread, not
    off. Returned as `intercepting: False` with no `pacError` it would read as "the PAC is off",
    which is the answer `up` and the menu bar act on."""
    import netproxy

    def cannot_launch():
        raise OSError("no such file or directory: networksetup")

    monkeypatch.setattr(netproxy, "active_service", cannot_launch)
    meta = asyncio.run(addon.Lyrebird()._meta())
    assert meta["intercepting"] is False
    assert "networksetup" in meta["pacError"]


def blocking_pac_status(monkeypatch, entered, release):
    """A `pac_status` that hangs the way a wedged `networksetup` does, with a failsafe.

    The 5s cap on the wait is what keeps a broken offload from hanging the whole suite: the test
    fails on its assertions instead. `expired` records whether the cap was what ended the wait,
    because a double that let go on its own proves nothing about the code under test.
    """
    import netproxy

    state = {"entries": 0, "expired": None}

    def blocked(service):
        state["entries"] += 1
        entered.set()
        state["expired"] = not release.wait(5)
        return ownership.Pac(url=ownership.our_url(config.CONTROL_PORT), enabled=True)

    monkeypatch.setattr(netproxy, "active_service", lambda: ownership.ServiceRef("Wi-Fi", "en0"))
    monkeypatch.setattr(netproxy, "pac_status", blocked)
    return state


def test_a_blocked_pac_read_does_not_stall_the_proxys_other_traffic(hosts, monkeypatch):
    """`/health` used to read the PAC on mitmproxy's own loop — the loop that serves traffic — so
    one wedged `networksetup` stopped everything until it returned. The deadline is lifted here on
    purpose: this pins the offload, and the bound has its own test below."""
    import control

    monkeypatch.setattr(addon, "_OBSERVE_DEADLINE", 30.0)
    entered, release = threading.Event(), threading.Event()
    state = blocking_pac_status(monkeypatch, entered, release)
    subject = addon.Lyrebird()
    app = control.make_app(subject.store, subject._meta)
    headers = {"Host": config.CONTROL_HOST_HEADER}

    async def main():
        async with TestClient(TestServer(app)) as client:
            health = asyncio.ensure_future(client.get("/__mock__/health", headers=headers))
            try:
                assert await asyncio.to_thread(entered.wait, 2), "the PAC read never started"
                recent = await asyncio.wait_for(client.get("/__mock__/recent", headers=headers), 2)
                assert recent.status == 200
                assert not health.done(), "health answered before the PAC read was released"
            finally:
                release.set()
            answered = await asyncio.wait_for(health, 5)
            return answered.status, await answered.json()

    status, body = asyncio.run(main())
    assert status == 200
    assert body["intercepting"] is True
    assert state["expired"] is False  # the double was released, not rescued by its own cap


def test_concurrent_health_polls_share_one_bounded_observation(hosts, monkeypatch):
    """Two facts in one run, because they are the same mechanism. The menu bar polls every 2s and
    the CLI every 1s, so a wedged `networksetup` must neither strand a worker thread per poll nor
    hold an answer back: the CLI reads a slow `/health` exactly as it reads a dead proxy, and the
    `up` starts a second proxy over a live one."""
    import control

    entered, release = threading.Event(), threading.Event()
    state = blocking_pac_status(monkeypatch, entered, release)
    subject = addon.Lyrebird()
    app = control.make_app(subject.store, subject._meta)
    headers = {"Host": config.CONTROL_HOST_HEADER}

    async def main():
        async with TestClient(TestServer(app)) as client:
            started = time.monotonic()
            try:
                responses = await asyncio.wait_for(
                    asyncio.gather(*(client.get("/__mock__/health", headers=headers) for _ in range(10))), 4
                )
                bodies = [await response.json() for response in responses]
                return time.monotonic() - started, [r.status for r in responses], bodies
            finally:
                release.set()

    elapsed, statuses, bodies = asyncio.run(main())
    assert statuses == [200] * 10
    assert elapsed < 3, "the bound did not hold: health waited for the wedged PAC read"
    for body in bodies:
        assert body["proxyUp"] is True
        assert body["intercepting"] is False  # unproven, not seen to be off
        assert body["pacError"] == "PAC read did not finish within 1.0s"
    assert state["entries"] == 1, "each poll started its own observation"


def test_the_addon_refuses_to_load_on_a_malformed_profile(profile):
    """The proxy is the thing that intercepts, so it is the thing that must not start on a profile
    it cannot read — a SystemExit here kills mitmdump at startup, which `up` reports."""
    (profile / "profile.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(SystemExit):
        addon.Lyrebird()


def _corrupt_journal():
    store = session.Session()
    store.ensure_root()
    store.journal_path.write_bytes(b"not json at all\xff")
    return store


def test_health_reports_an_unreadable_journal_without_denying_the_route(monkeypatch, hosts):
    """Where packets go is one fact and whether `down` can restore is another. A corrupt journal
    used to read as absent and vanish from health; falsifying `intercepting` over it would be the
    opposite mistake. The journal's state gets its own field."""
    _corrupt_journal()
    monkeypatch.setattr(netproxy, "active_service", lambda: ownership.ServiceRef("Wi-Fi", "en0"))
    monkeypatch.setattr(netproxy, "intercepting", lambda service, port: service == "Wi-Fi")

    service, intercepting, pac_error, journal_error = addon.Lyrebird()._observe()

    assert (service, intercepting, pac_error) == ("Wi-Fi", True, None)
    assert journal_error is not None
    meta = asyncio.run(_meta_of(addon.Lyrebird()))
    assert meta["journalError"] == journal_error
    assert meta["intercepting"] is True
    assert "session" not in meta


async def _meta_of(subject):
    return await subject._meta()


def test_health_forgets_a_journal_error_once_the_journal_is_fixed(monkeypatch, hosts):
    """Kept on the object, the error outlived the record it described: a later observation that
    failed on the PAC read repeated it. It is part of each observation instead."""
    store = _corrupt_journal()
    monkeypatch.setattr(netproxy, "active_service", lambda: ownership.ServiceRef("Wi-Fi", "en0"))
    monkeypatch.setattr(netproxy, "intercepting", lambda service, port: True)
    subject = addon.Lyrebird()
    assert subject._observe()[3] is not None

    store.journal_path.unlink()
    monkeypatch.setattr(
        netproxy, "intercepting", lambda service, port: (_ for _ in ()).throw(netproxy.NetworkSetupError("x"))
    )

    service, intercepting, pac_error, journal_error = subject._observe()
    assert (intercepting, pac_error, journal_error) == (False, "x", None)


def test_health_reads_the_journals_service_by_device_not_by_its_old_name(monkeypatch, hosts):
    """A rename that hands the old name to another device must not have this session's
    interception read off *that* device. The journal records name and device; the device is what
    survives, so resolution goes through it."""
    import procs
    from cli_doubles import FakeNetwork, FakePsutil, record, write_journal

    table = FakePsutil()
    monkeypatch.setattr(procs, "psutil", table)
    proxy = table.spawn_ref(config.CONTROL_PORT)
    ours = ownership.Pac(ownership.our_url(config.CONTROL_PORT), True)
    # The route stays on en0: this is a rename, not a move (a move is the next test's case).
    FakeNetwork({"Office Wi-Fi": ("en0", ours), "Wi-Fi": ("en1", ownership.Pac("", False))}, route="en0").install(
        monkeypatch
    )
    write_journal(record(proxy, service=ownership.ServiceRef("Wi-Fi", "en0")))

    service, intercepting, pac_error, journal_error = addon.Lyrebird()._observe()

    assert (service, intercepting) == ("Office Wi-Fi", True)
    assert (pac_error, journal_error) == (None, None)


def test_health_stops_claiming_interception_when_the_route_moved(monkeypatch, hosts):
    """Our PAC is still enabled on the journalled Wi-Fi; the default route now leaves over Ethernet,
    so nothing reaches the proxy. `intercepting: true` here was the app's one false claim after an
    undock, and `pacError` says where the route went."""
    import procs
    from cli_doubles import FakeNetwork, FakePsutil, record, write_journal

    table = FakePsutil()
    monkeypatch.setattr(procs, "psutil", table)
    proxy = table.spawn_ref(config.CONTROL_PORT)
    ours = ownership.Pac(ownership.our_url(config.CONTROL_PORT), True)
    FakeNetwork({"Wi-Fi": ("en0", ours), "Ethernet": ("en1", ownership.Pac("", False))}, route="en1").install(
        monkeypatch
    )
    write_journal(record(proxy, service=ownership.ServiceRef("Wi-Fi", "en0")))

    service, intercepting, pac_error, journal_error = addon.Lyrebird()._observe()

    assert service == "Wi-Fi" and intercepting is False and journal_error is None
    assert pac_error and "route moved to 'Ethernet'" in pac_error and "lyrebird down && lyrebird up" in pac_error


def test_health_reports_a_journalled_service_that_is_gone_as_unproven(monkeypatch, hosts):
    """Not "not intercepting": nobody read the PAC, and the field that says so is `pacError`."""
    import procs
    from cli_doubles import FakeNetwork, FakePsutil, record, write_journal

    table = FakePsutil()
    monkeypatch.setattr(procs, "psutil", table)
    proxy = table.spawn_ref(config.CONTROL_PORT)
    FakeNetwork({"Wi-Fi": ("en1", ownership.Pac("", False))}, route="en1").install(monkeypatch)
    write_journal(record(proxy, service=ownership.ServiceRef("Wi-Fi", "en0")))

    service, intercepting, pac_error, journal_error = addon.Lyrebird()._observe()

    assert intercepting is False and pac_error is not None and journal_error is None
    assert service is None, "the last known name, and there has never been one"


def test_health_reports_an_observation_that_overran_as_an_unread_pac(monkeypatch, hosts):
    """The CLI reads "no health" as "no proxy", so `/health` answers late-or-not-at-all only about
    the PAC: unproven, never seen to be off."""
    import procs
    from cli_doubles import FakeNetwork, FakePsutil

    monkeypatch.setattr(procs, "psutil", FakePsutil())
    FakeNetwork().install(monkeypatch)
    monkeypatch.setattr(addon, "_OBSERVE_DEADLINE", 0.001)

    def never(service):
        time.sleep(5)
        raise AssertionError("unreachable")

    monkeypatch.setattr(netproxy, "pac_status", never)
    meta = asyncio.run(addon.Lyrebird()._meta())
    assert meta["intercepting"] is False
    assert "did not finish" in meta["pacError"]


def test_health_caches_healthy_observation_within_ttl_and_never_caches_unhealthy(monkeypatch, hosts):
    """Healthy observations are reused across parallel `/health` polls within `_OBSERVE_TTL`, while
    unhealthy (`intercepting=False` or errors) are never cached so `up` sees PAC installation and
    recovery immediately."""
    calls = {"count": 0}
    state = {"intercepting": False, "pac_error": None, "journal_error": None}
    clock = {"now": 100.0}

    subject = addon.Lyrebird()

    def fake_observe():
        calls["count"] += 1
        return ("Wi-Fi", state["intercepting"], state["pac_error"], state["journal_error"])

    monkeypatch.setattr(subject, "_observe", fake_observe)
    monkeypatch.setattr(addon.time, "monotonic", lambda: clock["now"])

    # Unhealthy (`intercepting=False`) is never cached: two back-to-back calls observe twice.
    assert asyncio.run(subject._meta())["intercepting"] is False
    state["intercepting"] = True
    assert asyncio.run(subject._meta())["intercepting"] is True
    assert calls["count"] == 2

    # Healthy observation IS cached within `_OBSERVE_TTL`.
    clock["now"] += addon._OBSERVE_TTL / 2
    assert asyncio.run(subject._meta())["intercepting"] is True
    assert calls["count"] == 2

    # `fresh=True` bypasses the healthy TTL cache immediately (e.g. `_final_look` catching a
    # journal corruption written right after an earlier healthy poll) and clears the cache.
    state["journal_error"] = "corrupt session.json"
    fresh_meta = asyncio.run(subject._meta(fresh=True))
    assert fresh_meta["journalError"] == "corrupt session.json"
    assert calls["count"] == 3
    # Subsequent non-fresh poll re-observes because the unhealthy reading was not cached.
    state["journal_error"] = None
    assert asyncio.run(subject._meta())["intercepting"] is True
    assert calls["count"] == 4

    # Once TTL expires, the next poll observes again; an error clears the cache immediately.
    clock["now"] += addon._OBSERVE_TTL
    state["intercepting"] = False
    state["pac_error"] = "networksetup failed"
    meta = asyncio.run(subject._meta())
    assert meta["intercepting"] is False and meta["pacError"] == "networksetup failed"
    assert calls["count"] == 5

    # Recovery after an error is immediate (errors are not cached).
    state["intercepting"] = True
    state["pac_error"] = None
    assert asyncio.run(subject._meta())["intercepting"] is True
    assert calls["count"] == 6


# MARK: - Per-simulator attribution and unattributed passthrough


def test_two_simulators_get_different_answers_and_isolated_evidence(hosts, profile):
    scenario_file(
        profile,
        "scen-a",
        [{"id": "ovr_shared", "mode": "replace", "status": 200, "match": {"path": "/api/item"}, "body": {"who": "A"}}],
    )
    scenario_file(
        profile,
        "scen-b",
        [{"id": "ovr_shared", "mode": "replace", "status": 503, "match": {"path": "/api/item"}, "body": {"who": "B"}}],
    )
    attributor = _StubAttributor({("127.0.0.1", 50001): "SIM-A", ("127.0.0.1", 50002): "SIM-B"})
    subject = addon.Lyrebird(attributor=attributor)
    subject.store.attach_device("SIM-A", "iPhone A", "scen-a")
    subject.store.attach_device("SIM-B", "iPhone B", "scen-b")

    flow_a = _flow(path="/api/item")
    flow_a.client_conn.peername = ("127.0.0.1", 50001)
    flow_b = _flow(path="/api/item")
    flow_b.client_conn.peername = ("127.0.0.1", 50002)

    run_request(subject, flow_a)
    subject.response(flow_a)

    assert flow_a.response.status_code == 200
    assert json.loads(flow_a.response.get_text()) == {"who": "A"}
    assert subject.store.answer_states("SIM-A")[0]["count"] == 1
    assert subject.store.answer_states("SIM-B")[0]["count"] == 0, "traffic from A must never credit B"

    run_request(subject, flow_b)
    subject.response(flow_b)

    assert flow_b.response.status_code == 503
    assert json.loads(flow_b.response.get_text()) == {"who": "B"}
    assert subject.store.answer_states("SIM-B")[0]["count"] == 1
    assert [e["simulator"] for e in subject.store.recent_list()] == ["SIM-B", "SIM-A"]


def test_unattributed_https_is_blind_tunnelled_and_recorded_for_intercepted_hosts(hosts, profile):
    """Mac tools and unattached simulators do not trust Lyrebird's CA, so their HTTPS connections
    must be blind-tunnelled via `ignore_connection = True` rather than decrypted and passed through."""
    from types import SimpleNamespace

    subject = addon.Lyrebird(attributor=_StubAttributor({("127.0.0.1", 50001): "SIM-A"}))
    subject.store.attach_device("SIM-A", "iPhone A")

    # Mac host connection targeting an intercepted host: blind-tunnelled and visible in `recent`.
    host_client = tflow.tclient_conn()
    host_client.peername = ("127.0.0.1", 59999)
    host_hello = SimpleNamespace(
        context=SimpleNamespace(client=host_client),
        client_hello=SimpleNamespace(sni="api.example.com"),
        ignore_connection=False,
    )
    subject.tls_clienthello(host_hello)
    assert host_hello.ignore_connection is True
    recent = subject.store.recent_list()
    assert len(recent) == 1
    assert recent[0]["method"] == "CONNECT"
    assert recent[0]["host"] == "api.example.com"
    assert recent[0]["simulator"] is None
    assert recent[0]["unattributed"] == "not_attached_simulator"

    # Attached simulator connection: NOT ignored (decrypted and mocked).
    sim_client = tflow.tclient_conn()
    sim_client.peername = ("127.0.0.1", 50001)
    sim_hello = SimpleNamespace(
        context=SimpleNamespace(client=sim_client),
        client_hello=SimpleNamespace(sni="api.example.com"),
        ignore_connection=False,
    )
    subject.tls_clienthello(sim_hello)
    assert sim_hello.ignore_connection is False


def test_unattributed_http_passes_through_without_answering_or_crediting(hosts, profile):
    scenario_file(
        profile,
        "default",
        [{"id": "ovr_a", "mode": "replace", "status": 500, "match": {"path": "/api/item"}, "body": {"mock": True}}],
    )
    subject = addon.Lyrebird(attributor=_StubAttributor(None))
    subject.store.attach_device("SIM-A", "iPhone A")

    flow = _flow(path="/api/item")
    run_request(subject, flow)
    assert flow.response is None, "unattributed traffic must pass through untouched"
    assert subject.store.answer_states("SIM-A")[0]["count"] == 0

    flow.response = tutils.tresp(status_code=200)
    subject.response(flow)
    entry = subject.store.recent_list()[0]
    assert entry["simulator"] is None
    assert entry["matched"] is None
    assert entry["unattributed"] == "not_attached_simulator"


def test_detaching_a_device_during_a_delay_passes_through_untouched(hosts, profile, monkeypatch):
    scenario_file(
        profile,
        "default",
        [{"id": "slow", "mode": "replace", "status": 500, "delayMs": 100, "match": {"path": "/api/slow"}}],
    )
    subject = addon.Lyrebird(attributor=_StubAttributor("SIM-A"))
    subject.store.attach_device("SIM-A", "iPhone A")

    async def detach_during_sleep(_seconds):
        subject.store.detach_device("SIM-A")

    monkeypatch.setattr(asyncio, "sleep", detach_during_sleep)
    flow = _flow(path="/api/slow")
    run_request(subject, flow)
    assert flow.response is None
    assert flow.metadata["mock_unattributed"] == "detached"


def test_attribution_exception_fails_safe_to_blind_tunnel_on_tls(hosts, profile):
    """Any exception inside attribution must fail safe to `ignore_connection = True` so Mac and
    unattached traffic is never decrypted or broken by a lookup error."""
    from types import SimpleNamespace

    class BoomAttributor(attribution.Attributor):
        def resolve(self, client_addr, proxy_addr, attached_udids):
            raise RuntimeError("kernel exploded")

    subject = addon.Lyrebird(attributor=BoomAttributor())
    subject.store.attach_device("SIM-A", "iPhone A")

    client = tflow.tclient_conn()
    client.peername = ("127.0.0.1", 59998)
    hello = SimpleNamespace(
        context=SimpleNamespace(client=client),
        client_hello=SimpleNamespace(sni="api.example.com"),
        ignore_connection=False,
    )
    subject.tls_clienthello(hello)
    assert hello.ignore_connection is True
    assert subject.store.recent_list()[0]["unattributed"] == "lookup_error"


def test_pending_patch_is_skipped_when_device_detaches_before_response(hosts, profile):
    """If a simulator detaches while an upstream response for a patch rule is in flight, the
    detached app must receive the unmodified upstream response."""
    scenario_file(
        profile,
        "default",
        [{"id": "p", "mode": "patch", "match": {"path": "/api/item"}, "patch": {"injected": True}}],
    )
    subject = addon.Lyrebird(attributor=_StubAttributor("SIM-A"))
    subject.store.attach_device("SIM-A", "iPhone A")

    flow = _flow(path="/api/item")
    run_request(subject, flow)
    subject.store.detach_device("SIM-A")

    flow.response = tutils.tresp(headers=((b"content-type", b"application/json"),), content=b'{"real": true}')
    subject.response(flow)

    assert json.loads(flow.response.get_text()) == {"real": True}
    entry = subject.store.recent_list()[0]
    assert entry["matched"] is None
    assert entry["patchSkipped"] == "detached"


def test_failed_unattributed_http_request_is_recorded_in_recent(hosts, profile):
    """An unattributed HTTP request whose upstream fails before a response must still appear in
    `/recent` with its unattributed reason so missing mocks can be diagnosed."""
    subject = addon.Lyrebird(attributor=_StubAttributor(None))
    subject.store.attach_device("SIM-A", "iPhone A")

    flow = _flow(path="/api/item")
    run_request(subject, flow)
    subject.error(flow)

    entry = subject.store.recent_list()[0]
    assert entry["status"] == 0
    assert entry["simulator"] is None
    assert entry["unattributed"] == "not_attached_simulator"


def test_pending_patch_is_skipped_when_same_udid_detaches_and_reattaches(hosts, profile):
    """Finding #9 (patch): detaching SIM-A and reattaching the same UDID with an empty scenario
    while upstream is in flight must not apply the old attachment's patch."""
    scenario_file(
        profile,
        "default",
        [{"id": "p", "mode": "patch", "match": {"path": "/api/item"}, "patch": {"injected": True}}],
    )
    scenario_file(profile, "empty", [])
    subject = addon.Lyrebird(attributor=_StubAttributor("SIM-A"))
    subject.store.attach_device("SIM-A", "iPhone A", "default")

    flow = _flow(path="/api/item")
    run_request(subject, flow)
    subject.store.detach_device("SIM-A")
    subject.store.attach_device("SIM-A", "iPhone A", "empty")

    flow.response = tutils.tresp(headers=((b"content-type", b"application/json"),), content=b'{"real": true}')
    subject.response(flow)

    assert json.loads(flow.response.get_text()) == {"real": True}
    entry = subject.store.recent_list()[0]
    assert entry["matched"] is None
    assert entry["patchSkipped"] == "detached"


def test_delayed_request_passes_through_when_same_udid_detaches_and_reattaches(hosts, profile):
    """Finding #9 (delay): detaching SIM-A and reattaching the same UDID while a delayed request
    is sleeping must not serve from the new attachment."""
    scenario_file(
        profile,
        "default",
        [
            {
                "id": "slow",
                "mode": "replace",
                "status": 503,
                "delayMs": 100,
                "match": {"path": "/api/v1/orders/1"},
                "body": {"stale": True},
            }
        ],
    )
    scenario_file(
        profile,
        "other",
        [
            {
                "id": "fresh",
                "mode": "replace",
                "status": 201,
                "match": {"path": "/api/v1/orders/1"},
                "body": {"fresh": True},
            }
        ],
    )
    subject = addon.Lyrebird(attributor=_StubAttributor("SIM-A"))
    subject.store.attach_device("SIM-A", "iPhone A", "default")

    def detach_and_reattach():
        subject.store.detach_device("SIM-A")
        subject.store.attach_device("SIM-A", "iPhone A", "other")

    flow = _mid_flight(subject, detach_and_reattach)

    assert flow.response is None
    assert flow.metadata["mock_simulator"] is None
    assert flow.metadata["mock_unattributed"] == "detached"
