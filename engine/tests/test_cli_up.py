"""`lyrebird up`: taking the PAC, and the unwind that puts it back when the run cannot finish.

One session per user, so `up` refuses while a journal exists — this profile's or anybody's. Once it
has journalled the proxy it started, *any* failure unwinds: the settings go back, the journal goes
away and the child is stopped, because a half-acquired session nobody was told about is worse than
no session at all.
"""

import pytest

import cli
import config
import session
import simulator as sim
import supervisor
from cli_doubles import (
    SILENT,
    FakeHealth,
    FakeNetwork,
    FakePsutil,
    answering,
    fake_simctl,
    ours,
    ours_off,
    owner,
    record,
    spawning_proxy,
    up_after,
)
from ownership import Absent, Pac, Ref, SessionRecord, Unreadable

CORPORATE = Pac("http://proxy.example.com/corp.pac", True)
EMPTY = Pac("", False)


class _Place:
    def __init__(self, network, table, health):
        self.network = network
        self.table = table
        self.health = health
        self.session = session.Session()

    def journal(self):
        return self.session.read()

    def pac(self, name="Wi-Fi"):
        return self.network.pac(name)


def _fresh(monkeypatch, profile, *, services=None, route="en0", journal=None, table=None, health=None):
    """A machine ready for a fresh acquisition: no session, an empty PAC, nothing running."""
    table = table if table is not None else FakePsutil()
    network = FakeNetwork(services, route=route)
    reader = up_after(monkeypatch, profile, journal, network, table, health=health)
    return _Place(network, table, reader)


# MARK: - A fresh acquisition


def test_up_takes_the_pac_and_journals_the_session(profile, runner, monkeypatch):
    place = _fresh(monkeypatch, profile, services={"Wi-Fi": ("en0", CORPORATE)})

    result = runner.invoke(cli.cli, ["up"])

    assert result.exit_code == 0, result.output
    journal = place.journal()
    assert isinstance(journal, SessionRecord)
    assert journal.baseline == CORPORATE, "what was there before, verbatim"
    assert journal.proxy.pid == place.table.marked_pid(config.CONTROL_PORT)
    assert place.pac() == ours()


def test_up_installs_over_the_disabled_residue_a_down_leaves(profile, runner, monkeypatch):
    """`up → down → up`. An Off restore leaves our own URL disabled, because macOS rejects an empty
    one — so the second `up` must accept that residue as "there was nothing here" rather than
    recording it as a baseline to put back."""
    place = _fresh(monkeypatch, profile, services={"Wi-Fi": ("en0", ours_off())})

    result = runner.invoke(cli.cli, ["up"])

    assert result.exit_code == 0, result.output
    assert place.journal().baseline == EMPTY, "our own disabled URL is never the thing to restore"
    assert place.pac() == ours()


# MARK: - refusals that touch nothing


def test_up_refuses_over_a_journal_of_its_own_owner(profile, runner, monkeypatch):
    """One session per user: even this profile's own. `up --use X` on a running session is
    `lyrebird use X && lyrebird relaunch`, and the message has to say so."""
    place = _fresh(monkeypatch, profile, journal=record(Ref(pid=4321, create_time=1.0)))

    result = runner.invoke(cli.cli, ["up"])

    assert result.exit_code == 1
    assert "If you started it" in result.output and "lyrebird use" in result.output
    assert place.pac() == EMPTY and place.network.setters() == []


def test_up_refuses_over_another_owners_journal(profile, runner, monkeypatch):
    """The message used to order everyone to run `lyrebird down` first, and a second agent on the
    same Mac, following it, tore down the first agent's run."""
    place = _fresh(
        monkeypatch,
        profile,
        journal=record(Ref(pid=4321, create_time=1.0), owned_by=owner(port=9099, fingerprint="deadbeef")),
    )

    result = runner.invoke(cli.cli, ["up"])

    assert result.exit_code == 1
    assert "9099" in result.output and "deadbeef" in result.output
    assert "If another agent did" in result.output and "wait for its" in result.output
    assert "`lyrebird down` first;" not in result.output
    assert place.network.setters() == []


def test_up_refuses_on_the_journal_without_touching_simctl(profile, runner, monkeypatch):
    """`sim._run` has no timeout: an `up` refused on the journal alone must not hold the session
    lock for the length of a hanging `simctl`."""
    _fresh(monkeypatch, profile, journal=record(Ref(pid=4321, create_time=1.0)))
    calls = fake_simctl(monkeypatch, [])

    result = runner.invoke(cli.cli, ["up"])

    assert result.exit_code == 1
    assert calls == []


def test_up_refuses_over_an_unreadable_journal(profile, runner, monkeypatch):
    """A record that cannot be read may still be holding somebody's PAC, so it is refused hardest
    of all — and the remedy names `down`, which is what reads it next."""
    place = _fresh(monkeypatch, profile)
    place.session.journal_path.write_text("{not json}", encoding="utf-8")

    result = runner.invoke(cli.cli, ["up"])

    assert result.exit_code == 1
    assert "cannot be read" in result.output and "lyrebird down" in result.output
    assert isinstance(place.journal(), Unreadable)
    assert place.network.setters() == []


