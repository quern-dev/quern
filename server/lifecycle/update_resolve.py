"""Answer "is there an update?" from GitHub directly, without quern.dev.

quern.dev's `/api/check-update` (`src/worker.js` in the quern.dev repo) reads
the repository's ref advertisement from GitHub and compares the channel's
pointer branch against what the client sent. This module is that same answer,
computed on the user's Mac, for anyone who has turned usage counts off: every
request to quern.dev is recorded by Cloudflare, so a check that is not counted
cannot go there at all.

It is a port, which means two copies of logic that has been wrong before -- a
downgrade prompt for beta users, tarball installs never told about a release.
`tests/fixtures/update-resolution.json` holds cases whose expected answers
were produced by running the worker itself, and `tests/test_update_resolve.py`
holds this module to them. A change to either side changes that fixture and
the other side with it.

The resolution is pure (`resolve`) and the network is injected (`fetch_refs`
takes the fetcher), so tests never reach GitHub.
"""

from __future__ import annotations

import re
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping

GIT_REFS_URL = "https://github.com/quern-dev/quern.git/info/refs?service=git-upload-pack"
FETCH_TIMEOUT = 5  # seconds, the same budget as the quern.dev check

CHANNEL_BRANCHES = {
    "stable": "refs/heads/release/stable",
    "beta": "refs/heads/release/beta",
}
DEFAULT_CHANNEL = "stable"

_REF_LINE = re.compile(r"([0-9a-f]{40}) (refs/[^\s\0\n]+)")
_VERSION = re.compile(
    r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$"
)


class RefsUnavailable(ValueError):
    """GitHub's ref list could not be read or held no refs.

    Raised rather than answered with "no update": a check that could not be
    made must not read as a check that found nothing.
    """


def parse_refs(body: str) -> dict[str, str]:
    """A git smart-HTTP ref advertisement as ``{ref: sha}``, in order."""
    return {m.group(2): m.group(1) for m in _REF_LINE.finditer(body)}


def _parse_version(version: object) -> tuple[int, int, int, list[str]] | None:
    m = _VERSION.match(str(version or "").strip())
    if not m:
        return None
    pre = m.group(4).split(".") if m.group(4) else []
    return int(m.group(1)), int(m.group(2)), int(m.group(3)), pre


def compare_versions(a: object, b: object) -> int | None:
    """Semver precedence: -1, 0 or 1, or None if either side will not parse."""
    pa, pb = _parse_version(a), _parse_version(b)
    if pa is None or pb is None:
        return None
    for x, y in zip(pa[:3], pb[:3]):
        if x != y:
            return -1 if x < y else 1
    a_pre, b_pre = pa[3], pb[3]
    if not a_pre and b_pre:
        return 1
    if a_pre and not b_pre:
        return -1
    for i in range(max(len(a_pre), len(b_pre))):
        if i >= len(a_pre):
            return -1
        if i >= len(b_pre):
            return 1
        x, y = a_pre[i], b_pre[i]
        x_num, y_num = x.isdigit(), y.isdigit()
        if x_num and y_num:
            if int(x) != int(y):
                return -1 if int(x) < int(y) else 1
        elif x_num != y_num:
            return -1 if x_num else 1
        elif x != y:
            return -1 if x < y else 1
    return 0


def _channel_from_version(version: str) -> str:
    return "beta" if re.search(r"-(?:beta|rc|alpha)\b", version, re.I) else DEFAULT_CHANNEL


def _version_for_sha(refs: Mapping[str, str], sha: str | None) -> str | None:
    if not sha:
        return None
    for ref, target in refs.items():
        if ref.startswith("refs/tags/") and target == sha and ref.endswith("^{}"):
            return ref[len("refs/tags/"):-3].removeprefix("v")
    for ref, target in refs.items():
        if ref.startswith("refs/tags/") and not ref.endswith("^{}") and target == sha:
            return ref[len("refs/tags/"):].removeprefix("v")
    return None


