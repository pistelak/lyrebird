"""`lyrebird down`: the one recovery command, and the order it does things in.

Restore, then release the journal, then stop the proxy. The order is the whole design: a journal
kept after a successful restore let a *later* `down` read a baseline the operator had since enabled
by hand as RESUMABLE and switch it off again. With the journal gone the second `down` says "no
session" and touches nothing.

`down` reads no health and asks no proxy: it works from the journal, from any profile, port or
directory.
"""

import psutil
import pytest

import cli
import config
import netproxy
import session
from cli_doubles import CORPORATE, WIFI, FakeNetwork, FakeProc, FakePsutil, ours, ours_off, owner, record, world
from ownership import Absent, Pac, ServiceRef, SessionRecord

EMPTY = Pac("", False)
OTHER = Pac("http://proxy.example.net/other.pac", True)


def _up(monkeypatch, *, baseline=EMPTY, pac=None, services=None, route="en0", service=WIFI, table=None):
    """A machine with a live session: a journalled proxy, and the PAC it installed."""
    table = table if table is not None else FakePsutil()
    proxy = table.spawn_ref(config.CONTROL_PORT)
    found = ours() if pac is None else pac
    place = world(
        monkeypatch,
        record(proxy, baseline=baseline, service=service),
        services=services or {service.name: (service.device, found)},
        route=route,
        table=table,
    )
    place.proxy = proxy
    return place


# MARK: - nothing to stop


def test_down_with_no_session_exits_0(runner, monkeypatch):
    place = world(monkeypatch, None)

    result = runner.invoke(cli.cli, ["down"])

    assert result.exit_code == 0, result.output
    assert "nothing to stop" in result.output
    assert place.network.calls == [], "nothing was even read"


def test_down_on_a_machine_with_no_session_root_exits_0(runner, monkeypatch, tmp_path):
    monkeypatch.setattr(session, "default_root", lambda: tmp_path / "never-created")
    world(monkeypatch, None)

    result = runner.invoke(cli.cli, ["down"])

    assert result.exit_code == 0, result.output


def test_down_refuses_an_unreadable_journal_and_touches_nothing(runner, monkeypatch):
    """The bytes may still describe somebody's PAC. Guessing at them is how a `down` restores a
    baseline nobody read — so it says what to do by hand and changes nothing."""
    place = world(monkeypatch, None)
    place.session.journal_path.write_text("{not json}", encoding="utf-8")

    result = runner.invoke(cli.cli, ["down"])

    assert result.exit_code == 1
    assert "cannot be read" in result.output and "setautoproxystate" in result.output
    assert place.network.calls == []
    assert place.session.journal_path.exists(), "the bytes are left for the operator"


# MARK: - restoring


def test_down_switches_our_pac_off_and_releases_the_journal(runner, monkeypatch):
    place = _up(monkeypatch)

    result = runner.invoke(cli.cli, ["down"])

    assert result.exit_code == 0, result.output
    assert "direct networking restored" in result.output
    assert place.pac() == ours_off(), "macOS rejects an empty URL, so Off is the flag alone"
    assert place.journal() == Absent()
    assert not place.table.alive(place.proxy.pid)


def test_down_puts_a_configured_baseline_back(runner, monkeypatch):
    place = _up(monkeypatch, baseline=CORPORATE)

    result = runner.invoke(cli.cli, ["down"])

    assert result.exit_code == 0, result.output
    assert CORPORATE.url in result.output
    assert place.pac() == CORPORATE
    assert place.journal() == Absent()


def test_down_finishes_a_restore_that_failed_half_way(runner, monkeypatch):
    """RESUMABLE: the URL is already the baseline's and only the flag is wrong — one command, and
    the journal was kept by the `down` that could not finish."""
    place = _up(monkeypatch, baseline=CORPORATE, pac=Pac(CORPORATE.url, False))

    result = runner.invoke(cli.cli, ["down"])

    assert result.exit_code == 0, result.output
    assert place.pac() == CORPORATE
    assert [call[1] for call in place.network.setters()] == ["-setautoproxystate"], "one command, not two"


def test_down_over_an_already_restored_pac_writes_nothing(runner, monkeypatch):
    place = _up(monkeypatch, baseline=CORPORATE, pac=CORPORATE)

    result = runner.invoke(cli.cli, ["down"])

    assert result.exit_code == 0, result.output
    assert place.network.setters() == []
    assert place.journal() == Absent()


@pytest.mark.parametrize(
    ("baseline", "found", "expected"),
    [
        (EMPTY, ours(), ["-setautoproxystate"]),
        (EMPTY, ours_off(), []),  # the residue an Off restore leaves already satisfies it
        (EMPTY, EMPTY, []),
        (CORPORATE, ours(), ["-setautoproxyurl"]),  # setting the URL switches it on as a side effect
        (CORPORATE, Pac(CORPORATE.url, False), ["-setautoproxystate"]),
        (Pac(CORPORATE.url, False), ours(), ["-setautoproxyurl", "-setautoproxystate"]),
    ],
)
def test_restore_issues_exactly_the_commands_the_target_needs(runner, monkeypatch, baseline, found, expected):
    """Every class × target, over the real recipe. A target already satisfied costs zero writes and
    is still a success; a disabled configured baseline costs the URL *and* the flag, because
    `-setautoproxyurl` switches the PAC on."""
    place = _up(monkeypatch, baseline=baseline, pac=found)

    result = runner.invoke(cli.cli, ["down"])

    assert result.exit_code == 0, result.output
    assert [call[1] for call in place.network.setters()] == expected


