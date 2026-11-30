"""Global test fixtures — runs before any test module is imported."""

import functools
import json
import os
import tempfile
from pathlib import Path

import pytest

# Redirect state.json to a temp directory so tests don't clobber
# a running server's state file.
_test_state_dir = tempfile.mkdtemp(prefix="quern-test-")
os.environ["QUERN_STATE_DIR"] = _test_state_dir
# The simulators' data, which the disk measurement walks (#581): tens of GB
# of the real machine's, in a background thread of every server a test starts.
os.environ["QUERN_SIM_DEVICES_DIR"] = tempfile.mkdtemp(prefix="quern-test-sims-")


#: Everything on the real machine that quern installs, writes or removes.
#:
#: This exists because the suite deleted the developer's own `quern` command on
#: every run for months, and it presented as the CLI working intermittently --
#: about the least diagnosable symptom available. The lesson is not "remember to
#: patch Path.home". A suite that *can* reach outside its sandbox eventually
#: will, quietly, so reaching outside has to be the thing that fails.
#:
#: `QUERN_STATE_DIR` now redirects the whole of `~/.quern` (see the note on
#: CONFIG_DIR in server/config.py). It previously redirected `state.json` and
#: `active-device.json` and nothing else, while this file claimed otherwise --
#: so the sandbox everyone believed in did not cover the api key, config.json,
#: the device pool or the install manifest.
#:
#: The list below is not a substitute for redirection; it is what catches the
#: next path nobody redirected. Three strengths, because a machine running quern
#: is not idle: a live daemon appends to its log, a live server rewrites its own
#: state, and an editor rewrites its config, all while the suite runs. Watching
#: those for *modification* reports the machine working rather than a test
#: misbehaving, and a guard that cries wolf gets deleted.
_WATCH_EXACTLY: dict[str, list[Path]] = {
    "quern's own install": [
        Path.home() / ".local" / "bin" / "quern",
        # The binary, not only the bundle: rewriting a file inside a directory
        # does not move the directory's own mtime, so watching `Quern.app`
        # alone was blind to its signed executable being replaced.
        Path.home() / "Applications" / "Quern.app",
        Path.home() / "Applications" / "Quern.app" / "Contents" / "MacOS" / "QuernMenuBar",
        Path.home() / ".quern" / "api-key",
        Path.home() / ".quern" / "config.json",
        Path.home() / ".quern" / "installed-by-setup.json",
    ],
    "another tool's configuration": [
        Path.home() / ".claude" / "settings.json",
        Path.home() / ".claude" / "skills" / "quern-api",
        Path.home() / ".cursor" / "mcp.json",
        Path.home() / ".codex" / "config.toml",
        Path.home() / ".config" / "opencode" / "opencode.json",
    ],
    "the developer's shell": [
        # `install_wrapper_script` appends `export PATH=...` to whichever of
        # these it finds, after a prompt that defaults to yes and reads
        # /dev/tty -- so running the wrong test from a terminal and pressing
        # Enter edits a real shell profile.
        Path.home() / ".zshrc",
        Path.home() / ".bashrc",
        Path.home() / ".bash_profile",
        Path.home() / ".config" / "fish" / "config.fish",
    ],
    "the machine's shared state": [
        Path("/Library/LaunchDaemons/com.quern.tunneld.plist"),
        Path("/etc/sudoers.d/quern-tunneld"),
        Path.home() / ".mitmproxy" / "mitmproxy-ca-cert.pem",
        # The venv itself, not the pipx home: `pipx uninstall` removes the venv
        # and leaves the home in place, so watching the parent saw nothing.
        Path.home() / ".local" / "pipx" / "venvs" / "pymobiledevice3",
        Path.home() / "Library" / "Application Support" / "pipx" / "venvs"
        / "pymobiledevice3",
        Path("/opt/pipx/venvs/pymobiledevice3"),
    ],
}

#: Watched for existence only -- something live writes these constantly.
_WATCH_EXISTENCE: dict[str, list[Path]] = {
    "quern's own install": [
        Path.home() / ".quern",
        Path.home() / ".quern" / "state.json",
        Path.home() / ".quern" / "device-pool.json",
        Path.home() / ".quern" / "cert-state.json",
        Path.home() / ".quern" / "bin",
        Path.home() / ".local" / "share" / "quern",
    ],
    "another tool's configuration": [
        Path.home() / ".claude.json",
    ],
    "the machine's shared state": [
        Path("/Library/Logs/com.quern.tunneld.log"),
        Path.home() / ".android" / "avd",
        Path.home() / "Library" / "Developer" / "CoreSimulator" / "Devices",
    ],
}

#: Watched for their `mcpServers` section only. The app that owns the file
#: rewrites the rest of it while it runs -- Claude Desktop keeps its window and
#: session state under `preferences`, and saved it mid-run four times in one
#: suite, each failing whichever unrelated test was running. The section is all
#: quern's registration code touches, so it is all a misbehaving test could.
_WATCH_MCP_SERVERS: dict[str, list[Path]] = {
    "another tool's configuration": [
        Path.home() / "Library" / "Application Support" / "Claude"
        / "claude_desktop_config.json",
    ],
}

#: Sentinel for a path that could not be read. Distinct from "does not exist":
#: `/etc/sudoers.d` is commonly 0750 root:wheel, and returning "absent" there
#: made the entry a permanent quiet pass -- a failed check reading as one that
#: passed, for the two paths least likely to be readable.
_UNREADABLE = ("unreadable",)


