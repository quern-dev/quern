"""`quern session run|list|release` (#254), with the server and the socket faked."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from server import session_cli


@pytest.fixture
def server(monkeypatch):
    calls = []
    answers = {}

    def fake_call(method, url, key, path, session="", body=None):
        calls.append({"method": method, "path": path, "session": session, "body": body})
        return answers.get((method, path), (200, {}))

    sockets = []

    class FakeSocket:
        lose = False

        released = False

        def __init__(self, url, key, session, token, grace_seconds=120, prog=""):
            self.session, self.token, self.closed = session, token, False
            self.lost = FakeSocket.lose
            self.released = FakeSocket.released
            sockets.append(self)

        def close(self):
            self.closed = True

        def _lose(self, code):
            self.lost = True

    monkeypatch.setattr(session_cli, "_server", lambda: ("http://127.0.0.1:9", "KEY"))
    monkeypatch.setattr(session_cli, "_call", fake_call)
    monkeypatch.setattr(session_cli, "_Socket", FakeSocket)
    monkeypatch.delenv("QUERN_SESSION", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    return SimpleNamespace(calls=calls, answers=answers, sockets=sockets, Socket=FakeSocket)


@pytest.fixture
def child(monkeypatch):
    seen = {}

    class FakePopen:
        pid = 4242

        def __init__(self, cmd, env, **kw):
            seen["cmd"], seen["env"], seen["popen_kw"] = cmd, env, kw

        def wait(self):
            return seen.get("rc", 0)

        def poll(self):
            return None

        def send_signal(self, sig):
            seen["signal"] = sig

    monkeypatch.setattr(session_cli.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(session_cli.signal, "signal", lambda *a: None)
    monkeypatch.setattr(session_cli, "_terminal", lambda: None)
    monkeypatch.setattr(session_cli, "_wait_as_a_shell", lambda pid, group, tty: seen.get("rc", 0))
    monkeypatch.setattr(session_cli, "_signal_group",
                        lambda group, signum: seen.__setitem__("signal", (group, signum)))
    return seen


def _opened(server, name="ci-job"):
    server.answers[("POST", "/api/v1/sessions")] = (200, {"id": name, "resume_token": "TOK"})
    server.answers[("POST", f"/api/v1/sessions/{name}/reservations")] = (
        200, {"holding": ["SIM-1", "SIM-2"]})
    server.answers[("GET", f"/api/v1/sessions/{name}")] = (
        200, {"reservations": [{"udid": "SIM-1"}, {"udid": "SIM-2"}]})


def test_run_holds_reserves_runs_and_releases(server, child):
    _opened(server)
    rc = session_cli.main(["run", "--name", "ci-job", "--reserve", "2", "--device-type",
                           "simulator", "--on-release", "shutdown_booted", "--",
                           "xcodebuild", "test", "--flag"])
    assert rc == 0
    assert child["cmd"] == ["xcodebuild", "test", "--flag"], "everything after -- is the command"
    env = child["env"]
    assert (env["QUERN_SESSION"], env["QUERN_SESSION_TOKEN"], env["QUERN_DEVICES"]) == \
        ("ci-job", "TOK", "SIM-1,SIM-2")
    reserve = next(c for c in server.calls if c["path"].endswith("/reservations"))
    assert reserve["session"] == "ci-job"
    assert reserve["body"] == {"on_release": "shutdown_booted", "auto_boot": True, "count": 2,
                               "device_type": "simulator"}
    assert server.sockets[0].closed, "the session is released when the command exits"


def test_the_childs_exit_code_is_the_answer(server, child):
    _opened(server)
    child["rc"] = 7
    assert session_cli.main(["run", "--name", "ci-job", "--", "false"]) == 7
    assert server.sockets[0].closed


@pytest.mark.parametrize("error, rc", [(FileNotFoundError(2, "No such file or directory"), 127),
                                       (PermissionError(13, "Permission denied"), 126)])
def test_a_command_that_cannot_start_exits_as_a_shell_would(server, child, monkeypatch,
                                                           capsys, error, rc):
    """It raised out of main as a traceback (CodeRabbit)."""
    _opened(server)

    def refuse(*a, **kw):
        raise error

    monkeypatch.setattr(session_cli.subprocess, "Popen", refuse)
    assert session_cli.main(["run", "--name", "ci-job", "--", "no-such-tool"]) == rc
    assert "cannot run no-such-tool" in capsys.readouterr().err
    assert server.sockets[0].closed, "the session is still released"


def test_a_refused_reservation_exits_2_and_still_releases(server, child):
    _opened(server)
    server.answers[("POST", "/api/v1/sessions/ci-job/reservations")] = (
        409, {"detail": "SIM-1 is reserved by session other"})
    assert session_cli.main(["run", "--name", "ci-job", "--udid", "SIM-1", "--", "true"]) == 2
    assert "cmd" not in child, "the command does not run without its devices"
    assert server.sockets[0].closed


def test_no_command_is_a_usage_error(server, child):
    assert session_cli.main(["run", "--reserve", "1"]) == 2


def test_list_and_release(server, capsys):
    server.answers[("GET", "/api/v1/sessions")] = (200, {"sessions": [
        {"id": "a", "state": "live", "grace_remaining_s": None,
         "reservations": [{"udid": "SIM-1"}]},
        {"id": "b", "state": "grace", "grace_remaining_s": 42.4, "reservations": []},
    ]})
    assert session_cli.main(["list"]) == 0
    out = capsys.readouterr().out
    assert "a  [live]  SIM-1" in out and "b  [grace, 42s left]  no devices" in out
    server.answers[("DELETE", "/api/v1/sessions/b")] = (200, {"freed": []})
    assert session_cli.main(["release", "b"]) == 0
    # Both name a session: a client key that names none is refused with 400,
    # and may release only a session it is (CodeRabbit, #254 phase 2).
    listing = next(c for c in server.calls if c["method"] == "GET")
    release = next(c for c in server.calls if c["method"] == "DELETE")
    assert listing["session"], "list sends a session header"
    assert release["session"] == "b", "release is sent as the session itself"


def test_no_server_exits_1(monkeypatch, capsys):
    def nothing():
        raise ConnectionError("no server answering")

    monkeypatch.setattr(session_cli, "_server", nothing)
    assert session_cli.main(["list"]) == 1
    assert "no server answering" in capsys.readouterr().err


def test_doctor_calls_out_a_session_in_grace(monkeypatch, capsys, tmp_path):
    import io
    import json

    from server.cli import doctor as doctor_mod

    key = tmp_path / "api-key"
    key.write_text("K")
    monkeypatch.setattr("server.config.API_KEY_FILE", key)
    monkeypatch.setattr("server.__main__._server_base_url", lambda: "http://127.0.0.1:9")
    body = json.dumps({"sessions": [
        {"id": "claude-a", "state": "live", "reservations": [{"udid": "SIM-1"}]},
        {"id": "claude-b", "state": "grace", "grace_remaining_s": 95.2,
         "reservations": [{"udid": "SIM-2"}]},
    ]}).encode()

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class Opener:
        def open(self, req, timeout):
            return Resp(body)

    monkeypatch.setattr("server.remote.client.loopback_opener", Opener)
    doctor_mod._report_held_sessions()
    out = capsys.readouterr().out
    assert "✓ claude-a: live, holding SIM-1" in out
    assert "⚠ claude-b: connection lost, holding SIM-2 for 95s more" in out
    assert "quern session release claude-b" in out


def test_doctor_with_no_server_says_not_checked(monkeypatch, capsys):
    from server.cli import doctor as doctor_mod

    monkeypatch.setattr("server.__main__._server_base_url", lambda: None)
    doctor_mod._report_held_sessions()
    assert "not checked" in capsys.readouterr().out


def test_the_default_name_is_its_own_never_the_callers(server, child, monkeypatch):
    """Under Claude Code the caller's name is the agent's own MCP session; a
    run under it collided with, or took over, the agent's session (review)."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "abc123")
    server.answers[("POST", "/api/v1/sessions")] = (200, {"id": "x", "resume_token": "T"})
    server.answers[("POST", "/api/v1/sessions/x/reservations")] = (200, {"holding": ["S"]})
    server.answers[("GET", "/api/v1/sessions/x")] = (200, {"reservations": [{"udid": "S"}]})
    session_cli.main(["run", "--", "true"])
    opened = next(c for c in server.calls if c["path"] == "/api/v1/sessions")
    name = opened["body"]["name"]
    assert name.startswith("claude-abc123.run-") and name != "claude-abc123"