def test_down_keeps_the_journal_when_a_setter_changes_nothing(runner, monkeypatch):
    """`networksetup` exits 0 without applying its change. Read back, that is an open obligation
    kept — never one abandoned with "stopped" printed over it."""
    place = _up(monkeypatch, baseline=CORPORATE)
    place.network.inert_setters()

    result = runner.invoke(cli.cli, ["down"])

    assert result.exit_code == 1
    assert "did not restore" in result.output
    assert isinstance(place.journal(), SessionRecord), "the journal is the only record of the baseline"


def test_down_keeps_the_journal_when_a_setter_fails(runner, monkeypatch):
    place = _up(monkeypatch, baseline=CORPORATE)
    place.network.fail_at(3)  # the first setter, after the service table and the PAC read

    result = runner.invoke(cli.cli, ["down"])

    assert result.exit_code == 1
    assert "could not restore" in result.output
    assert isinstance(place.journal(), SessionRecord)


# MARK: - a PAC that is no longer this session's


def test_down_over_a_foreign_pac_prints_the_baseline_and_keeps_the_journal(runner, monkeypatch):
    """A hand-set PAC is never written over. The proxy still goes — nothing should keep routing to
    it — and the journal stays: it is the only durable record of what was there before, and once
    the operator has put that back by hand, the next `down` finds it in place and releases."""
    place = _up(monkeypatch, baseline=CORPORATE, pac=OTHER)

    result = runner.invoke(cli.cli, ["down"])

    assert result.exit_code == 1
    assert CORPORATE.url in result.output and "not restored" in result.output
    assert str(place.session.journal_path) in result.output, "the way out for somebody who meant it"
    assert place.pac() == OTHER, "untouched"
    assert place.network.setters() == []
    assert isinstance(place.journal(), SessionRecord)
    assert not place.table.alive(place.proxy.pid), "the proxy is stopped even so"

    place.network.set_pac("Wi-Fi", CORPORATE)  # by hand
    again = runner.invoke(cli.cli, ["down"])
    assert again.exit_code == 0 and "stopped" in again.output
    assert place.network.setters() == [], "found in place: nothing written"
    assert isinstance(place.journal(), Absent)


def test_down_keeps_the_journal_when_the_service_is_gone(runner, monkeypatch):
    place = _up(
        monkeypatch,
        baseline=CORPORATE,
        service=ServiceRef(name="Wi-Fi", device="en9"),
        services={"Wi-Fi": ("en0", ours())},
    )

    result = runner.invoke(cli.cli, ["down"])

    assert result.exit_code == 1
    assert "is gone" in result.output and CORPORATE.url in result.output
    assert place.network.setters() == []
    assert isinstance(place.journal(), SessionRecord)


def test_down_keeps_the_journal_when_the_service_is_ambiguous(runner, monkeypatch):
    place = _up(
        monkeypatch,
        baseline=CORPORATE,
        # The recorded name is gone and two services now carry its device: which one holds the PAC
        # is not something this Mac can be asked.
        services={"Work Wi-Fi": ("en0", ours()), "Wi-Fi copy": ("en0", EMPTY)},
    )

    result = runner.invoke(cli.cli, ["down"])

    assert result.exit_code == 1
    assert "ambiguous" in result.output
    assert isinstance(place.journal(), SessionRecord)


def test_down_keeps_the_journal_when_the_service_table_cannot_be_read(runner, monkeypatch):
    """A table that could not be read is not a service that is gone, and neither is a reason to
    write: both keep the journal, and only one of them says the service is missing."""
    place = _up(monkeypatch, baseline=CORPORATE)
    place.network.fail_at(1)

    result = runner.invoke(cli.cli, ["down"])

    assert result.exit_code == 1
    assert place.network.setters() == []
    assert isinstance(place.journal(), SessionRecord)


def test_down_keeps_the_journal_when_the_pac_cannot_be_read(runner, monkeypatch):
    place = _up(monkeypatch, baseline=CORPORATE)
    place.network.fail_at(2)  # the PAC read, after the service table

    result = runner.invoke(cli.cli, ["down"])

    assert result.exit_code == 1
    assert "could not be read" in result.output
    assert isinstance(place.journal(), SessionRecord)


def test_down_resolves_a_renamed_service_by_device(runner, monkeypatch):
    """The name is what `networksetup` takes; the device is what survives a rename. Writing to
    whatever now carries the old name would be somebody else's settings."""
    place = _up(monkeypatch, baseline=CORPORATE)
    place.network.rename("Wi-Fi", "Work Wi-Fi")

    result = runner.invoke(cli.cli, ["down"])

    assert result.exit_code == 0, result.output
    assert place.pac("Work Wi-Fi") == CORPORATE


def test_down_restores_a_service_that_is_disabled(runner, monkeypatch):
    """A `(*)` entry is still listed and still holds its PAC."""
    place = _up(monkeypatch, baseline=CORPORATE)
    place.network.disabled.add("Wi-Fi")

    result = runner.invoke(cli.cli, ["down"])

    assert result.exit_code == 0, result.output
    assert place.pac() == CORPORATE


# MARK: - stopping the proxy