def _exact(path: Path) -> tuple:
    try:
        st = path.stat()
    except FileNotFoundError:
        return (False, None, None)
    except OSError:
        return _UNREADABLE
    return (True, st.st_mtime_ns, st.st_size)


def _mcp_servers(path: Path) -> tuple:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return (False, None)
    except OSError:
        return _UNREADABLE
    try:
        # Bytes, not text: a file that is not UTF-8 raised UnicodeDecodeError
        # from read_text, outside any handler -- every later test errored at
        # setup and the one that did it was never named.
        servers = json.loads(raw).get("mcpServers")
    except (ValueError, AttributeError, RecursionError):
        # Not JSON, not UTF-8, or not an object: reported as content, so a test
        # that corrupts the file is still caught -- as "modified", not "deleted".
        return (True, "unparseable", len(raw))
    return (True, json.dumps(servers, sort_keys=True))


def _exists(path: Path) -> tuple:
    try:
        return (path.stat() is not None,)
    except FileNotFoundError:
        return (False,)
    except OSError:
        # Propagating here failed every test in the suite over one unreadable
        # path, rather than the one at fault.
        return _UNREADABLE


def _describe(before: tuple, after: tuple) -> str:
    if _UNREADABLE in (before, after):
        return "changed the readability of"
    if before[0] and not after[0]:
        return "deleted"
    if not before[0] and after[0]:
        return "created"
    return "modified"


_WATCHED: list[tuple] = [
    (kind, path, _exact) for kind, paths in _WATCH_EXACTLY.items() for path in paths
] + [
    (kind, path, _exists) for kind, paths in _WATCH_EXISTENCE.items() for path in paths
] + [
    (kind, path, _mcp_servers) for kind, paths in _WATCH_MCP_SERVERS.items() for path in paths
]

# Keyed by path, so the same path in two dicts would have one reading silently
# overwrite the other -- and comparing readings of different shapes is never
# equal, turning the whole suite red with a message that misdirects.
_seen = [path for _, path, _ in _WATCHED]
assert len(_seen) == len(set(_seen)), (
    f"a path is watched twice: {sorted({p for p in _seen if _seen.count(p) > 1})}"
)


@pytest.fixture(autouse=True)
def _the_real_machine_is_not_a_fixture():
    """Fail the test that touched the machine it ran on, and name what it did.

    Per-test rather than per-session so the failure names the culprit rather
    than the run. A few dozen stat calls each side; no measurable cost against a
    91-second suite.

    What it does not catch, so nobody assumes more:

    * A test that creates a file and removes it again, or rewrites one with
      identical bytes and mtime, leaves nothing to compare.
    * Only the *first* test to change a given path is named. A later test with
      the identical defect sees the already-changed state and reads clean, so
      fixing only the named one can still leave others broken.
    * Damage that is not a file. `run_uninstall` signals the PID from state, and
      the integration tests kill a real server; nothing here sees a process.
    * Anything outside `mcpServers` in Claude Desktop's config, and a rewrite
      of the file that leaves that section's meaning unchanged -- the price of
      not failing on the app's own saves.
    """
    before = {path: read(path) for _, path, read in _WATCHED}
    yield
    for kind, path, read in _WATCHED:
        after = read(path)
        if after == before[path]:
            continue
        pytest.fail(
            f"this test {_describe(before[path], after)} {path} — "
            f"{kind}, on the machine the suite is running on.\n"
            "Redirect it rather than patching Path.home at the call site: "
            "QUERN_STATE_DIR covers all of ~/.quern and setup.WRAPPER_PATH "
            "covers the wrapper; a path with no redirect wants one adding."
        )


@pytest.fixture(autouse=True)
def _reset_active_device_sidecar():
    """Clear active-device.json between tests. Without this, any test that
    mutates DeviceController._active_udid leaves a real file on disk that
    the next test's DeviceController() constructor reads back, producing
    cross-test state leaks (the persistence is now a sidecar file, not
    state.json — so the existing QUERN_STATE_DIR redirect alone isn't
    enough)."""
    sidecar = Path(_test_state_dir) / "active-device.json"
    if sidecar.exists():
        sidecar.unlink()
    yield
    if sidecar.exists():
        sidecar.unlink()


@pytest.fixture(autouse=True)
def _wda_available_by_default(monkeypatch):
    """Answer "WDA can run" without asking the Mac (#664): the real check
    runs `xcodebuild -version` and looks for a build, and a test must not.
    Tests of the no-WDA paths set it to a reason; tests of the check itself
    call `server.tooling.wda_availability._check`."""
    from server.tooling import wda_availability

    async def available():
        return None
    monkeypatch.setattr(wda_availability, "wda_unavailable_reason", available)


@pytest.fixture(scope="session")
def _turn_lock_dir(tmp_path_factory):
    return tmp_path_factory.mktemp("ax-turns")


@pytest.fixture(autouse=True)
def _own_turn_locks(monkeypatch, _turn_lock_dir):
    """Take a phone's cross-server turn (#734) in a directory of the suite's
    own: the real one is shared by every quern server this user runs, so a
    test would contend with a live server's reads -- and leave files there.
    One directory for the run, not one a test (review on #736). The file is
    named by the phone's id as given: resolving it asks tunneld."""
    from server.device.ios import coredevice_ax

    async def as_given(uuid: str) -> str:
        return uuid

    monkeypatch.setenv("QUERN_AX_LOCK_DIR", str(_turn_lock_dir))
    monkeypatch.setattr(coredevice_ax, "_lock_identity", as_given)


