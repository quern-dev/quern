"""Reporting which external tools quern is actually using.

The failure this exists for is quiet: two machines comparing `pymobiledevice3`
as a boolean agreed they both had it while being three majors apart, and the
disagreement surfaced instead as one of them reading code the other did not
have. A name is not one thing -- on a single machine it is a library and a
binary at different versions -- so these tests care mostly about not collapsing
things that differ.
"""

from __future__ import annotations

import json

import pytest

from server.lifecycle import setup as setup_mod
from server.tooling.tool_versions import (
    ToolSite,
    classify_source,
    is_volatile,
    parse_version,
    upgrade_note,
)


class TestParseVersion:
    """Every tool writes its version differently; all of these are real."""

    def test_bare_version(self):
        assert parse_version("9.15.1") == "9.15.1"

    def test_name_then_version(self):
        assert parse_version("idevice_id 1.4.0") == "1.4.0"

    def test_version_buried_in_prose(self):
        assert parse_version("Android Debug Bridge version 1.0.41") == "1.0.41"

    def test_v_prefix_is_dropped(self):
        assert parse_version("v22.22.2") == "22.22.2"

    def test_name_colon_version(self):
        assert parse_version("Mitmproxy: 12.2.3") == "12.2.3"

    def test_a_prerelease_keeps_its_build_number(self):
        """Truncating to `0.14.1-beta` makes beta.1 and beta.2 compare equal,
        so drift between two prereleases would go unreported."""
        assert parse_version("quern 0.14.1-beta.2") == "0.14.1-beta.2"

    def test_output_with_no_version_reports_none(self):
        assert parse_version("usage: idb [-h] [--log {DEBUG,INFO}]") is None

    def test_the_first_version_line_wins(self):
        assert parse_version("Mitmproxy: 12.2.3\nPython: 3.12.1") == "12.2.3"


class TestClassifySource:
    def test_brew(self):
        assert classify_source("/opt/homebrew/bin/idevice_id") == "brew"

    def test_pipx(self):
        assert classify_source("/opt/pipx/venvs/pymobiledevice3/bin/pymobiledevice3") == "pipx"

    def test_fnm(self):
        assert classify_source("/Users/x/.local/state/fnm_multishells/1794_17/bin/node") == "fnm"

    def test_android_sdk(self):
        assert classify_source("/Users/x/Library/Android/sdk/platform-tools/adb") == "android-sdk"

    def test_system(self):
        # A path that does not exist, so resolve() leaves it alone: on a real
        # machine /usr/local/bin is full of symlinks into Cellar and pipx.
        assert classify_source("/usr/bin/nonexistent-tool-xyz") == "system"

    def test_a_symlink_is_followed_before_classifying(self, tmp_path):
        """Brew links its binaries into bin directories that look like system
        paths. Classifying the link reports `system` for a formula, and its
        provenance is then never looked up."""
        cellar = tmp_path / "usr" / "local" / "Cellar" / "x" / "1.0" / "bin"
        cellar.mkdir(parents=True)
        real = cellar / "idevice_id"
        real.write_text("")
        link = tmp_path / "bin" / "idevice_id"
        link.parent.mkdir(parents=True)
        link.symlink_to(real)
        # The link is classified by what it points at, not by where it sits.
        assert classify_source(str(link)) == "brew"

    def test_nothing_to_go_on(self):
        assert classify_source(None) == "unknown"


class TestVolatilePaths:
    """A path that changes between shells identifies where a tool came from,
    and is useless as somewhere to look again."""

    def test_fnm_hands_out_a_per_shell_path(self):
        assert is_volatile("/Users/x/.local/state/fnm_multishells/1794_1787032486225/bin/node")

    def test_a_stable_path_is_not_volatile(self):
        assert not is_volatile("/opt/homebrew/bin/idevice_id")

    def test_no_path_is_not_volatile(self):
        assert not is_volatile(None)


