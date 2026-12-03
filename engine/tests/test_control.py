"""The control API's browser-facing boundary.

The API is unauthenticated and loopback-only. That alone does not protect it: any web page you
visit can send cross-origin requests to 127.0.0.1, and DNS rebinding can make a hostile origin
look same-origin. These tests pin the three checks that close that gap.
"""

import asyncio
import json
import socket
import urllib.error
import urllib.parse
import urllib.request

import pytest
from aiohttp.test_utils import TestClient, TestServer

import api
import config
import control
import store


async def _meta():
    """The stand-in for `addon.Lyrebird._meta`. Async because the real one observes the network in
    a worker thread and therefore suspends — a sync double would hide every ordering bug that
    suspension can cause."""
    return {"proxyUp": True}


def _store_with_device(udid="SIM-1", name="iPhone 17 Pro"):
    subject = store.Store()
    subject.attach_device(udid, name)
    return subject


def call(
    profile, method, path, *, headers=None, json_body=None, raw_body=None, content_type=None, prepare=None, attach=True
):
    """One request against a fresh control app on a throwaway profile.

    TestClient is already an async context manager, so there is no start/close bookkeeping to
    repeat per test. Returns (status, headers, parsed-body-or-None).
    """
    (profile / "profile.json").write_text('{"hosts": []}', encoding="utf-8")
    config.reload_profile()
    subject = _store_with_device() if attach else store.Store()
    if prepare is not None:
        prepare(subject)  # the store is built in here, so a test that needs live state seeds it here
    app = control.make_app(subject, _meta)

    sent = {"Host": config.CONTROL_HOST_HEADER, **(headers or {})}
    body = raw_body if raw_body is not None else (json.dumps(json_body) if json_body is not None else None)
    if body is not None and content_type is not False:
        sent.setdefault("Content-Type", content_type or "application/json")

    async def main():
        async with TestClient(TestServer(app)) as client:
            response = await client.request(method, path, data=body, headers=sent)
            try:
                parsed = await response.json()
            except Exception:  # noqa: BLE001 — some responses are not JSON, which is fine here
                parsed = None
            return response.status, dict(response.headers), parsed

    return asyncio.run(main())


# MARK: - The browser-facing guard


def test_cross_origin_text_plain_post_is_refused(profile):
    """aiohttp's request.json() ignores Content-Type, so without this check a plain form post —
    which needs no CORS preflight — would reach the API."""
    status, _, _ = call(
        profile, "POST", "/__mock__/scenarios/reload", json_body={"use": "evil"}, content_type="text/plain"
    )
    assert status == 415


def test_cross_origin_json_post_is_refused(profile):
    status, _, _ = call(
        profile,
        "POST",
        "/__mock__/scenarios/reload",
        json_body={"use": "evil"},
        headers={"Origin": "https://attacker.test"},
    )
    assert status == 403


def test_unknown_host_header_is_refused(profile):
    """Blocks DNS rebinding: the attacker controls the hostname, not the Host we accept."""
    status, _, _ = call(profile, "GET", "/__mock__/health", headers={"Host": "attacker.test"})
    assert status == 421


def test_same_origin_json_post_is_allowed(profile):
    status, _, _ = call(
        profile,
        "POST",
        "/__mock__/scenarios/reload",
        json_body={},
        headers={"Origin": f"http://{config.CONTROL_HOST_HEADER}"},
    )
    assert status == 200


def test_bodyless_mutation_needs_no_content_type(profile):
    """A bodyless DELETE carries no Content-Type; the guard must not demand one."""
    status, _, _ = call(profile, "DELETE", "/__mock__/recent")
    assert status == 200


def test_the_control_server_serves_no_pages(profile):
    """The dashboard is gone; the root and its old assets must not come back as anything."""
    for path in ("/", "/app.js", "/styles.css"):
        status, _, _ = call(profile, "GET", path)
        assert status == 404, path


# MARK: - Which profile the call means
#
# One proxy holds the control port. A CLI run with `--profile B` while profile A is running used to
# reach A and be told everything worked, so the operator watched an unchanged profile B and looked
# for the bug in their rule. The header says which profile the caller means; the API refuses to act
# for any other one.

_FOREIGN = {"X-Lyrebird-Profile": "deadbeefcafe"}


def test_a_call_naming_the_running_profile_is_served(profile):
    status, _, _ = call(
        profile, "GET", "/__mock__/overrides", headers={"X-Lyrebird-Profile": config.PROFILE_FINGERPRINT}
    )
    assert status == 200


def test_a_call_naming_another_profile_is_refused_and_changes_nothing(profile):
    """The failure this closes: `lyrebird --profile B use …` reported the switch while the proxy it
    reached was profile A's, which is what the port actually belongs to."""
    (profile / "profile.json").write_text('{"hosts": []}', encoding="utf-8")
    (profile / "scenarios" / "other.json").write_text(json.dumps({"overrides": []}), encoding="utf-8")
    config.reload_profile()
    app = control.make_app(_store_with_device(), _meta)

    async def main():
        async with TestClient(TestServer(app)) as client:
            switched = await client.put(
                "/__mock__/scenarios/active",
                data=json.dumps({"name": "other"}),
                headers={"Host": config.CONTROL_HOST_HEADER, "Content-Type": "application/json", **_FOREIGN},
            )
            health = await client.get("/__mock__/health", headers={"Host": config.CONTROL_HOST_HEADER})
            return switched.status, await switched.json(), await health.json()

    status, body, health = asyncio.run(main())
    assert status == 409
    assert body["error"] == "profile_mismatch"
    assert body["running"] == config.PROFILE_FINGERPRINT
    assert body["requested"] == "deadbeefcafe"
    assert health["activeScenario"] == "default", "a refused switch must leave the proxy where it was"


def test_a_read_naming_another_profile_is_refused_too(profile):
    """A read answered from the wrong profile is not harmless: it reports a stranger's scenarios and
    counters as yours, which is how you conclude a rule is missing that was never installed here."""
    status, _, body = call(profile, "GET", "/__mock__/overrides", headers=_FOREIGN)
    assert status == 409 and body["error"] == "profile_mismatch"


def test_a_bodyless_delete_naming_another_profile_is_refused(profile):
    """`DELETE /recent` carries no body — so it must not reach the handler through the gap left by a
    check that only looks at requests with one."""
    status, _, body = call(profile, "DELETE", "/__mock__/recent", headers=_FOREIGN)
    assert status == 409 and body["error"] == "profile_mismatch"


def test_health_answers_a_call_naming_another_profile(profile):
    """Health is how a caller finds out *which* profile holds the port — `down` restores the network
    whatever is running, and scoping the one endpoint that reports the running profile would break
    exactly the recovery that matters after a crash."""
    status, _, body = call(profile, "GET", "/__mock__/health", headers=_FOREIGN)
    assert status == 200 and body["ok"] is True


def test_the_pac_answers_a_call_naming_another_profile(profile):
    """macOS fetches the PAC and knows nothing about profiles; a 409 here would take the Mac's
    routing down."""
    status, _, _ = call(profile, "GET", "/proxy.pac", headers=_FOREIGN)
    assert status == 200


def test_an_empty_profile_header_is_a_mismatch_not_an_absence(profile):
    """`X-Lyrebird-Profile:` with nothing after it named nobody, and a truthiness check read that as
    "no header" — so a bodyless DELETE reached the handler. Empty is a value, and it is not ours."""
    status, _, body = call(profile, "DELETE", "/__mock__/recent", headers={"X-Lyrebird-Profile": ""})
    assert status == 409 and body["error"] == "profile_mismatch"


def test_the_profile_header_name_is_matched_case_insensitively(profile):
    """HTTP header names are case-insensitive; a client that lower-cases them must still be scoped,
    and one that names the running profile that way must still be served."""
    status, _, _ = call(
        profile, "GET", "/__mock__/overrides", headers={"x-lyrebird-profile": config.PROFILE_FINGERPRINT}
    )
    assert status == 200
    status, _, body = call(profile, "GET", "/__mock__/overrides", headers={"x-lyrebird-profile": "deadbeefcafe"})
    assert status == 409 and body["error"] == "profile_mismatch"


def test_a_call_that_names_no_profile_is_served(profile):
    """The header is a scoping declaration, not a credential: curl, the menu bar and an older CLI
    send nothing, and refusing them would break clients this change is not about."""
    status, _, _ = call(profile, "GET", "/__mock__/overrides")
    assert status == 200