@pytest.fixture(autouse=True)
def _no_image_mounts(monkeypatch):
    """Never mount a developer disk image from a test (#664 phase 5): the
    real `ensure_image` connects to the phone over USB, and a test's UDID can
    be a real, plugged-in phone's. Tests of it call `ENSURE_IMAGE`."""
    from server.device.ios import phone_readiness

    async def not_mounted(udid):
        return False
    monkeypatch.setattr(phone_readiness, "ensure_image", not_mounted)


@pytest.fixture(autouse=True)
def _default_xcode_available(monkeypatch):
    """Default xcode_available() to True so existing iOS-backend tests work
    regardless of whether the CI runner has Xcode installed. Each consumer
    holds its own local reference (`from server.device.ios._xcode import
    xcode_available`), so we patch every import site. Tests verifying the
    no-Xcode gate can monkeypatch the same names to ``lambda: False``.

    The replacement is lru_cached so callers that invoke ``.cache_clear()``
    (e.g. ``_fix_developer_dir_for_setup`` after it mutates DEVELOPER_DIR)
    don't blow up on a bare ``lambda``.
    """
    def _make_stub():
        return functools.lru_cache(maxsize=1)(lambda: True)
    for path in (
        "server.device.ios.simctl.xcode_available",
        "server.device.ios.devicectl.xcode_available",
        "server.device.ios.tunneld.xcode_available",
        # What `require_xcode` asks (#738); tests of xcode_available itself
        # import it by name, so this does not reach them.
        "server.device.ios._xcode.xcode_available",
        "server.sources.symbolicate.xcode_available",
        "server.profiling.manager.xcode_available",
        "server.lifecycle.setup.xcode_available",
        "server.device.media.preview.xcode_available",
        "server.device.media.media_engine.xcode_available",
    ):
        monkeypatch.setattr(path, _make_stub())


@pytest.fixture(autouse=True)
def _no_native_tunnels(monkeypatch):
    """Never open Apple's own tunnel to a phone from a test (#781): with no
    tunneld tunnel, `_device_address` asks macOS for one, and a test's UDID
    can be a real phone's on the network. Each test gets a fresh pool, so no
    tunnel or remembered failure carries over. Tests of the pool replace
    `_open` with a fake of their own."""
    from server.device.ios import native_tunnel

    pool = native_tunnel._Pool()

    async def _refused(udid, serial):
        raise native_tunnel.NativeTunnelUnavailable("not opened from a test")

    monkeypatch.setattr(pool, "_open", _refused)
    monkeypatch.setattr(native_tunnel, "_POOL", pool)
    return pool


@pytest.fixture(autouse=True)
def _no_tunneld_listing(monkeypatch):
    """Never ask the real tunneld for its tunnels from a listing (#826): it
    runs as root on a developer's Mac, and its answer would decide what a test
    reports. Answered as "could not be asked", which claims nothing about a
    phone. Tests of the read keep the real function, imported before this."""
    from server.device.ios import tunneld

    async def _not_asked(timeout: float = 2.0):
        return None, "tunneld not asked from a test"

    monkeypatch.setattr(tunneld, "tunneld_listing", _not_asked)


@pytest.fixture(autouse=True)
def _transports_forgotten(monkeypatch):
    """How devicectl last saw each phone (#781) is per test: one test's
    listing must not decide another's no-tunnel wording."""
    from server.device.ios import devicectl

    monkeypatch.setattr(devicectl, "_last_transports", {})


@pytest.fixture(autouse=True)
def _usbmux_not_asked(monkeypatch):
    """Never ask the real usbmuxd which phones it lists (#781): crash commands
    use it to choose between `--udid` and Apple's tunnel. "Could not tell"
    keeps `--udid`, as before; tests of the choice set an answer."""
    from server.sources import ios_crash

    async def _could_not_tell(udid):
        return None

    monkeypatch.setattr(ios_crash, "_on_usbmux", _could_not_tell)


@pytest.fixture(autouse=True)
def _devicectl_failures_forgotten(monkeypatch):
    """A devicectl failure is remembered for a while (#737): per test, so
    one test's failed lookup does not skip the next test's."""
    from server.device.ios import tunneld

    monkeypatch.setattr(tunneld, "_devicectl_failed_at", None)
    monkeypatch.setattr(tunneld, "_devicectl_runs", {})