def test_up_refuses_an_enabled_unowned_lyrebird_pac(profile, runner, monkeypatch):
    """An enabled Lyrebird PAC that no journal claims is somebody's unowned session — on any port.
    Acquiring over it strands whatever it points at, with nothing left naming the baseline."""
    place = _fresh(monkeypatch, profile, services={"Wi-Fi": ("en0", ours(9099))})

    result = runner.invoke(cli.cli, ["up"])

    assert result.exit_code == 1
    assert place.journal() == Absent()
    assert place.pac() == ours(9099)
    assert "setautoproxystate" in result.output


def test_up_refuses_when_this_mac_has_no_default_route(profile, runner, monkeypatch):
    place = _fresh(monkeypatch, profile, route=None)

    result = runner.invoke(cli.cli, ["up"])

    assert result.exit_code == 1
    assert "could not detect the active network service" in result.output
    assert place.journal() == Absent()


def test_up_refuses_when_two_services_carry_the_route_device(profile, runner, monkeypatch):
    """Which one holds the PAC is not something this Mac can be asked, and guessing is how a
    session ends up recorded against a service whose PAC it never installed."""
    place = _fresh(
        monkeypatch,
        profile,
        services={"Wi-Fi": ("en0", EMPTY), "Wi-Fi copy": ("en0", EMPTY)},
    )

    result = runner.invoke(cli.cli, ["up"])

    assert result.exit_code == 1
    assert "two network services carry device 'en0'" in result.output
    assert place.journal() == Absent()


def test_up_refuses_when_the_pac_cannot_be_read(profile, runner, monkeypatch):
    place = _fresh(monkeypatch, profile)
    place.network.fail_at(3)  # route, service order, then the PAC read

    result = runner.invoke(cli.cli, ["up"])

    assert result.exit_code == 1
    assert place.journal() == Absent()
    assert place.network.setters() == []


# MARK: - installing


def test_up_refuses_to_install_over_a_pac_that_changed_since_it_looked(profile, runner, monkeypatch):
    """The pre-write read must equal the reading `up` decided on, verbatim, or nothing is written
    at all: the baseline in the journal would otherwise describe a PAC that is no longer there."""
    place = _fresh(monkeypatch, profile)
    # The install's own read is the first command after the proxy is healthy; a stranger's write
    # lands immediately before it.
    place.network.write_at(4, "Wi-Fi", CORPORATE)

    result = runner.invoke(cli.cli, ["up"])

    assert result.exit_code == 1
    assert "changed while this `up` was deciding" in result.output
    assert place.network.setters() == [], "zero writes over a reading it did not admit"
    assert place.pac() == CORPORATE, "what landed is left exactly as it is"


def test_a_foreign_write_inside_the_install_window_is_overwritten(profile, runner, monkeypatch):
    """The documented limit (R1/R11). Between the install's read-back and the next command there is
    no lock macOS offers, so a PAC set by hand in that window is overwritten without trace — and
    the baseline recorded is the one `up` read *before* it, not the one that landed."""
    place = _fresh(monkeypatch, profile)
    place.network.write_at(5, "Wi-Fi", CORPORATE)  # after the pre-write read, before `-setautoproxyurl`

    result = runner.invoke(cli.cli, ["up"])

    assert result.exit_code == 0, result.output
    assert place.journal().baseline == EMPTY
    assert place.pac() == ours()


def test_up_unwinds_when_the_install_fails(profile, runner, monkeypatch):
    place = _fresh(monkeypatch, profile, services={"Wi-Fi": ("en0", CORPORATE)})
    place.network.fail_at(5)  # the `-setautoproxyurl`

    result = runner.invoke(cli.cli, ["up"])

    assert result.exit_code == 1
    assert place.journal() == Absent()
    assert place.pac() == CORPORATE, "what was there is what is there"


# MARK: - startup


def test_up_unwinds_when_the_proxy_never_becomes_healthy(profile, runner, monkeypatch):
    place = _fresh(monkeypatch, profile, health=FakeHealth(sequence=[SILENT]))
    monkeypatch.setattr(supervisor, "_STARTUP_DEADLINE_SECONDS", 0.0)

    result = runner.invoke(cli.cli, ["up"])

    assert result.exit_code == 1
    assert place.journal() == Absent(), "the journal is gone"
    assert place.pac() == EMPTY and place.network.setters() == [], "the PAC was never touched"
    assert place.table.signalled, "the child this run started is stopped"


def test_up_unwinds_when_the_proxy_exits_on_startup(profile, runner, monkeypatch):
    table = FakePsutil()
    place = _fresh(monkeypatch, profile, table=table, health=FakeHealth(sequence=[SILENT]))
    spawning_proxy(monkeypatch, table, dead=True)

    result = runner.invoke(cli.cli, ["up"])

    assert result.exit_code == 1
    assert "exited on startup" in result.output
    assert place.journal() == Absent()


def test_up_unwinds_when_another_pid_answers_on_the_port(profile, runner, monkeypatch):
    """The startup port race: adopting a reading from another pid would install a PAC for a proxy
    this run did not start, and `down` would then signal the wrong one."""
    place = _fresh(monkeypatch, profile, health=FakeHealth(sequence=[answering(pid=9999)]))

    result = runner.invoke(cli.cli, ["up"])

    assert result.exit_code == 1
    assert "another proxy (pid 9999)" in result.output
    assert place.journal() == Absent()
    assert place.network.setters() == []