def test_a_lost_hold_is_not_a_success(server, child):
    """The command succeeded but ran partly unprotected: exit 4, not 0."""
    _opened(server)
    server.Socket.lose = True
    try:
        assert session_cli.main(["run", "--name", "ci-job", "--", "true"]) == 4
        child["rc"] = 9
        assert session_cli.main(["run", "--name", "ci-job", "--", "false"]) == 9, \
            "a failing command keeps its own code"
    finally:
        server.Socket.lose = False


def test_a_hold_lost_unnoticed_by_the_socket_is_caught_at_the_end(server, child):
    """A server restart near the end of a run: the socket was still
    reconnecting when the command finished. The final check asks the server."""
    _opened(server)
    server.answers[("GET", "/api/v1/sessions/ci-job")] = (404, {"detail": "no held session"})
    assert session_cli.main(["run", "--name", "ci-job", "--", "true"]) == 4


def test_a_hold_that_cannot_be_confirmed_is_not_a_success(server, child):
    """The server could not be asked at the end: said as that, and exit 4."""
    _opened(server)
    server.answers[("GET", "/api/v1/sessions/ci-job")] = (503, {"detail": "busy"})
    assert session_cli.main(["run", "--name", "ci-job", "--", "true"]) == 4


def test_the_loss_warning_prints_once(capsys):
    """The socket thread and the final check can both find the loss (review)."""
    import threading

    sock = session_cli._Socket.__new__(session_cli._Socket)
    sock._session, sock.lost, sock._lock = "s", False, threading.Lock()
    sock._prog, sock.released, sock.warn_on_release = "quern session run", False, True
    sock._lose(4404)
    sock._lose("unconfirmed")
    err = capsys.readouterr().err
    assert err.count("lost its hold") == 1 and "no longer knows it" in err


