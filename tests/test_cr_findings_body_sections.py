"""scripts/cr-findings.sh: findings in the review body, whatever CodeRabbit calls them.

CodeRabbit writes the count of a review-body section two ways: "Nitpick comments
(4)" and, since October 2026, "🧹 Nitpick comments: 4". The script matched only
the first, so PR #472's four nitpicks printed as an empty section -- exactly
what a clean review prints. They were found by reading the review by hand.

`gh` is stubbed on PATH, so this reaches no network.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "cr-findings.sh"

NEW_FORMAT = """<details>
<summary>🧹 Nitpick comments: 2</summary><blockquote>
`205-207`: **`AbortError` is treated as a timeout, but the signal only gives `TimeoutError`.**
`22-25`: **A refusal that carries a connection code can still receive the hint.**
</blockquote></details>"""

OLD_FORMAT = """<details>
<summary>⚠️ Outside diff range comments (1)</summary><blockquote>
`88-90`: **A queued value equal to the one just written is written again.**
</blockquote></details>"""

UNKNOWN_SECTION = """<details>
<summary>🤔 Speculative comments: 3</summary><blockquote>
**Something nobody parses yet.**
</blockquote></details>"""

#: CodeRabbit's badge layout, from the real review on #885 (trimmed): the section
#: is named only in an image's alt text, and the count follows the image. The
#: headline line above it carries badges too, but those count inline threads.
_BADGE = ('<sub><picture><source media="(prefers-color-scheme: dark)" srcset="https://'
          'storage.googleapis.com/coderabbit_public_assets/review-finding-badges-v1/'
          'no-dot-v2/{slug}-dark.svg" /><img width="72" height="16" alt="{alt}" src="'
          'https://storage.googleapis.com/coderabbit_public_assets/review-finding-badges-v1/'
          'no-dot-v2/{slug}.svg" /></picture></sub>')
HEADLINE = ("**2 actionable comments inline** · " + _BADGE.format(alt="Minor", slug="minor")
            + " 2\n\n<!-- actionable-inline:59bb -->\n")
BADGE_FORMAT = HEADLINE + """<details>
<summary>""" + _BADGE.format(alt="Nitpick", slug="nitpick") + """ 1</summary>
<br>

<dl><dd>
<ol>
<li><div><strong>Test that disabling active capture skips certificate preflight.</strong></div>
<div><code>tests/test_cert_preflight.py</code>, lines <code>612</code> · <b>Q</b></div>
<div>This test calls <code>_local_capture_cert_gate([])</code>.</div>
<!-- ai-agent-prompt:start -->
</li></ol></dd></dl></details>"""
UNKNOWN_BADGE = """<details>
<summary>""" + _BADGE.format(alt="Speculative", slug="speculative") + """ 1</summary>
<ol><li><div><strong>Something nobody has named a section for yet.</strong></div>
<div><code>server/x.py</code>, lines <code>3</code></div></li></ol></details>"""
UNREADABLE_BADGE = """<details>
<summary>""" + _BADGE.format(alt="Nitpick", slug="nitpick") + """ 2</summary>
<p>findings in a shape nobody parses</p></details>"""


#: An unreadable badge section, then an unrelated block holding an item of the
#: same shape: the item is not the section's (CodeRabbit on #889).
BADGE_THEN_OTHER = UNREADABLE_BADGE + """
<details><summary>Review info</summary>
<ol><li><div><strong>Not a finding of the section above.</strong></div>
<div><code>server/elsewhere.py</code>, lines <code>9</code></div></li></ol></details>"""
#: A section whose item nests its own <details>, as CodeRabbit nests the prompt
#: block: the nested close must not end the section early.
NESTED = """<details>
<summary>""" + _BADGE.format(alt="Nitpick", slug="nitpick") + """ 2</summary>
<ol><li><div><strong>The first finding, with a prompt block.</strong></div>
<div><code>server/a.py</code>, lines <code>1</code></div>
<details><summary>Prompt to fix</summary>do the thing</details></li>
<li><div><strong>The second finding, after the nested block.</strong></div>
<div><code>server/b.py</code>, lines <code>2</code></div></li></ol></details>"""


GH_STUB = """#!/bin/bash
# Only `gh pr view ... reviews,comments` returns anything: the review body
# under test. Everything else is silent, so the other sections render empty.
for a in "$@"; do case "$a" in *reviews,comments*) BODY=1;; esac; done
if [ -n "${BODY:-}" ]; then printf '%s\\n' "$REVIEW_BODY"; fi
exit 0
"""


@pytest.fixture
def run_script(tmp_path):
    if shutil.which("bash") is None:  # pragma: no cover - bash is assumed
        pytest.skip("bash not available")
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "gh"
    stub.write_text(GH_STUB)
    stub.chmod(0o755)

    def run(body: str) -> str:
        env = dict(os.environ)
        env["PATH"] = f"{stub_dir}{os.pathsep}{env['PATH']}"
        env["REVIEW_BODY"] = body
        out = subprocess.run(
            ["bash", str(SCRIPT), "472"], env=env, capture_output=True, text=True,
            timeout=60,
        )
        section = out.stdout.split("── everything else", 1)[-1].split("── pre-merge", 1)[0]
        return section

    return run


def test_the_colon_count_format_is_read(run_script):
    out = run_script(NEW_FORMAT)
    assert "Nitpick comments (2):" in out, out
    assert "only gives `TimeoutError`" in out
    assert "at lines 205-207" in out


def test_the_parenthesised_count_format_still_is(run_script):
    out = run_script(OLD_FORMAT)
    assert "Outside diff range comments (1):" in out, out
    assert "written again" in out


def test_an_unrecognised_section_is_reported_not_skipped(run_script):
    """A third heading format, or a new section name, must not read as clean."""
    out = run_script(UNKNOWN_SECTION)
    assert "WARNING: an unrecognised findings section" in out, out
    assert "Speculative comments" in out


def test_the_badge_layout_is_read(run_script: Callable[[str], str]) -> None:
    """#886: on #885 a body nitpick printed as an empty section."""
    out = run_script(BADGE_FORMAT)
    assert "Nitpick comments (1):" in out, out
    assert "skips certificate preflight" in out
    assert "at tests/test_cert_preflight.py lines 612" in out


def test_the_headline_badges_are_not_a_body_section(run_script: Callable[[str], str]) -> None:
    """They count inline threads, which the first section already lists."""
    out = run_script(HEADLINE)
    assert "comments (" not in out, out


def test_a_badge_nobody_has_seen_is_still_a_section(run_script: Callable[[str], str]) -> None:
    out = run_script(UNKNOWN_BADGE)
    assert "Speculative comments (1):" in out, out
    assert "nobody has named a section for yet" in out


def test_a_badge_section_whose_items_cannot_be_read_says_so(
    run_script: Callable[[str], str],
) -> None:
    out = run_script(UNREADABLE_BADGE)
    assert "Nitpick comments (2):" in out, out
    assert "read it by hand" in out


def test_a_section_ends_at_its_own_details(run_script: Callable[[str], str]) -> None:
    out = run_script(BADGE_THEN_OTHER)
    assert "Nitpick comments (2):" in out, out
    assert "read it by hand" in out, "a later block's item was taken for the section's"
    assert "Not a finding of the section above" not in out


def test_a_nested_details_does_not_cut_a_section_short(run_script: Callable[[str], str]) -> None:
    out = run_script(NESTED)
    assert "The first finding" in out and "The second finding" in out, out
