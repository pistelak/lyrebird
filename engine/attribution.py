"""Attribute an incoming proxy client connection to the iOS Simulator that opened it.

Authority is `launchd_sim` ancestry: every process inside a simulator — the app, app extensions,
`nsurlsessiond` (background URLSession transfers), WebKit networking processes — is a descendant of
that simulator's `launchd_sim`, whose argv names `.../CoreSimulator/Devices/<UDID>/...`.

Resolution runs once per TCP connection in `addon.client_connected` (off the event loop) while the
socket is guaranteed ESTABLISHED, and is cached for the connection's lifetime:

1. Tier 1 (known-PID fast path): inspect recently attributed `(pid, create_time)` processes first
   (<1 ms on keep-alive / pooled app connections).
2. Tier 2 (`launchd_sim` subtree scan): BFS each attached simulator's `launchd_sim` descendants
   (direct children first — apps and `nsurlsessiond` sit at depth 1) and match the exact TCP 4-tuple
   `(client_ip, client_port, proxy_ip, proxy_port)`.

Unattributed connections (the Mac's own tools, unattached simulators, or failed lookups) always
return `udid=None` so the addon blind-tunnels HTTPS and passes HTTP straight through untouched.
"""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Collection
from dataclasses import dataclass

import procs
from ownership import Ref

# Sized for 6+ parallel simulators each running apps, app extensions, and `nsurlsessiond` across
# relaunches without thrashing the Tier 1 fast-path cache.
_KNOWN_PID_CAP = 256


@dataclass(frozen=True, slots=True)
class Attribution:
    """Which attached simulator opened a connection, or why none was matched."""

    udid: str | None
    pid: int | None = None
    reason: str | None = None


def _normalize_ip(ip: str) -> str:
    """Fold IPv4-mapped IPv6 addresses (`::ffff:127.0.0.1`) to plain IPv4 so dual-stack sockets match."""
    lower = ip.lower()
    if lower.startswith("::ffff:"):
        return lower[7:]
    return lower


def _parse_addr(addr: tuple[object, ...] | None) -> tuple[str, int] | None:
    if not addr or len(addr) < 2:
        return None
    ip, port = addr[0], addr[1]
    if not isinstance(ip, str) or isinstance(port, bool) or not isinstance(port, int) or port <= 0:
        return None
    return _normalize_ip(ip), port


def _has_endpoint(
    pairs: list[procs.EndpointPair],
    client: tuple[str, int],
    proxy: tuple[str, int],
) -> bool:
    for (lip, lport), (rip, rport) in pairs:
        if lport == client[1] and rport == proxy[1]:
            if _normalize_ip(lip) == client[0] and _normalize_ip(rip) == proxy[0]:
                return True
    return False


class Attributor:
    """Thread-safe socket-to-simulator resolver scoped strictly to currently attached UDIDs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._launchd_refs: dict[str, Ref] = {}
        # Most-recently-used order: dict preserves insertion order; hits re-insert at the tail.
        self._known_pids: dict[int, tuple[float, str]] = {}

    def forget_device(self, udid: str) -> None:
        """Drop cached launcher and client PIDs for a detached simulator."""
        with self._lock:
            self._launchd_refs.pop(udid, None)
            stale = [pid for pid, (_ctime, owner) in self._known_pids.items() if owner == udid]
            for pid in stale:
                self._known_pids.pop(pid, None)

    def resolve(
        self,
        client_addr: tuple[object, ...] | None,
        proxy_addr: tuple[object, ...] | None,
        attached_udids: Collection[str],
    ) -> Attribution:
        """Resolve `(client_addr, proxy_addr)` to one of `attached_udids`, or return `udid=None`."""
        attached = set(attached_udids)
        if not attached:
            return Attribution(None, reason="no_attached_devices")
        client = _parse_addr(client_addr)
        proxy = _parse_addr(proxy_addr)
        if client is None or proxy is None:
            return Attribution(None, reason="no_peername")

        # Tier 1: recently attributed client PIDs for attached simulators, newest first.
        checked: set[int] = set()
        with self._lock:
            candidates = [
                (pid, ctime, udid)
                for pid, (ctime, udid) in reversed(list(self._known_pids.items()))
                if udid in attached
            ]
        for pid, ctime, udid in candidates:
            checked.add(pid)
            result = procs.tcp_endpoints(pid, expected_create_time=ctime)
            if result is None:
                self._evict_known(pid, ctime)
                continue
            _verified_ctime, pairs = result
            if _has_endpoint(pairs, client, proxy):
                self._remember_known(pid, ctime, udid)
                return Attribution(udid=udid, pid=pid)

        # Tier 2: scan each attached simulator's `launchd_sim` subtree (BFS, direct children first).
        refs = self._live_launchd_refs(attached)
        for udid, launchd_ref in refs.items():
            matched = self._scan_subtree(launchd_ref.pid, udid, client, proxy, checked)
            if matched is not None:
                return matched

        return Attribution(None, reason="not_attached_simulator")

    def _live_launchd_refs(self, attached: set[str]) -> dict[str, Ref]:
        """Return live `launchd_sim` refs for `attached`.

        Full discovery (`find_launchd_sim_refs`) runs ONLY when an attached device has no cached
        launcher or its cached launcher has died — never on an ordinary miss from Mac host traffic.
        """
        with self._lock:
            cached = {udid: self._launchd_refs[udid] for udid in attached if udid in self._launchd_refs}

        needs_refresh = len(cached) < len(attached)
        live: dict[str, Ref] = {}
        for udid, ref in cached.items():
            if procs.ref_alive(ref):
                live[udid] = ref
            else:
                needs_refresh = True

        if not needs_refresh:
            return live

        discovered = procs.find_launchd_sim_refs()
        with self._lock:
            for udid in attached:
                if udid in discovered:
                    self._launchd_refs[udid] = discovered[udid]
                else:
                    self._launchd_refs.pop(udid, None)
            return {udid: self._launchd_refs[udid] for udid in attached if udid in self._launchd_refs}

    def _scan_subtree(
        self,
        root_pid: int,
        udid: str,
        client: tuple[str, int],
        proxy: tuple[str, int],
        checked: set[int],
    ) -> Attribution | None:
        queue: deque[int] = deque(procs.child_pids(root_pid))
        seen: set[int] = {root_pid}
        while queue:
            pid = queue.popleft()
            if pid in seen:
                continue
            seen.add(pid)
            if pid not in checked:
                checked.add(pid)
                result = procs.tcp_endpoints(pid)
                if result is not None:
                    ctime, pairs = result
                    if _has_endpoint(pairs, client, proxy):
                        self._remember_known(pid, ctime, udid)
                        return Attribution(udid=udid, pid=pid)
            for grandkid in procs.child_pids(pid):
                if grandkid not in seen:
                    queue.append(grandkid)
        return None

    def _remember_known(self, pid: int, create_time: float, udid: str) -> None:
        with self._lock:
            self._known_pids.pop(pid, None)
            self._known_pids[pid] = (create_time, udid)
            while len(self._known_pids) > _KNOWN_PID_CAP:
                oldest = next(iter(self._known_pids))
                self._known_pids.pop(oldest, None)

    def _evict_known(self, pid: int, expected_create_time: float) -> None:
        with self._lock:
            current = self._known_pids.get(pid)
            if current is not None and current[0] == expected_create_time:
                self._known_pids.pop(pid, None)