# MARK: - Names that become paths


def test_traversal_in_a_scenario_name_is_rejected(profile):
    status, _, body = call(profile, "PUT", "/__mock__/scenarios/active", json_body={"name": "../../ESCAPED"})
    assert status == 400
    assert body["error"] == "invalid_name"


def test_missing_scenario_name_is_a_bad_request(profile):
    status, _, body = call(profile, "PUT", "/__mock__/scenarios/active", json_body={})
    assert status == 400 and body["error"] == "name_required"


def test_unknown_scenario_is_not_found(profile):
    status, _, body = call(profile, "PUT", "/__mock__/scenarios/active", json_body={"name": "nope"})
    assert status == 404 and body["error"] == "unknown_scenario"
    # The CLI prints `detail` when there is one and the slug otherwise, so without this the
    # operator is told "unknown_scenario" — the category, not the mistake.
    assert body["detail"] == "no scenario named 'nope' in this profile"


def test_health_reports_a_scenario_that_did_not_load_whole(profile):
    """`scenarios` cannot carry this: a scenario whose invalid overrides were dropped is listed
    there exactly like one that loaded whole. `up --use NAME` refuses to relaunch the app on the
    strength of this, so it has to reach the CLI — keyed by scenario, and once per problem."""
    (profile / "scenarios" / "orders-outage.json").write_text(
        json.dumps(
            {
                "name": "orders-outage",
                "overrides": [
                    {"match": {"method": "GET", "path": "/api/v1/orders/*"}, "mode": "replace", "status": 500},
                    {"match": {"method": "GET", "path": "/api/v1/x"}, "mode": "replace", "statsu": 500},
                    {"match": {"method": "GET", "path": "/api/v1/y"}, "mode": "replace", "sttaus": 500},
                ],
            }
        ),
        encoding="utf-8",
    )

    status, _, body = call(profile, "GET", "/__mock__/health")

    assert status == 200
    assert "orders-outage" in body["scenarios"], "it loaded, which is exactly the trap"
    assert len(body["loadProblems"]) == 2, "one entry per problem, not per file"
    assert body["scenariosNotWhole"] == {"orders-outage": body["loadProblems"]}


def test_health_does_not_blame_a_scenario_for_a_file_merely_named_after_it(profile):
    """The reason the answer is keyed by scenario rather than read out of the strings. This file's
    name is rejected, so no scenario is reported against it — but the diagnostic it leaves behind
    begins exactly like one about `orders-outage`, whose own file is perfectly good."""
    good = {
        "name": "orders-outage",
        "overrides": [{"match": {"method": "GET", "path": "/api/v1/orders/*"}, "mode": "replace", "status": 500}],
    }
    (profile / "scenarios" / "orders-outage.json").write_text(json.dumps(good), encoding="utf-8")
    (profile / "scenarios" / "orders-outage.json: backup.json").write_text("{", encoding="utf-8")

    status, _, body = call(profile, "GET", "/__mock__/health")

    assert status == 200
    assert body["loadProblems"] and body["loadProblems"][0].startswith("skipped orders-outage.json: backup.json:"), (
        "the trap, verbatim"
    )
    assert body["scenariosNotWhole"] == {}, "orders-outage loaded whole and must not be blamed"


def test_health_forgets_a_scenario_once_the_file_is_fixed_and_reloaded(profile):
    """The recovery path. A malformed `orders-outage.json` is how the entry gets there; fixing the
    file and reloading is what an operator does about it, and the point of doing it is that
    `up --use orders-outage` stops refusing. An entry left behind would go on refusing to launch
    the app over a file that no longer decides anything."""
    (profile / "scenarios" / "orders-outage.json").write_text("{ not json", encoding="utf-8")

    def fix_the_file_and_reload(subject):
        assert subject.scenarios_not_whole["orders-outage"], "the malformed file was recorded"
        (profile / "scenarios" / "orders-outage.json").write_text(json.dumps({"overrides": []}), encoding="utf-8")
        subject.reload_scenarios()

    status, _, body = call(profile, "GET", "/__mock__/health", prepare=fix_the_file_and_reload)

    assert status == 200
    # Empty is what the CLI reads: `up --use orders-outage` finds no problems and goes on to relaunch.
    assert body["scenariosNotWhole"] == {}
    assert "orders-outage" in body["scenarios"]


def test_health_reports_scenario_files_changed_since_the_read(profile):
    """Every command described the loaded rules as the file; `status` reads this field to say
    otherwise. Empty right after the read, the file's label once it changed."""
    file = profile / "scenarios" / "orders-outage.json"
    file.write_text(json.dumps({"overrides": []}), encoding="utf-8")

    def edit_the_file(subject):
        assert subject.stale_files() == []
        file.write_text(json.dumps({"overrides": [], "notes": "edited"}), encoding="utf-8")

    status, _, body = call(profile, "GET", "/__mock__/health", prepare=edit_the_file)

    assert status == 200
    assert body["staleScenarioFiles"] == ["orders-outage.json"]


def test_health_reports_no_load_problems_when_every_scenario_loaded(profile):
    """The other half: empty is a real answer, and the CLI treats it as one."""
    status, _, body = call(profile, "GET", "/__mock__/health")
    assert status == 200
    assert body["loadProblems"] == [] and body["scenariosNotWhole"] == {}


def test_health_names_the_scenario_its_counts_come_from(profile):
    """A store whose active scenario has gone heals to `default` the moment anything reads it. The
    runtime views are read before the name now, so one snapshot cannot say `activeScenario: gone`
    beside counts and sequences that belong to `default`."""

    def orphan(subject):
        subject.devices["SIM-1"].active_name = "gone"

    _, _, body = call(profile, "GET", "/__mock__/health", prepare=orphan)

    assert body["activeScenario"] == "default"
    assert body["overrideCount"] == 0 and body["sequences"] == [] and body["answers"] == []


# MARK: - What /health may disclose


def test_health_does_not_leak_the_configured_host_list(profile):
    """The host list is private data belonging to whoever wrote the profile, and no client needs
    it — so no health field may carry it."""
    _, _, body = call(profile, "GET", "/__mock__/health")
    assert not [key for key in body if "host" in key.lower()]


def test_malformed_json_says_so(profile):
    """Returning {} instead reported the next problem it caused ("name_required") rather than the
    real one, sending the caller to look in the wrong place."""
    status, _, body = call(profile, "POST", "/__mock__/scenarios/reload", raw_body="{not json")
    assert status == 400
    assert "malformed" in body["detail"].lower()


def test_a_non_object_body_says_so(profile):
    status, _, body = call(profile, "POST", "/__mock__/scenarios/reload", raw_body="[1,2,3]")
    assert status == 400
    assert "object" in body["detail"].lower()


# MARK: - Sequences

SEQ_SCENARIO = {
    "name": "default",
    "overrides": [
        {
            "id": "ovr_seq",
            "mode": "replace",
            "match": {"path": "/api/items"},
            "sequence": {"steps": [{"status": 201}, {"status": 202}]},
        }
    ],
}


def seed(profile):
    """A scenario on disk, because `call` builds a fresh Store that loads from the profile."""
    (profile / "scenarios").mkdir(parents=True, exist_ok=True)
    (profile / "scenarios" / "default.json").write_text(json.dumps(SEQ_SCENARIO), encoding="utf-8")


def test_health_reports_live_sequence_state(profile):
    seed(profile)
    status, _, body = call(profile, "GET", "/__mock__/health")
    assert status == 200
    assert [state["id"] for state in body["sequences"]] == ["ovr_seq"]
    assert body["sequences"][0]["nextStep"] == 1


def test_health_reports_an_empty_list_when_nothing_is_sequenced(profile):
    status, _, body = call(profile, "GET", "/__mock__/health")
    assert body["sequences"] == []


OTHER_SCENARIO = {
    "name": "other",
    "overrides": [
        {
            "id": "ovr_other",
            "mode": "replace",
            "match": {"path": "/api/other"},
            "sequence": {"steps": [{"status": 204}]},
        }
    ],
}