class TestUpgradeNote:
    def _brew(self, **kw):
        return ToolSite(name="libimobiledevice", role="cli", available=True,
                        source="brew", **kw)

    def test_a_dependency_says_an_upgrade_may_be_undone(self):
        note = upgrade_note(self._brew(requested=False))
        assert "arrived as a dependency" in note

    def test_unrecorded_provenance_is_not_reported_as_a_dependency(self):
        """Installs predating the flag carry neither, and treating that as
        "arrived as a dependency" would be inventing a fact."""
        note = upgrade_note(self._brew(requested=None))
        assert "did not record" in note
        assert "arrived as a dependency" not in note

    def test_dependents_are_named_so_the_blast_radius_is_visible(self):
        note = upgrade_note(self._brew(
            requested=True, required_by=["ios-webkit-debug-proxy", "ideviceinstaller"]))
        assert "ideviceinstaller, ios-webkit-debug-proxy" in note

    def test_a_requested_formula_nothing_depends_on_needs_no_note(self):
        assert upgrade_note(self._brew(requested=True)) is None

    def test_non_brew_tools_get_no_brew_advice(self):
        site = ToolSite(name="node", role="cli", available=True, source="fnm",
                        requested=False, required_by=["something"])
        assert upgrade_note(site) is None


class TestDescribe:
    def test_a_missing_tool_says_so(self):
        assert "not found" in ToolSite(name="idb", role="cli").describe()

    def test_the_role_distinguishes_two_installs_of_one_name(self):
        library = ToolSite(name="pymobiledevice3", role="library", available=True,
                           version="11.3.1", source="venv")
        cli = ToolSite(name="pymobiledevice3", role="cli", available=True,
                       version="9.15.1", path="/opt/pipx/bin/pymobiledevice3")
        assert library.describe() != cli.describe()
        assert "library" in library.describe() and "cli" in cli.describe()


# ── the recorded snapshot, and drift against it ──────────────────────────


@pytest.fixture
def snapshot(tmp_path, monkeypatch):
    path = tmp_path / "tool-sites.json"
    monkeypatch.setattr(setup_mod, "TOOL_SNAPSHOT", path)
    return path


def _site(name="pymobiledevice3", role="cli", version="9.15.1",
          path="/opt/pipx/bin/pymobiledevice3", **kw):
    return {"name": name, "role": role, "version": version, "path": path,
            "source": "pipx", "available": True, "volatile_path": False,
            "upgrade_note": None, **kw}


def _record(snapshot, sites):
    snapshot.write_text(json.dumps({"recorded_at": "2026-01-01T00:00:00", "sites": sites}))


def test_a_version_change_is_reported(snapshot):
    _record(snapshot, [_site(version="7.7.1")])
    drift = setup_mod._report_drift([_site(version="9.15.1")])
    assert drift and "7.7.1 → 9.15.1" in drift[0].detail


def test_a_move_is_reported(snapshot):
    _record(snapshot, [_site(path="/usr/local/bin/pymobiledevice3")])
    drift = setup_mod._report_drift([_site(path="/opt/pipx/bin/pymobiledevice3")])
    assert drift and "moved" in drift[0].detail


def test_nothing_changed_reports_nothing(snapshot):
    _record(snapshot, [_site()])
    assert setup_mod._report_drift([_site()]) == []


def test_with_no_record_there_is_nothing_to_compare(snapshot):
    assert setup_mod._report_drift([_site()]) == []


def test_a_tool_absent_from_the_record_is_not_drift(snapshot):
    """It was installed since. That is news, but it is not a change to
    something that was working, and calling it drift would cry wolf."""
    _record(snapshot, [_site()])
    drift = setup_mod._report_drift([_site(), _site(name="adb", role="cli")])
    assert drift == []


def test_a_per_shell_path_cannot_report_a_move(snapshot):
    """fnm names node's directory for the pid that asked, so a recorded path
    would differ on every shell and drift would fire constantly."""
    _record(snapshot, [_site(name="node", version="22.22.2", path=None,
                             volatile_path=True)])
    drift = setup_mod._report_drift([
        _site(name="node", version="22.22.2", volatile_path=True,
              path="/x/.local/state/fnm_multishells/999_1/bin/node"),
    ])
    assert drift == []