def test_a_reconnect_after_close_is_closed_cleanly(monkeypatch):
    """Reconnected after the command finished: that socket is closed too, or
    the server would hold the devices for the grace period (review)."""
    import threading

    closed = []
    new_ws = type("WS", (), {"close": lambda self, code=1000, reason="": closed.append(code)})()
    sock = session_cli._Socket.__new__(session_cli._Socket)
    sock._session, sock.lost, sock._lock = "s", False, threading.Lock()
    sock._grace, sock._closing, sock._ws = 30, False, None

    def connect():
        sock._closing = True            # close() ran while the reconnect was in flight
        return new_ws

    monkeypatch.setattr(sock, "_connect", connect)
    monkeypatch.setattr(session_cli.time, "sleep", lambda s: None)
    assert sock._reconnect() is False
    assert closed == [1000] and sock._ws is None


class TestWaitingAsAShell:
    """The job-control loop, with waitpid and the terminal faked."""

    def _run(self, monkeypatch, statuses, tty=None, owners=None):
        """`owners`: what tcgetpgrp answers, in order (default: the child's
        group while it runs, this process's after it resumes)."""
        calls = []
        owner_seq = iter(owners or [4242, 100])
        monkeypatch.setattr(session_cli, "_owner", lambda fd: next(owner_seq))
        seq = iter(statuses)
        monkeypatch.setattr(session_cli.os, "waitpid", lambda pid, opts: (pid, next(seq)))
        monkeypatch.setattr(session_cli, "_hand_terminal_to",
                            lambda fd, pgrp: calls.append(("terminal", pgrp)))
        monkeypatch.setattr(session_cli, "_signal_group",
                            lambda group, sig: calls.append(("signal", group, sig)))
        monkeypatch.setattr(session_cli.os, "kill",
                            lambda pid, sig: calls.append(("stop-self", sig)))
        monkeypatch.setattr(session_cli.os, "getpgrp", lambda: 100)
        rc = session_cli._wait_as_a_shell(4242, 4242, tty)
        return rc, calls

    @staticmethod
    def exited(code):
        return code << 8

    @staticmethod
    def killed(sig):
        return sig

    @staticmethod
    def stopped(sig):
        return (sig << 8) | 0x7f

    @pytest.mark.parametrize("status,expected", [
        (0, 0), (3 << 8, 3), (15, 143), (2, 130),
    ])
    def test_status_as_the_shell_reports_it(self, monkeypatch, status, expected):
        """A child killed by signal N is 128+N: passed through as -N, sys.exit
        made SIGTERM 241, not 143 (CodeRabbit)."""
        assert self._run(monkeypatch, [status])[0] == expected

    def test_a_stopped_child_gives_the_terminal_back_and_resumes_on_continue(self, monkeypatch):
        """Ctrl-Z stops only the child's group now; waiting on regardless left
        the terminal held by a stopped job (CodeRabbit)."""
        import signal as sig

        rc, calls = self._run(monkeypatch, [self.stopped(sig.SIGTSTP), self.exited(0)], tty=0,
                              owners=[4242, 100])          # child held it; then `fg`
        assert rc == 0
        assert calls == [("terminal", 100), ("stop-self", sig.SIGSTOP),
                         ("terminal", 4242), ("signal", 4242, sig.SIGCONT)]

    def test_bg_continues_the_child_without_taking_the_terminal(self, monkeypatch):
        """After Ctrl-Z, `bg` keeps the terminal with the shell; handing it to
        the child then took it from the shell (CodeRabbit)."""
        import signal as sig

        rc, calls = self._run(monkeypatch, [self.stopped(sig.SIGTSTP), self.exited(0)], tty=0,
                              owners=[4242, 7])            # after resume: the shell's
        assert ("terminal", 4242) not in calls[1:], "the terminal stays with the shell"
        assert calls[-1] == ("signal", 4242, sig.SIGCONT)

    def test_started_in_the_background_a_stop_is_still_handled(self, monkeypatch):
        """Started with `&`, the child never had the terminal; a stop must still
        stop this job, so the shell can report and resume it (CodeRabbit)."""
        import signal as sig

        rc, calls = self._run(monkeypatch, [self.stopped(sig.SIGTTIN), self.exited(0)], tty=0,
                              owners=[7, 100])             # the shell's; then `fg`
        assert ("stop-self", sig.SIGSTOP) in calls
        assert calls[-2:] == [("terminal", 4242), ("signal", 4242, sig.SIGCONT)]