def test_health_reads_the_store_after_the_meta_await_and_not_across_it(profile):
    """`meta_provider` suspends — it observes the network off this loop — so a scenario switch can
    land inside that await. Reading the store first paired the outgoing scenario's counters with
    the incoming scenario's meta: a snapshot describing no moment that ever existed."""
    (profile / "profile.json").write_text('{"hosts": []}', encoding="utf-8")
    (profile / "scenarios").mkdir(parents=True, exist_ok=True)
    (profile / "scenarios" / "default.json").write_text(json.dumps(SEQ_SCENARIO), encoding="utf-8")
    (profile / "scenarios" / "other.json").write_text(json.dumps(OTHER_SCENARIO), encoding="utf-8")
    config.reload_profile()
    subject = _store_with_device()

    async def switch_while_awaited():
        await asyncio.sleep(0)  # the suspension the real provider has
        subject.set_active("other")
        return {"proxyUp": True}

    app = control.make_app(subject, switch_while_awaited)

    async def main():
        async with TestClient(TestServer(app)) as client:
            response = await client.get("/__mock__/health", headers={"Host": config.CONTROL_HOST_HEADER})
            return await response.json()

    body = asyncio.run(main())
    assert body["activeScenario"] == "other"
    assert [state["id"] for state in body["sequences"]] == ["ovr_other"]
    assert [state["id"] for state in body["answers"]] == ["ovr_other"]


def test_reset_reports_what_it_rewound(profile):
    seed(profile)
    status, _, body = call(profile, "POST", "/__mock__/reset", json_body={})
    assert status == 200
    assert list(body["reset"]) == ["ovr_seq"]


def test_resetting_an_unknown_rule_is_a_404(profile):
    """Not a 200 with an empty result: a typo must not look like a successful rewind."""
    seed(profile)
    status, _, body = call(profile, "POST", "/__mock__/reset", json_body={"id": "nope"})
    assert status == 404
    assert body["error"] == "unknown_override"


def test_a_non_string_reset_id_is_a_bad_request_not_a_crash(profile):
    """A list would reach a dict lookup and raise TypeError, which `_guard` does not translate — it
    catches ValueError — so this would otherwise surface as a 500 describing nothing."""
    seed(profile)
    status, _, body = call(profile, "POST", "/__mock__/reset", json_body={"id": []})
    assert status == 400
    assert body["error"] == "id_must_be_a_non_empty_string"


def test_reset_is_still_behind_the_content_type_guard(profile):
    seed(profile)
    status, _, _ = call(profile, "POST", "/__mock__/reset", raw_body="{}", content_type="text/plain")
    assert status == 415


# MARK: - Answer evidence


def test_health_reports_answer_counts_per_rule(profile):
    status, _, body = call(profile, "GET", "/__mock__/health")
    assert status == 200
    assert body["answers"] == [], "an empty scenario has no rules to report on"


def test_health_carries_a_rules_answer_count_over_the_wire(profile):
    """The store and addon tests prove the count is right; this proves it survives to the HTTP
    boundary, which is the only place `assert-answered` can read it from."""
    seed(profile)
    status, _, body = call(profile, "GET", "/__mock__/health", prepare=lambda s: store.credit(s.answer_slot("ovr_seq")))
    assert status == 200
    assert body["answers"] == [{"id": "ovr_seq", "active": True, "count": 1, "runId": body["sequences"][0]["runId"]}], (
        "with the run it was counted in, which is what binds an assertion to a reset boundary"
    )


def test_the_reset_route_stays_behind_the_guard(profile):
    """A new route is a new way in. `_guard` is global, and this pins that it stays that way."""
    status, _, body = call(profile, "POST", "/__mock__/reset", headers={"Host": "evil.example.com"}, json_body={})
    assert status == 421
    assert body["error"] == "bad_host"


# MARK: - The rules snapshot
#
# One read that hands a client everything a rules window shows: the rules as stored, the engine's
# own description of what each answers with, and the runtime state each has. The point of the
# description travelling with the rule is that no client has to re-derive step inheritance, the
# exhaustion default or the wire encoding of a body — a client that did would drift, silently, and
# describe behaviour this engine no longer has.

RULES_SCENARIO = {
    "name": "default",
    "overrides": [
        {
            "id": "ovr_orders",
            "mode": "replace",
            "match": {"method": "GET", "path": "/api/v1/orders"},
            "status": 200,
            "body": {"orders": []},
        },
        {
            "id": "ovr_flags",
            "mode": "patch",
            "match": {"method": "GET", "path": "/api/v1/features"},
            "patch": {"checkout_v2": True},
        },
        {
            "id": "ovr_seq",
            "mode": "replace",
            "match": {"path": "/api/v1/items"},
            "sequence": {"steps": [{"status": 201}, {"status": 202}]},
        },
    ],
}


def seed_rules(profile):
    (profile / "scenarios").mkdir(parents=True, exist_ok=True)
    (profile / "scenarios" / "default.json").write_text(json.dumps(RULES_SCENARIO), encoding="utf-8")


def test_the_rules_route_stays_behind_the_guard(profile):
    """A new route is a new way in, and this one reads a whole scenario — every rule, every saved
    body. `_guard` is global; this pins that the route did not arrive outside it."""
    seed_rules(profile)
    status, _, body = call(profile, "GET", "/__mock__/rules", headers={"Host": "evil.example.com"})
    assert status == 421 and body["error"] == "bad_host"
    status, _, body = call(profile, "GET", "/__mock__/rules", headers={"Origin": "https://attacker.test"})
    assert status == 403 and body["error"] == "cross_origin_denied"
    status, _, body = call(profile, "GET", "/__mock__/rules", headers=_FOREIGN)
    assert status == 409 and body["error"] == "profile_mismatch"


def test_rules_lists_the_same_rules_in_the_same_order_as_the_overrides_listing(profile):
    """The two reads describe one list. A window showing rules in another order, or missing one,
    would send an operator looking for a rule by a position the proxy does not use."""
    seed_rules(profile)
    _, _, listed = call(profile, "GET", "/__mock__/overrides")
    status, _, body = call(profile, "GET", "/__mock__/rules")
    assert status == 200
    assert body["scenario"] == "default"
    assert [rule["id"] for rule in body["rules"]] == [override["id"] for override in listed]


def test_a_rules_row_carries_the_rule_exactly_as_stored(profile):
    """The row claims to hold the rule as written, so nothing added beside it may overwrite a field
    of it — `sequenceState` is spelled that way because `sequence` already holds the steps, and a
    row that dropped them would be a rules window unable to show what a sequence answers with."""
    seed_rules(profile)
    _, _, body = call(profile, "GET", "/__mock__/rules")
    rows = {rule["id"]: rule for rule in body["rules"]}
    assert rows["ovr_seq"]["sequence"] == RULES_SCENARIO["overrides"][2]["sequence"]
    assert rows["ovr_orders"]["body"] == {"orders": []}
    assert rows["ovr_flags"]["patch"] == {"checkout_v2": True}


def test_a_rules_row_describes_what_the_rule_answers_with(profile):
    """`rewrite` is the engine's description, not the client's reading of the schema. It is here so
    that a rules window can show 'json, 14 bytes' or 'step 2 of 2' without reimplementing either."""
    seed_rules(profile)
    _, _, body = call(profile, "GET", "/__mock__/rules")
    rows = {rule["id"]: rule for rule in body["rules"]}
    assert rows["ovr_orders"]["rewrite"]["bodyKind"] == "json"
    assert rows["ovr_flags"]["rewrite"]["patchKeys"] == 1
    sequence = rows["ovr_seq"]["rewrite"]["sequence"]
    assert [step["status"] for step in sequence["steps"]] == [201, 202]
    # Each step as the wire would answer it, over the wire: a pane composes nothing, and `inherited`
    # is what lets it say which of those values the step did not write itself.
    assert sequence["steps"][0] == {
        "status": 201,
        "headers": {},
        "body": None,
        "bodyKind": "none",
        "bodyBytes": None,
        "inherited": ["body", "headers"],
    }
    assert sequence["advanceOn"] is None, "this sequence advances on its own answer"


def test_a_rule_with_no_sequence_reports_no_sequence_state(profile):
    """Null, not an empty cursor: a plain rule has no step to be on, and a zeroed one would read as
    a sequence waiting at step 1."""
    seed_rules(profile)
    _, _, body = call(profile, "GET", "/__mock__/rules")
    rows = {rule["id"]: rule for rule in body["rules"]}
    assert rows["ovr_orders"]["sequenceState"] is None
    assert rows["ovr_flags"]["sequenceState"] is None
    assert rows["ovr_seq"]["sequenceState"]["nextStep"] == 1