def test_a_per_shell_tool_still_reports_a_version_change(snapshot):
    """Dropping the path must not drop the tool from the comparison."""
    _record(snapshot, [_site(name="node", version="20.1.0", path=None,
                             volatile_path=True)])
    drift = setup_mod._report_drift([
        _site(name="node", version="22.22.2", volatile_path=True, path=None),
    ])
    assert drift and "20.1.0 → 22.22.2" in drift[0].detail


def test_recording_drops_volatile_paths(snapshot, monkeypatch):
    monkeypatch.setattr(
        setup_mod, "_collect_sites_sync",
        lambda: [_site(name="node", volatile_path=True,
                       path="/x/fnm_multishells/1_2/bin/node")],
    )
    setup_mod.record_tool_sites()
    stored = json.loads(snapshot.read_text())["sites"][0]
    assert stored["path"] is None
    assert stored["version"] == "9.15.1"


def test_the_two_pymobiledevice3_installs_are_tracked_apart(snapshot):
    """The whole point: one name, two installs, and a change to one of them
    must not be hidden by the other agreeing."""
    _record(snapshot, [
        _site(role="library", version="11.3.1", path=None),
        _site(role="cli", version="9.15.1"),
    ])
    drift = setup_mod._report_drift([
        _site(role="library", version="11.3.1", path=None),
        _site(role="cli", version="7.7.1"),
    ])
    assert drift and "9.15.1 → 7.7.1" in drift[0].detail
    assert "library" not in drift[0].detail


class TestSnapshotIsShapeChecked:
    """It is a file on disk that a person can edit. A doctor run that raises on
    a malformed snapshot fails at the point it was meant to be reporting."""

    def test_a_list_instead_of_an_object(self, snapshot):
        snapshot.write_text("[]")
        assert setup_mod._load_recorded_sites() == {}

    def test_sites_that_is_not_a_list(self, snapshot):
        snapshot.write_text(json.dumps({"sites": "nope"}))
        assert setup_mod._load_recorded_sites() == {}

    def test_a_null_entry_is_dropped_not_crashed_on(self, snapshot):
        snapshot.write_text(json.dumps({"sites": [None, _site()]}))
        loaded = setup_mod._load_recorded_sites()
        assert [s["name"] for s in loaded["sites"]] == ["pymobiledevice3"]

    def test_an_entry_missing_its_key_fields_is_dropped(self, snapshot):
        snapshot.write_text(json.dumps({"sites": [{"version": "1.0"}, _site()]}))
        assert len(setup_mod._load_recorded_sites()["sites"]) == 1

    def test_a_malformed_snapshot_reports_no_drift_rather_than_raising(self, snapshot):
        snapshot.write_text("{ not json")
        assert setup_mod._report_drift([_site()]) == []


def test_a_snapshot_that_is_not_text_reports_nothing(snapshot):
    """UnicodeDecodeError is a ValueError, not an OSError, and read_text raises
    it before json ever sees the bytes."""
    snapshot.write_bytes(b"\xff\xfe\x00not valid utf-8 \xc3\x28")
    assert setup_mod._load_recorded_sites() == {}
    assert setup_mod._report_drift([_site()]) == []


class TestVenvDetectionUnderASystemPython:
    """`sys.executable`'s directory is only quern's environment when quern is
    in a virtualenv. Under a system interpreter it is /usr/bin, and matching on
    it would report every binary there as living in quern's environment."""

    def test_a_system_binary_is_not_called_venv(self, monkeypatch):
        from server.tooling import tool_versions as tv
        monkeypatch.setattr(tv.sys, "executable", "/usr/bin/python3")
        monkeypatch.setattr(tv.sys, "prefix", "/usr")
        monkeypatch.setattr(tv.sys, "base_prefix", "/usr")   # not a virtualenv
        assert tv.classify_source("/usr/bin/some-tool") == "system"

    def test_inside_a_virtualenv_the_interpreter_directory_counts(
        self, monkeypatch, tmp_path,
    ):
        from server.tooling import tool_versions as tv
        venv_bin = tmp_path / "env" / "bin"
        venv_bin.mkdir(parents=True)
        monkeypatch.setattr(tv.sys, "executable", str(venv_bin / "python"))
        monkeypatch.setattr(tv.sys, "prefix", str(tmp_path / "env"))
        monkeypatch.setattr(tv.sys, "base_prefix", "/usr")   # is a virtualenv
        assert tv.classify_source(str(venv_bin / "idb")) == "venv"