def test_up_stops_the_child_when_the_journal_cannot_be_written(profile, runner, monkeypatch):
    """Nothing is installed and there is no journal to unwind from, so the child this run started
    is stopped here or it is never stopped at all."""
    place = _fresh(monkeypatch, profile)

    def refuse(_self, _record):
        raise OSError(13, "permission denied")

    monkeypatch.setattr(session.Session, "write", refuse)

    result = runner.invoke(cli.cli, ["up"])

    assert result.exit_code == 1
    assert "could not write the session journal" in result.output
    assert place.network.setters() == []
    assert place.table.signalled, "the proxy this run started was stopped"


def test_up_exits_1_when_the_proxy_cannot_be_started(profile, runner, monkeypatch):
    table = FakePsutil()
    place = _fresh(monkeypatch, profile, table=table)
    spawning_proxy(monkeypatch, table, raises=OSError(2, "no such file"))

    result = runner.invoke(cli.cli, ["up"])

    assert result.exit_code == 1
    assert "could not be started" in result.output
    assert place.journal() == Absent() and place.network.setters() == []


# MARK: - the CA, the relaunch and the final look


def test_up_records_the_simulator_only_after_trusting_it(profile, runner, monkeypatch):
    """The journal's `simulator` means "the device holding the CA": a failed trust must not leave
    the session bound to a device without one."""
    place = _fresh(monkeypatch, profile)
    monkeypatch.setattr(sim, "trust_ca_in_sim", lambda simulator: (False, "keychain failed"))

    result = runner.invoke(cli.cli, ["up"])

    assert result.exit_code == 1
    assert place.journal() == Absent(), "a failed CA trust unwinds the whole acquisition"
    assert place.pac() == ours_off(), "the disabled residue an Off restore leaves"


def test_up_records_the_device_it_trusted(profile, runner, monkeypatch):
    place = _fresh(monkeypatch, profile)

    result = runner.invoke(cli.cli, ["up"])

    assert result.exit_code == 0, result.output
    assert place.journal().simulator.udid == "PHONE-1"


def test_up_unwinds_when_the_relaunch_fails(profile, runner, monkeypatch):
    place = _fresh(monkeypatch, profile)
    monkeypatch.setattr(sim, "_relaunch", lambda bundle_id, simulator: (False, "not installed"))
    (profile / "profile.json").write_text(
        '{"hosts": ["api.example.com"], "simBundleId": "com.example.Store"}', encoding="utf-8"
    )
    config.reload_profile()

    result = runner.invoke(cli.cli, ["up"])

    assert result.exit_code == 1
    assert place.journal() == Absent()
    assert place.pac() == ours_off(), "the network is back: macOS rejects an empty URL, so Off is the flag"


def test_up_unwinds_when_the_route_moved_during_startup(profile, runner, monkeypatch):
    """The final look is the postcondition: a PAC installed on a service the route has since left
    intercepts nothing, however well every step before it went."""
    place = _fresh(monkeypatch, profile, services={"Wi-Fi": ("en0", EMPTY), "Ethernet": ("en5", EMPTY)})
    real_run = place.network._run

    def moving(args, check=False):
        result = real_run(args, check=check)
        if args[:2] == ["route", "-n"]:
            place.network.route = "en5"  # the next `route` call answers with the new device
        return result

    monkeypatch.setattr(supervisor.netproxy, "_run", moving)

    result = runner.invoke(cli.cli, ["up"])

    assert result.exit_code == 1
    assert "route moved" in result.output.lower()
    assert place.journal() == Absent()
    assert place.pac() == ours_off()


def test_up_unwinds_when_the_final_look_finds_another_pid_on_the_port(profile, runner, monkeypatch):
    table = FakePsutil()
    started = table.spawn(config.CONTROL_PORT, pid=7001)
    health = FakeHealth(sequence=[answering(pid=started), answering(pid=9999)])
    place = _fresh(monkeypatch, profile, table=table, health=health)
    spawning_proxy(monkeypatch, table, pid=started)

    result = runner.invoke(cli.cli, ["up"])

    assert result.exit_code == 1
    assert place.journal() == Absent()
    assert place.pac() == ours_off()


def test_up_unwinds_when_the_proxy_reports_the_journal_unreadable(profile, runner, monkeypatch):
    """The proxy reads the journal too; it saying the journal is broken means the `down` this `up`
    promises cannot restore from it."""
    table = FakePsutil()
    started = table.spawn(config.CONTROL_PORT, pid=7002)
    health = FakeHealth(
        sequence=[answering(pid=started), answering(pid=started, journalError="session.json: unknown key")]
    )
    place = _fresh(monkeypatch, profile, table=table, health=health)
    spawning_proxy(monkeypatch, table, pid=started)

    result = runner.invoke(cli.cli, ["up"])

    assert result.exit_code == 1
    assert "journal unreadable" in result.output
    assert place.journal() == Absent()


