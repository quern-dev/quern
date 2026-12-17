"""Tests for server.lifecycle.ports — port availability and scanning."""

from __future__ import annotations

import signal
import socket

import pytest

from server.lifecycle.ports import find_available_port, is_port_available

# Fixed ports are flaky here: 49152-65535 is macOS's ephemeral range, so the
# OS hands any of them to an outgoing connection, and a busy CI runner had
# 59130 in use mid-run. The real-socket tests take a port the OS has just
# handed out; the scan tests decide availability themselves.


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_port_available_when_free():
    """A port that nobody is using should be available."""
    assert is_port_available(_free_port()) is True


def test_port_taken_when_bound():
    """A port that's already bound should not be available."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        assert is_port_available(s.getsockname()[1]) is False


@pytest.fixture
def taken(monkeypatch):
    """The ports the scan finds in use: a set the test fills in."""
    from server.lifecycle import ports

    busy: set[int] = set()
    monkeypatch.setattr(ports, "is_port_available", lambda port, host="127.0.0.1": port not in busy)
    return busy


def test_find_available_returns_preferred_when_free(taken):
    """find_available_port should return the preferred port if it's free."""
    assert find_available_port(59125) == 59125


def test_find_available_skips_taken(taken):
    """find_available_port should skip ports that are in use."""
    taken.add(59126)
    assert find_available_port(59126) == 59127


def test_find_available_respects_exclude(taken):
    """find_available_port should skip ports in the exclude set."""
    assert find_available_port(59128, exclude={59128, 59129}) == 59130


def test_find_available_raises_when_exhausted(taken):
    """find_available_port should raise RuntimeError when all ports are taken."""
    # Use max_attempts=1 with the port excluded
    with pytest.raises(RuntimeError, match="No available port found"):
        find_available_port(59131, max_attempts=1, exclude={59131})