async def test_every_cli_site_is_asked_whether_its_path_survives_a_shell(monkeypatch):
    """One site forgetting means the snapshot records a path that changes on
    its own, and the next doctor reports a move that never happened.

    Every tool is pointed at a volatile path here, so the check does not depend
    on where this machine happens to keep them -- adb sits in a stable SDK
    directory locally, and the omission it is guarding against was invisible
    for exactly that reason.
    """
    from server.tooling import tool_versions as tv

    volatile = "/x/.local/state/fnm_multishells/1_2/bin/tool"
    monkeypatch.setattr(tv.shutil, "which", lambda _n, path=None: volatile)
    monkeypatch.setattr(tv, "which", lambda _n: volatile)
    monkeypatch.setattr(tv, "brew_provenance", _no_provenance)
    monkeypatch.setattr(tv, "probe_version", _no_probe)

    for site in await tv.collect_sites():
        if site.role != "cli" or not site.path:
            continue
        assert site.volatile_path, (
            f"{site.name} does not report whether its path is volatile"
        )


async def _no_provenance(_formula):
    return None, []


async def _no_probe(*_a: object, **_kw: object) -> tuple[None, None]:
    return None, None


class TestAWarningOnStderrCannotOutrankTheVersion:
    """#154: quern reported urllib3's version as pymobiledevice3's.

    `binary_version` merged stderr into stdout and `parse_version` returns the
    first match, so a `RequestsDependencyWarning` naming three dependency
    versions arrived first and won. Doctor then showed a perpetual
    `2.6.3 -> 11.12.4` upgrade that `pipx upgrade` could never clear, because
    the tool was already at 11.12.4.

    These run a real subprocess. The bug is in stream plumbing, so mocking
    `create_subprocess_exec` would test the mock's idea of the streams rather
    than the code's.
    """

    WARNING = (
        "RequestsDependencyWarning: urllib3 (2.6.3) or chardet (7.6.0)"
        "/charset_normalizer (3.4.4) doesn't match a supported version!"
    )

    def _tool(self, tmp_path, *, stdout: str = "", stderr: str = ""):
        """A stand-in binary that writes exactly what we tell it to."""
        import json as _json

        script = tmp_path / "fake_tool.py"
        script.write_text(
            "import sys\n"
            f"sys.stderr.write({_json.dumps(stderr)})\n"
            f"sys.stdout.write({_json.dumps(stdout)})\n"
        )
        return str(script)

    async def test_the_real_version_on_stdout_wins(self, tmp_path):
        import sys

        from server.tooling.tool_versions import binary_version

        tool = self._tool(tmp_path, stdout="11.12.4\n", stderr=self.WARNING + "\n")
        assert await binary_version(sys.executable, [tool]) == "11.12.4"

    async def test_stderr_is_still_read_when_stdout_has_no_version(self, tmp_path):
        # Printing a version to stderr is a real shape, and merging was
        # presumably meant to catch it. The fallback keeps that working, so
        # this cannot be "fixed" by ignoring stderr altogether.
        import sys

        from server.tooling.tool_versions import binary_version

        tool = self._tool(tmp_path, stdout="", stderr="tool version 3.2.1\n")
        assert await binary_version(sys.executable, [tool]) == "3.2.1"

    async def test_no_version_anywhere_is_none(self, tmp_path):
        import sys

        from server.tooling.tool_versions import binary_version

        tool = self._tool(tmp_path, stdout="nothing here\n", stderr="nor here\n")
        assert await binary_version(sys.executable, [tool]) is None

    def test_the_merged_stream_is_what_produced_the_wrong_answer(self):
        """Pins the mechanism, so the cause stays legible if this regresses.

        `parse_version` is unchanged and still returns the first match; it is
        the merge that was wrong.
        """
        from server.tooling.tool_versions import parse_version

        assert parse_version(self.WARNING + "\n11.12.4\n") == "2.6.3"
        assert parse_version("11.12.4\n") == "11.12.4"