def test_down_reports_a_proxy_that_will_not_stop_after_the_settings_are_back(runner, monkeypatch):
    table = FakePsutil()
    place = _up(monkeypatch, baseline=CORPORATE, table=table)
    spec = table.processes[place.proxy.pid]
    spec.dies = False  # it ignores SIGTERM and survives SIGKILL
    spec.waits = [psutil.TimeoutExpired(0.1), psutil.TimeoutExpired(0.1)]

    result = runner.invoke(cli.cli, ["down"])

    assert result.exit_code == 1
    assert f"kill -9 {place.proxy.pid}" in result.output
    assert place.pac() == CORPORATE, "the settings are back all the same"
    assert place.journal() == Absent(), "and the journal is released"


def test_down_never_touches_the_pac_after_a_restore_whose_stop_failed(runner, monkeypatch):
    """The reason the journal goes before the proxy is signalled.

    Kept, a later `down` would read a baseline the operator has since enabled by hand as RESUMABLE
    and switch it off again. Gone, the second `down` says "no session" and writes nothing.
    """
    table = FakePsutil()
    place = _up(monkeypatch, baseline=CORPORATE, table=table)
    spec = table.processes[place.proxy.pid]
    spec.dies = False  # the stop fails, and the restore before it did not
    spec.waits = [psutil.TimeoutExpired(0.1), psutil.TimeoutExpired(0.1)]
    assert runner.invoke(cli.cli, ["down"]).exit_code == 1
    place.network.set_pac("Wi-Fi", Pac(CORPORATE.url, False))  # the operator switches it off by hand
    before = len(place.network.calls)

    result = runner.invoke(cli.cli, ["down"])

    assert result.exit_code == 0, result.output
    assert "nothing to stop" in result.output
    assert place.network.calls[before:] == [], "the second down reads nothing and writes nothing"
    assert place.pac() == Pac(CORPORATE.url, False)


def test_down_refuses_to_signal_a_pid_it_cannot_prove_is_this_sessions(runner, monkeypatch):
    """A reused pid. The marker and the port match and the create time does not, which is a clock
    step and a reuse at once — neither is proof, and doubt never signals."""
    table = FakePsutil()
    place = _up(monkeypatch, baseline=CORPORATE, table=table)
    table.processes[place.proxy.pid].create_time = place.proxy.create_time + 5

    result = runner.invoke(cli.cli, ["down"])

    assert result.exit_code == 1
    assert f"kill -9 {place.proxy.pid}" in result.output and "could not be proved" in result.output
    assert table.signalled == []
    assert place.pac() == CORPORATE and place.journal() == Absent()


def test_down_says_stopped_when_the_recorded_proxy_is_already_gone(runner, monkeypatch):
    table = FakePsutil()
    place = _up(monkeypatch, baseline=CORPORATE, table=table)
    table.processes[place.proxy.pid].gone = True

    result = runner.invoke(cli.cli, ["down"])

    assert result.exit_code == 0, result.output
    assert "stopped" in result.output
    assert table.signalled == []


# MARK: - from anywhere


@pytest.mark.parametrize(
    "different",
    [{"port": 9099}, {"fingerprint": "deadbeef"}, {"state_root": "/tmp/lyrebird-tests/elsewhere"}],
    ids=["another control port", "another profile", "another state directory"],
)
def test_down_restores_a_session_it_does_not_own(runner, monkeypatch, different):
    """There is one session per user and `down` is the only recovery command: it must work from any
    profile, port or directory, and it reads no health to find out."""
    holder = owner(**different)
    table = FakePsutil()
    proxy = table.spawn_ref(holder.control_port)
    place = world(
        monkeypatch,
        record(proxy, baseline=CORPORATE, owned_by=holder),
        services={"Wi-Fi": ("en0", ours(holder.control_port))},
        table=table,
    )

    result = runner.invoke(cli.cli, ["down"])

    assert result.exit_code == 0, result.output
    assert place.pac() == CORPORATE
    assert place.journal() == Absent()


def test_down_asks_no_proxy_at_all(runner, monkeypatch):
    """No health reading anywhere in `down`: a proxy with a hung control port must not be able to
    stop the network being put back."""
    place = _up(monkeypatch, baseline=CORPORATE)

    def refuse(*_args, **_kwargs):
        raise AssertionError("`down` must not read health")

    monkeypatch.setattr(cli.supervisor.api, "_health", refuse)

    result = runner.invoke(cli.cli, ["down"])

    assert result.exit_code == 0, result.output
    assert place.pac() == CORPORATE


def test_down_refuses_while_another_command_holds_the_lock(runner, monkeypatch):
    place = _up(monkeypatch, baseline=CORPORATE)
    monkeypatch.setattr(session.Session, "locked", _busy)

    result = runner.invoke(cli.cli, ["down"])

    assert result.exit_code == 1
    assert place.network.calls == []


def _busy(self, timeout=None):
    raise session.LockBusy(f"another Lyrebird command is holding {self.lock_path}")


def test_down_reports_a_journal_it_could_not_remove(runner, monkeypatch):
    """The settings are back, so that is said first — but a journal still on disk is a session the
    next `up` refuses over, and the operator has to hear the path."""
    place = _up(monkeypatch, baseline=CORPORATE)

    def refuse(_self):
        raise OSError(13, "permission denied")

    monkeypatch.setattr(session.Session, "unlink", refuse)

    result = runner.invoke(cli.cli, ["down"])

    assert result.exit_code == 1
    assert "could not be removed" in result.output
    assert place.pac() == CORPORATE