def test_the_child_is_its_own_job_and_each_signal_arrives_once(server, child, monkeypatch):
    """Its own process group, so a signal to this process or its group reaches
    the child only by forwarding -- once. Inferring 'from the terminal' from
    foreground membership dropped a kill -INT aimed at this process
    (CodeRabbit)."""
    import signal as sig

    installed = {}

    def fake_signal(s, h):
        previous = installed.get(s, "original")
        installed[s] = h
        return previous

    monkeypatch.setattr(session_cli.signal, "signal", fake_signal)
    monkeypatch.setattr(session_cli, "_terminal", lambda: None)
    during = {}

    def wait(pid, group, tty):
        during.update(installed)            # the handlers while the child runs
        return 0

    _opened(server)
    monkeypatch.setattr(session_cli, "_wait_as_a_shell", wait)
    session_cli.main(["run", "--name", "ci-job", "--", "x"])
    assert child["popen_kw"].get("process_group") == 0
    during[sig.SIGINT](sig.SIGINT, None)
    assert child["signal"] == (4242, sig.SIGINT), "SIGINT forwarded, to the child's group"
    during[sig.SIGTERM](sig.SIGTERM, None)
    assert child["signal"] == (4242, sig.SIGTERM), "SIGTERM forwarded, to the child's group"
    assert installed[sig.SIGINT] == "original" and installed[sig.SIGTERM] == "original", \
        "handlers put back once the child is gone, before the hold check"


# ---------------------------------------------------------------------------
# quern session hold (#561)
# ---------------------------------------------------------------------------


@pytest.fixture
def stopped(monkeypatch):
    """A signal arrives as soon as the hold waits: the user pressed Ctrl-C."""
    def fake_signal(signum, handler):
        if signum == session_cli.signal.SIGTERM:
            handler(signum, None)
    monkeypatch.setattr(session_cli.signal, "signal", fake_signal)


def test_hold_prints_the_id_holds_and_closes_cleanly_on_a_signal(server, stopped, capsys):
    _opened(server, "rest-job")
    assert session_cli.main(["hold", "rest-job"]) == 0
    out = capsys.readouterr()
    assert out.out.strip() == "rest-job"                  # stdout: the id, for scripts
    assert "X-Quern-Session: rest-job" in out.err
    assert server.sockets[0].token == "TOK" and server.sockets[0].closed


def test_a_released_hold_ends_quietly_and_succeeds(server, monkeypatch, capsys):
    _opened(server, "rest-job")
    monkeypatch.setattr(session_cli.signal, "signal", lambda *a: None)
    server.Socket.lose = server.Socket.released = True
    assert session_cli.main(["hold", "rest-job"]) == 0
    assert "was released" in capsys.readouterr().err