def test_rules_and_health_report_the_same_runtime_state(profile):
    """One store, two reads, and they must agree — including the `runId`, which is what binds a
    count to the reset that started it. Separate readings of the same counters that could disagree
    would leave 'the window says 1, assert-answered says 0' with no way to tell which is right."""
    seed_rules(profile)
    (profile / "profile.json").write_text('{"hosts": []}', encoding="utf-8")
    config.reload_profile()
    subject = _store_with_device()
    store.credit(subject.answer_slot("ovr_orders"))
    app = control.make_app(subject, _meta)

    async def main():
        async with TestClient(TestServer(app)) as client:
            headers = {"Host": config.CONTROL_HOST_HEADER}
            health = await (await client.get("/__mock__/health", headers=headers)).json()
            snapshot = await (await client.get("/__mock__/rules", headers=headers)).json()
            return health, snapshot

    health, snapshot = asyncio.run(main())
    assert [rule["answer"] for rule in snapshot["rules"]] == health["answers"]
    assert [rule["sequenceState"] for rule in snapshot["rules"] if rule["sequenceState"]] == health["sequences"]


def test_a_rules_row_reports_a_request_the_rule_answered(profile):
    """The count is the evidence that a mock was in play. It reaches the window from the same slot
    `assert-answered` reads, so a rule shown as never used is a rule that never answered."""
    seed_rules(profile)
    status, _, body = call(
        profile, "GET", "/__mock__/rules", prepare=lambda s: store.credit(s.answer_slot("ovr_orders"))
    )
    assert status == 200
    rows = {rule["id"]: rule for rule in body["rules"]}
    assert rows["ovr_orders"]["answer"]["count"] == 1
    assert rows["ovr_orders"]["answer"]["runId"], "the run it was counted in, not merely a number"
    assert rows["ovr_flags"]["answer"]["count"] == 0


def test_rules_lists_what_loaded_and_names_what_did_not(profile):
    """A rule dropped at load time leaves a window that looks complete: the rules that survived are
    all there, and nothing on the screen says one is missing. `notWhole` is that sentence."""
    (profile / "scenarios" / "default.json").write_text(
        json.dumps(
            {
                "name": "default",
                "overrides": [
                    {"id": "ovr_orders", "match": {"path": "/api/v1/orders"}, "mode": "replace", "status": 500},
                    {"id": "ovr_typo", "match": {"path": "/api/v1/items"}, "mode": "replace", "statsu": 500},
                ],
            }
        ),
        encoding="utf-8",
    )

    status, _, body = call(profile, "GET", "/__mock__/rules")

    assert status == 200
    assert [rule["id"] for rule in body["rules"]] == ["ovr_orders"], "what loaded is still served"
    assert len(body["notWhole"]) == 1
    assert "'statsu'" in body["notWhole"][0], "the problem itself, so the window can say which rule"


def test_rules_blames_no_scenario_for_a_file_merely_named_after_one(profile):
    """Why `notWhole` is read from the keyed map and never filtered out of the flat strings: this
    file's name is rejected, and the line it leaves begins exactly like a problem with `default`,
    whose own file is perfectly good."""
    seed_rules(profile)
    (profile / "scenarios" / "default.json: backup.json").write_text("{", encoding="utf-8")

    status, _, body = call(profile, "GET", "/__mock__/rules")

    assert status == 200
    assert body["notWhole"] == [], "default loaded whole and must not be blamed"
    assert len(body["rules"]) == 3


def test_rules_reports_no_problems_when_the_scenario_loaded_whole(profile):
    """The other half: empty is a real answer, and a window that greys itself out on any non-empty
    `notWhole` needs it to mean exactly nothing went wrong."""
    seed_rules(profile)
    status, _, body = call(profile, "GET", "/__mock__/rules")
    assert status == 200 and body["notWhole"] == []


def test_a_fresh_snapshot_gives_a_sequenced_rule_one_run_id(profile):
    """The first read of a store nobody has touched. `sequence_states` mints a rule's runtime slot
    where `answer_states` only reads one, so reading answers first reported `answer.runId: null`
    beside a live `sequenceState.runId` for the same rule — two run ids for one run, and a client
    binding a count to a boundary cannot tell which of them it drew.

    No health call and no credit first, deliberately: anything that touches the store beforehand
    creates the slot and hides this."""
    seed_rules(profile)
    status, _, body = call(profile, "GET", "/__mock__/rules")

    assert status == 200
    sequenced = [rule for rule in body["rules"] if rule["sequenceState"]]
    assert sequenced, "the scenario has a sequenced rule; without one this proves nothing"
    for rule in sequenced:
        assert rule["answer"]["runId"] == rule["sequenceState"]["runId"], rule["id"]


# MARK: - Browsing a scenario that is not the active one
#
# A sidebar selection is a look, not a switch. The window shows what a scenario would do while the
# proxy goes on answering from whichever one is active, so the snapshot has to say which of the two
# it is describing — a browsed scenario presented as the running one is a person reading rules that
# are not in force and concluding the proxy is broken.

# The ids are `default`'s on purpose. A snapshot that filled a browsed row's runtime from the
# active scenario's maps — the obvious way to write this handler — would look right against a
# scenario whose ids are all its own, and be wrong for every profile where two scenarios describe
# the same endpoints, which is what scenarios of one app usually are.
BROWSED_SCENARIO = {
    "name": "orders-outage",
    "overrides": [
        {
            "id": "ovr_orders",
            "mode": "replace",
            "match": {"method": "GET", "path": "/api/v1/orders"},
            "status": 500,
        },
        {
            "id": "ovr_seq",
            "mode": "replace",
            "match": {"path": "/api/v1/items"},
            "sequence": {"steps": [{"status": 500}, {"status": 500}, {"status": 200}]},
        },
    ],
}


def seed_browsable(profile):
    seed_rules(profile)  # `default`, which stays active
    (profile / "scenarios" / "orders-outage.json").write_text(json.dumps(BROWSED_SCENARIO), encoding="utf-8")


def test_browsing_a_scenario_reports_its_rules_with_no_run(profile):
    """The rules are real; the runtime is not. Cursors and answer counts belong to the scenario the
    proxy is serving, and a browsed rule that borrowed them would report a run it has never had.

    Both scenarios name their rules `ovr_orders` and `ovr_seq` — two scenarios for one app describe
    the same endpoints — so a handler keying the active runtime by id would hand the browsed rows
    the active scenario's count and cursor, and look correct anywhere the ids happened to differ."""
    seed_browsable(profile)
    (profile / "profile.json").write_text('{"hosts": []}', encoding="utf-8")
    config.reload_profile()
    subject = _store_with_device()
    store.credit(subject.answer_slot("ovr_orders"))  # the *active* rule answered a request
    subject.bump_selected(next(o for o in subject.active_overrides() if o["id"] == "ovr_seq"))
    app = control.make_app(subject, _meta)

    async def main():
        async with TestClient(TestServer(app)) as client:
            headers = {"Host": config.CONTROL_HOST_HEADER}
            browsed = await (await client.get("/__mock__/rules?scenario=orders-outage", headers=headers)).json()
            live = await (await client.get("/__mock__/rules", headers=headers)).json()
            return browsed, live

    browsed, live = asyncio.run(main())

    assert browsed["scenario"] == "orders-outage" and browsed["active"] is False
    assert [rule["id"] for rule in browsed["rules"]] == ["ovr_orders", "ovr_seq"]
    for rule in browsed["rules"]:
        assert rule["answer"] is None and rule["sequenceState"] is None, rule["id"]
    browsed_rules = {rule["id"]: rule for rule in browsed["rules"]}
    assert len(browsed_rules["ovr_seq"]["rewrite"]["sequence"]["steps"]) == 3, (
        "the browsed scenario's own steps, not the active scenario's two"
    )

    live_rules = {rule["id"]: rule for rule in live["rules"]}
    assert live["active"] is True
    assert live_rules["ovr_orders"]["answer"]["count"] == 1, "the run is still reported where it exists"
    assert live_rules["ovr_seq"]["sequenceState"]["nextStep"] == 2
    # The failure this closes is the whole reason the parameter exists: a read that activated what
    # it was asked about would repoint the running proxy at every scenario a pointer moved over.
    assert live["scenario"] == "default", "browsing must not switch the proxy"
    assert subject.active_name == "default", "browsing must not switch the proxy"