def test_up_unwinds_when_something_unexpected_raises_after_the_install(profile, runner, monkeypatch):
    """Not every failure is one this code named: a transport error nobody mapped, a Ctrl-C in the
    startup wait. Whatever it is, the network goes back — an exception that escaped `up` left the
    PAC installed at a port whose proxy this run had just abandoned."""
    table = FakePsutil()
    started = table.spawn(config.CONTROL_PORT, pid=7005)
    place = _fresh(monkeypatch, profile, table=table, health=FakeHealth(sequence=[answering(pid=started)]))
    spawning_proxy(monkeypatch, table, pid=started)

    def boom(*_args, **_kwargs):
        raise RuntimeError("nobody expected this")

    monkeypatch.setattr(supervisor, "_relaunch", boom)

    result = runner.invoke(cli.cli, ["up"])

    assert isinstance(result.exception, RuntimeError), "re-raised, not swallowed"
    assert "putting the network back" in result.output
    assert place.journal() == Absent()
    assert place.pac() == ours_off()
    assert not table.alive(started)


def test_up_reports_a_simulator_it_could_not_resolve_and_unwinds(profile, runner, monkeypatch):
    place = _fresh(monkeypatch, profile)
    fake_simctl(monkeypatch, [])

    result = runner.invoke(cli.cli, ["up"])

    assert result.exit_code == 1
    assert "CA was NOT trusted" in result.output
    assert place.journal() == Absent()


# MARK: - `--use`


def test_up_use_selects_through_the_health_reading_it_decided_on(profile, runner, monkeypatch):
    """The scenario is selected before the relaunch, from the reading `up` already has: asking
    again would only widen the window in which the answer moves."""
    place = _fresh(monkeypatch, profile)
    selected = []
    monkeypatch.setattr(
        supervisor.api,
        "_control",
        lambda path, method="GET", payload=None, timeout=3.0, **_kw: (
            selected.append(payload.get("scenario") or payload.get("name")),
            {"active": payload.get("scenario") or payload.get("name")},
        )[1],
    )
    place.health.payload = {"scenariosNotWhole": {}, "scenarios": ["default", "orders-outage"]}

    result = runner.invoke(cli.cli, ["up", "--use", "orders-outage"])

    assert result.exit_code == 0, result.output
    assert selected == ["orders-outage"]


def test_up_use_refuses_to_relaunch_against_a_scenario_that_did_not_load_whole(profile, runner, monkeypatch):
    place = _fresh(monkeypatch, profile)
    place.health.payload = {"scenariosNotWhole": {"orders-outage": ["override 2 dropped"]}}

    result = runner.invoke(cli.cli, ["up", "--use", "orders-outage"])

    assert result.exit_code == 1
    assert "did not load whole" in result.output
    assert place.journal() == Absent(), "the acquisition unwound"


@pytest.mark.parametrize(
    "argv",
    [
        ["up", "--relaunch", "com.example.Store", "--no-relaunch"],
        ["up", "--use", "  "],
        ["up", "--use-file", "   "],
        ["up", "--use", "orders-outage", "--use-file", "/tmp/mock.json"],
    ],
)
def test_up_refuses_contradictory_usage_before_anything_starts(profile, runner, monkeypatch, argv):
    """ "Which of these two did you mean" is not a question to ask after the network has been
    rewired."""
    place = _fresh(monkeypatch, profile)

    result = runner.invoke(cli.cli, argv)

    assert result.exit_code == 2
    assert place.journal() == Absent() and place.network.calls == []


# MARK: - Attaching a second simulator


_SIM_A = {"udid": "PHONE-A", "name": "iPhone A", "state": "Booted", "isAvailable": True}
_SIM_B = {"udid": "PHONE-B", "name": "iPhone B", "state": "Booted", "isAvailable": True}


def test_up_attaches_a_second_simulator_to_the_same_profile_without_rewriting_the_pac(profile, runner, monkeypatch):
    from ownership import Simulator

    table = FakePsutil()
    proxy = table.spawn_ref(config.CONTROL_PORT, pid=7100)
    existing = record(proxy, devices=(Simulator("PHONE-A", "iPhone A"),))
    place = _fresh(
        monkeypatch,
        profile,
        services={"Wi-Fi": ("en0", ours())},
        journal=existing,
        table=table,
        health=FakeHealth(
            table,
            payload={
                "scenarios": ["default", "orders-outage"],
                "scenariosNotWhole": {},
                "devices": {
                    "PHONE-A": {"udid": "PHONE-A", "name": "iPhone A", "activeScenario": "default", "overrideCount": 0}
                },
            },
        ),
    )
    sim_calls = fake_simctl(monkeypatch, [_SIM_A, _SIM_B])
    trusted = []
    monkeypatch.setattr(sim, "trust_ca_in_sim", lambda s: (trusted.append(s.udid), (True, f"trusted {s}"))[1])

    result = runner.invoke(cli.cli, ["up", "--simulator", "PHONE-B", "--use", "orders-outage"])

    assert result.exit_code == 0, result.output
    assert place.network.setters() == [], "attaching must not rewrite the installed PAC"
    assert trusted == ["PHONE-B"]
    journal = place.journal()
    assert isinstance(journal, SessionRecord)
    assert [d.udid for d in journal.devices] == ["PHONE-A", "PHONE-B"]
    assert any("list" in call for call in sim_calls)