def test_down_hands_no_descriptor_to_networksetup(runner, monkeypatch):
    """The lock is `O_CLOEXEC` and no command is given a descriptor of its own: a `networksetup`
    that inherited the lock would hold it past this command's exit."""
    place = _up(monkeypatch, baseline=CORPORATE)
    extra = []

    def recording(args, check=False, **kwargs):
        extra.append(kwargs)
        return place.network._run(args, check=check)

    monkeypatch.setattr(netproxy, "_run", recording)

    assert runner.invoke(cli.cli, ["down"]).exit_code == 0
    assert extra and all(kwargs == {} for kwargs in extra)


def test_a_process_that_is_not_a_proxy_on_our_port_is_never_signalled(runner, monkeypatch):
    table = FakePsutil()
    place = _up(monkeypatch, baseline=CORPORATE, table=table)
    table.processes[place.proxy.pid] = FakeProc(
        cmdline=["/usr/bin/vim", "notes.txt"], create_time=place.proxy.create_time
    )

    result = runner.invoke(cli.cli, ["down"])

    assert result.exit_code == 0, result.output
    assert table.signalled == []


def test_down_restores_over_a_network_whose_route_has_moved(runner, monkeypatch):
    """`down` never asks where the route is: the journal names the service it installed on, and
    that is the one to put back."""
    table = FakePsutil()
    proxy = table.spawn_ref(config.CONTROL_PORT)
    network = FakeNetwork({"Wi-Fi": ("en0", ours()), "Ethernet": ("en5", EMPTY)}, route="en5")
    place = world(monkeypatch, record(proxy, baseline=CORPORATE), table=table)
    place.network = network.install(monkeypatch)

    result = runner.invoke(cli.cli, ["down"])

    assert result.exit_code == 0, result.output
    assert place.pac("Wi-Fi") == CORPORATE
    assert place.pac("Ethernet") == EMPTY


# MARK: - Per-simulator detach, stale reaping, and `--all`


def test_down_simulator_detaches_one_and_keeps_the_other_running(runner, monkeypatch):
    from cli_doubles import fake_simctl
    from ownership import Simulator

    table = FakePsutil()
    proxy = table.spawn_ref(config.CONTROL_PORT)
    sim_a = Simulator("PHONE-A", "iPhone A")
    sim_b = Simulator("PHONE-B", "iPhone B")
    place = world(
        monkeypatch,
        record(proxy, devices=(sim_a, sim_b)),
        services={"Wi-Fi": ("en0", ours())},
        table=table,
    )
    fake_simctl(
        monkeypatch,
        [
            {"udid": "PHONE-A", "name": "iPhone A", "state": "Booted"},
            {"udid": "PHONE-B", "name": "iPhone B", "state": "Booted"},
        ],
    )

    result = runner.invoke(cli.cli, ["down", "--simulator", "PHONE-A"])

    assert result.exit_code == 0, result.output
    assert "detached" in result.output and "PHONE-B" in result.output
    assert place.pac() == ours(), "PAC stays installed while PHONE-B is still attached"
    assert table.alive(proxy.pid), "proxy stays running"
    remaining = place.journal()
    assert isinstance(remaining, SessionRecord) and remaining.devices == (sim_b,)

    # Detaching the last simulator stops the proxy and restores the PAC.
    last = runner.invoke(cli.cli, ["down", "--simulator", "PHONE-B"])
    assert last.exit_code == 0, last.output
    assert place.pac() == ours_off()
    assert place.journal() == Absent()
    assert not table.alive(proxy.pid)


def test_bare_down_refuses_when_two_booted_simulators_are_attached(runner, monkeypatch):
    from cli_doubles import fake_simctl
    from ownership import Simulator

    table = FakePsutil()
    proxy = table.spawn_ref(config.CONTROL_PORT)
    sim_a = Simulator("PHONE-A", "iPhone A")
    sim_b = Simulator("PHONE-B", "iPhone B")
    place = world(
        monkeypatch,
        record(proxy, devices=(sim_a, sim_b)),
        services={"Wi-Fi": ("en0", ours())},
        table=table,
    )
    fake_simctl(
        monkeypatch,
        [
            {"udid": "PHONE-A", "name": "iPhone A", "state": "Booted"},
            {"udid": "PHONE-B", "name": "iPhone B", "state": "Booted"},
        ],
    )

    result = runner.invoke(cli.cli, ["down"])

    assert result.exit_code == 1
    assert "2 simulators are attached" in result.output
    assert "--simulator" in result.output and "--all" in result.output
    assert place.pac() == ours()
    assert table.alive(proxy.pid)


def test_down_all_tears_down_multi_simulator_session_without_simctl(runner, monkeypatch):
    from cli_doubles import fake_simctl
    from ownership import Simulator

    table = FakePsutil()
    proxy = table.spawn_ref(config.CONTROL_PORT)
    place = world(
        monkeypatch,
        record(proxy, devices=(Simulator("PHONE-A", "iPhone A"), Simulator("PHONE-B", "iPhone B"))),
        services={"Wi-Fi": ("en0", ours())},
        table=table,
    )
    sim_calls = fake_simctl(monkeypatch, [])

    result = runner.invoke(cli.cli, ["down", "--all"])

    assert result.exit_code == 0, result.output
    assert sim_calls == [], "`down --all` must never depend on simctl"
    assert place.pac() == ours_off()
    assert place.journal() == Absent()
    assert not table.alive(proxy.pid)


