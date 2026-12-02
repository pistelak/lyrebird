"""Connection-to-simulator attribution: `launchd_sim` ancestry, caching and fail-safe misses."""

import psutil
import pytest

import attribution
import procs
from cli_doubles import FakeProc

SIM_A = "PHONE-A"
SIM_B = "PHONE-B"
SIM_UNATTACHED = "PHONE-C"
PROXY = ("127.0.0.1", 8080)


def _launchd(udid, *, create_time=100.0):
    return FakeProc(
        name="launchd_sim",
        cmdline=[
            "launchd_sim",
            f"/Users/dev/Library/Developer/CoreSimulator/Devices/{udid}/data/var/run/launchd_bootstrap.plist",
        ],
        create_time=create_time,
        ppid=1,
    )


def _app(ppid, client_port, *, ip="127.0.0.1", proxy=PROXY, create_time=200.0, name="StoreApp"):
    return FakeProc(
        name=name,
        cmdline=[f"/path/to/{name}"],
        create_time=create_time,
        ppid=ppid,
        connections=[((ip, client_port), proxy)],
    )


# MARK: - launchd_sim_udid


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (
            [
                "launchd_sim",
                "/Users/dev/Library/Developer/CoreSimulator/Devices/SIM-1/data/var/run/launchd_bootstrap.plist",
            ],
            "SIM-1",
        ),
        (
            [
                "/Library/Developer/CoreSimulator/Runtime/sbin/launchd_sim",
                "/Users/dev/Library/Developer/CoreSimulator/Devices/SIM-2/data/x",
            ],
            "SIM-2",
        ),
        (["other_daemon", "/Users/dev/Library/Developer/CoreSimulator/Devices/SIM-1/data/x"], None),
        (["launchd_sim", "/Users/dev/Library/Developer/CoreSimulator/Devices/"], None),
        (["launchd_sim"], None),
        ([], None),
    ],
)
def test_launchd_sim_udid_parses_exact_device_segment(argv, expected):
    assert procs.launchd_sim_udid(argv) == expected


# MARK: - Attribution


def test_attributes_two_simulators_and_ignores_host_and_unattached_simulator(table):
    table.processes[10] = _launchd(SIM_A)
    table.processes[20] = _launchd(SIM_B)
    table.processes[30] = _launchd(SIM_UNATTACHED)
    table.processes[101] = _app(10, 50001)
    table.processes[201] = _app(20, 50002)
    table.processes[301] = _app(30, 50003)
    table.processes[999] = _app(1, 50004, name="curl")  # Mac host process

    resolver = attribution.Attributor()
    attached = [SIM_A, SIM_B]

    assert resolver.resolve(("127.0.0.1", 50001), PROXY, attached) == attribution.Attribution(udid=SIM_A, pid=101)
    assert resolver.resolve(("127.0.0.1", 50002), PROXY, attached) == attribution.Attribution(udid=SIM_B, pid=201)

    # Unattached simulator and Mac host both fail safe as unattributed.
    unattached = resolver.resolve(("127.0.0.1", 50003), PROXY, attached)
    assert unattached.udid is None
    assert unattached.reason == "not_attached_simulator"

    host = resolver.resolve(("127.0.0.1", 50004), PROXY, attached)
    assert host.udid is None
    assert host.reason == "not_attached_simulator"


def test_attributes_grandchild_process_under_launchd_sim(table):
    table.processes[10] = _launchd(SIM_A)
    table.processes[101] = FakeProc(name="StoreApp", ppid=10, create_time=200.0)
    table.processes[102] = _app(101, 51001, name="com.example.WebNetworking")

    resolver = attribution.Attributor()
    assert resolver.resolve(("127.0.0.1", 51001), PROXY, [SIM_A]) == attribution.Attribution(udid=SIM_A, pid=102)


def test_known_pid_fast_path_avoids_rescanning_launchd_children(table, monkeypatch):
    table.processes[10] = _launchd(SIM_A)
    table.processes[101] = _app(10, 52001)

    child_calls = []
    real_child_pids = procs.child_pids

    def spy_children(ppid):
        child_calls.append(ppid)
        return real_child_pids(ppid)

    monkeypatch.setattr(procs, "child_pids", spy_children)

    resolver = attribution.Attributor()
    assert resolver.resolve(("127.0.0.1", 52001), PROXY, [SIM_A]).udid == SIM_A
    assert child_calls  # first connection scanned the subtree

    # Second connection from the same app PID hits Tier 1 without walking the subtree.
    child_calls.clear()
    table.processes[101].connections.append((("127.0.0.1", 52002), PROXY))
    assert resolver.resolve(("127.0.0.1", 52002), PROXY, [SIM_A]) == attribution.Attribution(udid=SIM_A, pid=101)
    assert child_calls == []