def test_up_use_file_attaches_inline_scenario_and_rejects_bad_file_before_starting(
    profile, runner, monkeypatch, tmp_path
):
    """`up --use-file PATH` validates upfront before touching the proxy, CA or PAC, and attaches
    with an inline scenario so launch requests meet it without touching the shared profile."""
    import json

    from ownership import Simulator

    bad_file = tmp_path / "bad.json"
    bad_file.write_text(json.dumps({"overrides": [{"mode": "replace", "statsu": 503}]}), encoding="utf-8")
    place = _fresh(monkeypatch, profile)
    bad = runner.invoke(cli.cli, ["up", "--use-file", str(bad_file)])
    assert bad.exit_code == 1
    assert place.journal() == Absent() and place.network.calls == []

    good_file = tmp_path / "inline-orders.json"
    good_file.write_text(
        json.dumps(
            {
                "name": "slot-b-mock",
                "overrides": [{"id": "ovr_b", "mode": "replace", "status": 503, "match": {"path": "/api/v1/orders"}}],
            }
        ),
        encoding="utf-8",
    )
    table = FakePsutil()
    proxy = table.spawn_ref(config.CONTROL_PORT, pid=7100)
    existing = record(proxy, devices=(Simulator("PHONE-A", "iPhone A"),))
    place = _fresh(
        monkeypatch,
        profile,
        services={"Wi-Fi": ("en0", ours())},
        journal=existing,
        table=table,
        health=FakeHealth(
            table,
            payload={
                "scenarios": ["default"],
                "scenariosNotWhole": {},
                "devices": {
                    "PHONE-A": {"udid": "PHONE-A", "name": "iPhone A", "activeScenario": "default", "overrideCount": 0}
                },
            },
        ),
    )
    fake_simctl(monkeypatch, [_SIM_A, _SIM_B])
    monkeypatch.setattr(sim, "trust_ca_in_sim", lambda s: (True, f"trusted {s}"))

    result = runner.invoke(cli.cli, ["up", "--simulator", "PHONE-B", "--use-file", str(good_file)])
    assert result.exit_code == 0, result.output
    assert "active: inline:slot-b-mock" in result.output
    assert place.network.setters() == []


def test_up_use_file_refuses_older_proxy_without_relaunching_the_app(profile, runner, monkeypatch, tmp_path):
    """An older proxy accepts `POST /__mock__/devices` while ignoring unknown `inlineScenario` and
    attaching `default`. `up --use-file` must refuse immediately before `_relaunch` runs, and roll
    back only the new device without disturbing siblings."""
    import json
    import urllib.parse

    from cli_doubles import _Response
    from ownership import Simulator

    mock_file = tmp_path / "inline-orders.json"
    mock_file.write_text(
        json.dumps({"name": "slot-b-mock", "overrides": [{"id": "ovr_b", "mode": "replace", "status": 503}]}),
        encoding="utf-8",
    )
    table = FakePsutil()
    proxy = table.spawn_ref(config.CONTROL_PORT, pid=7100)
    existing = record(proxy, devices=(Simulator("PHONE-A", "iPhone A"),))

    class LegacyAttachHealth(FakeHealth):
        def _open(self, request, timeout=1.5):
            parsed = urllib.parse.urlsplit(request.full_url)
            if parsed.path == "/__mock__/devices" and request.get_method() == "POST":
                body = json.loads((request.data or b"{}").decode())
                udid, name = body["udid"], body["name"]
                # Simulates an older proxy ignoring `inlineScenario` and attaching `default`.
                self.attached[udid] = {
                    "udid": udid,
                    "name": name,
                    "activeScenario": "default",
                    "overrideCount": 0,
                    "sequences": [],
                    "answers": [],
                }
                return _Response({"udid": udid, "name": name, "activeScenario": "default"})
            return super()._open(request, timeout)

    health = LegacyAttachHealth(
        table,
        payload={
            "scenarios": ["default"],
            "scenariosNotWhole": {},
            "devices": {
                "PHONE-A": {"udid": "PHONE-A", "name": "iPhone A", "activeScenario": "default", "overrideCount": 0}
            },
        },
    )
    place = _fresh(
        monkeypatch,
        profile,
        services={"Wi-Fi": ("en0", ours())},
        journal=existing,
        table=table,
        health=health,
    )
    fake_simctl(monkeypatch, [_SIM_A, _SIM_B])
    monkeypatch.setattr(sim, "trust_ca_in_sim", lambda s: (True, f"trusted {s}"))
    relaunched = []
    monkeypatch.setattr(
        sim, "_relaunch", lambda bundle, device: (relaunched.append((bundle, device.udid)), (True, ""))[1]
    )

    result = runner.invoke(
        cli.cli,
        ["up", "--simulator", "PHONE-B", "--relaunch", "com.example.Store", "--use-file", str(mock_file)],
    )

    assert result.exit_code == 1
    assert relaunched == [], "must never relaunch the app against `default` when inline mount was ignored"
    assert "PHONE-B" not in health.attached, "failed attach rolled back on the proxy"
    journal = place.journal()
    assert isinstance(journal, SessionRecord) and [d.udid for d in journal.devices] == ["PHONE-A"]