@pytest.fixture(autouse=True)
def _no_real_network_settings(monkeypatch):
    """Fail any test that reconfigures the machine's network.

    The path backstop above cannot see this: `networksetup` writes to system
    preferences, not to a file the suite watches. Three tests reached it for a
    week -- they patched `server.proxy.system_proxy.detect_and_configure` while
    the handler does a module-scope `from ... import detect_and_configure`, so
    the patch bound a name nobody calls and the real one ran.

    It is the worse half of that class, too. `configure_system_proxy` records
    what it changed through `update_state`, which the suite redirects to a temp
    directory -- so the setting was applied to the real machine and the record
    of it went somewhere that gets deleted. Quern's own `restore_from_state`
    then has nothing to restore from, and the developer is left with an
    interface pointed at a proxy that stops existing when the suite does.

    Reads are left alone: `-getwebproxy` and friends are harmless, and
    `detect_active_interface` legitimately runs during status checks.

    The violation is recorded and re-raised at teardown, not only raised in
    place. Both call sites wrap the configure in `except Exception` and log a
    warning, so raising alone is swallowed by the code under test and the guard
    reports nothing -- which is exactly what happened the first time this was
    written. Raising still blocks the real call; the teardown is what makes it
    a failure.
    """
    import subprocess

    violations: list[str] = []
    real_run = subprocess.run
    _SETTERS = ("-setwebproxy", "-setsecurewebproxy", "-setwebproxystate",
                "-setsecurewebproxystate", "-setproxybypassdomains",
                "-setautoproxyurl", "-setautoproxystate")

    def guarded(cmd, *args, **kwargs):
        argv = cmd if isinstance(cmd, (list, tuple)) else [cmd]
        parts = [str(a) for a in argv]
        if parts and parts[0].split("/")[-1] == "networksetup":
            if any(p in _SETTERS for p in parts):
                violations.append(" ".join(parts))
                raise AssertionError(f"blocked: {' '.join(parts)}")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", guarded)
    yield
    assert not violations, (
        "this test tried to change the machine's network settings: "
        + "; ".join(violations)
        + ". Patch the name the caller actually uses -- server/api/proxy.py "
        "imports detect_and_configure at module scope, so patching "
        "server.proxy.system_proxy binds a name nobody calls."
    )


@pytest.fixture(autouse=True)
def _no_device_identity_leaks_between_tests():
    """`_identity_aliases` is module-level, and nothing clears it in a test run.

    Every module that parses a devicectl fixture writes into it permanently, so
    aliases leaked across files -- measured, after `test_devicectl_backend.py`:

        {'53DA57AA-...': '53DA57AA-...', '00008130-AAAA1111': 'UDID-0',
         'UDID-0': 'UDID-0', 'UDID-1': 'UDID-1', ...}

    Three distinct fixture devices had collapsed onto one hardware udid with
    silent last-writer-wins. A test that then canonicalises anything is reading
    another file's fixtures, and the order tests run in decides the answer.

    Autouse and here rather than in the one file that noticed, because the
    writes come from every file that loads a device list -- which is most of
    them -- and only the file doing the reading would ever think to clear it.
    """
    from server.device.ios import devicectl

    devicectl._identity_aliases.clear()
    yield
    devicectl._identity_aliases.clear()


@pytest.fixture(autouse=True)
def _no_phone_inspector_kept_between_tests():
    """The phones' Web Inspector connections are kept in a module-level pool
    (#718). Left there, one test's fake service would answer the next test's
    call, and its idle timer belongs to an event loop that has gone."""
    from server.device.web import phone_webinspector

    phone_webinspector.POOL.forget()
    yield
    phone_webinspector.POOL.forget()


@pytest.fixture(autouse=True)
def _no_hardware_attached(monkeypatch, request):
    """Device enumeration finds nothing, unless a test says otherwise.

    The four backends behind `DeviceController.list_devices` are where the
    machine actually gets asked. Stubbing them there leaves the aggregation,
    the type cache and the identifier canonicalisation running for real: the
    logic stays under test, only the question to the hardware goes away.

    Empty is the honest default -- it is what a machine with nothing attached
    returns, and what CI sees.

    **On the instance, not the class, is how a test opts out.** Every test
    that exercises `list_devices` itself already assigns
    `ctrl.simctl.list_devices = AsyncMock(...)` and its three siblings, and an
    instance attribute shadows this patch, so those keep working untouched.
    That is also why the seam is here rather than on
    `DeviceController.list_devices`: patching there replaced the very method
    those tests exist to check, and broke fourteen of them.

    The backend unit tests are the other direction -- they call
    `SimctlBackend.list_devices` directly, mocking the subprocess beneath it,
    so this patch would erase their subject. They carry
    `pytest.mark.device_discovery`.

    Without any of this, 101 tests reached the developer's desk and their
    assertions were about whatever happened to be plugged in. See
    `_no_real_subprocess_spawns` below: that is what makes a regression fail
    rather than quietly go back to asking.
    """
    if request.node.get_closest_marker("real_device_tools"):
        return
    if request.node.get_closest_marker("device_discovery"):
        return

    from server.device.android.adb import AdbBackend
    from server.device.ios.devicectl import DevicectlBackend
    from server.device.ios.simctl import SimctlBackend
    from server.device.ios.usbmux import UsbmuxBackend

    async def _none(self, *a, **k):
        return []

    for backend in (SimctlBackend, DevicectlBackend, UsbmuxBackend, AdbBackend):
        monkeypatch.setattr(backend, "list_devices", _none, raising=False)
    monkeypatch.setattr(UsbmuxBackend, "get_usb_devices", _none, raising=False)
    monkeypatch.setattr(AdbBackend, "list_avds", _none, raising=False)

    # "Is this tool installed?" is the machine's second question, asked by
    # `check_tools` via `simctl help`, `idb --help`, `devicectl list devices`,
    # `pymobiledevice3 version` and `adb version`. It is as machine-dependent
    # as the device list: a test would pass or fail on whether idb happens to
    # be installed on the developer's laptop. Answer yes, deterministically,
    # so the code under test takes its normal path rather than its
    # tool-missing one -- a test about the missing path patches its own
    # instance, which shadows this.
    from server.device.ios.idb import IdbBackend
    from server.device.ios.pmd3 import Pmd3Backend
    from server.device.ios.sim_bridge import SimBridgeManager

    async def _yes(self, *a, **k):
        return True

    # `SimBridgeManager`, not `SimBridgeBackend`. The backend has no
    # `is_available` at all -- `controller.py` builds both and asks the
    # *manager* (`self.sim_bridge_manager.is_available()`). Patching the
    # backend created the attribute on a class nobody consults and left six
    # real `xcode-select` spawns per run, which is the exact no-op this file
    # exists to prevent, inside the fixture meant to prevent it.
    #
    # No `raising=False`: every name here has the attribute, so a rename
    # should fail loudly rather than silently patch nothing. That flag is
    # what hid the bug above.
    for owner in (
        SimctlBackend, DevicectlBackend, UsbmuxBackend, AdbBackend,
        IdbBackend, Pmd3Backend, SimBridgeManager,
    ):
        monkeypatch.setattr(owner, "is_available", _yes)