def test_known_pid_evicts_on_pid_reuse_by_create_time(table):
    """A recycled PID that now belongs to a host process must not inherit the old simulator's cache entry."""
    table.processes[10] = _launchd(SIM_A)
    table.processes[101] = _app(10, 53001, create_time=200.0)

    resolver = attribution.Attributor()
    assert resolver.resolve(("127.0.0.1", 53001), PROXY, [SIM_A]).udid == SIM_A

    # PID 101 exits and is reused by a Mac host process with a new create_time.
    table.processes[101] = _app(1, 53002, create_time=999.0, name="curl")
    result = resolver.resolve(("127.0.0.1", 53002), PROXY, [SIM_A])
    assert result.udid is None


def test_host_traffic_misses_do_not_rescan_all_processes_when_launchers_are_alive(table, monkeypatch):
    table.processes[10] = _launchd(SIM_A)
    table.processes[999] = _app(1, 54001, name="curl")

    discoveries = []
    real_find = procs.find_launchd_sim_refs

    def spy_find():
        discoveries.append(1)
        return real_find()

    monkeypatch.setattr(procs, "find_launchd_sim_refs", spy_find)

    resolver = attribution.Attributor()
    assert resolver.resolve(("127.0.0.1", 54001), PROXY, [SIM_A]).udid is None
    assert len(discoveries) == 1

    # Subsequent host misses keep the cached launcher ref and skip full discovery.
    assert resolver.resolve(("127.0.0.1", 54001), PROXY, [SIM_A]).udid is None
    assert len(discoveries) == 1


def test_refreshes_launchd_sim_after_simulator_reboot(table):
    table.processes[10] = _launchd(SIM_A, create_time=100.0)
    table.processes[101] = _app(10, 55001, create_time=200.0)

    resolver = attribution.Attributor()
    assert resolver.resolve(("127.0.0.1", 55001), PROXY, [SIM_A]).udid == SIM_A

    # Simulator reboots: old launcher dies, new launcher starts under a new PID.
    table.processes[10].gone = True
    table.processes[101].gone = True
    table.processes[40] = _launchd(SIM_A, create_time=500.0)
    table.processes[401] = _app(40, 55002, create_time=510.0)

    assert resolver.resolve(("127.0.0.1", 55002), PROXY, [SIM_A]) == attribution.Attribution(udid=SIM_A, pid=401)


def test_skips_sibling_process_errors_and_still_attributes(table):
    table.processes[10] = _launchd(SIM_A)
    table.processes[100] = FakeProc(
        name="hardened",
        ppid=10,
        errors={"net_connections": RuntimeError("proc_pidinfo failed")},
    )
    table.processes[101] = FakeProc(
        name="denied",
        ppid=10,
        errors={"net_connections": psutil.AccessDenied(101)},
    )
    table.processes[102] = _app(10, 56001)

    resolver = attribution.Attributor()
    assert resolver.resolve(("127.0.0.1", 56001), PROXY, [SIM_A]) == attribution.Attribution(udid=SIM_A, pid=102)


def test_normalizes_ipv4_mapped_ipv6_addresses(table):
    table.processes[10] = _launchd(SIM_A)
    table.processes[101] = _app(10, 57001, ip="127.0.0.1", proxy=("127.0.0.1", 8080))

    resolver = attribution.Attributor()
    result = resolver.resolve(("::ffff:127.0.0.1", 57001, 0, 0), ("::ffff:127.0.0.1", 8080, 0, 0), [SIM_A])
    assert result == attribution.Attribution(udid=SIM_A, pid=101)


def test_fails_safe_on_no_attached_devices_or_missing_peername(table):
    resolver = attribution.Attributor()
    assert resolver.resolve(("127.0.0.1", 58001), PROXY, []) == attribution.Attribution(
        None, reason="no_attached_devices"
    )
    assert resolver.resolve(None, PROXY, [SIM_A]) == attribution.Attribution(None, reason="no_peername")
    assert resolver.resolve(("127.0.0.1", 58001), None, [SIM_A]) == attribution.Attribution(None, reason="no_peername")


def test_forget_device_drops_cached_state(table):
    table.processes[10] = _launchd(SIM_A)
    table.processes[101] = _app(10, 59001)

    resolver = attribution.Attributor()
    assert resolver.resolve(("127.0.0.1", 59001), PROXY, [SIM_A]).udid == SIM_A
    resolver.forget_device(SIM_A)
    assert resolver.resolve(("127.0.0.1", 59001), PROXY, []).udid is None


def test_lazy_process_iter_oserror_mid_iteration_fails_safe(monkeypatch):
    """psutil.process_iter returns a lazy generator: an OSError raised while iterating must be
    caught inside discovery rather than escaping attribution."""

    def broken_iter(_attrs=None):
        yield from ()
        raise OSError("enumeration failed")

    class LazyFailPsutil:
        Error = psutil.Error
        STATUS_ZOMBIE = psutil.STATUS_ZOMBIE

        def process_iter(self, attrs=None):
            return broken_iter(attrs)

    monkeypatch.setattr(procs, "psutil", LazyFailPsutil())
    resolver = attribution.Attributor()
    result = resolver.resolve(("127.0.0.1", 59100), PROXY, [SIM_A])
    assert result.udid is None
    assert result.reason == "not_attached_simulator"