def test_naming_the_active_scenario_returns_the_parameterless_snapshot(profile):
    """One payload, two ways of asking for it. A window that names the scenario it is showing —
    which is what it does once a sidebar exists — must not get a different answer from the same
    read, including the run ids that bind a count to a boundary."""
    seed_browsable(profile)
    (profile / "profile.json").write_text('{"hosts": []}', encoding="utf-8")
    config.reload_profile()
    app = control.make_app(_store_with_device(), _meta)

    async def main():
        async with TestClient(TestServer(app)) as client:
            headers = {"Host": config.CONTROL_HOST_HEADER}
            named = await (await client.get("/__mock__/rules?scenario=default", headers=headers)).json()
            plain = await (await client.get("/__mock__/rules", headers=headers)).json()
            return named, plain

    named, plain = asyncio.run(main())
    assert named == plain
    assert named["active"] is True


def test_browsing_an_unknown_scenario_is_a_404_that_names_it(profile):
    """Not an empty snapshot: a typo must not look like a scenario with no rules, which is a real
    thing a profile can contain and reads exactly the same on screen."""
    seed_browsable(profile)
    status, _, body = call(profile, "GET", "/__mock__/rules?scenario=nope")
    assert status == 404
    assert body["error"] == "unknown_scenario" and body["name"] == "nope"
    assert body["detail"] == "no scenario named 'nope' in this profile"


def test_browsing_with_an_empty_scenario_name_is_a_bad_request(profile):
    """`?scenario=` is a client that meant to name one and sent nothing. Reported as that, not as
    an unknown scenario called "" — the second sends someone looking for a file they never wrote."""
    seed_browsable(profile)
    status, _, body = call(profile, "GET", "/__mock__/rules?scenario=")
    assert status == 400 and body["error"] == "name_required"


def test_browsing_is_still_scoped_to_the_running_profile(profile):
    """The parameter is a new way into the same read, and the read is another profile's rules and
    saved bodies. `_guard` is global; this pins that the parameter did not step around it."""
    seed_browsable(profile)
    status, _, body = call(profile, "GET", "/__mock__/rules?scenario=orders-outage", headers=_FOREIGN)
    assert status == 409 and body["error"] == "profile_mismatch"


def test_browsing_reports_a_scenario_that_did_not_load_whole(profile):
    """Keyed by the scenario being browsed, not by the active one — otherwise a window would show
    `default`'s problems beside another scenario's rules and blame the wrong file."""
    seed_rules(profile)
    (profile / "scenarios" / "orders-outage.json").write_text(
        json.dumps(
            {
                "name": "orders-outage",
                "overrides": [
                    {"id": "ovr_kept", "match": {"path": "/api/v1/orders"}, "mode": "replace", "status": 500},
                    {"id": "ovr_typo", "match": {"path": "/api/v1/items"}, "mode": "replace", "statsu": 500},
                ],
            }
        ),
        encoding="utf-8",
    )

    status, _, body = call(profile, "GET", "/__mock__/rules?scenario=orders-outage")

    assert status == 200
    assert [rule["id"] for rule in body["rules"]] == ["ovr_kept"]
    assert len(body["notWhole"]) == 1 and "'statsu'" in body["notWhole"][0]

    _, _, plain = call(profile, "GET", "/__mock__/rules")
    assert plain["notWhole"] == [], "`default` loaded whole and must not wear another file's problem"


# MARK: - Identity for the recent list


def test_recent_rows_carry_an_id(profile):
    """The id has to survive to the HTTP boundary: it exists so a client can keep a selection
    across polls, and a client only ever sees this list through here."""

    def record(subject):
        subject.record_recent({"method": "GET", "path": "/api/v1/orders"})
        subject.record_recent({"method": "GET", "path": "/api/v1/orders"})

    status, _, body = call(profile, "GET", "/__mock__/recent", prepare=record)
    assert status == 200
    assert [entry["id"] for entry in body] == ["evt-2", "evt-1"]


def test_browsing_a_name_that_differs_only_by_case_is_unknown(profile):
    """Scenario names are exact everywhere else — they are filenames, and `set_active` matches them
    exactly — so a read that quietly resolved `Orders-Outage` would be the one place in the tool
    where two names mean one scenario, and the first place a case-sensitive filesystem disagrees."""
    seed_browsable(profile)
    status, _, body = call(profile, "GET", "/__mock__/rules?scenario=Orders-Outage")
    assert status == 404 and body["name"] == "Orders-Outage"


def test_browsing_a_scenario_whose_file_was_rejected_is_unknown(profile):
    """A file that would not parse leaves a name that is *mentioned* — health reports the problem
    against it — but no scenario. 404 is the honest answer: there are no rules to show. An empty
    snapshot would present a broken file as a scenario with nothing in it."""
    seed_rules(profile)
    (profile / "scenarios" / "broken.json").write_text("{ not json", encoding="utf-8")

    status, _, body = call(profile, "GET", "/__mock__/rules?scenario=broken")
    assert status == 404 and body["error"] == "unknown_scenario"

    _, _, health = call(profile, "GET", "/__mock__/health")
    assert "broken" not in health["scenarios"], "it never became one"
    assert list(health["scenariosNotWhole"]) == ["broken"], "but the name is still named"
    assert health["loadProblems"] and "broken" in health["loadProblems"][0]


def test_browsing_default_whose_file_was_rejected_reports_the_empty_fallback(profile):
    """Default must always exist, so its rejected file leaves an empty active scenario whose
    `notWhole` must still expose the parse failure instead of presenting it as a valid empty file."""
    (profile / "scenarios").mkdir(parents=True, exist_ok=True)
    (profile / "scenarios" / "default.json").write_text("{ not json", encoding="utf-8")

    status, _, body = call(profile, "GET", "/__mock__/rules?scenario=default")
    assert status == 200
    assert body["rules"] == []
    assert body["active"] is True
    assert len(body["notWhole"]) == 1 and "default.json" in body["notWhole"][0]


# MARK: - When a sequence's trigger is another rule

STORY_OVERRIDES = [
    {
        "id": "ovr_place",
        "mode": "replace",
        "match": {"method": "post", "path": "/api/v1/orders"},
        "status": 201,
    },
    {
        "id": "ovr_orders",
        "mode": "replace",
        "match": {"method": "GET", "path": "/api/v1/orders"},
        "sequence": {
            # Spelled differently from the rule above on purpose: same requests, other letters.
            "steps": [{"status": 200}, {"status": 200}],
            "advanceOn": {"method": "POST", "path": "/api/v1/orders"},
        },
    },
    {
        "id": "ovr_items",
        "mode": "replace",
        "match": {"method": "GET", "path": "/api/v1/items"},
        "sequence": {"steps": [{"status": 200}], "advanceOn": {"method": "PUT", "path": "/api/v1/nothing"}},
    },
    {
        "id": "ovr_self",
        "mode": "replace",
        "match": {"method": "GET", "path": "/api/v1/features"},
        "sequence": {"steps": [{"status": 200}]},
    },
    {
        "id": "ovr_cancel",
        "active": False,
        "mode": "replace",
        "match": {"method": "DELETE", "path": "/api/v1/orders"},
        "status": 204,
    },
    {
        "id": "ovr_cancelled",
        "mode": "replace",
        "match": {"method": "GET", "path": "/api/v1/cancelled"},
        "sequence": {"steps": [{"status": 200}], "advanceOn": {"method": "DELETE", "path": "/api/v1/orders"}},
    },
]


def seed_story(profile):
    """The same rules under two names: one active, one only ever browsed."""
    (profile / "scenarios").mkdir(parents=True, exist_ok=True)
    for name in ("default", "story"):
        (profile / "scenarios" / f"{name}.json").write_text(
            json.dumps({"name": name, "overrides": STORY_OVERRIDES}), encoding="utf-8"
        )


def sequences_of(body):
    return {rule["id"]: rule["rewrite"]["sequence"] for rule in body["rules"] if rule["rewrite"]["sequence"]}