#: Commands that ask the machine what hardware is attached to it, or talk to
#: it. A test reaching any of these is reading the developer's desk.
_DEVICE_TOOLS = frozenset({
    "xcrun", "simctl", "devicectl", "instruments",
    "adb", "emulator", "avdmanager", "sdkmanager",
    "idb", "idb_companion", "pymobiledevice3", "scrcpy",
    # Added after review: each of these is spawned by `server/` and reads the
    # machine. `ideviceinstaller` installs an app on a real attached iPhone
    # (`server/device/ios/wda.py`), the webkit proxies talk to one, and
    # `xcode-select` / `xcodebuild` / `swiftc` report whatever toolchain this
    # particular laptop has.
    "ideviceinstaller", "ios-webkit-debug-proxy", "ios_webkit_debug_proxy",
    "xcode-select", "xcodebuild", "swiftc",
    # `swift build` compiles quern-media during setup (#285). A test reaching
    # it runs a real multi-minute release build of the developer's checkout.
    "swift",
})

#: Shells, which carry the real command in an argument rather than in argv[0].
_SHELLS = frozenset({"sh", "bash", "zsh", "dash"})


def _fixture_binary_roots(config) -> tuple[str, ...]:
    """Directories a test may legitimately build and run a binary in.

    `tempfile.gettempdir()` alone was wrong: pytest's `tmp_path` lives under
    whatever `--basetemp` says, and that relocates it out of the temp root.
    The exemption then silently stopped applying and 19 tests failed in
    `test_tool_probe.py` -- a signature identical to deleting the exemption
    outright, and pointing nowhere near the guard.
    """
    roots = [os.path.realpath(tempfile.gettempdir())]
    factory = getattr(config, "_tmp_path_factory", None)
    if factory is not None:
        try:
            roots.append(os.path.realpath(str(factory.getbasetemp())))
        except Exception:
            pass
    return tuple(roots)


def _is_a_fixture_binary(program: str, roots: tuple[str, ...]) -> bool:
    """Is this a binary the test built, rather than one on the machine?

    `test_tool_probe.py` writes a fake `idb_companion` into `tmp_path` and
    execs it to check the probe reports a broken binary correctly. That is the
    opposite of reading the developer's desk -- the whole point is that the
    binary is fabricated -- but it matches on basename, so a guard that only
    looks at the name blocks the tests that are doing it right.

    The distinction is the path: an explicit path under the temp root is
    something the run created. A bare name is resolved from `PATH`, which is
    the machine.
    """
    if "/" not in program:
        return False
    resolved = os.path.realpath(program)
    return any(resolved.startswith(root + os.sep) for root in roots)


def _device_tool_in(parts: list[str], roots: tuple[str, ...] = ()) -> str | None:
    """The device tool this command runs, or None.

    Reads argv[0], and *through* a shell: `SimctlBackend._run_shell` spawns
    `sh -c "xcrun simctl listapps ... | plutil ..."`, where argv[0] is `sh`
    and the check that only looked there saw nothing. That is the one seam
    that voids the whole guard, and it lives in the class the guard is named
    after.
    """
    if _is_a_fixture_binary(parts[0], roots):
        return None
    name = parts[0].split("/")[-1]
    if name in _DEVICE_TOOLS:
        return name
    if name in _SHELLS:
        # Every word of the script, so a tool anywhere in a pipeline counts.
        for chunk in parts[1:]:
            for word in chunk.replace("|", " ").replace(";", " ").split():
                if word.split("/")[-1] in _DEVICE_TOOLS:
                    return word.split("/")[-1]
    return None