def test_down_simulator_reaps_shutdown_sibling_and_restores_pac(runner, monkeypatch):
    from cli_doubles import fake_simctl
    from ownership import Simulator

    table = FakePsutil()
    proxy = table.spawn_ref(config.CONTROL_PORT)
    place = world(
        monkeypatch,
        record(proxy, devices=(Simulator("PHONE-A", "iPhone A"), Simulator("PHONE-B", "iPhone B"))),
        services={"Wi-Fi": ("en0", ours())},
        table=table,
    )
    fake_simctl(
        monkeypatch,
        [
            {"udid": "PHONE-A", "name": "iPhone A", "state": "Booted"},
            {"udid": "PHONE-B", "name": "iPhone B", "state": "Shutdown"},
        ],
    )

    result = runner.invoke(cli.cli, ["down", "--simulator", "PHONE-A"])

    assert result.exit_code == 0, result.output
    assert "reaped shut-down simulator" in result.output
    assert place.pac() == ours_off()
    assert place.journal() == Absent()
    assert not table.alive(proxy.pid)


def test_down_simulator_refuses_an_unknown_device(runner, monkeypatch):
    from ownership import Simulator

    table = FakePsutil()
    proxy = table.spawn_ref(config.CONTROL_PORT)
    place = world(
        monkeypatch,
        record(proxy, devices=(Simulator("PHONE-A", "iPhone A"),)),
        services={"Wi-Fi": ("en0", ours())},
        table=table,
    )

    result = runner.invoke(cli.cli, ["down", "--simulator", "NO-SUCH"])

    assert result.exit_code == 1
    assert "not attached" in result.output
    assert place.pac() == ours()
    assert table.alive(proxy.pid)


def test_down_simulator_keeps_journal_when_detach_fails_on_live_proxy(runner, monkeypatch):
    """If the proxy stays running and DELETE /devices fails, `down --simulator` must not drop the
    device from the journal and claim success while the proxy is still mocking it."""
    import supervisor
    from cli_doubles import fake_simctl
    from ownership import Simulator

    table = FakePsutil()
    proxy = table.spawn_ref(config.CONTROL_PORT)
    sim_a = Simulator("PHONE-A", "iPhone A")
    sim_b = Simulator("PHONE-B", "iPhone B")
    place = world(
        monkeypatch,
        record(proxy, devices=(sim_a, sim_b)),
        services={"Wi-Fi": ("en0", ours())},
        table=table,
    )
    fake_simctl(
        monkeypatch,
        [
            {"udid": "PHONE-A", "name": "iPhone A", "state": "Booted"},
            {"udid": "PHONE-B", "name": "iPhone B", "state": "Booted"},
        ],
    )
    monkeypatch.setattr(supervisor, "_detach_on_proxy", lambda _udid, _port, **_kw: (False, "connection reset"))

    result = runner.invoke(cli.cli, ["down", "--simulator", "PHONE-A"])

    assert result.exit_code == 1
    assert "could not detach" in result.output
    assert place.journal().devices == (sim_a, sim_b)


def test_top_level_simulator_flag_contradicts_down_all_but_env_var_does_not(runner, monkeypatch):
    from ownership import Simulator

    table = FakePsutil()
    proxy = table.spawn_ref(config.CONTROL_PORT)
    place = world(
        monkeypatch,
        record(proxy, devices=(Simulator("PHONE-A", "iPhone A"), Simulator("PHONE-B", "iPhone B"))),
        services={"Wi-Fi": ("en0", ours())},
        table=table,
    )

    refused = runner.invoke(cli.cli, ["--simulator", "PHONE-A", "down", "--all"])
    assert refused.exit_code == 2
    assert "contradict" in refused.output
    assert table.alive(proxy.pid)

    # An ambient LYREBIRD_SIMULATOR in the shell must not block emergency `down --all`.
    monkeypatch.setenv("LYREBIRD_SIMULATOR", "PHONE-A")
    config.configure()
    ok = runner.invoke(cli.cli, ["down", "--all"])
    assert ok.exit_code == 0, ok.output
    assert place.journal() == Absent()


def test_down_simulator_without_profile_sends_journal_owner_fingerprint(runner, monkeypatch):
    """`down --simulator` works from any working directory without `--profile`, so its DELETE call
    must authorize with the session owner's profile fingerprint recorded in the journal rather than
    whatever default profile `config` loaded."""
    import api
    from cli_doubles import fake_simctl
    from ownership import Simulator

    class _OkResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def read(self):
            return b'{"ok": true}'

    table = FakePsutil()
    proxy = table.spawn_ref(config.CONTROL_PORT)
    sim_a = Simulator("PHONE-A", "iPhone A")
    sim_b = Simulator("PHONE-B", "iPhone B")
    journal_owner = owner(fingerprint="deadbeef1234", state_root="/other/profile")
    assert journal_owner.profile_fingerprint != config.PROFILE_FINGERPRINT
    place = world(
        monkeypatch,
        record(proxy, owned_by=journal_owner, devices=(sim_a, sim_b)),
        services={"Wi-Fi": ("en0", ours())},
        table=table,
    )
    fake_simctl(
        monkeypatch,
        [
            {"udid": "PHONE-A", "name": "iPhone A", "state": "Booted"},
            {"udid": "PHONE-B", "name": "iPhone B", "state": "Booted"},
        ],
    )
    seen = []

    def fake_open(req, timeout):
        seen.append((req.get_method(), req.full_url, req.get_header("X-lyrebird-profile")))
        return _OkResponse()

    monkeypatch.setattr(api, "_open", fake_open)

    result = runner.invoke(cli.cli, ["down", "--simulator", "PHONE-A"])

    assert result.exit_code == 0, result.output
    assert seen == [("DELETE", f"http://127.0.0.1:{config.CONTROL_PORT}/__mock__/devices/PHONE-A", "deadbeef1234")]
    assert place.journal().devices == (sim_b,)