def test_a_lost_hold_exits_4(server, monkeypatch):
    _opened(server, "rest-job")
    monkeypatch.setattr(session_cli.signal, "signal", lambda *a: None)
    server.Socket.lose = True
    assert session_cli.main(["hold", "rest-job"]) == session_cli.HOLD_LOST


def test_a_session_held_elsewhere_is_refused(server, capsys):
    server.answers[("POST", "/api/v1/sessions")] = (
        409, {"detail": "session rest-job is held by a live connection"})
    assert session_cli.main(["hold", "rest-job"]) == 2
    assert "live connection" in capsys.readouterr().err


def test_a_socket_that_cannot_open_releases_the_session(server, monkeypatch):
    _opened(server, "rest-job")
    monkeypatch.setattr(session_cli.signal, "signal", lambda *a: None)

    def refuse(*a, **kw):
        raise ConnectionError("refused")

    monkeypatch.setattr(session_cli, "_Socket", refuse)
    assert session_cli.main(["hold", "rest-job"]) == 1
    assert {"method": "DELETE", "path": "/api/v1/sessions/rest-job",
            "session": "rest-job", "body": None} in server.calls


def test_remote_names_the_paired_remote(server, stopped, monkeypatch):
    monkeypatch.delenv("QUERN_REMOTE", raising=False)
    _opened(server, "rest-job")
    session_cli.main(["hold", "rest-job", "--remote", "office"])
    assert session_cli.os.environ.pop("QUERN_REMOTE") == "office"


class _Holder:
    """The detached `hold --attach` process, faked."""

    def __init__(self, exits=None):
        self.exits, self.pid, self.returncode = exits, 777, exits
        self.terminated = self.killed = False
        self.started: dict = {}

    def __call__(self, cmd, **kw):
        self.started = {"cmd": cmd, **kw}
        return self

    def poll(self):
        return self.exits

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


@pytest.fixture
def quick(monkeypatch, tmp_path):
    monkeypatch.setattr(session_cli.time, "sleep", lambda s: None)
    monkeypatch.setattr("server.config.CONFIG_DIR", tmp_path)


def test_background_returns_once_the_session_is_live(server, quick, monkeypatch, capsys):
    _opened(server, "rest-job")
    server.answers[("GET", "/api/v1/sessions/rest-job")] = (200, {"state": "live"})
    holder = _Holder()
    monkeypatch.setattr(session_cli.subprocess, "Popen", holder)

    assert session_cli.main(["hold", "rest-job", "--background"]) == 0
    assert capsys.readouterr().out.strip() == "rest-job"
    cmd, env = holder.started["cmd"], holder.started["env"]
    assert cmd[3:6] == ["session", "hold", "rest-job"] and "--attach" in cmd
    assert "TOK" not in cmd and env[session_cli._HOLD_TOKEN_ENV] == "TOK"   # not in ps
    assert holder.started["start_new_session"] is True


def test_background_reports_a_holder_that_died(server, quick, monkeypatch, capsys):
    _opened(server, "rest-job")
    monkeypatch.setattr(session_cli.subprocess, "Popen", _Holder(exits=1))
    assert session_cli.main(["hold", "rest-job", "--background"]) == 1
    assert "exited" in capsys.readouterr().err
    assert any(c["method"] == "DELETE" for c in server.calls)


def test_background_gives_up_when_never_live(server, quick, monkeypatch):
    _opened(server, "rest-job")
    server.answers[("GET", "/api/v1/sessions/rest-job")] = (200, {"state": "grace"})
    holder = _Holder()
    monkeypatch.setattr(session_cli.subprocess, "Popen", holder)
    monkeypatch.setattr(session_cli, "HOLD_START_TIMEOUT", 0.01)
    assert session_cli.main(["hold", "rest-job", "--background"]) == 1
    assert holder.terminated and any(c["method"] == "DELETE" for c in server.calls)


def test_attach_takes_the_token_from_its_environment(server, stopped, monkeypatch):
    monkeypatch.setenv(session_cli._HOLD_TOKEN_ENV, "SECRET")
    assert session_cli.main(["hold", "rest-job", "--attach"]) == 0
    assert server.sockets[0].token == "SECRET"
    assert session_cli._HOLD_TOKEN_ENV not in session_cli.os.environ
    assert not [c for c in server.calls if c["path"] == "/api/v1/sessions"]   # no reopen


