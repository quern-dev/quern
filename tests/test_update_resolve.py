"""`update_resolve` must give the answer quern.dev's worker gives.

The expected answers in `fixtures/update-resolution.json` were produced by
running the worker's own `handleCheckUpdate` on each case, so a pass here
means the port agrees with the worker -- not with what someone believed the
worker does.
"""

from __future__ import annotations

import json
import urllib.error
from pathlib import Path

import pytest

from server.lifecycle import update_resolve

FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "update-resolution.json").read_text())


@pytest.mark.parametrize("case", FIXTURE["cases"], ids=lambda c: c["name"])
def test_resolution_matches_the_worker(case):
    refs = dict(FIXTURE["refs"][case["refs"]])
    params = case["params"]
    got = update_resolve.resolve(
        refs,
        sha=params.get("sha"),
        version=params.get("version"),
        channel=params.get("channel"),
    )
    assert got == case["expect"]


def test_the_fixture_covers_both_answers_and_both_channels():
    # A fixture of nothing but "no update" would pass a resolver that always
    # says no.
    expects = [c["expect"] for c in FIXTURE["cases"]]
    assert {e["update_available"] for e in expects} == {True, False}
    assert {e["channel"] for e in expects} == {"stable", "beta"}


ADVERTISEMENT = (
    "001e# service=git-upload-pack\n0000"
    "00f1" + "c" * 40 + " HEAD\0multi_ack thin-pack side-band\n"
    "003f" + "c" * 40 + " refs/heads/release/stable\n"
    "003d" + "4" * 40 + " refs/tags/v0.26.0\n"
    "0040" + "c" * 40 + " refs/tags/v0.26.0^{}\n"
    "0000"
)


def test_fetch_refs_parses_a_smart_http_advertisement():
    seen = {}

    def fetch(url, ua):
        seen["url"], seen["ua"] = url, ua
        return ADVERTISEMENT

    refs = update_resolve.fetch_refs("quern-update-check/1.0", fetch=fetch)
    assert refs["refs/heads/release/stable"] == "c" * 40
    assert refs["refs/tags/v0.26.0^{}"] == "c" * 40
    assert seen["url"] == update_resolve.GIT_REFS_URL
    assert "github.com" in seen["url"] and "quern.dev" not in seen["url"]
    assert seen["ua"] == "quern-update-check/1.0"
    got = update_resolve.resolve(refs, sha=None, version="0.25.0", channel="stable")
    assert got["update_available"] is True and got["latest_version"] == "0.26.0"


def test_an_answer_with_no_refs_is_a_failure_not_no_update():
    with pytest.raises(update_resolve.RefsUnavailable):
        update_resolve.fetch_refs("ua", fetch=lambda url, ua: "<html>rate limited</html>")


def test_a_network_failure_propagates():
    def fetch(url, ua):
        raise urllib.error.URLError("offline")

    with pytest.raises(urllib.error.URLError):
        update_resolve.fetch_refs("ua", fetch=fetch)