def test_direct_api_attachment_is_visible_to_cli_teardown_and_preserves_sibling(profile, runner, monkeypatch):
    """Finding #2: attach B via `POST /__mock__/devices` while A is running from CLI, then
    `down --simulator A` keeps B's proxy, scenario and run ID alive; detaching B restores PAC."""
    import asyncio
    import json
    import os
    import threading
    import urllib.request

    from aiohttp import web

    import api
    import control
    from cli_doubles import fake_simctl
    from ownership import Simulator
    from store import Store

    (profile / "scenarios").mkdir(parents=True, exist_ok=True)
    (profile / "scenarios" / "default.json").write_text(
        json.dumps({"overrides": [{"id": "ovr_a", "mode": "replace", "status": 200, "match": {"path": "/a"}}]}),
        encoding="utf-8",
    )
    (profile / "scenarios" / "checkout.json").write_text(
        json.dumps({"overrides": [{"id": "ovr_b", "mode": "replace", "status": 503, "match": {"path": "/b"}}]}),
        encoding="utf-8",
    )

    store = Store()
    store.attach_device("PHONE-A", "iPhone A", "default")

    async def meta():
        return {
            "proxyUp": True,
            "intercepting": True,
            "profileFingerprint": config.PROFILE_FINGERPRINT,
            "pid": os.getpid(),
        }

    # Start a real control server on an ephemeral loopback port in a background thread.
    ready = threading.Event()
    port_box: dict[str, int] = {}
    stop_loop: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Event]] = {}

    def serve():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        async def main():
            app = control.make_app(store, meta)
            web_runner = web.AppRunner(app)
            await web_runner.setup()
            site = web.TCPSite(web_runner, "127.0.0.1", 0)
            await site.start()
            sock_port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
            port_box["port"] = sock_port
            ev = asyncio.Event()
            stop_loop["ctrl"] = (loop, ev)
            ready.set()
            await ev.wait()
            await web_runner.cleanup()

        loop.run_until_complete(main())
        loop.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    assert ready.wait(5.0)
    port = port_box["port"]

    try:
        monkeypatch.setattr(config, "CONTROL_PORT", port)
        monkeypatch.setattr(config, "CONTROL_ORIGIN", f"http://127.0.0.1:{port}")
        monkeypatch.setattr(config, "CONTROL_HOST_HEADER", f"127.0.0.1:{port}")
        monkeypatch.setattr(api, "CONTROL", f"http://127.0.0.1:{port}")

        table = FakePsutil()
        proxy = table.spawn_ref(port, pid=os.getpid())
        sim_a = Simulator("PHONE-A", "iPhone A")
        place = world(
            monkeypatch,
            record(proxy, devices=(sim_a,)),
            services={"Wi-Fi": ("en0", ours(port))},
            table=table,
        )
        # Restore the real HTTP opener so CLI calls hit our real control server.
        monkeypatch.setattr(api, "_open", lambda req, timeout: api._OPENER.open(req, timeout=timeout))
        fake_simctl(
            monkeypatch,
            [
                {"udid": "PHONE-A", "name": "iPhone A", "state": "Booted"},
                {"udid": "PHONE-B", "name": "iPhone B", "state": "Booted"},
            ],
        )

        # Attach B directly through the documented POST /__mock__/devices endpoint.
        attach_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/__mock__/devices",
            data=json.dumps({"udid": "PHONE-B", "name": "iPhone B", "scenario": "checkout"}).encode(),
            headers={
                "Host": f"127.0.0.1:{port}",
                "Content-Type": "application/json",
                "X-Lyrebird-Profile": config.PROFILE_FINGERPRINT,
            },
            method="POST",
        )
        with api._OPENER.open(attach_req, timeout=3.0) as resp:
            assert resp.status == 200

        # Journal now records both A and B, and B has its own run ID.
        assert {d.udid for d in place.journal().devices} == {"PHONE-A", "PHONE-B"}
        b_run = store.reset_runtime("ovr_b", device="PHONE-B")["reset"]["ovr_b"]

        # Detach A through the CLI (which holds the session lock while calling DELETE).
        det_a = runner.invoke(cli.cli, ["down", "--simulator", "PHONE-A"])
        assert det_a.exit_code == 0, det_a.output
        assert table.alive(proxy.pid), "B's proxy must stay alive"
        assert place.pac() == ours(port), "PAC must remain installed for B"
        assert [d.udid for d in place.journal().devices] == ["PHONE-B"]
        assert "PHONE-B" in store.devices
        assert store.devices["PHONE-B"].active_name == "checkout"
        assert store.answer_states(device="PHONE-B")[0]["runId"] == b_run

        # Detach B: last simulator -> restores PAC and removes journal.
        det_b = runner.invoke(cli.cli, ["down", "--simulator", "PHONE-B"])
        assert det_b.exit_code == 0, det_b.output
        assert place.pac() == ours_off(port)
        assert place.journal() == Absent()
    finally:
        loop, ev = stop_loop["ctrl"]
        loop.call_soon_threadsafe(ev.set)
        thread.join(timeout=5.0)