@pytest.mark.parametrize("path", ["/__mock__/rules", "/__mock__/rules?scenario=story"])
def test_a_sequence_names_the_rule_its_trigger_is(profile, path):
    """Both forms, because the window draws a browsed scenario exactly as it draws the active one —
    and the answer cannot come from runtime state, which a browsed scenario does not have."""
    seed_story(profile)
    status, _, body = call(profile, "GET", path)
    assert status == 200
    assert sequences_of(body)["ovr_orders"]["advanceOnRule"] == "ovr_place", (
        "the trigger and the rule are spelled differently and describe the same requests"
    )


def test_a_trigger_no_rule_answers_names_nothing(profile):
    """Null, not a guess. The request that advances this sequence comes from somewhere outside the
    scenario, and a window drawing some near-enough rule in its place would be inventing the story."""
    seed_story(profile)
    _, _, body = call(profile, "GET", "/__mock__/rules")
    assert sequences_of(body)["ovr_items"]["advanceOnRule"] is None


def test_a_self_advancing_sequence_names_no_trigger_rule(profile):
    """`self` is not a request at all — the rule moves when it answers — so there is no rule to
    draw between the steps."""
    seed_story(profile)
    _, _, body = call(profile, "GET", "/__mock__/rules")
    sequence = sequences_of(body)["ovr_self"]
    assert sequence["advanceOn"] is None and sequence["advanceOnRule"] is None


def test_an_inactive_rule_is_still_the_rule_a_trigger_is(profile):
    """The field describes the scenario as written, not what is switched on: that endpoint still
    belongs to `ovr_cancel` on screen, and a story with a hole in it where a disabled rule sits
    would send someone looking for a rule that is right there."""
    seed_story(profile)
    _, _, body = call(profile, "GET", "/__mock__/rules")
    assert sequences_of(body)["ovr_cancelled"]["advanceOnRule"] == "ovr_cancel"
    assert next(rule for rule in body["rules"] if rule["id"] == "ovr_cancel")["rewrite"]["active"] is False


@pytest.mark.parametrize("foreign", [False, True])
def test_clear_recent_preserves_rules_evidence_and_event_identity(profile, foreign):
    subjects = []

    (profile / "scenarios" / "default.json").write_text(
        json.dumps({"overrides": [{"id": "ovr_orders", "match": {"path": "/api/orders"}, "mode": "replace"}]}),
        encoding="utf-8",
    )

    def prepare(subject):
        subject.reset_runtime("ovr_orders")
        store.credit(subject.answer_slot("ovr_orders"))
        store.credit(subject.answer_slot("ovr_orders"))
        subject.record_recent({"method": "GET", "path": "/api/orders"})
        subjects.append((subject, subject.answer_states(), subject.active_overrides().copy()))

    status, _, _ = call(profile, "DELETE", "/__mock__/recent", headers=_FOREIGN if foreign else {}, prepare=prepare)
    subject, answers, overrides = subjects[0]
    assert status == (409 if foreign else 200)
    assert len(subject.recent_list()) == (1 if foreign else 0)
    assert answers[0]["count"] == 2
    assert subject.answer_states() == answers
    assert subject.active_overrides() == overrides
    subject.record_recent({"method": "GET", "path": "/api/orders"})
    assert subject.recent_list()[0]["id"] == "evt-2"


# MARK: - Scenario groups over the API
#
# A grouped name contains a `/`, so it can travel in a body or a query but never in a path segment.
# These pin the routes that carry it and the refusals that must not read as "not found".


def _grouped(profile):
    """Two grouped scenarios on disk. `call` builds its Store from the profile, so they go in
    before it, not through a `prepare` that runs after the loading is done."""
    for group, name in (("checkout", "orders-outage"), ("archive", "old")):
        directory = profile / "scenarios" / group
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{name}.json").write_text(json.dumps({"overrides": []}), encoding="utf-8")


def test_listing_reports_each_scenarios_group(profile):
    _grouped(profile)
    status, _, body = call(profile, "GET", "/__mock__/scenarios")

    assert status == 200
    groups = {row["name"]: row["group"] for row in body["scenarios"]}
    assert groups == {"default": "", "checkout/orders-outage": "checkout", "archive/old": "archive"}


@pytest.mark.parametrize("name", ["../x", "a/b/c"])
def test_activating_an_unsafe_qualified_name_is_a_400(profile, name):
    """400, not 404: "there is no such scenario" invites a retry with a different name, when the
    problem is that this string could never be one."""
    status, _, body = call(profile, "PUT", "/__mock__/scenarios/active", json_body={"name": name})

    assert status == 400
    assert body["error"] == "invalid_name"


@pytest.mark.parametrize("name", ["../x", "a/b/c"])
def test_browsing_an_unsafe_qualified_name_is_a_400(profile, name):
    status, _, body = call(profile, "GET", f"/__mock__/rules?scenario={urllib.parse.quote(name, safe='')}")

    assert status == 400
    assert body["error"] == "invalid_name"


def test_browsing_a_grouped_scenario(profile):
    _grouped(profile)
    status, _, body = call(profile, "GET", "/__mock__/rules?scenario=checkout%2Forders-outage")

    assert status == 200
    assert body["scenario"] == "checkout/orders-outage"


def test_health_keys_not_whole_by_the_qualified_name(profile):
    def prepare(subject):
        directory = config.SCENARIOS_DIR / "checkout"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "partial.json").write_text(
            json.dumps({"overrides": [{"id": "bad", "mode": "nonsense"}]}), encoding="utf-8"
        )
        subject._load()

    status, _, body = call(profile, "GET", "/__mock__/health", prepare=prepare)

    assert status == 200
    assert "checkout/partial" in (body.get("scenariosNotWhole") or {})


# MARK: - Reload


def test_reload_picks_up_a_file_added_by_hand(profile):
    def prepare(subject):
        directory = config.SCENARIOS_DIR / "checkout"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "added.json").write_text(json.dumps({"overrides": []}), encoding="utf-8")

    status, _, body = call(profile, "POST", "/__mock__/scenarios/reload", json_body={}, prepare=prepare)

    assert status == 200
    assert "checkout/added" in {row["name"] for row in body["scenarios"]}


def test_a_refused_reload_reports_its_problems_and_keeps_serving_the_old_rules(profile):
    """The proxy answers from the snapshot it already has. A reload that published half a profile
    would leave it answering from one nobody wrote."""

    (profile / "scenarios" / "default.json").write_text(
        json.dumps({"overrides": [{"id": "live", "mode": "replace", "status": 200}]}), encoding="utf-8"
    )

    def prepare(subject):
        (config.SCENARIOS_DIR / "broken.json").write_text("{not json", encoding="utf-8")

    status, _, body = call(profile, "POST", "/__mock__/scenarios/reload", json_body={}, prepare=prepare)

    assert status == 409
    assert body["error"] == "reload_refused"
    assert body["problems"] and "broken.json" in body["detail"]


def test_reload_with_use_switches_the_active_scenario(profile):
    _grouped(profile)
    status, _, body = call(
        profile,
        "POST",
        "/__mock__/scenarios/reload",
        json_body={"use": "checkout/orders-outage"},
    )

    assert status == 200
    assert body["active"] == "checkout/orders-outage"


def test_reload_refusing_the_missing_active_scenario_is_a_409(profile):
    (profile / "scenarios" / "scratch.json").write_text(json.dumps({"overrides": []}), encoding="utf-8")

    def prepare(subject):
        subject.set_active("scratch")
        (config.SCENARIOS_DIR / "scratch.json").unlink()

    status, _, body = call(profile, "POST", "/__mock__/scenarios/reload", json_body={}, prepare=prepare)

    assert status == 409
    assert body["error"] == "reload_refused"