@pytest.fixture(autouse=True)
def _no_real_subprocess_spawns(monkeypatch, request):
    """Fail any test that spawns a real device-side subprocess.

    `_start_usbmux_forward` runs `pymobiledevice3 usbmux forward 18100 8100
    --udid <udid>`, and a test reaching it leaves that process **running after
    the test ends** -- nothing owns it, so it squats port 18100 until someone
    notices. A leaked one with the literal udid `test-udid` was found holding
    that port on a developer machine, which silently disables physical-device
    automation: WDA reports `ready: true` because the forward exists, and every
    accessibility query comes back empty because it points at a device that
    does not.

    That is issue #160, and the reason it recurs is that nothing fails when a
    test spawns one. The path backstop cannot see it (no file is written) and
    the network guard cannot either (it is not networksetup). Same shape as
    both: reaching outside the sandbox has to be the thing that fails.

    Recorded and re-raised at teardown, because callers of this path wrap it in
    their own error handling.

    **Widened in #272 from one command shape to every device tool.** It used to
    block only `pymobiledevice3 ... forward` while this docstring claimed the
    whole class, and `simctl`, `devicectl`, `adb` and `emulator` went straight
    through: one test in `test_device_controller.py` spawned fifty real
    processes, including `adb -s <a real phone's serial>`. That is not merely
    slow (88s for 129 tests). It is the exact defect `CONTRIBUTING.md` records
    from the first Linux CI run -- tests that "shelled out to a real `xcrun`,
    got a list their fake UDID was not in, and passed regardless". Green then
    means the developer's desk, not the code.

    Escape hatch: `@pytest.mark.real_device_tools` on a test that genuinely
    needs hardware. It is a marker rather than a silent stub on purpose --
    substituting an empty list would let a test go on asserting against a
    query it never really made, which is the same failure one level quieter.
    """
    import asyncio
    import subprocess

    violations: list[str] = []
    forwards: list[str] = []
    real_exec = asyncio.create_subprocess_exec
    real_run = subprocess.run
    real_popen = subprocess.Popen
    tmp_roots = _fixture_binary_roots(request.config)
    allowed = request.node.get_closest_marker("real_device_tools") is not None

    def _check(parts: list[str]) -> None:
        name = parts[0].split("/")[-1]
        if name.startswith("pymobiledevice3") and "forward" in parts:
            forwards.append(" ".join(parts))
            raise AssertionError(f"blocked: {' '.join(parts)}")
        if not allowed and _device_tool_in(parts, tmp_roots) is not None:
            violations.append(" ".join(parts[:4]))
            raise AssertionError(f"blocked: {' '.join(parts[:4])}")

    async def guarded(program, *args, **kwargs):
        _check([str(program), *(str(a) for a in args)])
        return await real_exec(program, *args, **kwargs)

    # Three wrappers, deliberately, and not redundancy to be tidied away:
    # `asyncio.create_subprocess_exec` and `subprocess.run` both funnel
    # through `subprocess.Popen` on today's CPython, so patching `Popen`
    # alone would in fact catch all three. That is a fact about the
    # interpreter's internal layering, not a contract -- and a guard whose
    # coverage silently shrinks when Python reorganises internals is this
    # file's own subject arriving by a slower route. Each wrapper states
    # what it covers. The double-check costs nothing: `violations` is
    # deduplicated with `dict.fromkeys` before it is reported.
    #
    # Both seams. The async one is what the device backends use, but
    # `server/main.py` reaches for `subprocess.run(["xcrun", "simctl",
    # "help"])` and `setup.py` for `xcodebuild -version`, and a guard on one
    # of two seams claims more than it covers -- the same "a guard on one path
    # does not cover its siblings" this repo has hit twice in the proxy code.
    def _sync_args(cmd, shell: bool) -> list[str]:
        if isinstance(cmd, (list, tuple)):
            return [str(c) for c in cmd]
        # `subprocess.run("adb devices", shell=True)` is a script, not a
        # program name. Wrapping it as a one-element list tested the whole
        # string as argv[0], which never matches -- the same seam the `sh -c`
        # fix closed on the async side, left open on this one.
        if shell:
            return ["sh", "-c", str(cmd)]
        return [str(cmd)]

    def guarded_run(cmd, *a, **k):
        _check(_sync_args(cmd, bool(k.get("shell"))))
        return real_run(cmd, *a, **k)

    # A subclass, not a function: while this fixture is active
    # `subprocess.Popen` *is* whatever we put here, and a function is not a
    # type. `isinstance(p, subprocess.Popen)` then raises "arg 2 must be a
    # type", subclassing it fails at import, and `Popen[bytes]` in a runtime
    # annotation fails -- each pointing at the code under test rather than at
    # the guard that broke it.
    class GuardedPopen(real_popen):
        def __init__(self, cmd, *a, **k):
            _check(_sync_args(cmd, bool(k.get("shell"))))
            super().__init__(cmd, *a, **k)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", guarded)
    monkeypatch.setattr(subprocess, "run", guarded_run)
    monkeypatch.setattr(subprocess, "Popen", GuardedPopen)
    yield
    assert not forwards, (
        "this test spawned a real usbmux forward, which outlives it and squats "
        "port 18100 (issue #160): " + "; ".join(forwards)
    )
    assert not violations, (
        "this test asked the developer's actual machine what devices are "
        "attached (#272). Its assertions are then about whatever happened to "
        "be plugged in: a fake UDID passes because it is absent from a real "
        "list, not because the code is right -- which is how the first Linux "
        "CI run produced 41 failures from one bug. Mock the backend, or mark "
        "the test `@pytest.mark.real_device_tools` if it genuinely needs "
        "hardware. Spawned: " + "; ".join(dict.fromkeys(violations))
    )