def test_up_use_file_fresh_start_succeeds_and_requests_fresh_final_health(profile, runner, monkeypatch, tmp_path):
    """Fresh `up --use-file` mounts inline on startup and queries `?fresh=1` for its final
    postcondition check."""
    import json
    import urllib.parse

    mock_file = tmp_path / "fresh.json"
    mock_file.write_text(
        json.dumps({"name": "fresh-mock", "overrides": [{"id": "ovr_1", "mode": "replace", "status": 503}]}),
        encoding="utf-8",
    )

    seen_queries: list[str] = []

    class RecordingHealth(FakeHealth):
        def _open(self, request, timeout=1.5):
            parsed = urllib.parse.urlsplit(request.full_url)
            if parsed.path == "/__mock__/health":
                seen_queries.append(parsed.query)
            return super()._open(request, timeout)

    table = FakePsutil()
    health = RecordingHealth(table, payload={"scenarios": ["default"], "scenariosNotWhole": {}, "devices": {}})
    place = _fresh(monkeypatch, profile, table=table, health=health)
    fake_simctl(monkeypatch, [_SIM_A])
    monkeypatch.setattr(sim, "trust_ca_in_sim", lambda s: (True, f"trusted {s}"))

    ok = runner.invoke(cli.cli, ["up", "--simulator", "PHONE-A", "--use-file", str(mock_file)])
    assert ok.exit_code == 0, ok.output
    assert "active: inline:fresh-mock" in ok.output
    assert "fresh=1" in seen_queries, "`_final_look` must bypass the healthy observation TTL cache"
    assert isinstance(place.journal(), SessionRecord)


def test_up_use_file_unwinds_cleanly_when_no_simulator_is_booted(profile, runner, monkeypatch, tmp_path):
    """When no simulator is booted on a fresh start, `up --use-file` unwinds cleanly."""
    import json

    mock_file = tmp_path / "fresh.json"
    mock_file.write_text(
        json.dumps({"name": "fresh-mock", "overrides": [{"id": "ovr_1", "mode": "replace", "status": 503}]}),
        encoding="utf-8",
    )
    place = _fresh(monkeypatch, profile)
    fake_simctl(monkeypatch, [])

    no_sim = runner.invoke(cli.cli, ["up", "--use-file", str(mock_file)])
    assert no_sim.exit_code == 1
    assert place.journal() == Absent()


def test_up_refuses_to_attach_a_simulator_that_is_already_attached(profile, runner, monkeypatch):
    from ownership import Simulator

    table = FakePsutil()
    proxy = table.spawn_ref(config.CONTROL_PORT, pid=7101)
    existing = record(proxy, devices=(Simulator("PHONE-A", "iPhone A"),))
    place = _fresh(
        monkeypatch,
        profile,
        services={"Wi-Fi": ("en0", ours())},
        journal=existing,
        table=table,
    )
    fake_simctl(monkeypatch, [_SIM_A, _SIM_B])

    result = runner.invoke(cli.cli, ["up", "--simulator", "PHONE-A"])

    assert result.exit_code == 1
    assert "already attached" in result.output
    assert place.journal() == existing
    assert place.network.setters() == []


def test_failed_attach_unwinds_only_the_new_simulator_and_keeps_the_existing_session(profile, runner, monkeypatch):
    from ownership import Simulator

    table = FakePsutil()
    proxy = table.spawn_ref(config.CONTROL_PORT, pid=7102)
    existing = record(proxy, devices=(Simulator("PHONE-A", "iPhone A"),))
    place = _fresh(
        monkeypatch,
        profile,
        services={"Wi-Fi": ("en0", ours())},
        journal=existing,
        table=table,
        health=FakeHealth(table, payload={"scenarios": ["default"], "scenariosNotWhole": {}}),
    )
    (profile / "profile.json").write_text(
        '{"hosts": ["api.example.com"], "simBundleId": "com.example.Store"}', encoding="utf-8"
    )
    config.reload_profile()
    fake_simctl(monkeypatch, [_SIM_A, _SIM_B], launch_status=1)

    detached = []
    monkeypatch.setattr(
        supervisor,
        "_detach_on_proxy",
        lambda udid, port, **_kw: (detached.append((udid, port)) or True, None),
    )

    result = runner.invoke(cli.cli, ["up", "--simulator", "PHONE-B"])

    assert result.exit_code == 1
    assert detached == [("PHONE-B", config.CONTROL_PORT)]
    assert place.journal() == existing, "existing simulator stays recorded"
    assert place.pac() == ours(), "existing PAC stays installed"
    assert table.alive(proxy.pid), "existing proxy keeps running"


def test_attach_still_detaches_on_unwind_when_post_response_is_lost(profile, runner, monkeypatch):
    """If POST /devices mutates the proxy and the HTTP response drops before reaching the CLI,
    unwind must still send DELETE so an unjournalled simulator is not left mocked."""
    from ownership import Simulator

    table = FakePsutil()
    proxy = table.spawn_ref(config.CONTROL_PORT, pid=7103)
    existing = record(proxy, devices=(Simulator("PHONE-A", "iPhone A"),))
    place = _fresh(
        monkeypatch,
        profile,
        services={"Wi-Fi": ("en0", ours())},
        journal=existing,
        table=table,
        health=FakeHealth(table, payload={"scenarios": ["default"], "scenariosNotWhole": {}}),
    )
    fake_simctl(monkeypatch, [_SIM_A, _SIM_B])
    detached = []
    monkeypatch.setattr(
        supervisor,
        "_detach_on_proxy",
        lambda udid, port, **_kw: (detached.append((udid, port)) or True, None),
    )
    monkeypatch.setattr(supervisor, "_attach_device_on_proxy", lambda *_a, **_kw: "transport lost")

    result = runner.invoke(cli.cli, ["up", "--simulator", "PHONE-B"])

    assert result.exit_code == 1
    assert detached == [("PHONE-B", config.CONTROL_PORT)]
    assert place.journal() == existing