def test_down_simulator_restores_pac_when_recorded_proxy_is_proven_dead(runner, monkeypatch):
    """Finding #4: when process identity proves the recorded proxy is gone, `down --simulator A`
    restores the PAC and removes the journal instead of leaving B 'attached' to a dead port."""
    from cli_doubles import fake_simctl
    from ownership import Simulator

    table = FakePsutil()
    proxy = table.spawn_ref(config.CONTROL_PORT)
    table.processes[proxy.pid].gone = True
    sim_a = Simulator("PHONE-A", "iPhone A")
    sim_b = Simulator("PHONE-B", "iPhone B")
    place = world(
        monkeypatch,
        record(proxy, baseline=CORPORATE, devices=(sim_a, sim_b)),
        services={"Wi-Fi": ("en0", ours())},
        table=table,
    )
    fake_simctl(
        monkeypatch,
        [
            {"udid": "PHONE-A", "name": "iPhone A", "state": "Booted"},
            {"udid": "PHONE-B", "name": "iPhone B", "state": "Booted"},
        ],
    )

    result = runner.invoke(cli.cli, ["down", "--simulator", "PHONE-A"])

    assert result.exit_code == 0, result.output
    assert place.pac() == CORPORATE
    assert place.journal() == Absent()


def test_down_simulator_over_dead_proxy_respects_foreign_pac_and_uncertain_identity(runner, monkeypatch):
    """Finding #4 companion: a dead proxy still refuses to overwrite a hand-set foreign PAC, and
    an uncertain process identity must NOT be treated as proven dead."""
    import supervisor
    from cli_doubles import fake_simctl
    from ownership import Simulator

    sim_a = Simulator("PHONE-A", "iPhone A")
    sim_b = Simulator("PHONE-B", "iPhone B")
    fake_simctl(
        monkeypatch,
        [
            {"udid": "PHONE-A", "name": "iPhone A", "state": "Booted"},
            {"udid": "PHONE-B", "name": "iPhone B", "state": "Booted"},
        ],
    )

    # Dead proxy + hand-set FOREIGN PAC: never overwrites OTHER, keeps journal.
    table_dead = FakePsutil()
    proxy_dead = table_dead.spawn_ref(config.CONTROL_PORT)
    table_dead.processes[proxy_dead.pid].gone = True
    place_foreign = world(
        monkeypatch,
        record(proxy_dead, baseline=CORPORATE, devices=(sim_a, sim_b)),
        services={"Wi-Fi": ("en0", OTHER)},
        table=table_dead,
    )
    foreign_res = runner.invoke(cli.cli, ["down", "--simulator", "PHONE-A"])
    assert foreign_res.exit_code == 1
    assert place_foreign.pac() == OTHER
    assert isinstance(place_foreign.journal(), SessionRecord)

    # Uncertain identity (clock-stepped create_time): NOT proven dead -> detaches A only.
    table_uncertain = FakePsutil()
    proxy_unc = table_uncertain.spawn_ref(config.CONTROL_PORT)
    table_uncertain.processes[proxy_unc.pid].create_time += 999.0
    place_unc = world(
        monkeypatch,
        record(proxy_unc, devices=(sim_a, sim_b)),
        services={"Wi-Fi": ("en0", ours())},
        table=table_uncertain,
    )
    monkeypatch.setattr(supervisor, "_detach_on_proxy", lambda _u, _p, **_kw: (True, None))
    unc_res = runner.invoke(cli.cli, ["down", "--simulator", "PHONE-A"])
    assert unc_res.exit_code == 0, unc_res.output
    assert place_unc.pac() == ours(), "must not tear down PAC when proxy liveness is uncertain"
    assert place_unc.journal().devices == (sim_b,)


@pytest.mark.parametrize(
    "argv",
    [
        ["--simulator", "", "down"],
        ["--simulator", "   ", "down"],
        ["down", "--simulator", ""],
        ["down", "--simulator", "   "],
        ["down", "--all", "--simulator", ""],
        ["down", "--all", "--simulator", "   "],
    ],
)
def test_empty_or_whitespace_simulator_selector_is_refused_before_mutation(runner, monkeypatch, argv):
    """Finding #5: explicit empty or whitespace-only `--simulator` must fail with usage error 2
    before touching the running session or PAC."""
    from ownership import Simulator

    table = FakePsutil()
    proxy = table.spawn_ref(config.CONTROL_PORT)
    sim_a = Simulator("PHONE-A", "iPhone A")
    place = world(
        monkeypatch,
        record(proxy, devices=(sim_a,)),
        services={"Wi-Fi": ("en0", ours())},
        table=table,
    )

    result = runner.invoke(cli.cli, argv)

    assert result.exit_code == 2, result.output
    expected_msg = "contradict" if "--all" in argv else "--simulator needs a device UDID or name"
    assert expected_msg in result.output
    assert place.pac() == ours()
    assert place.journal().devices == (sim_a,)
    assert table.alive(proxy.pid)