@pytest.fixture(autouse=True)
def _update_finishes_in_process(monkeypatch):
    """Keep `quern update` from spawning a real finishing process.

    Since #212 the second half of an update runs as `python -m server update
    --finish` in the project directory, which is this checkout. Reached from a
    test, that is a real setup and a real restart on the machine running the
    suite -- and it happened: the first run of the updated tests rewrote the
    developer's Claude Code hook to point at a temporary state directory, which
    the child inherited through QUERN_STATE_DIR.

    So by default the finishing half runs in-process, which is what every test
    written before the hand-off assumed. The hand-off's own tests replace
    `_spawn_finish` with a recording fake.
    """
    import functools

    from server.lifecycle import updater

    def in_process(cmd, _project_root):
        return updater.finish_update(apply_tools="--tools" in cmd)

    monkeypatch.setattr(updater, "_spawn_finish", in_process)

    # And behind it, the steps themselves. They install packages, build the MCP
    # wrapper, run setup against the real HOME and restart the server. The
    # conftest path guard reports a write to ~/.claude/settings.json only
    # *after* it has happened, and it happened twice while this was written:
    # once from the tests above before the hand-off had a seam, once from a
    # mutation that removed the hand-off. A test reaching them unpatched is now
    # an immediate failure rather than a change to the developer's machine.
    real = updater._rebuild_and_restart

    @functools.wraps(real)
    def refuse(project_root):
        raise AssertionError(
            "a test reached the real _rebuild_and_restart, which runs setup "
            "and restarts the server on this machine. Patch it, or drive the "
            "real one under its own fakes via inspect.unwrap -- see the "
            "`rebuild` fixture in tests/test_tool_updates.py."
        )

    monkeypatch.setattr(updater, "_rebuild_and_restart", refuse)


@pytest.fixture(autouse=True)
def _node_env_is_not_this_machine(monkeypatch, tmp_path):
    """`node_env.probe` runs the developer's login and non-interactive shells.

    Harmless, but it makes every setup test a report about whoever runs the
    suite -- and slower, and different on CI. Tests that exercise the probe
    itself inject `run` and `which` and call it through `node_env.probe`'s
    original, kept as `_real_probe`.
    """
    from server.lifecycle import node_env

    def all_fine(**_kw):
        return [
            node_env.NodeSite(place, "test", node_env.OK, "/test/node", "v22.20.0")
            for place in ("this command", "login shell", "non-interactive shell", "GUI apps")
        ]

    monkeypatch.setattr(node_env, "_real_probe", node_env.probe, raising=False)
    monkeypatch.setattr(node_env, "probe", all_fine)
    # `here` too: every git-update test reaches it, and the real one runs the
    # developer's `node --version`.
    monkeypatch.setattr(node_env, "here", lambda **_kw: all_fine()[0])
    # And the node MCP clients are registered with, and what doctor checks a
    # registration by: the real ones run the developer's node binaries, and
    # the registrations reader opens their MCP client configs. Tests of those
    # reach the originals as `_real_*`.
    from server.lifecycle import setup

    monkeypatch.setattr(node_env, "_real_node_for_clients", node_env.node_for_clients,
                        raising=False)
    monkeypatch.setattr(node_env, "node_for_clients",
                        lambda *_a, **_kw: node_env.ClientNode("/test/node", "v22.20.0",
                                                               "login shell"))
    monkeypatch.setattr(node_env, "_real_check_outside_a_shell",
                        node_env.check_outside_a_shell, raising=False)
    monkeypatch.setattr(node_env, "check_outside_a_shell",
                        lambda *_a, **_kw: (node_env.OK, "v22.20.0"))
    monkeypatch.setattr(setup, "_real_mcp_registrations", setup.mcp_registrations,
                        raising=False)
    monkeypatch.setattr(setup, "mcp_registrations", lambda: [])
    # And where the MCP clients answer goes: it now feeds the next pass, so a
    # shared file let one test's answer reach another's.
    from server.lifecycle import mcp_clients

    monkeypatch.setattr(mcp_clients, "STATE_FILE", tmp_path / "mcp-clients.json")


@pytest.fixture(autouse=True)
def _no_real_release_downloads(monkeypatch, request):
    """Fail any test that tries to fetch a release asset, or to ask quern.dev
    whether there is one.

    `quern doctor --fix` installs a missing or stale Quern app, so a test that
    runs it on a machine without one goes to the network and downloads an app.
    CI found that the hard way: the doctor exit-contract tests do not stub the
    section, and every runner is a machine without one.

    Both hops: the release lookup and the asset download. The first version
    guarded only the second, while promising both.

    The update check too. `run_update` ends with a forced `check_for_updates`
    -- forced, so neither the once-a-day stamp nor the opt-out stops it -- and
    fourteen tests that stubbed everything else in an update left that call
    real. Each full run sent fourteen checks to quern.dev, so every CI run sent
    about seventy from GitHub's runners, which read in quern.dev's analytics as
    traffic from Azure. Measured with a DNS probe on the whole suite; a test
    that means to check stubs `updater._refresh_update_check` or the check.

    Tests that exercise the download itself mark themselves
    `@pytest.mark.release_download` and inject their own transport; tests that
    exercise a *caller* replace this with a fake (see
    `tests/test_menubar_cli.py`).
    """
    if request.node.get_closest_marker("release_download"):
        return

    class ReleaseFetchBlocked(BaseException):
        """Not an Exception on purpose.

        `updater._fetch_latest_release` and friends catch `Exception` around
        exactly these calls, so an AssertionError here was swallowed: the test
        passed with a silently wrong answer and the guard's message went into
        captured stdout. A BaseException reaches the runner.
        """

    import urllib.parse
    import urllib.request

    from server.lifecycle import setup as setup_mod

    real_urlopen = urllib.request.urlopen

    def guarded_urlopen(url, *a, **kw):
        target = getattr(url, "full_url", url)
        if isinstance(target, str) and "/releases" in target:
            raise ReleaseFetchBlocked(
                f"a test tried to fetch {target}. Patch urlopen, or stub the "
                "section that calls it."
            )
        if isinstance(target, str) and urllib.parse.urlsplit(target).hostname == "quern.dev":
            raise ReleaseFetchBlocked(
                f"a test sent a real update check ({target}). Stub "
                "updater._refresh_update_check, or check_for_updates, in it."
            )
        return real_urlopen(url, *a, **kw)

    monkeypatch.setattr(urllib.request, "urlopen", guarded_urlopen)

    def refuse(url, version, work):
        raise ReleaseFetchBlocked(
            f"a test tried to download {url}. Patch download_release_app, or "
            "stub the section that calls it."
        )

    monkeypatch.setattr(setup_mod, "download_release_app", refuse)


