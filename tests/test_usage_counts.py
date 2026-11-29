"""Usage counts off means quern.dev is never contacted, by any update path.

The setting decides where a check goes, not whether it is reported: every
request to quern.dev is recorded by Cloudflare. So each test here makes any
request to quern.dev fail loudly, and checks the answer still arrives -- from
GitHub, through `update_resolve` -- rather than only that a flag was read.
"""

from __future__ import annotations

import json
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from server.lifecycle import update_resolve

STABLE = "c" * 40
OLD = "a" * 40
REFS = {
    "refs/heads/main": "e" * 40,
    "refs/heads/release/stable": STABLE,
    "refs/heads/release/beta": "d" * 40,
    "refs/tags/v0.26.0": "4" * 40,
    "refs/tags/v0.26.0^{}": STABLE,
}


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setattr("server.config.USER_CONFIG_FILE", tmp_path / "config.json")
    return tmp_path / "config.json"


@pytest.fixture
def update_files(tmp_path, monkeypatch):
    from server.lifecycle import update_check

    monkeypatch.setattr(update_check, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(update_check, "LAST_CHECK_FILE", tmp_path / "last-update-check")
    monkeypatch.setattr(update_check, "UPDATE_INFO_FILE", tmp_path / "update-info.json")
    monkeypatch.setattr(update_check, "CHANNEL_LOCK_FILE", tmp_path / "channel.lock")
    monkeypatch.setattr(update_check, "_get_local_version", lambda: "0.25.0")
    monkeypatch.setattr(update_check, "_get_head_sha", lambda: None)
    return tmp_path


def _write(config: Path, **values) -> None:
    config.write_text(json.dumps(values))


def _quern_dev_refused():
    def urlopen(req, *a, **k):
        url = getattr(req, "full_url", req)
        raise AssertionError(f"quern.dev was contacted: {url}")
    return patch("urllib.request.urlopen", side_effect=urlopen)


def _quern_dev_answers(body: dict):
    resp = MagicMock()
    resp.__enter__ = MagicMock(return_value=resp)
    resp.__exit__ = MagicMock(return_value=False)
    resp.read = MagicMock(return_value=json.dumps(body).encode())
    return patch("urllib.request.urlopen", return_value=resp)


# --- the setting ------------------------------------------------------------


class TestTheSetting:
    def test_defaults_on(self, config):
        from server.config import get_usage_counts

        assert get_usage_counts() is True

    def test_only_a_literal_false_turns_it_off(self, config):
        from server.config import get_usage_counts

        for value in ("false", 0, None, "off"):
            _write(config, usage_counts=value)
            assert get_usage_counts() is True, value
        _write(config, usage_counts=False)
        assert get_usage_counts() is False

    def test_set_persists_and_leaves_other_keys(self, config):
        from server.config import get_usage_counts, set_usage_counts

        _write(config, update_check=False)
        set_usage_counts(False)
        stored = json.loads(config.read_text())
        assert stored == {"update_check": False, "usage_counts": False}
        assert get_usage_counts() is False
        set_usage_counts(True)
        assert json.loads(config.read_text())["usage_counts"] is True

    def test_independent_of_the_automatic_check(self, config):
        from server.config import get_update_check, get_usage_counts

        _write(config, usage_counts=False)
        assert get_update_check() is True
        _write(config, update_check=False)
        assert get_usage_counts() is True


# --- the check --------------------------------------------------------------


class TestTheCheck:
    def test_off_asks_github_and_never_quern_dev(self, config, update_files, monkeypatch):
        from server.lifecycle import update_check

        _write(config, usage_counts=False)
        asked = []
        monkeypatch.setattr(
            update_resolve, "fetch_refs", lambda ua: asked.append(ua) or dict(REFS))
        with _quern_dev_refused():
            message = update_check.check_for_updates(force=True)

        assert asked == ["quern-update-check/1.0"]
        assert message and "v0.26.0" in message
        record = json.loads((update_files / "update-info.json").read_text())
        assert record["update_available"] is True
        assert record["latest_version"] == "0.26.0"
        assert record["channel"] == "stable"

    def test_off_at_the_channel_head_is_up_to_date(self, config, update_files, monkeypatch):
        from server.lifecycle import update_check

        _write(config, usage_counts=False)
        monkeypatch.setattr(update_check, "_get_local_version", lambda: "0.26.0")
        monkeypatch.setattr(update_resolve, "fetch_refs", lambda ua: dict(REFS))
        with _quern_dev_refused():
            assert update_check.check_for_updates(force=True) is None
        record = json.loads((update_files / "update-info.json").read_text())
        assert record["update_available"] is False

    def test_on_asks_quern_dev_and_not_github(self, config, update_files, monkeypatch):
        from server.lifecycle import update_check

        def no_github(ua):
            raise AssertionError("GitHub was asked with usage counts on")

        monkeypatch.setattr(update_resolve, "fetch_refs", no_github)
        with _quern_dev_answers(
            {"update_available": True, "latest_version": "0.26.0"}
        ) as urlopen:
            update_check.check_for_updates(force=True)
        assert urlopen.call_count == 1
        assert urlopen.call_args[0][0].full_url.startswith("https://quern.dev/")

    def test_the_setting_is_read_at_each_check(self, config, update_files, monkeypatch):
        """Unticking the box stops the very next check, not the next server."""
        from server.lifecycle import update_check

        monkeypatch.setattr(update_resolve, "fetch_refs", lambda ua: dict(REFS))
        with _quern_dev_answers({"update_available": False}) as urlopen:
            update_check.check_for_updates(force=True)
            _write(config, usage_counts=False)
            update_check.check_for_updates(force=True)
        assert urlopen.call_count == 1

    def test_a_failed_github_check_is_reported_against_github(
        self, config, update_files, monkeypatch,
    ):
        from server.lifecycle import update_check

        _write(config, usage_counts=False)

        def offline(ua):
            raise urllib.error.URLError(OSError("no route"))

        monkeypatch.setattr(update_resolve, "fetch_refs", offline)
        failures = []
        with _quern_dev_refused():
            assert update_check.check_for_updates(
                force=True, on_error=failures.append) is None
        assert len(failures) == 1
        assert failures[0].summary == "could not reach github.com."
        # A check that could not be made must not leave an "up to date" record.
        assert not (update_files / "update-info.json").exists()

    def test_an_empty_ref_list_is_a_failure_not_up_to_date(
        self, config, update_files, monkeypatch,
    ):
        from server.lifecycle import update_check

        _write(config, usage_counts=False)
        monkeypatch.setattr(
            update_resolve, "_default_fetch", lambda url, ua: "<html>busy</html>")
        failures = []
        with _quern_dev_refused():
            update_check.check_for_updates(force=True, on_error=failures.append)
        assert len(failures) == 1
        assert failures[0].summary == "github.com sent something unreadable."
        assert not (update_files / "update-info.json").exists()

    def test_the_automatic_opt_out_still_governs_with_counts_off(
        self, config, update_files, monkeypatch,
    ):
        from server.lifecycle import update_check

        _write(config, usage_counts=False, update_check=False)
        # Recording mocks, not ones that raise: check_for_updates catches every
        # exception, so a raise inside it would be swallowed and the test would
        # pass with the forbidden request made (CodeRabbit on #804).
        github = MagicMock(return_value=dict(REFS))
        monkeypatch.setattr(update_resolve, "fetch_refs", github)
        with patch("urllib.request.urlopen") as urlopen:
            result = update_check.check_for_updates()
        assert result is None
        github.assert_not_called()
        urlopen.assert_not_called()


# --- quern update on a git install -----------------------------------------


def _run(rc=0, stdout=""):
    m = MagicMock()
    m.returncode, m.stdout, m.stderr = rc, stdout, ""
    return m


def test_quern_update_on_a_git_install_skips_quern_dev(config, monkeypatch, capsys):
    from server.lifecycle import updater

    _write(config, usage_counts=False)

    def no_quern_dev(sha):
        raise AssertionError("quern update asked quern.dev with usage counts off")

    monkeypatch.setattr(updater, "_check_via_quern_dev", no_quern_dev)
    calls = []

    def run(cmd, *a, **k):
        calls.append(cmd)
        if cmd[:3] == ["git", "rev-parse", "HEAD"]:
            return _run(stdout=OLD + "\n")
        if cmd[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return _run(stdout="release/stable\n")
        if cmd[:2] == ["git", "rev-list"]:
            return _run(stdout="0\n")
        return _run()

    with patch("server.lifecycle.updater.subprocess.run", side_effect=run):
        rc = updater._update_via_git(Path("/fake"))

    assert rc == 2
    # The answer came from GitHub, via git fetch.
    assert ["git", "fetch", "origin"] in calls


def test_quern_update_on_a_git_install_still_asks_quern_dev_when_on(config, monkeypatch):
    from server.lifecycle import updater

    asked = []
    monkeypatch.setattr(updater, "_check_via_quern_dev", lambda sha: asked.append(sha) or False)
    with patch("server.lifecycle.updater.subprocess.run",
               side_effect=lambda cmd, *a, **k: _run(stdout=OLD + "\n")):
        assert updater._update_via_git(Path("/fake")) == 2
    assert asked == [OLD]


# --- the proxy ---------------------------------------------------------------


class TestQuernsOwnProxy:
    def test_querns_proxy_is_skipped(self):
        assert update_resolve.skips_proxy({"https": "http://127.0.0.1:9101"}, 9101)
        assert update_resolve.skips_proxy({"https": "localhost:9101"}, 9101)
        assert update_resolve.skips_proxy({"all": "http://[::1]:9101"}, 9101)

    def test_any_other_proxy_is_honoured(self):
        # A local forwarder on another port, and a company proxy.
        assert not update_resolve.skips_proxy({"https": "http://127.0.0.1:3128"}, 9101)
        assert not update_resolve.skips_proxy({"https": "http://proxy.corp:9101"}, 9101)

    def test_no_proxy_or_no_quern_port_changes_nothing(self):
        assert not update_resolve.skips_proxy({}, 9101)
        assert not update_resolve.skips_proxy({"https": "http://127.0.0.1:9101"}, None)
        assert not update_resolve.skips_proxy({"https": "http://127.0.0.1:notaport"}, 9101)

    def test_the_fetch_goes_direct_through_querns_proxy(self, monkeypatch):
        monkeypatch.setattr(
            update_resolve.urllib.request, "getproxies",
            lambda: {"https": "http://127.0.0.1:9101"})
        monkeypatch.setattr(update_resolve, "_quern_proxy_port", lambda: 9101)
        built = []
        real_build = update_resolve.urllib.request.build_opener

        def build_opener(*handlers):
            built.append(handlers)
            opener = MagicMock()
            resp = MagicMock()
            resp.__enter__ = MagicMock(return_value=resp)
            resp.__exit__ = MagicMock(return_value=False)
            resp.read = MagicMock(return_value=b"")
            opener.open = MagicMock(return_value=resp)
            return opener

        monkeypatch.setattr(update_resolve.urllib.request, "build_opener", build_opener)
        update_resolve._default_fetch(update_resolve.GIT_REFS_URL, "ua")
        assert len(built) == 1 and len(built[0]) == 1
        handler = built[0][0]
        assert isinstance(handler, update_resolve.urllib.request.ProxyHandler)
        assert handler.proxies == {}
        assert real_build is not build_opener


# --- the command -------------------------------------------------------------


class TestTheCommand:
    def test_off_on_and_show(self, config, capsys):
        from server.__main__ import _cmd_set_usage_counts
        from server.config import get_usage_counts

        assert _cmd_set_usage_counts(["off"]) == 0
        assert get_usage_counts() is False
        assert "quern.dev is not contacted" in capsys.readouterr().out
        assert _cmd_set_usage_counts([]) == 0
        assert "Usage counts: off" in capsys.readouterr().out
        assert _cmd_set_usage_counts(["on"]) == 0
        assert get_usage_counts() is True

    def test_a_bad_value_fails_and_changes_nothing(self, config, capsys):
        from server.__main__ import _cmd_set_usage_counts
        from server.config import get_usage_counts

        assert _cmd_set_usage_counts(["maybe"]) == 2
        assert get_usage_counts() is True
        assert not config.exists()


# --- the setup notice ----------------------------------------------------------


def test_setup_says_checks_are_counted_and_how_to_stop(config, capsys):
    from server.lifecycle.setup import SetupReport

    SetupReport().print_summary()
    out = capsys.readouterr().out
    assert "quern.dev, which counts installs" in out
    assert "set-usage-counts off" in out


def test_setup_says_nothing_once_counts_are_off(config, capsys):
    from server.lifecycle.setup import SetupReport

    _write(config, usage_counts=False)
    SetupReport().print_summary()
    assert "set-usage-counts" not in capsys.readouterr().out