def test_a_release_by_the_server_is_recognised(capsys):
    """`quern session release` closes the socket with 4404 "session released":
    for hold that is the end it was waiting for, not a loss to warn about."""
    import threading

    ws = type("WS", (), {"__iter__": lambda self: iter(()), "close_code": 4404,
                         "close_reason": "session released"})()
    sock = session_cli._Socket.__new__(session_cli._Socket)
    sock._session, sock.lost, sock._lock, sock._closing = "s", False, threading.Lock(), False
    sock._ws, sock._prog, sock.released = ws, "quern session hold", False
    sock.warn_on_release = False
    sock._hold()
    assert sock.released and sock.lost
    assert "WARNING" not in capsys.readouterr().err


# -- review of #561 ------------------------------------------------------------


def _bare_socket(prog="quern session hold"):
    import threading

    sock = session_cli._Socket.__new__(session_cli._Socket)
    sock._session, sock.lost, sock._lock, sock._closing = "s", False, threading.Lock(), False
    sock._prog, sock.released = prog, False
    sock.warn_on_release = prog != "quern session hold"
    return sock


def test_a_4404_for_another_reason_is_not_a_release(capsys):
    """A server restart also closes with 4404: hold must not exit 0 on it."""
    sock = _bare_socket()
    sock._ws = type("WS", (), {"__iter__": lambda self: iter(()), "close_code": 4404,
                               "close_reason": "no held session s"})()
    sock._hold()
    assert sock.lost and not sock.released
    assert "WARNING" in capsys.readouterr().err


def test_run_still_warns_when_its_session_is_released(capsys):
    sock = _bare_socket("quern session run")
    sock.released = True
    sock._lose(4404)
    err = capsys.readouterr().err
    assert "quern session run: WARNING" in err and "it was released" in err


def test_only_hold_is_quiet_about_a_release(monkeypatch):
    """The flag comes from who built the socket: run's default warns."""
    monkeypatch.setattr(session_cli._Socket, "_connect", lambda self: None)
    monkeypatch.setattr(session_cli.threading, "Thread",
                        lambda **kw: SimpleNamespace(start=lambda: None))
    assert session_cli._Socket("http://h", "K", "s", "T").warn_on_release is True
    assert session_cli._Socket("http://h", "K", "s", "T",
                               prog="quern session hold").warn_on_release is False


def test_attach_without_a_token_releases_nothing(server, monkeypatch, capsys):
    monkeypatch.delenv(session_cli._HOLD_TOKEN_ENV, raising=False)
    # Bounded if the guard is ever lost: a hold that did start ends at once
    # rather than waiting for a signal that never comes.
    monkeypatch.setattr(session_cli.signal, "signal", lambda *a: None)
    server.Socket.lose = True
    assert session_cli.main(["hold", "someone-elses", "--attach"]) == 2
    assert not [c for c in server.calls if c["method"] == "DELETE"]
    assert server.sockets == []


def test_attach_that_cannot_connect_releases_nothing(server, monkeypatch):
    monkeypatch.setenv(session_cli._HOLD_TOKEN_ENV, "TOK")
    monkeypatch.setattr(session_cli, "_Socket",
                        lambda *a, **kw: (_ for _ in ()).throw(ConnectionError("4403")))
    monkeypatch.setattr(session_cli.signal, "signal", lambda *a: None)
    assert session_cli.main(["hold", "s", "--attach"]) == 1
    assert not [c for c in server.calls if c["method"] == "DELETE"]


def test_hold_closes_on_a_hangup_too(server, monkeypatch):
    seen = []
    monkeypatch.setattr(session_cli.signal, "signal", lambda signum, h: seen.append(signum))
    server.Socket.lose = True
    _opened(server, "rest-job")
    session_cli.main(["hold", "rest-job"])
    assert session_cli.signal.SIGHUP in seen


def test_background_runs_this_tree_with_the_remote(server, quick, monkeypatch):
    from pathlib import Path

    monkeypatch.setenv("QUERN_REMOTE", "office")
    _opened(server, "rest-job")
    server.answers[("GET", "/api/v1/sessions/rest-job")] = (200, {"state": "live"})
    holder = _Holder()
    monkeypatch.setattr(session_cli.subprocess, "Popen", holder)
    assert session_cli.main(["hold", "rest-job", "--background"]) == 0
    assert Path(holder.started["cwd"]) == Path(session_cli.__file__).resolve().parent.parent
    assert holder.started["env"]["QUERN_REMOTE"] == "office"