def test_final_look_fails_and_unwinds_when_attached_device_disappears_from_proxy(profile, runner, monkeypatch):
    """`_final_look` must verify that the simulator is actually present in `health["devices"]` on
    the running proxy rather than declaring success over a missing device."""
    table = FakePsutil()
    started = table.spawn(config.CONTROL_PORT, pid=7104)
    # Startup health reports an empty `devices` map; final look ALSO reports empty `devices`
    # (simulating a concurrent DELETE racing the final check).
    health = FakeHealth(
        sequence=[
            answering(pid=started, scenarios=["default"], scenariosNotWhole={}, devices={}),
            answering(pid=started, scenarios=["default"], scenariosNotWhole={}, devices={}),
        ]
    )
    place = _fresh(monkeypatch, profile, table=table, health=health)
    spawning_proxy(monkeypatch, table, pid=started)

    result = runner.invoke(cli.cli, ["up"])

    assert result.exit_code == 1
    assert "not attached on the running proxy" in result.output
    assert place.journal() == Absent()


def test_failed_attach_with_failed_cleanup_keeps_b_recoverable_for_retry(profile, runner, monkeypatch):
    """Finding #3 (confirmed POST + failed relaunch + failed DELETE): B stays recorded in the
    journal and incomplete cleanup is reported so a later `down --simulator B` succeeds while
    preserving A's PAC and proxy."""
    from ownership import Simulator

    table = FakePsutil()
    proxy = table.spawn_ref(config.CONTROL_PORT, pid=7105)
    sim_a = Simulator("PHONE-A", "iPhone A")
    sim_b = Simulator("PHONE-B", "iPhone B")
    existing = record(proxy, devices=(sim_a,))
    place = _fresh(
        monkeypatch,
        profile,
        services={"Wi-Fi": ("en0", ours())},
        journal=existing,
        table=table,
        health=FakeHealth(table, payload={"scenarios": ["default"], "scenariosNotWhole": {}}),
    )
    (profile / "profile.json").write_text(
        '{"hosts": ["api.example.com"], "simBundleId": "com.example.Store"}', encoding="utf-8"
    )
    config.reload_profile()
    fake_simctl(monkeypatch, [_SIM_A, _SIM_B], launch_status=1)

    detach_attempts = []
    monkeypatch.setattr(
        supervisor,
        "_detach_on_proxy",
        lambda udid, port, **_kw: (detach_attempts.append(udid) and False, "connection reset"),
    )

    failed = runner.invoke(cli.cli, ["up", "--simulator", "PHONE-B"])
    assert failed.exit_code == 1
    assert "incomplete cleanup" in failed.output
    assert detach_attempts == ["PHONE-B"]
    assert place.journal().devices == (sim_a, sim_b), "B stays journalled until DELETE succeeds"

    # Now retry `down --simulator PHONE-B` with DELETE succeeding: A and PAC survive.
    monkeypatch.setattr(
        supervisor,
        "_detach_on_proxy",
        lambda udid, port, **_kw: (detach_attempts.append(udid) or True, None),
    )
    retry = runner.invoke(cli.cli, ["down", "--simulator", "PHONE-B"])
    assert retry.exit_code == 0, retry.output
    assert place.journal().devices == (sim_a,)
    assert place.pac() == ours()
    assert table.alive(proxy.pid)


def test_failed_attach_with_lost_post_response_and_failed_delete_records_b_for_retry(profile, runner, monkeypatch):
    """Finding #3 (lost POST response + failed DELETE): even when POST failed before updating the
    journal, a failed rollback DELETE must record B in the journal so `down --simulator B` can clean up."""
    from ownership import Simulator

    table = FakePsutil()
    proxy = table.spawn_ref(config.CONTROL_PORT, pid=7106)
    sim_a = Simulator("PHONE-A", "iPhone A")
    sim_b = Simulator("PHONE-B", "iPhone B")
    existing = record(proxy, devices=(sim_a,))
    place = _fresh(
        monkeypatch,
        profile,
        services={"Wi-Fi": ("en0", ours())},
        journal=existing,
        table=table,
        health=FakeHealth(table, payload={"scenarios": ["default"], "scenariosNotWhole": {}}),
    )
    fake_simctl(monkeypatch, [_SIM_A, _SIM_B])
    monkeypatch.setattr(supervisor, "_attach_device_on_proxy", lambda *_a, **_kw: "transport lost")
    monkeypatch.setattr(supervisor, "_detach_on_proxy", lambda *_a, **_kw: (False, "connection refused"))

    failed = runner.invoke(cli.cli, ["up", "--simulator", "PHONE-B"])
    assert failed.exit_code == 1
    assert "incomplete cleanup" in failed.output
    assert place.journal().devices == (sim_a, sim_b)

    monkeypatch.setattr(supervisor, "_detach_on_proxy", lambda *_a, **_kw: (True, None))
    retry = runner.invoke(cli.cli, ["down", "--simulator", "PHONE-B"])
    assert retry.exit_code == 0, retry.output
    assert place.journal().devices == (sim_a,)
    assert place.pac() == ours()


