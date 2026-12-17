"""quern update — pull latest changes and rebuild.

Supports two install modes:
  - Git clone (developers): updates via git pull --ff-only
  - Release tarball (users): downloads latest GitHub release

Usage:
    quern update
"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # the runtime import stays inside the function, as elsewhere here
    from packaging.version import Version
from datetime import UTC, datetime
from pathlib import Path

from server.config import CONFIG_DIR
from server.lifecycle import releases
from server.lifecycle.invocation import run_it_yourself
from server.lifecycle.ports import DEFAULT_SERVER_PORT, LEGACY_SERVER_PORT
from server.lifecycle.update_check import ENDPOINT, user_agent
from server.lifecycle.update_check import TIMEOUT as CHECK_TIMEOUT

GITHUB_REPO = releases.GITHUB_REPO


def _find_project_root() -> Path | None:
    """Find the project root by looking for pyproject.toml."""
    path = Path(__file__).resolve().parent
    for _ in range(5):
        if (path / "pyproject.toml").exists():
            return path
        parent = path.parent
        if parent == path:
            break
        path = parent
    return None


def _read_local_version(project_root: Path) -> str | None:
    """Read version from pyproject.toml."""
    pyproject = project_root / "pyproject.toml"
    if not pyproject.exists():
        return None
    for line in pyproject.read_text().splitlines():
        if line.startswith("version"):
            return line.split('"')[1]
    return None


def _select_asset_url(assets: list, version: str) -> str | None:
    """Return the download URL of this release's bundled tarball, if any.

    Requires the exact ``quern-<version>.tar.gz`` produced by
    ``scripts/release-menubar.sh`` for *this* tag. Matching ``quern-*.tar.gz``
    loosely took whichever such asset happened to be listed first, so a stale
    or hand-uploaded archive left on a release would be installed while the
    caller went on reporting the current tag as ``latest_version`` -- an
    install silently older or newer than the version it claims to be.

    Returns None when this release has no matching asset, so the caller falls
    back to GitHub's auto-generated source tarball. That covers releases made
    before the asset existed, and source-only installs.
    """
    if not version:
        return None
    wanted = f"quern-{version}.tar.gz"
    for asset in assets:
        if asset.get("name", "") == wanted:
            url = asset.get("browser_download_url")
            if url:
                return url
    return None


def _parses(release: dict) -> bool:
    """Whether this release's tag is a version we can compare."""
    from packaging.version import InvalidVersion, Version

    try:
        Version((release.get("tag_name") or "").lstrip("v"))
    except InvalidVersion:
        return False
    return True


def _best_release(releases: list) -> dict | None:
    """The highest-versioned release in a list, or None if it is empty.

    Malformed tags are not filtered here on purpose. `_newer_release` already
    treats an unparseable tag as the lesser, so one never beats a usable
    candidate; and when *every* candidate is malformed the winner is caught by
    the validation in `_fetch_latest_release`, which has to exist anyway for the
    stable path (`/releases/latest` returns a single object and never reaches
    this function). Filtering here as well was a second mechanism for the same
    guarantee, and no test could tell the two apart.
    """
    best = None
    for release in releases:
        best = _newer_release(best, release)
    return best


def _newer_release(a: dict | None, b: dict | None) -> dict | None:
    """Whichever of two GitHub release objects has the greater version.

    Ordering is PEP 440 via ``packaging``, which already sorts
    ``0.15.0-beta.1`` before ``0.15.0`` -- the behaviour wanted for
    prereleases, and the reason not to hand-roll this.

    A tag that will not parse is treated as the *lesser*, so a malformed one
    cannot win by accident and offer itself as an update. If neither parses,
    the first argument wins, which preserves the old "prefer the prerelease"
    behaviour for a repo whose tags this cannot read at all.
    """
    if a is None or b is None:
        return a or b

    def _v(release: dict) -> Version | None:
        from packaging.version import InvalidVersion, Version

        try:
            # `or ""` rather than a default: a JSON `"tag_name": null` gives
            # None from `.get`, and `.lstrip` on it raises AttributeError, which
            # is not in the tuple below and escapes to `_fetch_latest_release`'s
            # broad handler -- reported as "could not fetch release info", so
            # the whole update fails instead of falling back to the candidate
            # that parsed fine.
            return Version((release.get("tag_name") or "").lstrip("v"))
        except InvalidVersion:
            return None

    va, vb = _v(a), _v(b)
    if va is None and vb is None:
        return a
    if va is None:
        return b
    if vb is None:
        return a
    return b if vb > va else a