def test_the_scan_asks_the_real_probe():
    """With nothing injected, a port bound right now is skipped."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        bound = s.getsockname()[1]
        # One attempt, so no other port need be free (or exist past 65535).
        with pytest.raises(RuntimeError, match="No available port found"):
            find_available_port(bound, max_attempts=1)


class TestWhatCountsAsAQuernProcess:
    """`reclaim_port` SIGTERMs and then SIGKILLs whatever this says yes to,
    so a loose answer here is a loose answer to "may I kill that process".

    It used to say yes to any argv containing `uvicorn`. That is the most
    widely used ASGI server in Python, so an unrelated app holding the port
    was identified as a stale quern and killed by `quern start` — on 9100,
    which is also Prometheus node_exporter's default and the JetDirect
    printing port, so sharing it is ordinary rather than unlucky. Quern's own
    daemon never matched that pattern anyway: its argv is `<python> -m
    server`.
    """

    @staticmethod
    def _argv(argv: str) -> bool:
        from types import SimpleNamespace
        from unittest.mock import patch

        from server.lifecycle.ports import _is_quern_process

        with patch(
            "server.lifecycle.ports.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout=argv),
        ):
            return _is_quern_process(1234)

    @pytest.mark.parametrize("argv", [
        "/opt/homebrew/bin/python3.12 -m server",
        "/Users/x/.local/share/quern/.venv/bin/python -m server --port 9100",
        "/usr/bin/python3 -m server.main",
    ])
    def test_ours_is_recognised(self, argv):
        assert self._argv(argv) is True, "a stale quern would never be reclaimed"

    @pytest.mark.parametrize("argv", [
        # The regression. Someone else's ASGI app, which quern would have
        # killed to take the port.
        "/usr/local/bin/uvicorn myapp:api --host 0.0.0.0 --port 9100",
        "/usr/bin/python3 -m uvicorn myapp:app",
        # A module whose name merely starts the same way.
        "/usr/bin/python3 -m serverfoo --port 9100",
        # node_exporter, which owns 9100 by convention.
        "/usr/local/bin/node_exporter --web.listen-address=:9100",
        "",
    ])
    def test_somebody_else_is_not_killed(self, argv):
        assert self._argv(argv) is False, f"quern would have killed: {argv}"

    def test_the_mitmdump_addon_has_to_be_ours(self):
        """An orphaned mitmdump running *our* addon is ours to clean up. A
        file that merely shares the path tail is not."""
        assert self._argv(
            "mitmdump -s /Users/x/.local/share/quern/server/proxy/addon.py"
        ) is True
        assert self._argv("mitmdump -s /Users/x/vendor/proxy/addon.py") is False


class TestTheChildIsToldWhichPort:
    """`daemonize` re-invokes the command for the child, and used to rebuild
    it from `sys.argv` — so the child re-derived the port instead of being
    told the one the parent had settled on.

    They agreed only by coincidence. `quern start --port N` put the flag in
    argv and the child re-parsed it; `quern restart` has an empty argv, so the
    child bound the default while the parent waited on health at the port the
    server had actually been using. The symptom was "Server started but
    health check timed out after 30.1s" beside a perfectly healthy server on
    another port, and it made `quern update`'s restart fail on any install not
    using 9100.
    """

    def test_port_flags_are_stripped_before_the_resolved_ones_are_added(self):
        from server.lifecycle.daemon import _without_port_flags

        assert _without_port_flags(["--port", "9190", "--verbose"]) == ["--verbose"]
        assert _without_port_flags(["--proxy-port", "9191", "-v"]) == ["-v"]
        assert _without_port_flags(["--port=9190", "--oslog"]) == ["--oslog"]
        assert _without_port_flags(["--proxy-port=9191"]) == []
        assert _without_port_flags(["--process", "Safari"]) == ["--process", "Safari"]

    def test_the_child_command_carries_the_resolved_ports(self, monkeypatch, tmp_path):
        """What the parent resolved, not what the user typed: the parent may
        have scanned upward because the port was busy."""
        import subprocess as sp

        from server.lifecycle import daemon

        seen = {}

        class FakePopen:
            def __init__(self, cmd, **kwargs):
                seen["cmd"] = cmd
                self.pid = 4321

        monkeypatch.setattr(daemon.subprocess, "Popen", FakePopen)
        monkeypatch.setattr(daemon, "CONFIG_DIR", tmp_path)
        monkeypatch.setattr(daemon, "LOG_FILE", tmp_path / "server.log")
        monkeypatch.setattr(daemon.sys, "argv", ["quern", "restart"])
        monkeypatch.setattr(daemon, "_parent_wait_and_exit",
                            lambda pid, port: None)

        daemon.daemonize(9190, 9191)

        cmd = seen["cmd"]
        assert "--port" in cmd and cmd[cmd.index("--port") + 1] == "9190", cmd
        assert "--proxy-port" in cmd and cmd[cmd.index("--proxy-port") + 1] == "9191", cmd
        assert cmd.count("--port") == 1, f"two --port would let the wrong one win: {cmd}"
        assert sp  # imported for the type only

    def test_an_argv_port_does_not_survive_to_contradict_it(self, monkeypatch, tmp_path):
        from server.lifecycle import daemon

        seen = {}
        monkeypatch.setattr(daemon.subprocess, "Popen",
                            lambda cmd, **kw: seen.update(cmd=cmd)
                            or type("P", (), {"pid": 1})())
        monkeypatch.setattr(daemon, "CONFIG_DIR", tmp_path)
        monkeypatch.setattr(daemon, "LOG_FILE", tmp_path / "server.log")
        monkeypatch.setattr(daemon.sys, "argv", ["quern", "start", "--port", "9100"])
        monkeypatch.setattr(daemon, "_parent_wait_and_exit", lambda pid, port: None)

        daemon.daemonize(9102, None)

        cmd = seen["cmd"]
        assert cmd.count("--port") == 1
        assert cmd[cmd.index("--port") + 1] == "9102", (
            "the scanned-for port lost to the one the user asked for and "
            "could not have"
        )


class TestTheDefaultPorts:
    """#446: the server's default moved off 9100, where WDA's MJPEG server and
    Prometheus node_exporter both default; the proxy, which devices are
    pointed at by hand, stayed."""

    def test_the_server_is_on_9110_and_the_proxy_stays_on_9101(self):
        from server.lifecycle import ports

        assert (ports.DEFAULT_SERVER_PORT, ports.DEFAULT_PROXY_PORT) == (9110, 9101)
        assert ports.LEGACY_SERVER_PORT == 9100

    def test_the_default_is_clear_of_wda_and_the_viewer(self):
        from server.config import VIEWER_DEFAULT_PORT
        from server.device.ios import wda
        from server.lifecycle import ports

        wda_ports = set(range(wda.SIM_PORT_FIRST, wda.SIM_PORT_LAST + 1)) | {8100}
        assert ports.DEFAULT_SERVER_PORT not in wda_ports | {ports.LEGACY_SERVER_PORT}
        assert VIEWER_DEFAULT_PORT not in {ports.DEFAULT_SERVER_PORT, ports.DEFAULT_PROXY_PORT}

    def test_the_server_config_default_follows_the_constant(self):
        from server.config import ServerConfig
        from server.lifecycle.ports import DEFAULT_SERVER_PORT

        assert ServerConfig().port == DEFAULT_SERVER_PORT


class TestStartNeverSharesAPort:
    """`quern start` chooses the server's and the proxy's ports before binding
    either, so `reclaim_port` finds a shared port free for both. A restart
    that moved the server to 9110 while the proxy had scanned up to 9110 put
    the two on one port (review, #446). The viewer's port is never either."""

    @pytest.fixture
    def start(self, tmp_path, monkeypatch):
        import argparse

        from server.cli import commands as cli_commands

        monkeypatch.setattr("server.__main__._ensure_python_deps", lambda **k: None)
        monkeypatch.setattr("server.__main__._ensure_mcp_built", lambda **k: True)
        monkeypatch.setattr(cli_commands, "read_state", lambda: None)
        monkeypatch.setattr(cli_commands, "reclaim_port", lambda *a, **k: True)  # nothing real
        monkeypatch.setattr("server.lifecycle.ports.is_port_available", lambda *a, **k: True)
        key = tmp_path / "api-key"
        key.write_text("k" * 32)
        monkeypatch.setattr("server.config.API_KEY_FILE", key)
        monkeypatch.setattr("server.config.CONFIG_DIR", tmp_path)
        chosen = {}

        def daemonize(server_port, proxy_port):
            chosen.update(server=server_port, proxy=proxy_port)
            raise SystemExit(0)

        monkeypatch.setattr(cli_commands, "daemonize", daemonize)

        def run(port, proxy_port, viewer_port=9120):
            monkeypatch.setattr("server.config.viewer_settings",
                                lambda: {"port": viewer_port})
            args = argparse.Namespace(
                host="127.0.0.1", port=port, proxy_port=proxy_port, buffer_size=10,
                foreground=False, verbose=False, syslog=False, no_syslog=True,
                oslog=False, no_oslog=True, no_crash=True, no_proxy=False)
            with pytest.raises(SystemExit):
                cli_commands._cmd_start(args)
            return chosen["server"], chosen["proxy"]

        return run

    def test_a_proxy_on_the_servers_port_moves_up(self, start):
        server, proxy = start(9110, 9110)
        assert server == 9110 and proxy not in (9110, 9120)

    def test_a_proxy_on_the_viewers_port_moves_up(self, start):
        server, proxy = start(9110, 9120)
        assert proxy not in (server, 9120)

    def test_a_server_asked_for_the_viewers_port_moves_up(self, start):
        server, proxy = start(9120, 9101)
        assert server not in (9120, 9101) and proxy == 9101

    def test_ordinary_ports_are_left_as_asked(self, start):
        assert start(9110, 9101) == (9110, 9101)


class TestAWorkingQuernIsNotReclaimed:
    """#405: `reclaim_port` killed any quern-looking holder, healthy or not, so
    a server started with a fresh `QUERN_STATE_DIR` on the default port -- the
    command CONTRIBUTING gave for live-testing a worktree -- shut down the
    person's own daemon. Only a quern that no longer works is reclaimed."""

    SERVER = "/opt/homebrew/bin/python3 -m server start -f"
    PROXY = "/x/.venv/bin/mitmdump -s /x/quern/server/proxy/addon.py --listen-port 9101"

    def _reclaim(self, monkeypatch, *, processes, healthy, host="127.0.0.1",
                 listening="n*:9110"):
        """`processes` maps pid -> (args, ppid); pid 500 holds the port.
        `healthy` is a bool, or the set of addresses that answer /health."""
        from types import SimpleNamespace

        from server.lifecycle import ports

        def run(cmd, **kw):
            if cmd[0] == "lsof":
                return SimpleNamespace(returncode=0, stdout=f"p500\nf5\n{listening}\n")
            pid, field = int(cmd[2]), cmd[4].rstrip("=")
            if pid not in processes:
                return SimpleNamespace(returncode=1, stdout="")
            args, ppid = processes[pid]
            return SimpleNamespace(returncode=0, stdout=args if field == "args" else str(ppid))

        killed = []

        def kill(pid, sig):
            killed.append((pid, sig))
            if sig == 0:
                raise ProcessLookupError

        monkeypatch.setattr(ports.subprocess, "run", run)
        monkeypatch.setattr(ports, "_get_pid_on_port", lambda port: 500)
        monkeypatch.setattr(ports, "is_port_available", lambda *a, **k: bool(killed))
        monkeypatch.setattr(ports.os, "kill", kill)
        monkeypatch.setattr(ports.time, "sleep", lambda s: None)
        def answers(port, host="127.0.0.1", **k):
            return healthy if isinstance(healthy, bool) else host in healthy

        monkeypatch.setattr("server.lifecycle.state.is_server_healthy", answers)
        return ports.reclaim_port(9110, host), killed

    def test_a_healthy_server_is_left_running(self, monkeypatch):
        ok, killed = self._reclaim(
            monkeypatch, processes={500: (self.SERVER, 80)}, healthy=True)
        assert killed == [], "a working quern was killed to take its port"
        assert ok is False

    def test_a_server_that_does_not_answer_is_still_reclaimed(self, monkeypatch):
        """The case reclaiming exists for: a wedged server from a crashed
        session. Dropping reclaim altogether would fail this one."""
        ok, killed = self._reclaim(
            monkeypatch, processes={500: (self.SERVER, 80)}, healthy=False)
        assert (500, signal.SIGTERM) in killed
        assert ok is True

    def test_a_running_querns_proxy_is_left_running(self, monkeypatch):
        ok, killed = self._reclaim(monkeypatch, processes={
            500: (self.PROXY, 400), 400: (self.SERVER, 80)}, healthy=False)
        assert killed == []
        assert ok is False

    def test_an_orphaned_proxy_is_reclaimed(self, monkeypatch):
        """Its server died, so it was reparented to launchd."""
        ok, killed = self._reclaim(
            monkeypatch, processes={500: (self.PROXY, 1)}, healthy=True)
        assert (500, signal.SIGTERM) in killed

    def test_a_proxy_whose_parent_is_not_quern_is_reclaimed(self, monkeypatch):
        ok, killed = self._reclaim(monkeypatch, processes={
            500: (self.PROXY, 400), 400: ("/bin/zsh -l", 1)}, healthy=True)
        assert (500, signal.SIGTERM) in killed

    def test_live_quern_on_port_names_the_holder(self, monkeypatch):
        from server.lifecycle import ports

        self._reclaim(monkeypatch, processes={500: (self.SERVER, 80)}, healthy=True)
        assert ports.live_quern_on_port(9110) == 500

    def test_a_loopback_server_is_asked_on_loopback(self, monkeypatch):
        """A start on a LAN address meets a healthy server on loopback. Asked
        only at the new server's address, it answered nothing and was killed
        (review on #895)."""
        ok, killed = self._reclaim(
            monkeypatch, processes={500: (self.SERVER, 80)},
            healthy={"127.0.0.1"}, host="192.168.1.5", listening="n127.0.0.1:9110")
        assert killed == []
        assert ok is False

    def test_a_lan_only_server_is_asked_at_its_own_address(self, monkeypatch):
        """Bound to one LAN address only, it answers nowhere else."""
        ok, killed = self._reclaim(
            monkeypatch, processes={500: (self.SERVER, 80)},
            healthy={"10.0.0.7"}, listening="n10.0.0.7:9110")
        assert killed == []

    def test_a_server_whose_addresses_cannot_be_read_is_left_running(self, monkeypatch):
        """lsof found the pid but not its addresses. Bound to a LAN address
        only, it answers nowhere asked -- which is no evidence it is wedged
        (review on #895)."""
        ok, killed = self._reclaim(
            monkeypatch, processes={500: (self.SERVER, 80)},
            healthy={"10.0.0.7"}, listening="")
        assert killed == []
        assert ok is False