class TestAToolThatWorksButComplains:
    """#154's follow-up: surface the warning instead of discarding it.

    Before the parse fix quern *misread* this text as the tool's version. After
    it, quern would have thrown it away entirely -- a quieter failure than the
    loud one, and arguably worse, because the environment is still wrong and
    now nothing says so.

    The sample is captured verbatim from a real reproduction: pymobiledevice3
    11.12.4 on Python 3.14.5 with requests 2.32.3, whose check_compatibility
    bounds chardet below 6.0.0 while ASGIWebDAV pulls in 7.6.0.
    """

    REAL_STDERR = (
        "/tmp/repro314/lib/python3.14/site-packages/requests/__init__.py:113: "
        "RequestsDependencyWarning: urllib3 (2.7.0) or chardet (7.6.0)"
        "/charset_normalizer (3.5.1) doesn't match a supported version!\n"
        "  warnings.warn(\n"
    )

    def _tool(self, tmp_path, *, stdout: str, stderr: str):
        import json as _json

        script = tmp_path / "fake_tool.py"
        script.write_text(
            "import sys\n"
            f"sys.stderr.write({_json.dumps(stderr)})\n"
            f"sys.stdout.write({_json.dumps(stdout)})\n"
        )
        return str(script)

    async def test_the_version_is_right_and_the_complaint_is_kept(self, tmp_path):
        import sys

        from server.tooling.tool_versions import probe_version

        tool = self._tool(tmp_path, stdout="11.12.4\n", stderr=self.REAL_STDERR)
        version, diagnostic = await probe_version(sys.executable, [tool])
        assert version == "11.12.4"
        assert diagnostic is not None
        assert "RequestsDependencyWarning" in diagnostic
        assert "chardet (7.6.0)" in diagnostic

    async def test_the_file_path_prefix_is_dropped(self, tmp_path):
        # It names a file inside someone else's venv, is longer than the
        # message, and there is nothing the reader can do with it.
        import sys

        from server.tooling.tool_versions import probe_version

        tool = self._tool(tmp_path, stdout="11.12.4\n", stderr=self.REAL_STDERR)
        _, diagnostic = await probe_version(sys.executable, [tool])
        assert not diagnostic.startswith("/")
        assert "site-packages" not in diagnostic
        assert diagnostic.startswith("RequestsDependencyWarning")

    async def test_only_the_first_line(self, tmp_path):
        # Warnings are followed by the source line that raised them, which is
        # noise to anyone not editing that library.
        import sys

        from server.tooling.tool_versions import probe_version

        tool = self._tool(tmp_path, stdout="11.12.4\n", stderr=self.REAL_STDERR)
        _, diagnostic = await probe_version(sys.executable, [tool])
        assert "warnings.warn" not in diagnostic

    async def test_a_healthy_tool_reports_nothing(self, tmp_path):
        import sys

        from server.tooling.tool_versions import probe_version

        tool = self._tool(tmp_path, stdout="1.0.41\n", stderr="")
        assert await probe_version(sys.executable, [tool]) == ("1.0.41", None)

    async def test_stderr_used_as_the_version_is_not_also_a_complaint(self, tmp_path):
        # When stdout is empty, stderr *is* the answer. Reporting it twice --
        # once as the version and once as a grievance -- would be nonsense.
        import sys

        from server.tooling.tool_versions import probe_version

        tool = self._tool(tmp_path, stdout="", stderr="tool version 3.2.1\n")
        assert await probe_version(sys.executable, [tool]) == ("3.2.1", None)