def test_bare_down_persists_reaped_shutdown_device_before_refusing(profile, runner, monkeypatch):
    """Finding #7: when A and B are booted and C is shut down, bare `down` reaps C on the proxy
    AND persists `(A, B)` to the journal before refusing, so `status --simulator A` still passes."""
    import api
    import supervisor
    from cli_doubles import _health_payload, fake_simctl
    from ownership import Simulator

    table = FakePsutil()
    proxy = table.spawn_ref(config.CONTROL_PORT)
    sim_a = Simulator("PHONE-A", "iPhone A")
    sim_b = Simulator("PHONE-B", "iPhone B")
    sim_c = Simulator("PHONE-C", "iPhone C")
    place = world(
        monkeypatch,
        record(proxy, devices=(sim_a, sim_b, sim_c)),
        services={"Wi-Fi": ("en0", ours())},
        table=table,
    )
    fake_simctl(
        monkeypatch,
        [
            {"udid": "PHONE-A", "name": "iPhone A", "state": "Booted"},
            {"udid": "PHONE-B", "name": "iPhone B", "state": "Booted"},
            {"udid": "PHONE-C", "name": "iPhone C", "state": "Shutdown"},
        ],
    )
    detached = []
    monkeypatch.setattr(
        supervisor,
        "_detach_on_proxy",
        lambda udid, _port, **_kw: (detached.append(udid) or True, None),
    )

    down_res = runner.invoke(cli.cli, ["down"])
    assert down_res.exit_code == 1
    assert detached == ["PHONE-C"]
    assert place.journal().devices == (sim_a, sim_b), "reaped C must be dropped from journal too"

    # Scoped status for A against proxy holding only A and B now succeeds.
    health = _health_payload(
        pid=proxy.pid,
        devices={
            "PHONE-A": {
                "udid": "PHONE-A",
                "name": "iPhone A",
                "activeScenario": "default",
                "overrideCount": 1,
                "sequences": [],
                "answers": [],
            },
            "PHONE-B": {
                "udid": "PHONE-B",
                "name": "iPhone B",
                "activeScenario": "default",
                "overrideCount": 1,
                "sequences": [],
                "answers": [],
            },
        },
    )
    monkeypatch.setattr(api, "_health", lambda *_a, **_kw: health)
    status_res = runner.invoke(cli.cli, ["status", "--simulator", "PHONE-A", "--json"])
    assert status_res.exit_code == 0, status_res.output


def test_down_bounds_hung_simctl_boot_query_and_releases_session_lock(runner, monkeypatch):
    """Finding #8: a hung `simctl list devices` query under the session lock must time out cleanly,
    treat boot state as unknown (never reaping siblings), and release the session lock."""
    import subprocess

    import simulator as sim
    import supervisor
    from ownership import Simulator

    table = FakePsutil()
    proxy = table.spawn_ref(config.CONTROL_PORT)
    sim_a = Simulator("PHONE-A", "iPhone A")
    sim_b = Simulator("PHONE-B", "iPhone B")
    place = world(
        monkeypatch,
        record(proxy, devices=(sim_a, sim_b)),
        services={"Wi-Fi": ("en0", ours())},
        table=table,
    )

    seen_timeouts = []

    def hanging_run(args, *, timeout=None):
        seen_timeouts.append(timeout)
        raise subprocess.TimeoutExpired(args, timeout or 5.0)

    monkeypatch.setattr(sim, "_run", hanging_run)
    detached = []
    monkeypatch.setattr(
        supervisor,
        "_detach_on_proxy",
        lambda udid, _port, **_kw: (detached.append(udid) or True, None),
    )

    result = runner.invoke(cli.cli, ["down", "--simulator", "PHONE-A"])

    assert result.exit_code == 0, result.output
    assert seen_timeouts == [sim._BOOT_QUERY_TIMEOUT], "boot query must pass a finite timeout"
    assert detached == ["PHONE-A"], "uncertain timeout must never reap sibling B"
    assert place.journal().devices == (sim_b,)
    # Session lock is released promptly after `down` finishes.
    with place.session.locked(timeout=0.1):
        pass


def test_down_empty_simulator_is_refused_even_with_no_session(runner, monkeypatch):
    """Empty `--simulator` must fail with usage error 2 before touching the session root or lock."""
    world(monkeypatch, None)
    result = runner.invoke(cli.cli, ["down", "--simulator", ""])
    assert result.exit_code == 2
    assert "--simulator needs a device UDID or name" in result.output


def test_selective_down_persists_reaped_sibling_even_when_target_detach_fails(runner, monkeypatch):
    """If `down --simulator A` reaps shut-down sibling C on the proxy and detaching A then fails,
    C's removal must still be persisted to `session.json` so journal and proxy agree on (A, B)."""
    import supervisor
    from cli_doubles import fake_simctl
    from ownership import Simulator

    table = FakePsutil()
    proxy = table.spawn_ref(config.CONTROL_PORT)
    sim_a = Simulator("PHONE-A", "iPhone A")
    sim_b = Simulator("PHONE-B", "iPhone B")
    sim_c = Simulator("PHONE-C", "iPhone C")
    place = world(
        monkeypatch,
        record(proxy, devices=(sim_a, sim_b, sim_c)),
        services={"Wi-Fi": ("en0", ours())},
        table=table,
    )
    fake_simctl(
        monkeypatch,
        [
            {"udid": "PHONE-A", "name": "iPhone A", "state": "Booted"},
            {"udid": "PHONE-B", "name": "iPhone B", "state": "Booted"},
            {"udid": "PHONE-C", "name": "iPhone C", "state": "Shutdown"},
        ],
    )

    def detach(udid, _port, **_kw):
        if udid == "PHONE-C":
            return True, None
        return False, "connection reset"

    monkeypatch.setattr(supervisor, "_detach_on_proxy", detach)

    result = runner.invoke(cli.cli, ["down", "--simulator", "PHONE-A"])

    assert result.exit_code == 1
    assert {d.udid for d in place.journal().devices} == {"PHONE-A", "PHONE-B"}