# MARK: - A reader on another port
#
# A health reading may be taken on a port that is not this process's configured
# one. The guard answers 421 to any Host but its own, so both halves of the request have to follow
# that port — and only a real server proves it.


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_health_on_a_port_answers_a_real_control_server(profile, monkeypatch, _no_real_control_transport):
    """Read through the configured origin instead, a `down` invoked with another
    `LYREBIRD_CONTROL_PORT` asked the wrong port and reported the live proxy as gone."""
    monkeypatch.setattr(api, "_open", _no_real_control_transport)
    port = _free_port()
    stranger = _free_port()
    monkeypatch.setattr(config, "CONTROL_PORT", port)
    monkeypatch.setattr(config, "CONTROL_HOST_HEADER", f"127.0.0.1:{port}")
    (profile / "profile.json").write_text('{"hosts": []}', encoding="utf-8")
    config.reload_profile()
    subject = store.Store()

    def probe():
        payload = api._health(port)
        wrong_host = urllib.request.Request(
            f"http://127.0.0.1:{port}/__mock__/health", headers={"Host": f"127.0.0.1:{stranger}"}
        )
        try:
            api._open(wrong_host, 1.5)
            refused = None
        except urllib.error.HTTPError as error:
            refused = error.code
        return payload, refused

    async def main():
        runner = await control.start(subject, _meta)
        try:
            return await asyncio.get_running_loop().run_in_executor(None, probe)
        finally:
            await runner.cleanup()

    payload, refused = asyncio.run(main())
    assert payload is not None and payload["proxyUp"] is True
    assert refused == 421, "the Host header is what the guard judges, so sending the wrong one must fail"


# MARK: - Per-device control API


def test_devices_attach_list_and_detach_with_callback(profile):
    (profile / "profile.json").write_text('{"hosts": []}', encoding="utf-8")
    (profile / "scenarios" / "other.json").write_text(json.dumps({"overrides": []}), encoding="utf-8")
    config.reload_profile()
    subject = store.Store()
    detached_callbacks = []
    app = control.make_app(subject, _meta, on_detach=detached_callbacks.append)
    headers = {"Host": config.CONTROL_HOST_HEADER, "Content-Type": "application/json"}

    async def main():
        async with TestClient(TestServer(app)) as client:
            r1 = await client.post(
                "/__mock__/devices",
                data=json.dumps({"udid": "SIM-A", "name": "iPhone A", "scenario": "other"}),
                headers=headers,
            )
            dup = await client.post(
                "/__mock__/devices",
                data=json.dumps({"udid": "SIM-A", "name": "iPhone A"}),
                headers=headers,
            )
            listed = await client.get("/__mock__/devices", headers={"Host": config.CONTROL_HOST_HEADER})
            removed = await client.delete("/__mock__/devices/SIM-A", headers={"Host": config.CONTROL_HOST_HEADER})
            missing = await client.delete("/__mock__/devices/SIM-A", headers={"Host": config.CONTROL_HOST_HEADER})
            return (
                (r1.status, await r1.json()),
                (dup.status, await dup.json()),
                (listed.status, await listed.json()),
                (removed.status, await removed.json()),
                (missing.status, await missing.json()),
            )

    r1, dup, listed, removed, missing = asyncio.run(main())
    assert r1 == (200, {"udid": "SIM-A", "name": "iPhone A", "activeScenario": "other"})
    assert dup[0] == 409 and dup[1]["error"] == "device_already_attached"
    assert listed[0] == 200 and len(listed[1]["devices"]) == 1
    assert removed == (200, {"detached": "SIM-A", "remaining": []})
    assert detached_callbacks == ["SIM-A"]
    assert missing[0] == 404 and missing[1]["error"] == "unknown_device"


def test_delete_recent_refuses_unscoped_with_multiple_devices_and_scopes_cleanly(profile):
    """Unscoped `DELETE /__mock__/recent` must return 409 `device_required` when 2+ simulators are
    attached instead of wiping sibling simulators' traffic."""
    (profile / "profile.json").write_text('{"hosts": []}', encoding="utf-8")
    config.reload_profile()
    subject = store.Store()
    subject.attach_device("SIM-A", "iPhone A")
    subject.attach_device("SIM-B", "iPhone B")
    subject.record_recent({"method": "GET", "path": "/a", "simulator": "SIM-A"})
    subject.record_recent({"method": "GET", "path": "/b", "simulator": "SIM-B"})
    app = control.make_app(subject, _meta)

    async def main():
        async with TestClient(TestServer(app)) as client:
            unscoped = await client.delete("/__mock__/recent", headers={"Host": config.CONTROL_HOST_HEADER})
            scoped = await client.delete(
                "/__mock__/recent", headers={"Host": config.CONTROL_HOST_HEADER, "X-Lyrebird-Device": "SIM-A"}
            )
            return (unscoped.status, await unscoped.json()), scoped.status

    unscoped, scoped_status = asyncio.run(main())
    assert unscoped[0] == 409 and unscoped[1]["error"] == "device_required"
    assert scoped_status == 200
    assert subject.recent_list("SIM-A") == []
    assert [e["path"] for e in subject.recent_list("SIM-B")] == ["/b"]


def test_put_scenarios_inline_and_post_devices_inline_scenario(profile):
    """`PUT /__mock__/scenarios/inline` and `POST /__mock__/devices` with `inlineScenario` isolate
    per device, reject bad payloads/bodyFile without mutating state, and work with `/__mock__/rules`."""
    (profile / "profile.json").write_text('{"hosts": []}', encoding="utf-8")
    (profile / "scenarios" / "a.json").write_text(
        json.dumps({"overrides": [{"id": "ovr_a", "mode": "replace", "status": 200}]}), encoding="utf-8"
    )
    config.reload_profile()
    subject = store.Store()
    subject.attach_device("SIM-A", "iPhone A", "a")
    app = control.make_app(subject, _meta)
    base_headers = {"Host": config.CONTROL_HOST_HEADER, "Content-Type": "application/json"}

    async def main():
        async with TestClient(TestServer(app)) as client:
            # Attach SIM-B directly with an inlineScenario.
            conflict = await client.post(
                "/__mock__/devices",
                data=json.dumps({"udid": "SIM-B", "name": "iPhone B", "scenario": "a", "inlineScenario": {}}),
                headers=base_headers,
            )
            bad_attach = await client.post(
                "/__mock__/devices",
                data=json.dumps(
                    {
                        "udid": "SIM-B",
                        "name": "iPhone B",
                        "inlineScenario": {
                            "overrides": [
                                {"mode": "replace", "bodyFile": "x.png", "headers": {"Content-Type": "image/png"}}
                            ]
                        },
                    }
                ),
                headers=base_headers,
            )
            attached_inline = await client.post(
                "/__mock__/devices",
                data=json.dumps(
                    {
                        "udid": "SIM-B",
                        "name": "iPhone B",
                        "inlineScenario": {
                            "name": "sim-b-mock",
                            "overrides": [
                                {"id": "ovr_b", "mode": "replace", "status": 503, "match": {"path": "/api/b"}}
                            ],
                        },
                    }
                ),
                headers=base_headers,
            )
            # With 2 attached, unscoped inline PUT refuses 409.
            unscoped_inline = await client.put(
                "/__mock__/scenarios/inline",
                data=json.dumps({"overrides": []}),
                headers=base_headers,
            )
            # Scoped inline PUT on SIM-A applies cleanly; SIM-B stays untouched.
            scoped_inline = await client.put(
                "/__mock__/scenarios/inline",
                data=json.dumps(
                    {"name": "sim-a-mock", "overrides": [{"id": "ovr_inline_a", "mode": "replace", "status": 418}]}
                ),
                headers={**base_headers, "X-Lyrebird-Device": "SIM-A"},
            )
            # Both parameterless and `?scenario=inline:...` `/__mock__/rules` work for that device.
            rules_paramless = await client.get(
                "/__mock__/rules", headers={"Host": config.CONTROL_HOST_HEADER, "X-Lyrebird-Device": "SIM-A"}
            )
            rules_named = await client.get(
                "/__mock__/rules?scenario=inline:sim-a-mock",
                headers={"Host": config.CONTROL_HOST_HEADER, "X-Lyrebird-Device": "SIM-A"},
            )
            # Asking another device for SIM-A's inline name is refused (not leaked across devices).
            rules_other = await client.get(
                "/__mock__/rules?scenario=inline:sim-a-mock",
                headers={"Host": config.CONTROL_HOST_HEADER, "X-Lyrebird-Device": "SIM-B"},
            )
            health_a = await client.get(
                "/__mock__/health", headers={"Host": config.CONTROL_HOST_HEADER, "X-Lyrebird-Device": "SIM-A"}
            )
            scenarios_a = await client.get(
                "/__mock__/scenarios", headers={"Host": config.CONTROL_HOST_HEADER, "X-Lyrebird-Device": "SIM-A"}
            )
            return (
                (conflict.status, await conflict.json()),
                (bad_attach.status, await bad_attach.json()),
                (attached_inline.status, await attached_inline.json()),
                (unscoped_inline.status, await unscoped_inline.json()),
                (scoped_inline.status, await scoped_inline.json()),
                (rules_paramless.status, await rules_paramless.json()),
                (rules_named.status, await rules_named.json()),
                rules_other.status,
                (health_a.status, await health_a.json()),
                (scenarios_a.status, await scenarios_a.json()),
            )

    (
        conflict,
        bad_attach,
        attached_inline,
        unscoped_inline,
        scoped_inline,
        rules_paramless,
        rules_named,
        rules_other,
        health_a,
        scenarios_a,
    ) = asyncio.run(main())
    assert conflict[0] == 400
    assert bad_attach[0] == 400 and "bodyFile" in bad_attach[1]["detail"]
    assert attached_inline == (
        200,
        {"udid": "SIM-B", "name": "iPhone B", "activeScenario": "inline:sim-b-mock", "inline": True},
    )
    assert unscoped_inline[0] == 409 and unscoped_inline[1]["error"] == "device_required"
    assert scoped_inline[0] == 200
    assert scoped_inline[1]["active"] == "inline:sim-a-mock"
    assert scoped_inline[1]["ruleIds"] == ["ovr_inline_a"]
    assert rules_paramless[0] == 200 and rules_paramless[1]["active"] is True
    assert [r["id"] for r in rules_paramless[1]["rules"]] == ["ovr_inline_a"]
    assert rules_named[0] == 200 and rules_named[1]["active"] is True
    assert rules_other == 400
    assert health_a[0] == 200
    assert health_a[1]["activeScenario"] == "inline:sim-a-mock"
    assert health_a[1]["devices"]["SIM-A"]["inline"] is True
    assert health_a[1]["devices"]["SIM-B"]["inline"] is True
    assert scenarios_a[0] == 200 and scenarios_a[1]["active"] == "inline:sim-a-mock"