def _newest_tagged_version(refs: Mapping[str, str], channel: str) -> str | None:
    best: str | None = None
    for ref in refs:
        if not ref.startswith("refs/tags/"):
            continue
        name = ref[len("refs/tags/"):].removesuffix("^{}")
        parsed = _parse_version(name)
        if parsed is None:
            continue
        if channel != "beta" and parsed[3]:
            continue
        version = name.removeprefix("v")
        if best is None or compare_versions(version, best) == 1:
            best = version
    return best


def _is_update_available(
    client_sha: str, latest_sha: str | None, client_version: str, latest_version: str | None,
) -> bool:
    if not latest_sha:
        return False
    if client_sha:
        return client_sha != latest_sha
    if not latest_version or not client_version:
        return False
    return compare_versions(client_version, latest_version) == -1


def resolve(
    refs: Mapping[str, str], *, sha: str | None, version: str | None, channel: str | None,
) -> dict:
    """The body quern.dev's `/api/check-update` would return for these params.

    Same keys, same meaning, so `check_for_updates` treats both sources alike:
    ``latest_sha``, ``latest_version``, ``channel``, ``update_available``.
    """
    client_sha = sha or ""
    client_version = version or ""
    requested = channel or _channel_from_version(client_version)
    resolved_channel = requested if requested in CHANNEL_BRANCHES else DEFAULT_CHANNEL

    latest_sha = refs.get(CHANNEL_BRANCHES[resolved_channel]) or refs.get("refs/heads/main")
    latest_version = _version_for_sha(refs, latest_sha)
    if latest_version is None:
        latest_version = _newest_tagged_version(refs, resolved_channel)

    return {
        "latest_sha": latest_sha,
        "latest_version": latest_version,
        "channel": resolved_channel,
        "update_available": _is_update_available(
            client_sha, latest_sha, client_version, latest_version),
    }


_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def skips_proxy(proxies: Mapping[str, str], quern_proxy_port: int | None) -> bool:
    """Whether the HTTPS proxy in `proxies` is quern's own capture proxy.

    urllib follows the macOS system proxy, and `configure_system_proxy` points
    that at quern's mitmproxy. quern.dev is in `ALWAYS_BYPASS`
    (server/proxy/addon.py), so the counted check passes through untouched;
    github.com is deliberately not -- someone debugging their app's GitHub
    sign-in needs to capture it -- so an uncounted check would be intercepted,
    fail certificate verification, and report "something on this network is
    intercepting HTTPS" about quern itself.

    So this request alone goes direct when, and only when, the proxy is
    quern's: a loopback host on quern's proxy port. Any other proxy -- a
    company's, or a local forwarder such as Cntlm on another port -- is
    honoured, because there going direct is what fails.
    """
    if quern_proxy_port is None:
        return False
    proxy = proxies.get("https") or proxies.get("all")
    if not proxy:
        return False
    parsed = urllib.parse.urlsplit(proxy if "//" in proxy else f"//{proxy}")
    try:
        port = parsed.port
    except ValueError:
        return False
    return (parsed.hostname or "").lower() in _LOOPBACK and port == quern_proxy_port


def _quern_proxy_port() -> int | None:
    try:
        from server.lifecycle.state import read_state

        state = read_state()
    except Exception:
        return None
    port = state.get("proxy_port") if state else None
    return port if isinstance(port, int) and not isinstance(port, bool) else None


def _default_fetch(url: str, user_agent: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": user_agent})
    if skips_proxy(urllib.request.getproxies(), _quern_proxy_port()):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    else:
        opener = urllib.request.build_opener()
    with opener.open(req, timeout=FETCH_TIMEOUT) as resp:
        return resp.read().decode("utf-8", errors="replace")


def fetch_refs(
    user_agent: str, fetch: Callable[[str, str], str] | None = None,
) -> dict[str, str]:
    """Read the quern repository's refs from GitHub.

    Raises whatever the fetch raises (a URLError, a timeout), and
    `RefsUnavailable` for an answer with no refs in it -- never an empty
    mapping, which `resolve` would read as "no update".
    """
    body = (fetch or _default_fetch)(GIT_REFS_URL, user_agent)
    refs = parse_refs(body)
    if not refs:
        raise RefsUnavailable("GitHub's ref list for quern held no refs.")
    return refs