def _fetch_latest_release(channel: str = "stable") -> tuple[str, str] | None:
    """Fetch the latest release for the user's channel from GitHub.

    For ``stable``: hits ``/releases/latest``, which is GitHub-defined as
    the most recent release with ``prerelease: false``.

    For ``beta``: hits ``/releases`` and takes the newer of the most recent
    prerelease and the most recent stable, so beta users never see older
    content than stable users.

    That comparison is the whole point, and it used to be an assumption. The
    code took the topmost prerelease and fell back to stable only when there
    were *none* -- which covers a repo that has never cut a beta, and not the
    normal state of this one between beta cycles. With 0.18.0 stable and
    0.15.0-beta.1 the newest prerelease, a beta user on 0.18.0 was told
    ``Updating v0.18.0 -> v0.15.0-beta.1`` and downgraded three minor versions,
    onto a source-only tarball with no menu-bar app. Then pinned there, because
    the next check found current == latest and reported "already up to date".

    Returns ``(version, tarball_url)`` or None on failure.
    """
    try:
        base = releases.api_base()
        if channel == "beta":
            url = f"{base}/releases"
        else:
            url = f"{base}/releases/latest"
        req = urllib.request.Request(url, headers={"User-Agent": "quern-update/1.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())

        if channel == "beta":
            # /releases is sorted newest-first, but "newest prerelease" and
            # "newest release" are different questions and the answer to the
            # first can be older than the answer to the second.
            # The *highest-versioned* of each kind, not the topmost.
            # `/releases` is ordered by `created_at`, so a hotfix published
            # after a newer release sits above it and would win its category.
            live = [r for r in data if not r.get("draft")]
            prerelease = _best_release(
                [r for r in live if r.get("prerelease")],
            )
            stable = _best_release(
                [r for r in live if not r.get("prerelease")],
            )
            data = _newer_release(prerelease, stable)
            if data is None:
                return None

        if not _parses(data):
            # Covers the stable path too, which takes whatever
            # `/releases/latest` names without passing through `_best_release`.
            print(
                f"Error: the latest release on '{channel}' has an unusable tag "
                f"({data.get('tag_name')!r}); not updating."
            )
            return None

        tag = data.get("tag_name") or ""
        version = tag.lstrip("v")
        # Prefer an uploaded asset tarball (``quern-<version>.tar.gz``) — it
        # bundles the signed/notarized menu-bar Quern.app alongside the source
        # tree (see scripts/release-menubar.sh). Fall back to GitHub's
        # auto-generated source ``tarball_url`` for releases without an asset,
        # so older releases and source-only installs keep working.
        tarball_url = _select_asset_url(data.get("assets", []), version) or data.get(
            "tarball_url", ""
        )
        if version and tarball_url:
            return version, tarball_url
    except Exception as e:
        print(f"Error: could not fetch release info: {e}")
    return None


def _is_git_install(project_root: Path) -> bool:
    """Check if this is a git-based install."""
    return (project_root / ".git").exists()


# ---------------------------------------------------------------------------
# Git-based update (for developers)
# ---------------------------------------------------------------------------


def _check_via_quern_dev(head_sha: str) -> bool | None:
    """Check quern.dev for updates. Returns True/False, or None on failure.

    Sends `channel`, for the reason `check_for_updates` gives at its own call:
    quern.dev compares the SHA against that channel's pointer branch, and
    omitting it makes the endpoint assume stable. Without it a beta user
    sitting at the stable pointer is told there is nothing to update to, while
    beta is ahead -- and since this is the answer `run_update` acts on, that
    became a persisted "up to date" rather than one wrong console line.
    """
    from server.config import get_update_channel

    try:
        url = f"{ENDPOINT}?sha={head_sha}&channel={get_update_channel()}"
        req = urllib.request.Request(url, headers={"User-Agent": user_agent("quern-update/1.0")})
        with urllib.request.urlopen(req, timeout=CHECK_TIMEOUT) as resp:
            data = json.loads(resp.read().decode())
        return data.get("update_available", False)
    except Exception:
        return None


def _get_release_branch() -> str:
    """Return the branch the user's update channel tracks.

    Reads ``update_channel`` from ``~/.quern/config.json`` (#41). Default
    is ``stable`` → ``release/stable``; opt-in to ``beta`` → ``release/
    beta`` via ``quern set-channel beta``. Maintainers fast-forward
    these branches on each release cut.
    """
    from server.config import channel_to_release_branch, get_update_channel
    return channel_to_release_branch(get_update_channel())


def _check_via_git(project_root: Path) -> tuple[bool, str, int] | None:
    """Fall back to git fetch to check for updates.

    Always compares HEAD against ``origin/<release_branch>``, where the
    release branch is determined by the user's configured channel
    (``stable`` → ``release/stable``, ``beta`` → ``release/beta``).
    Closes #40 (the original bug used the current branch's tracking ref,
    silently missing real releases for users on a feature branch) and
    introduces the channel selection from #41.

    Returns ``(has_updates, current_branch, behind_count)`` or None on
    failure. ``has_updates`` and ``behind_count`` are always measured
    against ``origin/<release_branch>``; ``current_branch`` is reported
    so the caller can decide whether to actually pull (only safe on the
    release branch) or just warn (any other branch).
    """
    release_branch = _get_release_branch()
    result = subprocess.run(
        ["git", "fetch", "origin"],
        cwd=str(project_root),
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        print(f"Error: git fetch failed: {result.stderr.strip()}")
        return None

    # Get current branch
    result = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=str(project_root),
        capture_output=True,
        text=True,
        timeout=10,
    )
    if result.returncode != 0:
        print("Error: could not determine current branch")
        return None
    current_branch = result.stdout.strip()

    # Count commits behind origin/<release_branch> — always, regardless
    # of which branch is currently checked out.
    result = subprocess.run(
        ["git", "rev-list", f"HEAD..origin/{release_branch}", "--count"],
        cwd=str(project_root),
        capture_output=True,
        text=True,
        timeout=10,
    )
    if result.returncode != 0:
        print(
            f"Error: could not compare HEAD against origin/{release_branch} "
            f"({result.stderr.strip()})"
        )
        return None

    behind_count = int(result.stdout.strip())
    return (behind_count > 0, current_branch, behind_count)


def _update_via_git(project_root: Path) -> int:
    """Update a git-based install via git pull."""
    # Check for updates via quern.dev, fall back to git fetch
    print("Checking for updates...")

    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(project_root),
        capture_output=True,
        text=True,
        timeout=5,
    )
    sha = head_sha.stdout.strip() if head_sha.returncode == 0 else None

    # With usage counts off, quern.dev is not asked at all: the git fetch
    # below goes to GitHub and answers the same question.
    from server.config import get_usage_counts

    update_available = _check_via_quern_dev(sha) if sha and get_usage_counts() else None

    if update_available is False:
        print("Already up to date.")
        return 2  # No update needed

    # quern.dev said yes or was unreachable — need git fetch either way for the pull
    git_check = _check_via_git(project_root)
    if git_check is None:
        return 1

    has_updates, branch, behind_count = git_check
    release_branch = _get_release_branch()

    # Approach (A) from #40: when the user is on a non-release branch
    # (typical for dev clones), the commit count is now truthful about
    # `origin/<release_branch>`, but pulling here would be wrong — `git
    # pull --ff-only` tracks the current branch's upstream, not the
    # release branch. So we report what's available and let the user
    # decide whether to switch.
    if branch != release_branch:
        if has_updates:
            plural = "s" if behind_count != 1 else ""
            print(
                f"You're on branch `{branch}`. "
                f"`origin/{release_branch}` is {behind_count} commit{plural} ahead. "
                f"Switch with `git checkout {release_branch}` and rerun "
                f"`quern update` to apply — or stay on `{branch}` "
                f"if you're working on Quern itself."
            )
        else:
            print(
                f"You're on branch `{branch}` "
                f"(not the release branch `{release_branch}`). "
                f"No new commits on `origin/{release_branch}`."
            )
        return 2  # Skip rebuild — current workspace isn't pull-able

    if not has_updates:
        print("Already up to date.")
        return 2  # No update needed

    print(f"{behind_count} new commit{'s' if behind_count != 1 else ''} available.")

    # Pull with fast-forward only
    print("Pulling changes...")
    result = subprocess.run(
        ["git", "pull", "--ff-only"],
        cwd=str(project_root),
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode != 0:
        stderr = result.stderr.strip()
        if "local changes" in stderr.lower() or "uncommitted" in stderr.lower():
            print(
                "Error: you have local changes that would be overwritten.\n"
                "Commit or stash your changes first, then try again."
            )
        elif "diverged" in stderr.lower() or "not possible to fast-forward" in stderr.lower():
            print(
                "Error: your local branch has diverged from the remote.\n"
                f"Run 'git rebase origin/{branch}' to reconcile, then try again."
            )
        else:
            print(f"Error: git pull failed: {stderr}")
        return 1

    new_version = _read_local_version(project_root) or "unknown"
    print(f"\nUpdated successfully to v{new_version} "
          f"({behind_count} commit{'s' if behind_count != 1 else ''}).\n")
    return 0


# ---------------------------------------------------------------------------
# Tarball-based update (for release installs)
# ---------------------------------------------------------------------------


def _update_via_tarball(project_root: Path) -> int:
    """Update a tarball-based install by downloading the latest release."""
    from server.config import get_update_channel
    channel = get_update_channel()

    print(f"Checking for updates on channel '{channel}'...")

    current_version = _read_local_version(project_root)
    release = _fetch_latest_release(channel)
    if release is None:
        return 1

    latest_version, tarball_url = release

    if current_version == latest_version:
        print(f"Already up to date (v{current_version}, channel '{channel}').")
        return 2  # No update needed

    # Never move backwards *by accident*. The equality check above treats "the
    # version differs" as "there is an update", so any wrong answer from the
    # resolver is acted on without question -- and one of them shipped: the beta
    # channel offered the newest *prerelease* even when it was older than
    # stable, which downgraded users three minor versions and pinned them there,
    # since the next check then found current == latest.
    #
    # Going backwards *on purpose* is a different thing, and the one case of it
    # is documented: `quern set-channel stable && quern update` from a beta
    # build, mid beta cycle, where the newest stable genuinely is older than
    # what is installed. Refusing that leaves a tarball user with no way back to
    # stable, and -- because rc 2 reads as "already up to date" -- told the move
    # succeeded. That is the failure this whole release is about, so it is worth
    # being precise rather than blunt here.
    #
    # Hence: a prerelease going to the stable channel is the deliberate case and
    # is allowed. Everything else backwards is the resolver being wrong.
    # Unparseable versions fall through rather than wedging updates shut.
    if current_version:
        from packaging.version import InvalidVersion, Version

        try:
            installed = Version(current_version)
            offered = Version(latest_version)
            leaving_beta = installed.is_prerelease and channel == "stable"
            if offered < installed and not leaving_beta:
                print(
                    f"Channel '{channel}' offers v{latest_version}, which is older "
                    f"than the installed v{current_version}. Not downgrading."
                )
                print(
                    "This usually means the channel is resolving the wrong "
                    "release. Nothing has been changed."
                )
                # Not rc 2: that is mapped to "already up to date", and this is
                # the opposite -- an update that was wanted and did not happen.
                # A refusal reported as success is what put people on a stale
                # build without noticing in the first place.
                return 1
        except (InvalidVersion, TypeError):
            pass

    if not releases.asset_url_is_trusted(tarball_url):
        # The URL comes out of the API response, and what is downloaded here is
        # extracted over the install. Checked at the download rather than at
        # resolution: this is the step that runs the bytes. setup's app fetch
        # has had this check; the path that replaces the whole source tree did
        # not.
        print(f"Error: the release points at {tarball_url}, which is not on the "
              "release host; not updating.")
        return 1

    print(f"Updating v{current_version or 'unknown'} → v{latest_version} (channel '{channel}')...")

    # Download tarball
    tmpdir = tempfile.mkdtemp()
    try:
        tarball_path = Path(tmpdir) / "quern.tar.gz"
        print("Downloading...")
        req = urllib.request.Request(tarball_url, headers={"User-Agent": "quern-update/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                tarball_path.write_bytes(resp.read())
        except (OSError, http.client.HTTPException) as exc:
            # A missing asset (HTTPError), no route or DNS (URLError), a timeout
            # and a reset are all OSError; a body cut short mid-read is
            # IncompleteRead, an HTTPException. Uncaught, any of them ended
            # `quern update` in a traceback, and run_update -- which records a
            # result only from this function's return code -- left no
            # last-update.json, so the menu bar had no outcome to show (#385).
            # Nothing has been touched yet: the install is replaced only after
            # extraction.
            print(f"Error: could not download the update from {tarball_url}: {exc}")
            print("Nothing was changed. Check the network connection and run "
                  "`quern update` again.")
            return 1

        # Extract
        result = subprocess.run(
            ["tar", "-xzf", str(tarball_path), "-C", tmpdir],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            print(f"Error: failed to extract tarball: {result.stderr.strip()}")
            return 1

        # Find extracted directory
        extracted = [p for p in Path(tmpdir).iterdir() if p.is_dir() and p.name != "__MACOSX"]
        if not extracted:
            print("Error: tarball extracted but no directory found")
            return 1
        extracted_dir = extracted[0]

        # Preserve venv
        venv_dir = project_root / ".venv"
        venv_tmp = Path(tmpdir) / ".venv-preserve"
        if venv_dir.exists():
            shutil.move(str(venv_dir), str(venv_tmp))

        # Replace project files (keep .quern config dir if somehow present)
        for item in project_root.iterdir():
            if item.name == ".venv":
                continue
            if item.is_dir():
                shutil.rmtree(item)
            else:
                item.unlink()

        # Move new files in
        for item in extracted_dir.iterdir():
            shutil.move(str(item), str(project_root / item.name))

        # Restore venv
        if venv_tmp.exists():
            shutil.move(str(venv_tmp), str(venv_dir))

        print(f"\nUpdated successfully to v{latest_version}.\n")
        return 0

    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


def _restart_args(state: dict) -> list[str]:
    """Arguments for the update's restart: empty to stay put, or `--port` to
    move a server off the old default port (#446).

    `quern restart` keeps the port the running server is on, deliberately --
    an update that silently moved the port broke every script that knew it.
    So the move from 9100 to 9110 happens here, once, during an update the
    user asked for, and is said out loud, instead of whenever the server
    next happens to start fresh. A server on any other port was put there --
    by `--port`, or by the scan past a busy 9100 -- and stays.

    The target is the first port from 9110 that nothing listens on, skipping
    the proxy's and the viewer's, so the move never takes a port from a live
    server.
    """
    if state.get("server_port") != LEGACY_SERVER_PORT:
        return []
    # The first port from the new default that nothing is listening on --
    # not 9110 unconditionally. Asked for explicitly, a held port goes to
    # `reclaim_port`, which kills any quern-looking holder: another install, or
    # a worktree's scratch server, would be taken down by this update
    # (CodeRabbit on #467). Nothing free in range: stay put this time.
    from server.config import viewer_settings
    from server.lifecycle.ports import MAX_PORT_SCAN

    avoid = {state.get("proxy_port"), viewer_settings().get("port")}
    for port in range(DEFAULT_SERVER_PORT, DEFAULT_SERVER_PORT + MAX_PORT_SCAN):
        if port not in avoid and not _listening(port):
            return ["--port", str(port)]
    return []


def _listening(port: int) -> bool:
    """Whether anything listens on the port, on any local address.

    The question `reclaim_port` will act on, asked the same way: it kills a
    holder `lsof` names, on whatever address, so a listener `lsof` sees is
    held -- a server bound to a LAN address alone accepts no loopback
    connection, and was missed (CodeRabbit on #467). A loopback connect as
    well, for when lsof cannot answer. Never a bind: binding 127.0.0.1 with
    SO_REUSEADDR succeeds while a server holds 0.0.0.0, which is how the
    rehearsal once decided a port was free and killed the server on it."""
    import socket

    from server.lifecycle.ports import _get_pid_on_port

    if _get_pid_on_port(port) is not None:
        return True
    for family, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        try:
            with socket.socket(family, socket.SOCK_STREAM) as s:
                s.settimeout(0.5)
                if s.connect_ex((host, port)) == 0:
                    return True
        except OSError:
            continue
    return False


def _rebuild_and_restart(project_root: Path) -> list[str]:
    """Reinstall deps, rebuild MCP, run setup, restart server if running.

    Returns the steps that failed, empty when everything worked.

    Every step runs even after an earlier one fails -- an update that cannot
    build the MCP wrapper should still reconcile the venv -- but each failure is
    recorded, because only `deps` used to be. A failed MCP build was a warning,
    `run_setup`'s exit code was discarded outright, and the restart's was never
    read, so `quern update` could exit 0 having left the MCP tools stale or the
    server down.

    Named steps rather than one bool so the caller can say which part failed:
    reporting "dependencies could not be installed" after a failed restart sends
    the reader to the wrong place.
    """
    failures: list[str] = []

    # Reinstall Python deps. Delegated so there is one implementation and one
    # failure semantic — this used to be a separate pip call whose failure was
    # only a warning, so an update could report success onto a stale venv.
    from server.__main__ import _ensure_python_deps

    if not _ensure_python_deps(quiet=False, force=True, eager=True):
        failures.append("dependencies")

    # Rebuild MCP server
    from server.__main__ import _ensure_mcp_built

    # `_ensure_mcp_built` no longer raises -- that guard moved into the function,
    # where it covers all three callers instead of this one (#193). This kept
    # its own anyway, and deliberately: an exception escaping here aborts an
    # update part-way, with the source tree already replaced and the rebuild and
    # restart not yet done, which is the worst state the update can stop in. The
    # contract says it returns False; this does not depend on the contract.
    try:
        if not _ensure_mcp_built(quiet=False):
            print("Warning: MCP server build failed — MCP tools may be stale")
            failures.append("MCP build")
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"Warning: MCP server build failed: {exc}")
        failures.append("MCP build")

    # Run setup to check for new external dependencies
    from server.lifecycle.setup import run_setup

    if run_setup(after_update=True) != 0:
        print("Warning: setup reported errors — see above")
        failures.append("setup")

    # Restart the server if it was running
    from server.lifecycle.state import is_server_healthy, read_state

    state = read_state()
    if state and is_server_healthy(state.get("server_port", DEFAULT_SERVER_PORT)):
        print("Restarting server to pick up changes...")
        venv_python = project_root / ".venv" / "bin" / "python"
        move = _restart_args(state)
        if move:
            print(f"Quern's default port is now {DEFAULT_SERVER_PORT} (was "
                  f"{LEGACY_SERVER_PORT}), so the server is moving off {LEGACY_SERVER_PORT}.",
                  flush=True)  # before the restart's output
        try:
            restart = subprocess.run(
                [str(venv_python), "-m", "server", "restart", *move],
                cwd=str(project_root),
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            # A 30s timeout here left the exception uncaught, so an update that
            # hung on restart crashed rather than reporting.
            print(f"Warning: restart failed: {exc}")
            failures.append("restart")
        else:
            if restart.returncode != 0:
                print(f"Warning: restart exited {restart.returncode} — "
                      "the server may be down; check `quern status`")
                failures.append("restart")
            elif move:
                # Where it landed, read back rather than promised: a 9110 held
                # by something else sends it further up (review, #446).
                landed = (read_state() or {}).get("server_port")
                print(f"The server is now on port {landed}. Anything pointed at port "
                      f"{LEGACY_SERVER_PORT} needs updating (`quern url` prints the "
                      "current address); MCP clients find it by themselves.")
    else:
        print("Server is not running — start it with: quern start")

    return failures


def _can_ask_for_a_password() -> bool:
    """Whether there is a terminal sudo could prompt on.

    Same test `setup._prompt_yn` makes, and for the same reason: a GUI-launched
    process has no controlling terminal, so /dev/tty cannot be opened.

    Deliberately not "was I run by the menu bar". That is a different question,
    answered separately by `invoked_by()`, and using identity where capability
    is meant gets it wrong in both directions: a caller that forgets to
    identify itself still cannot prompt, and `quern update --tools | tee log`
    has no tty while the user sits right in front of one.
    """
    if sys.stdin.isatty():
        return True
    try:
        open("/dev/tty").close()
    except OSError:
        return False
    return True


def _report_tool_updates(apply: bool = False) -> bool:
    """Show external tools that have moved on, and optionally move them.

    Runs on every `quern update`, including the "already up to date" path.
    External tools go stale on their own schedule, so gating this on quern
    having an update means learning about a two-major-old binary only when
    something unrelated happens to ship.

    Reporting is the default because these commands touch state outside the
    project -- a pipx or brew upgrade affects every other consumer on the
    machine, and doing that unasked as a side effect of updating quern is not
    the caller's decision to have made for them.

    Returns False only when `apply` was asked for and an upgrade command failed.
    Reporting alone always returns True: a stale tool is information, not a
    failed update. But `--tools` is an instruction, and printing "failed" while
    the process still exits 0 tells a script the opposite of what happened.
    """
    import asyncio

    from server.tooling.tool_updates import actionable, format_offer, plan_updates
    from server.tooling.tool_versions import collect_sites

    try:
        async def gather():
            return await plan_updates(await collect_sites())

        updates = asyncio.run(gather())
    except Exception as exc:
        # Never fail an update over a version check.
        print(f"Note: could not check external tool versions ({exc}).")
        return True

    offer = format_offer(updates, apply=apply)
    todo = actionable(updates)
    # Below a floor is not a preference, so it is applied with or without
    # `--tools` -- from the menu bar too, which never passes it. A copy quern
    # cannot work with is not the caller's to keep (#725): Romulus ran tunneld
    # on pymobiledevice3 11.14.0 while every update only printed an offer.
    # Merely newer stays opt-in, for the reason above.
    required = [u for u in todo if u.action == "upgrade_required"]
    run_now = todo if apply else required
    if not offer:
        return _record_pending([])
    print(offer)
    if not apply and len(run_now) < len(todo):
        print("\n  Run `quern update --tools` to apply the rest.")
    if not run_now:
        return _record_pending([])

    failures: list[str] = []
    #: Upgrades that were never attempted. Still unfinished work, so it still
    #: reaches the exit code -- a script that asked for updates and got none
    #: must not read success. But it is not a *failure*, and saying "1 tool
    #: upgrade(s) failed" about something never tried sends the reader looking
    #: for a broken tool instead of opening a terminal.
    deferred: list[str] = []
    for update in run_now:
        if update.needs_root and not _can_ask_for_a_password():
            # sudo with nowhere to prompt either hangs or fails with a message
            # about a terminal, neither of which tells the reader what to do.
            print(f"\n{update.name} needs sudo, and there is no terminal here "
                  f"to ask for a password on.")
            for line in run_it_yourself(update.command):
                print(f"  {line}")
            deferred.append(update.name)
            continue
        print(f"\nUpgrading {update.name}...")
        if update.needs_root:
            print("  This needs sudo; you may be asked for your password.")
        try:
            result = subprocess.run(update.command, timeout=600)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"  failed: {exc}")
            failures.append(update.name)
            continue
        if result.returncode != 0:
            print(f"  failed: {' '.join(update.command)} exited {result.returncode}")
            failures.append(update.name)

    # What is still required now, asked again rather than inferred from exit
    # codes: `pipx upgrade` exits 0 for a pinned package it skipped, and a
    # failed or deferred upgrade is still owed (CodeRabbit on #726). Whatever
    # is still below its floor is recorded, however it came to be.
    try:
        after = asyncio.run(gather())
        still = [u for u in after if u.action == "upgrade_required"]
    except Exception:  # noqa: BLE001 -- a check that cannot run must not clear the record
        still = [u for u in required if u.name in deferred or u.name in failures]
    deferred_names = set(deferred)
    for update in still:
        if update.name not in deferred_names and update.name not in failures:
            # Ran, said it worked, and is still below the floor.
            print(f"\n{update.name} is still {update.current}, below the "
                  f"{update.floor} quern requires, after its upgrade.")
            failures.append(update.name)
    if failures:
        print(f"\n{len(failures)} tool upgrade(s) failed: {', '.join(failures)}")
    if deferred:
        print(f"\n{len(deferred)} still to do, needing a terminal: "
              f"{', '.join(deferred)}")
    if not _record_pending(still):
        # Owed work that could not be written down would be lost: the update
        # has to say so itself (CodeRabbit on #726).
        print(f"\nCould not record the upgrades still owed in {PENDING_FILE}.")
        failures.append("the pending-upgrade record")
    if not apply:
        # Nobody asked for tools: a required upgrade that failed is still a
        # failed update, but one left for a terminal is recorded, not failed --
        # a menu-bar update would otherwise read as broken over a password it
        # had no way to ask for.
        return not failures
    # Deferred counts against the exit status, deliberately: the caller asked
    # for the upgrades to be applied and one was not. Only the wording changes.
    return not failures and not deferred


#: Required tool upgrades an update could not run -- sudo, with no terminal to
#: ask for the password on (#725). Kept apart from `last-update.json`, which
#: every update rewrites: a later no-op update must not erase the reminder.
PENDING_FILE = CONFIG_DIR / "pending-tool-upgrades.json"


def _record_pending(updates: list) -> bool:
    """Write the required upgrades still owed, or remove the file when none
    are. Rewritten by every check, so it clears itself once the work is done
    -- however it was done. False when the record could not be written."""
    try:
        if not updates:
            PENDING_FILE.unlink(missing_ok=True)
            return True
        PENDING_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = PENDING_FILE.with_name(f".{PENDING_FILE.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({
            "checked_at": datetime.now(UTC).isoformat(),
            "pending": [{
                "name": u.name, "role": u.role, "current": u.current,
                "floor": u.floor, "reason": u.reason,
                "command": u.command, "needs_root": u.needs_root,
            } for u in updates],
        }, indent=2))
        os.replace(tmp, PENDING_FILE)
        return True
    except OSError:
        return False


def read_pending() -> list[dict]:
    """The required upgrades left for a terminal, as last recorded."""
    try:
        data = json.loads(PENDING_FILE.read_text())
    except (OSError, ValueError):
        return []
    pending = data.get("pending") if isinstance(data, dict) else None
    return [p for p in pending if isinstance(p, dict)] if isinstance(pending, list) else []


#: Where `quern update` records what it did.
#:
#: The exit code cannot carry this. "Already up to date" has to stay 0 or every
#: script that treats nonzero as failure breaks, so success and did-nothing
#: arrive at a caller looking identical -- and the menu bar, seeing 0, waited
#: thirty seconds for a version to change that was never going to, then
#: reported that an update had finished when none was attempted.
#:
#: A file rather than a flag on stdout: it outlives the run, so "what happened
#: last time I updated?" has an answer at all. Nothing else did -- the menu bar
#: logged the CLI's output only on failure, so a successful or no-op update
#: left no record anywhere.
RESULT_FILE = CONFIG_DIR / "last-update.json"

#: The outcomes. `no_op` is the one the exit code could not express.
UPDATED = "updated"
NO_OP = "no_op"
FAILED = "failed"


def _clear_result() -> None:
    """Drop any previous result, so a stale one cannot answer for this run."""
    try:
        RESULT_FILE.unlink(missing_ok=True)
    except OSError:
        pass


def _installed_version() -> str | None:
    """The version on disk now that the update has finished, or None."""
    root = _find_project_root()
    return _read_local_version(root) if root is not None else None


def _write_result(outcome: str, detail: str, version: str | None = None) -> None:
    """Record the outcome. Best-effort: a failed write must not fail the update."""
    payload = json.dumps({
        "outcome": outcome,
        "detail": detail,
        "version": version,
        "finished_at": datetime.now(UTC).isoformat(),
    }, indent=2)
    try:
        RESULT_FILE.parent.mkdir(parents=True, exist_ok=True)
        # Written aside and moved into place, not written over. The menu bar
        # reads this file while the CLI writes it, and `write_text` truncates
        # first -- so a read landing in that window gets a partial document.
        # `os.replace` is atomic within a filesystem, so a reader sees either
        # the old file or the new one. Same directory for that reason: a move
        # across filesystems is a copy, and the window comes back.
        tmp = RESULT_FILE.with_name(f".{RESULT_FILE.name}.{os.getpid()}.tmp")
        tmp.write_text(payload)
        os.replace(tmp, RESULT_FILE)
    except OSError:
        # Best-effort. Losing the record costs a caller its shortcut and it
        # falls back to the version poll; failing here would cost the user the
        # update.
        try:
            tmp.unlink(missing_ok=True)
        except (OSError, NameError, UnboundLocalError):
            pass


def _refresh_update_check() -> None:
    """Ask, rather than infer, whether an update is still available.

    Called on the paths where the run completed, so the cached answer is
    stale: the version may have changed, and the 24-hour stamp would otherwise
    keep serving the pre-update answer -- which is the reported bug, a menu bar
    offering an update that had already been applied.

    A real check, forced, because `rc == 2` does not mean "at the channel tip":
    `_update_via_git` also returns it when you are on a feature branch *and the
    release branch is ahead*, where it prints "switch and rerun". Writing
    `update_available: false` there would hide a real update -- worse than the
    stale cache, which at least erred towards offering.

    If the check does not produce an answer -- offline, endpoint down -- the
    rate-limit stamp is put back. `check_for_updates` touches it *before* the
    network call so failures do not retry rapidly, which is right for the
    automatic check and wrong here: a refresh that failed would leave the stale
    record in place *and* a fresh stamp suppressing the automatic check that
    would have corrected it. Before this function existed, `quern update` never
    touched that stamp, so silently extending the stale window from an hour to
    a day would be this change making the reported bug worse.

    Forced also skips the opt-out, deliberately and consistently with
    `check-updates`: the user ran an update command, which is an explicit
    request, and that setting governs the *automatic* check. It is also what
    stops an opted-out user being left with no record at all.

    Never raises, and on failure leaves the previous record alone rather than
    removing it -- `UpdateInfo` in the menu bar defaults `updateAvailable` to
    false, so a missing file reads as "Up to date". An absent record is not a
    neutral state.
    """
    try:
        from server.lifecycle.update_check import (
            LAST_CHECK_FILE,
            UPDATE_INFO_FILE,
            check_for_updates,
        )

        def _mtime(path):
            try:
                return path.stat().st_mtime
            except OSError:
                return None

        stamp_before = _mtime(LAST_CHECK_FILE)
        record_before = _mtime(UPDATE_INFO_FILE)

        check_for_updates(force=True)

        # The record not moving means no answer was obtained. Put the stamp
        # back rather than let a failed refresh buy 24 hours of silence.
        if _mtime(UPDATE_INFO_FILE) == record_before:
            if stamp_before is None:
                LAST_CHECK_FILE.unlink(missing_ok=True)
            else:
                import os

                os.utime(LAST_CHECK_FILE, (stamp_before, stamp_before))
    except Exception:
        import logging

        logging.getLogger(__name__).debug(
            "Could not refresh the update check", exc_info=True,
        )


#: Hidden argument to `quern update` naming the second half of an update: the
#: part that runs the *new* code, in a process that has loaded only new code.
FINISH_FLAG = "--finish"


def run_update(apply_tools: bool = False) -> int:
    """Pull latest changes and rebuild.

    Args:
        apply_tools: also run the external-tool upgrades, instead of only
            reporting them.

    Returns 0 on success, 1 on failure.
    """
    # Cleared first, on every path. A stale result from the last run is worse
    # than none: the menu bar would read a previous "updated" as this run's
    # answer and relaunch into a version nothing just installed.
    _clear_result()

    project_root = _find_project_root()
    if project_root is None:
        print("Error: could not find project root")
        _write_result(FAILED, "could not find project root")
        return 1

    if _is_git_install(project_root):
        _warn_if_node_cannot_build()
        rc = _update_via_git(project_root)
    else:
        rc = _update_via_tarball(project_root)

    if rc == 1:
        _write_result(FAILED, "the update could not be applied")
        return 1  # Error
    if rc == 2:
        # Nothing was pulled, so there is nothing to rebuild and nothing for a
        # caller to wait for. External tools age independently of quern, so
        # they are still reported.
        tools_ok = _report_tool_updates(apply_tools)
        if not tools_ok:
            # A success marker must not survive a failure. Recording "nothing
            # to do" and then returning 1 leaves the file saying the run went
            # fine while the exit code says it did not, and the file is the
            # durable one -- it is what anybody reads afterwards.
            _write_result(FAILED, "a tool upgrade failed")
            return 1
        _refresh_update_check()
        _write_result(NO_OP, "already up to date", version=_installed_version())
        return 0

    # The source has moved. Everything from here runs the new release's code,
    # so it runs in a process that has loaded nothing but new code.
    return _hand_off(project_root, apply_tools)


def _spawn_finish(cmd: list[str], project_root: Path) -> int:
    """Run the finishing process and return its exit code.

    Its own function so the test suite can replace it in one place. The real
    one runs setup and restarts the server *on the machine running the suite*,
    against whatever checkout the suite is in -- which is what the first
    version of these tests did, rewriting the developer's Claude Code hook to
    point at a temporary directory.
    """
    return subprocess.run(cmd, cwd=str(project_root)).returncode  # noqa: S603


def _warn_if_node_cannot_build() -> None:
    """Say up front when a git update will have trouble building the wrapper.

    A warning, not a refusal (#214): the field report's Node 20 built it with
    only an npm engine warning, and an update that refused over the user's Node
    arrangement would strand a working install on an old release.
    """
    from server.lifecycle import node_env

    try:
        site = node_env.here()
    except Exception as exc:  # noqa: BLE001 -- a warning must not stop an update
        print(f"Warning: could not check which node this command would use: {exc}")
        return
    if site.ok:
        return
    from server.config import quern_cmd

    print(f"Warning: {node_env.fix_for(site, [site])}")
    print(f"  The MCP wrapper needs Node {node_env.MIN_NODE_TEXT}+. Continuing; "
          f"`{quern_cmd()} doctor` shows every place a node is picked.")


def _hand_off(project_root: Path, apply_tools: bool) -> int:
    """Finish the update in a fresh interpreter, and report how it went.

    Carrying on in this process is what #212 was: modules imported before the
    swap are the old release's, modules imported after it are the new one's,
    and the first new module to ask an old one for a name added since crashes
    the update -- after the pull, before setup and the restart. No amount of
    care inside the new code fixes that from here, because this process decides
    what is already loaded.

    The venv's interpreter, because the swap preserves it and the finishing
    steps install into it. cwd is the project, which `-m` puts first on
    `sys.path`, so the child imports the tree that was just installed.
    """
    python = project_root / ".venv" / "bin" / "python"
    if not python.exists():
        python = Path(sys.executable)
    cmd = [str(python), "-m", "server", "update", FINISH_FLAG]
    if apply_tools:
        cmd.append("--tools")

    # The child writes straight to the same descriptors while anything printed
    # here may still be buffered -- block-buffered, when the menu bar reads the
    # output through a pipe -- which put "Updated successfully" after the
    # child's whole setup summary.
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        rc = _spawn_finish(cmd, project_root)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"Error: could not start the updated quern to finish the update: {exc}")
        rc = 1

    if rc != 0 and not RESULT_FILE.exists():
        # The child records its own outcome. One that died before it could --
        # an interpreter that would not start, an import that failed -- leaves
        # nothing, and the menu bar would read that as "still running".
        _write_result(FAILED, "the updated version could not finish the update")
        print("The source was updated, but setup and the restart did not run.")
        from server.config import quern_cmd
        for step in ("setup", "restart"):
            for line in run_it_yourself([quern_cmd(), step]):
                print(f"  {line}")
    return 0 if rc == 0 else 1


def finish_update(apply_tools: bool = False) -> int:
    """The part of an update that runs the new release: rebuild, set up,
    restart, record. Invoked as `quern update --finish` by `_hand_off`.

    Its name is also the marker `stale_modules` looks for: an updater that
    defines it hands off, one that does not is an older in-process updater.
    """
    project_root = _find_project_root()
    if project_root is None:
        print("Error: could not find project root")
        _write_result(FAILED, "could not find project root")
        return 1

    # The pull or swap succeeded, so the installed version has changed and the
    # cached answer is about the old one. Refresh here rather than at the exits
    # below: a failed rebuild or a failed tool upgrade still leaves the source
    # moved, and `_write_result` on those paths already reports the new version.
    _refresh_update_check()

    failures = _rebuild_and_restart(project_root)

    # External tools live outside the project and do not depend on the rebuild
    # having worked, so they are reported either way. Returning early here meant
    # a failed rebuild also silently dropped `--tools`, which the caller asked
    # for explicitly.
    tools_ok = _report_tool_updates(apply_tools)

    if failures:
        # The source moved but part of the rebuild did not. Saying "success"
        # here is the exact failure this reporting exists to prevent, and
        # naming the step matters: "dependencies could not be installed" after
        # a failed restart sends the reader to the wrong place.
        print(f"Update incomplete: {', '.join(failures)} failed.")
        _write_result(FAILED, f"{', '.join(failures)} failed")
        return 1

    if not tools_ok:
        # quern itself updated, but a tool upgrade the caller asked for did
        # not, and that is what the exit code reports. The record agrees rather
        # than claiming the whole run succeeded.
        _write_result(FAILED, "quern updated, but a tool upgrade failed",
                      version=_installed_version())
        return 1

    _write_result(UPDATED, "update applied", version=_installed_version())
    # After the result, not before: the menu bar opens its MCP clients dialog
    # only on an answer at least as new as the update, and the restarted
    # server's own check ran before this record was written (#214).
    try:
        from server.lifecycle import mcp_clients

        mcp_clients.refresh()
    except Exception:  # noqa: BLE001 -- an update that worked must not fail here
        pass
    return 0