def test_health_fresh_query_param_forwards_fresh_to_meta_provider(profile):
    """`GET /__mock__/health?fresh=1` forwards `fresh=True` to `meta_provider` so postcondition
    checks bypass the healthy observation TTL cache."""
    (profile / "profile.json").write_text('{"hosts": []}', encoding="utf-8")
    config.reload_profile()
    subject = store.Store()
    seen: list[bool] = []

    async def meta_with_fresh(*, fresh: bool = False):
        seen.append(fresh)
        return await _meta()

    app = control.make_app(subject, meta_with_fresh)

    async def main():
        async with TestClient(TestServer(app)) as client:
            r1 = await client.get("/__mock__/health", headers={"Host": config.CONTROL_HOST_HEADER})
            r2 = await client.get("/__mock__/health?fresh=1", headers={"Host": config.CONTROL_HOST_HEADER})
            return r1.status, r2.status

    assert asyncio.run(main()) == (200, 200)
    assert seen == [False, True]


def test_device_header_isolates_two_simulators_and_unscoped_writes_refuse(profile):
    (profile / "profile.json").write_text('{"hosts": []}', encoding="utf-8")
    (profile / "scenarios" / "a.json").write_text(
        json.dumps({"overrides": [{"id": "ovr_a", "mode": "replace", "status": 200}]}), encoding="utf-8"
    )
    (profile / "scenarios" / "b.json").write_text(
        json.dumps({"overrides": [{"id": "ovr_b", "mode": "replace", "status": 200}]}), encoding="utf-8"
    )
    config.reload_profile()
    subject = store.Store()
    subject.attach_device("SIM-A", "iPhone A", "a")
    subject.attach_device("SIM-B", "iPhone B", "b")
    app = control.make_app(subject, _meta)
    base_headers = {"Host": config.CONTROL_HOST_HEADER, "Content-Type": "application/json"}

    async def main():
        async with TestClient(TestServer(app)) as client:
            unscoped = await client.put(
                "/__mock__/scenarios/active", data=json.dumps({"name": "default"}), headers=base_headers
            )
            empty_hdr = await client.get(
                "/__mock__/overrides", headers={"Host": config.CONTROL_HOST_HEADER, "X-Lyrebird-Device": "   "}
            )
            scoped_switch = await client.put(
                "/__mock__/scenarios/active",
                data=json.dumps({"name": "default"}),
                headers={**base_headers, "X-Lyrebird-Device": "SIM-A"},
            )
            scoped_reset = await client.post(
                "/__mock__/reset",
                data=json.dumps({"id": "ovr_b"}),
                headers={**base_headers, "X-Lyrebird-Device": "SIM-B"},
            )
            health_unscoped = await client.get("/__mock__/health", headers={"Host": config.CONTROL_HOST_HEADER})
            health_b = await client.get(
                "/__mock__/health", headers={"Host": config.CONTROL_HOST_HEADER, "X-Lyrebird-Device": "SIM-B"}
            )
            browsed = await client.get("/__mock__/rules?scenario=b", headers={"Host": config.CONTROL_HOST_HEADER})
            return (
                (unscoped.status, await unscoped.json()),
                empty_hdr.status,
                (scoped_switch.status, await scoped_switch.json()),
                (scoped_reset.status, await scoped_reset.json()),
                await health_unscoped.json(),
                await health_b.json(),
                (browsed.status, await browsed.json()),
            )

    unscoped, empty_hdr, scoped_switch, scoped_reset, health_unscoped, health_b, browsed = asyncio.run(main())
    assert unscoped[0] == 409 and unscoped[1]["error"] == "device_required"
    assert empty_hdr == 400
    assert scoped_switch == (200, {"active": "default", "simulator": "SIM-A"})
    assert scoped_reset[0] == 200 and scoped_reset[1]["simulator"] == "SIM-B"
    assert health_unscoped["activeScenario"] is None
    assert set(health_unscoped["devices"]) == {"SIM-A", "SIM-B"}
    assert health_unscoped["devices"]["SIM-A"]["activeScenario"] == "default"
    assert health_unscoped["devices"]["SIM-B"]["activeScenario"] == "b"
    assert health_b["activeScenario"] == "b"
    assert browsed[0] == 200 and browsed[1]["active"] is False and browsed[1]["scenario"] == "b"


def test_post_devices_validates_udid_and_scenario_before_touching_session_journal(profile, monkeypatch, tmp_path):
    """Invalid UDIDs (`bad/udid`) and unsafe scenario names (`../evil`) must fail with 400
    BEFORE `_sync_journal_device` can write a phantom device into `session.json`."""
    import os

    import ownership
    import session

    (profile / "profile.json").write_text('{"hosts": []}', encoding="utf-8")
    config.reload_profile()
    root = tmp_path / "session"
    monkeypatch.setattr(session, "default_root", lambda: root)
    sess = session.Session()
    sess.ensure_root()
    initial = ownership.SessionRecord(
        version=ownership.SESSION_VERSION,
        owner=ownership.Owner(config.CONTROL_PORT, config.PROFILE_FINGERPRINT, str(config.STATE_ROOT)),
        service=ownership.ServiceRef("Wi-Fi", "en0"),
        baseline=ownership.Pac("", False),
        proxy=ownership.Ref(pid=os.getpid(), create_time=100.0),
        devices=(ownership.Simulator("SIM-A", "iPhone A"),),
    )
    sess.write(initial)

    subject = store.Store()
    subject.attach_device("SIM-A", "iPhone A", "default")
    app = control.make_app(subject, _meta)
    headers = {"Host": config.CONTROL_HOST_HEADER, "Content-Type": "application/json"}

    async def main():
        async with TestClient(TestServer(app)) as client:
            bad_udid = await client.post(
                "/__mock__/devices",
                data=json.dumps({"udid": "bad/udid", "name": "Bad"}),
                headers=headers,
            )
            bad_scenario = await client.post(
                "/__mock__/devices",
                data=json.dumps({"udid": "SIM-B", "name": "iPhone B", "scenario": "../evil"}),
                headers=headers,
            )
            return (bad_udid.status, await bad_udid.json()), (bad_scenario.status, await bad_scenario.json())

    bad_udid, bad_scenario = asyncio.run(main())
    assert bad_udid[0] == 400
    assert bad_scenario[0] == 400 and bad_scenario[1]["error"] == "invalid_name"
    assert sess.read() == initial, "invalid POST must never pollute session.json"