@pytest.fixture(autouse=True)
def no_simulator_input_probes(monkeypatch, request):
    """Keep the input-service probe off the real machine.

    `_warn_if_input_is_suppressed` runs on every tap, swipe, keystroke and
    button press, and asks the device through `xcrun simctl spawn`. Against
    the fake udids unit tests use, that is a real subprocess per call -- ~0.11s
    each, answering nothing. CONTRIBUTING's rule is that tests inject every
    external lookup; this is the backstop for the ones that do not.

    Healthy, so the check passes silently. A test about suppression patches
    `legacy_input_is_suppressed` itself, which overrides this.
    """
    if request.module.__name__.endswith("test_sim_input"):
        # The file that tests this machinery drives the real functions with
        # `_spawn` stubbed, which this fixture would replace out from under it.
        return

    from server.device.ios import sim_input

    async def not_suppressed(udid):
        return False

    async def no_device_hub():
        return False

    monkeypatch.setattr(sim_input, "legacy_input_is_suppressed", not_suppressed)
    monkeypatch.setattr(sim_input, "device_hub_is_running", no_device_hub)


@pytest.fixture
def pinned_timezone(monkeypatch):
    """Set the process timezone for one test, and actually put it back.

    `monkeypatch.setenv("TZ", ...)` restores the environment variable, but the
    timezone C libraries use is only re-read by `time.tzset()` -- so without an
    explicit teardown the *variable* reverts while the process keeps the test's
    timezone. Every test that ran afterwards in that process inherited it,
    which is a cross-test dependency that shows up as an unrelated failure much
    later, and only in some run orders. Reproduced: `TZ` back to `UTC` and
    `time.tzname` still `('JST', 'JST')`.

    Use this rather than calling `tzset` inline. Timezone-sensitive tests are
    worth writing -- a naive-datetime bug is invisible under `TZ=UTC`, which is
    where CI runs -- so the mechanism to write them safely belongs here.
    """
    import time

    def _set(name: str) -> None:
        monkeypatch.setenv("TZ", name)
        time.tzset()

    yield _set
    # After monkeypatch has restored TZ, re-read it. The undo is the point.
    monkeypatch.undo()
    time.tzset()


@pytest.fixture(autouse=True)
def _no_real_frame_capture(monkeypatch):
    """Every tap_element through the routes captures a frame first (#502),
    and a mocked controller would send that to a real simctl or adb. Tests
    of the capture itself call `frames._capture` with a mocked backend."""
    from server.device import frames

    async def no_frame(controller, udid):
        return None, 0.0, "none"

    async def no_screenshot(controller, udid):
        return None

    monkeypatch.setattr(frames, "capture", no_frame)
    # verify_changed's route for a phone with no WDA frame to give.
    monkeypatch.setattr(frames, "device_screenshot", no_screenshot)


@pytest.fixture(autouse=True)
def _no_real_boot_waits(monkeypatch):
    """A boot waits for `simctl bootstatus` and then for a readable screen:
    a real subprocess, and real reads of a fake UDID. Tests of those waits
    call the real methods, captured before this runs."""
    from server.device.controller import DeviceController

    async def booted(self, udid):
        return None

    async def readable(self, udid, timeout=None, interval=1.0):
        return True, 0.0, None

    monkeypatch.setattr(DeviceController, "_wait_for_boot", booted)
    monkeypatch.setattr(DeviceController, "wait_until_screen_readable", readable)


@pytest.fixture(autouse=True)
def _no_real_screen_mirror_refresh(monkeypatch):
    """Server start brings the screen-mirror app up to date: a real swiftc, a
    real `ps`, and quitting real Quern Preview windows. Tests of the refresh
    call `refresh_preview_app` with its tools faked."""
    from server.device.media import preview

    monkeypatch.setattr(preview, "refresh_at_server_start", lambda: None)
    # And quern-media after it: a real `swift build` of the package.
    from server.device.media import media_engine

    monkeypatch.setattr(media_engine, "refresh_at_server_start", lambda: None)


@pytest.fixture
def wda_fallback_on(monkeypatch):
    """`wda_fallback: true`: the automatic WDA fallback on an iOS 27 phone,
    off by default since #780. For tests of what that fallback does when it
    runs -- every other test sees no-WDA mode, as a user does."""
    monkeypatch.setattr("server.config.get_wda_fallback", lambda: True)