def test_attach_refuses_when_profile_hosts_changed_since_proxy_started(profile, runner, monkeypatch):
    """Finding #10: editing `profile.json` hosts while A runs must stop B from attaching to a
    stale PAC, without disturbing A or exposing hostnames in `/health`."""
    from ownership import Simulator

    table = FakePsutil()
    proxy = table.spawn_ref(config.CONTROL_PORT, pid=7107)
    existing = record(proxy, devices=(Simulator("PHONE-A", "iPhone A"),))
    # Startup proxy was configured for api.example.com.
    (profile / "profile.json").write_text('{"hosts": ["api.example.com"]}', encoding="utf-8")
    config.reload_profile()
    startup_hosts_fp = config.hosts_fingerprint()

    place = _fresh(
        monkeypatch,
        profile,
        services={"Wi-Fi": ("en0", ours())},
        journal=existing,
        table=table,
        health=FakeHealth(
            table,
            payload={
                "scenarios": ["default"],
                "scenariosNotWhole": {},
                "hostsFingerprint": startup_hosts_fp,
            },
        ),
    )
    # Now edit the profile on disk to shop.example.com before attaching B.
    (profile / "profile.json").write_text('{"hosts": ["shop.example.com"]}', encoding="utf-8")
    ca_calls = []
    monkeypatch.setattr(sim, "trust_ca_in_sim", lambda s: (ca_calls.append(s) or True, "trusted"))
    fake_simctl(monkeypatch, [_SIM_A, _SIM_B])

    result = runner.invoke(cli.cli, ["up", "--simulator", "PHONE-B"])

    assert result.exit_code == 1
    assert "changed since the running proxy started" in result.output
    assert "shop.example.com" not in result.output and "api.example.com" not in result.output
    assert ca_calls == [], "must refuse before trusting CA"
    assert place.journal() == existing
    assert place.pac() == ours()


def test_attach_succeeds_after_network_service_is_renamed_on_same_interface(profile, runner, monkeypatch):
    """Finding #12: if Wi-Fi (en0) is renamed to Office Wi-Fi while A runs, attaching B resolves
    the service by its recorded interface during both initial and final checks."""
    from ownership import ServiceRef, Simulator

    table = FakePsutil()
    proxy = table.spawn_ref(config.CONTROL_PORT, pid=7108)
    sim_a = Simulator("PHONE-A", "iPhone A")
    existing = record(proxy, service=ServiceRef(name="Wi-Fi", device="en0"), devices=(sim_a,))
    place = _fresh(
        monkeypatch,
        profile,
        services={"Office Wi-Fi": ("en0", ours())},
        journal=existing,
        table=table,
        health=FakeHealth(
            table,
            payload={
                "scenarios": ["default"],
                "scenariosNotWhole": {},
                "devices": {
                    "PHONE-A": {
                        "udid": "PHONE-A",
                        "name": "iPhone A",
                        "activeScenario": "default",
                        "overrideCount": 0,
                        "sequences": [],
                        "answers": [],
                    }
                },
            },
        ),
    )
    fake_simctl(monkeypatch, [_SIM_A, _SIM_B])

    result = runner.invoke(cli.cli, ["up", "--simulator", "PHONE-B", "--no-relaunch"])

    assert result.exit_code == 0, result.output
    assert [d.udid for d in place.journal().devices] == ["PHONE-A", "PHONE-B"]
    assert place.pac("Office Wi-Fi") == ours()


def test_attach_refuses_unknown_use_scenario_before_trusting_ca(profile, runner, monkeypatch):
    """Finding #13: `up --simulator B --use typo` against a running session must fail before
    touching B's keychain, posting to `/__mock__/devices`, or relaunching B."""
    from ownership import Simulator

    table = FakePsutil()
    proxy = table.spawn_ref(config.CONTROL_PORT, pid=7109)
    existing = record(proxy, devices=(Simulator("PHONE-A", "iPhone A"),))
    place = _fresh(
        monkeypatch,
        profile,
        services={"Wi-Fi": ("en0", ours())},
        journal=existing,
        table=table,
        health=FakeHealth(table, payload={"scenarios": ["default", "checkout"], "scenariosNotWhole": {}}),
    )
    calls = fake_simctl(monkeypatch, [_SIM_A, _SIM_B])
    ca_calls = []
    monkeypatch.setattr(sim, "trust_ca_in_sim", lambda s: (ca_calls.append(s) or True, "trusted"))

    result = runner.invoke(cli.cli, ["up", "--simulator", "PHONE-B", "--use", "typo"])

    assert result.exit_code == 1
    assert "no scenario named 'typo'" in result.output
    assert ca_calls == [], "must not trust CA for a typo scenario"
    assert not any("launch" in c or "keychain" in c for c in calls)
    assert place.journal() == existing