@pytest.mark.parametrize("failure", [ConnectionError("server gone"), KeyboardInterrupt()])
def test_background_cleans_up_when_waiting_fails(server, quick, monkeypatch, failure):
    """The parent giving up for any reason stops the holder and releases the
    session: a detached holder must not go on after "failed" (review)."""
    _opened(server, "rest-job")
    holder = _Holder()
    monkeypatch.setattr(session_cli.subprocess, "Popen", holder)
    real = session_cli._call

    def flaky(method, url, key, path, session="", body=None):
        if method == "GET":
            raise failure
        return real(method, url, key, path, session, body)

    monkeypatch.setattr(session_cli, "_call", flaky)
    with pytest.raises(type(failure)):
        session_cli._hold_in_background("http://h", "K", "rest-job", "TOK", 120)
    assert holder.terminated
    assert any(c["method"] == "DELETE" for c in server.calls)


# -- CodeRabbit on #569 ------------------------------------------------------------


def test_a_failed_takeover_does_not_delete_the_session(server, monkeypatch):
    """A session taken over in its grace period existed before, and may hold
    devices: failing to hold it is not a reason to end it."""
    server.answers[("POST", "/api/v1/sessions")] = (
        200, {"id": "rest-job", "resume_token": "TOK", "resumed": True})
    monkeypatch.setattr(session_cli.signal, "signal", lambda *a: None)
    monkeypatch.setattr(session_cli, "_Socket",
                        lambda *a, **kw: (_ for _ in ()).throw(ConnectionError("refused")))
    assert session_cli.main(["hold", "rest-job"]) == 1
    assert not [c for c in server.calls if c["method"] == "DELETE"]


def test_a_failed_background_takeover_stops_the_holder_but_keeps_the_session(
        server, quick, monkeypatch):
    server.answers[("POST", "/api/v1/sessions")] = (
        200, {"id": "rest-job", "resume_token": "TOK", "resumed": True})
    holder = _Holder(exits=1)
    monkeypatch.setattr(session_cli.subprocess, "Popen", holder)
    assert session_cli.main(["hold", "rest-job", "--background"]) == 1
    assert not [c for c in server.calls if c["method"] == "DELETE"]


def test_the_signal_handlers_are_put_back(server, monkeypatch):
    installed: dict = {}
    original = {s: f"previous-{s}" for s in (session_cli.signal.SIGINT,
                                            session_cli.signal.SIGTERM,
                                            session_cli.signal.SIGHUP)}

    def fake_signal(signum, handler):
        before = installed.get(signum, original.get(signum))
        installed[signum] = handler
        return before

    monkeypatch.setattr(session_cli.signal, "signal", fake_signal)
    server.Socket.lose = True
    _opened(server, "rest-job")
    session_cli.main(["hold", "rest-job"])
    assert installed == original


def test_a_holder_gone_right_after_attaching_is_not_a_success(server, quick, monkeypatch,
                                                              capsys):
    _opened(server, "rest-job")
    server.answers[("GET", "/api/v1/sessions/rest-job")] = (200, {"state": "live"})
    holder = _Holder()
    polls = iter([None, 1])                    # alive at the first look, gone after "live"
    holder.poll = lambda: next(polls, 1)
    holder.returncode = 1
    monkeypatch.setattr(session_cli.subprocess, "Popen", holder)
    assert session_cli.main(["hold", "rest-job", "--background"]) == 1
    assert "just after attaching" in capsys.readouterr().err


def test_a_failed_takeover_kills_the_holder_so_the_session_keeps_its_grace(
        server, quick, monkeypatch):
    """SIGTERM would close the socket cleanly, and a clean close releases the
    session at once -- the very thing not deleting it was for (CodeRabbit)."""
    server.answers[("POST", "/api/v1/sessions")] = (
        200, {"id": "rest-job", "resume_token": "TOK", "resumed": True})
    server.answers[("GET", "/api/v1/sessions/rest-job")] = (200, {"state": "grace"})
    holder = _Holder()
    monkeypatch.setattr(session_cli.subprocess, "Popen", holder)
    monkeypatch.setattr(session_cli, "HOLD_START_TIMEOUT", 0.01)
    assert session_cli.main(["hold", "rest-job", "--background"]) == 1
    assert holder.killed and not holder.terminated
