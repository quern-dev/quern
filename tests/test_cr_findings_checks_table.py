"""`cr-findings.sh` must not pair one comment's tally with another's rows.

The pre-merge checks table is the third place CodeRabbit findings live, after
inline threads and review bodies, and `scripts/cr-findings.sh` reads it. The
first version of that reading took the tally from the newest comment and the
rows from *every* comment concatenated, so an older walkthrough's failures were
printed underneath a current, passing tally — reporting a failure that had
already been fixed, in the tool whose whole purpose is to stop findings being
misreported. Found on review of #310.

Only one comment per PR carries a table today, because CodeRabbit edits the
walkthrough in place rather than posting a new one, so no real PR reproduces
this. That is exactly why it wants a test: the guard would otherwise rest on a
condition nobody can currently observe, and would break silently the first time
a second walkthrough appeared.

`gh` is stubbed on `PATH`, so this reaches no network.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "cr-findings.sh"

# Two walkthroughs. The older one failed three checks; the newer passed all
# five. Marker-separated, which is the shape the script's own --jq produces.
OLDER = """\U0001f6a5 Pre-merge checks | ✅ 2 | ❌ 3

### ❌ Failed checks (3)

| Check name | Status | Explanation | Resolution |
| :---: | :--- | :--- | :--- |
| Out of Scope Changes check | ⚠️ Warning | STALE-ALREADY-FIXED | do a thing |
| Title check | ❓ Inconclusive | STALE-ALREADY-FIXED | do a thing |
| Docstring Coverage | ⚠️ Warning | 12.00% insufficient | write docstrings |
"""

NEWER = """\U0001f6a5 Pre-merge checks | ✅ 5

### ✅ Passed checks (5 passed)

| Check name | Status | Explanation |
| :---: | :--- | :--- |
| Title check | ✅ Passed | fine now |
"""

# A comment that *names* the checks without carrying a table. Selecting on the
# phrase rather than on a parseable tally made this an IndexError, which
# `set -euo pipefail` turned into a non-zero exit for the whole script.
PROSE_ONLY = """CodeRabbit here. I could not evaluate the Pre-merge checks for this run.

No table is included in this comment.
"""

# A custom check name with a digit and a hyphen, which a `[A-Za-z ]` name
# pattern silently dropped -- and the report still looked tidy, because
# Docstring Coverage parsed. CodeRabbit allows custom names up to 50 chars.
CUSTOM_NAME = """\U0001f6a5 Pre-merge checks | \u2705 3 | \u274c 2

### \u274c Failed checks (2)

| Check name | Status | Explanation | Resolution |
| :---: | :--- | :--- | :--- |
| CI-1 | \u26a0\ufe0f Warning | a custom gate failed | look at CI |
| Docstring Coverage | \u26a0\ufe0f Warning | 12.00% insufficient | write docstrings |
"""

# The walkthrough comment carries tables that are not the checks table. A
# cell-shaped pattern run over the whole comment reports their header rows as
# failing checks, which is the false positive that widening the name cell
# introduced before the region was scoped.
OTHER_TABLE = """\U0001f4dd Walkthrough

| Layer / File(s) | Summary |
| :--- | :--- |
| server/api | changed a thing |

\U0001f6a5 Pre-merge checks | \u2705 4 | \u274c 1

### \u274c Failed checks (1)

| Check name | Status | Explanation | Resolution |
| :---: | :--- | :--- | :--- |
| Docstring Coverage | \u26a0\ufe0f Warning | 12.00% insufficient | write docstrings |
"""

# A check named after one of the region's stop markers. Cutting the region on
# bare label text let a check truncate the region at its own name and drop its
# own row -- with only the count warning left to hint at it.
NAME_COLLIDES_WITH_STOP_MARKER = """\U0001f6a5 Pre-merge checks | \u2705 3 | \u274c 2

### \u274c Failed checks (2)

| Check name | Status | Explanation | Resolution |
| :---: | :--- | :--- | :--- |
| Generate unit tests | \u26a0\ufe0f Warning | a custom gate with an awkward name | look at it |
| Docstring Coverage | \u26a0\ufe0f Warning | 12.00% insufficient | write docstrings |

<details>
<summary>\u2728 Finishing Touches</summary>
not part of the checks table
</details>
"""

# The image format, trimmed from #810's walkthrough (2026-11-29): each count
# and each status is an image, and the word is the alt text. The first parser
# knew only the "Pre-merge checks | ✅ 4" line and a 40-character status
# cell, so it printed "the phrase appears but no table does" for every PR in
# this format -- five of the 25 surveyed carried a failing or inconclusive
# check (#824).
_A = "https://storage.googleapis.com/coderabbit_public_assets"


def _counter(word: str) -> str:
    """A tally counter as CodeRabbit draws it: the word is only in the alt text."""
    return (f'<sup><picture><img src="{_A}/pre-merge-checks-counter-{word.lower()}-14-v2.svg"'
            f' width="14" height="14" align="middle" alt="{word}" title="{word}">'
            "</picture></sup>")


def _status(word: str) -> str:
    """A status cell: an image whose alt text is the status, ~95 characters."""
    return f"![{word}]({_A}/pre-merge-checks-{word.lower()}.svg)"


_PAD = " " * 40  # CodeRabbit pads its header cells to the width of the status image
IMAGE_FORMAT = "\n".join([
    "<details>",
    f"<summary><strong>Pre-merge checks: {_counter('Passed')} 2 · {_counter('Failed')} 1"
    f" · {_counter('Inconclusive')} 1</strong></summary>",
    "<dl>", "<dd>", "<br>", "",
    f"<strong>{_counter('Failed')} Failed checks: 1 warning</strong>",
    "",
    f"|      Check name     | {_PAD}Status{_PAD} | Explanation | Resolution |",
    f"| :----------------- | :{'-' * 90}: | :---------- | :--------- |",
    f"| Linked Issues check | {_status('Warning')} | IMAGE-FORMAT-WARNING orientation | do it |",
    f"| Title check | {_status('Inconclusive')} | IMAGE-FORMAT-INCONCLUSIVE | do a thing |",
    "",
    "<details>",
    f"<summary><strong>{_counter('Passed')} Passed checks: 2 passed</strong></summary>",
    "",
    f"|         Check name         | {_PAD}Status{_PAD} | Explanation |",
    f"| :------------------------ | :{'-' * 90}: | :---------- |",
    f"|      Description Check     | {_status('Passed')} | fine |",
    f"| Out of Scope Changes check | {_status('Passed')} | fine |",
    "",
    "</details>", "</dd>", "</dl>", "</details>",
    "",
    "<!-- pre_merge_checks_walkthrough_end -->",
    "<!-- finishing_touch_checkbox_start -->",
    "<details>",
    "<summary><strong>✨ Finishing Touches</strong></summary>",
    "",
    f"| Docstring Coverage | {_status('Warning')} | NOT-IN-THE-CHECKS-TABLE | x |",
    "</details>",
    "",
])


GH_STUB = """#!/bin/bash
# Only the issue-comments call returns anything; everything else is silent, so
# the threads and review-body sections render empty and this test is about the
# checks table alone.
for a in "$@"; do case "$a" in *issues/*comments*) COMMENTS=1;; esac; done
if [ -n "${COMMENTS:-}" ]; then
  printf '\\000CR-COMMENT\\000%s' "$OLDER_BODY"
  printf '\\000CR-COMMENT\\000%s' "$NEWER_BODY"
fi
exit 0
"""


@pytest.fixture
def run_script(tmp_path):
    """Run cr-findings.sh with `gh` stubbed to return two walkthrough comments."""
    if shutil.which("bash") is None:  # pragma: no cover - bash is assumed
        pytest.skip("bash not available")

    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "gh"
    stub.write_text(GH_STUB)
    stub.chmod(0o755)

    def run(older: str = OLDER, newer: str = NEWER) -> str:
        env = dict(os.environ)
        env["PATH"] = f"{stub_dir}{os.pathsep}{env['PATH']}"
        env["OLDER_BODY"] = older
        env["NEWER_BODY"] = newer
        proc = subprocess.run(
            ["bash", str(SCRIPT), "999"],
            capture_output=True, text=True, env=env, timeout=60,
        )
        assert proc.returncode == 0, proc.stderr[-2000:]
        return proc.stdout

    return run


class TestTheTallyAndItsRowsComeFromOneComment:
    def test_the_newest_tally_is_the_one_reported(self, run_script):
        assert "tally: ✅ 5" in run_script()

    def test_an_older_comments_failures_are_not_reported_under_it(self, run_script):
        """The defect. Asserting on the tally alone passes against it."""
        out = run_script()

        assert "STALE-ALREADY-FIXED" not in out, (
            "a resolved failure from an older walkthrough was reported beside "
            f"the current passing tally:\n{out}"
        )
        assert "Out of Scope Changes check" not in out, out
        assert "FAILED -- look at these" not in out, out

    def test_it_says_when_more_than_one_comment_has_a_table(self, run_script):
        """Silently picking one of several is the same class of problem; say so."""
        assert "2 comments carry a table" in run_script()

    def test_no_row_leaks_across_the_comment_boundary(self, run_script):
        """The pre-fix version emitted a row whose name was scraped out of the
        marker between two comments, which is how the bleed announced itself."""
        assert "CR-COMMENT" not in run_script()


class TestACommentThatNamesTheChecksWithoutCarryingATable:
    """Selecting comments on the phrase rather than on a parseable tally made
    this an `IndexError`, and `set -euo pipefail` turned that into a non-zero
    exit for the whole script -- so a PR could break the tool by mentioning
    the checks in prose."""

    def test_it_does_not_crash(self, run_script):
        out = run_script(older=PROSE_ONLY, newer=PROSE_ONLY)

        assert "Traceback" not in out, out
        assert "IndexError" not in out, out

    def test_it_says_the_phrase_appeared_without_a_table(self, run_script):
        """Distinguishing this from "never processed" is the point: one means
        read the page yourself, the other means there is nothing to read."""
        assert "no table does" in run_script(older=PROSE_ONLY, newer=PROSE_ONLY)

    def test_a_real_table_still_wins_over_prose(self, run_script):
        """The prose comment must not shadow a comment that does have one."""
        out = run_script(older=PROSE_ONLY, newer=NEWER)

        assert "tally: \u2705 5" in out
        assert "no table does" not in out


class TestTheCheckNameCellIsNotAssumedToBeLettersOnly:
    """Check names are user-defined, so a character class is the wrong tool.
    A `[A-Za-z ]` pattern dropped `CI-1` while Docstring Coverage still parsed,
    so the output looked orderly with a real failure missing from it."""

    def test_a_name_with_a_digit_and_hyphen_is_reported(self, run_script):
        out = run_script(older=CUSTOM_NAME, newer=CUSTOM_NAME)

        assert "CI-1" in out, f"a custom check name was dropped:\n{out}"
        assert "FAILED -- look at these" in out, out

    def test_it_is_not_filed_under_the_noise_heading(self, run_script):
        """Only Docstring Coverage is noise; a custom gate is not."""
        out = run_script(older=CUSTOM_NAME, newer=CUSTOM_NAME)
        failed_block = out.split("FAILED -- look at these")[1].split("known-noisy")[0]

        assert "CI-1" in failed_block, out


class TestTheParsedCountIsCheckedAgainstTheTally:
    """The general guard. Widening a pattern fixes the case you thought of;
    comparing parsed rows against the declared count makes the *next* gap loud
    instead of silent -- and it is what caught the false positive below."""

    def test_a_mismatch_is_reported(self, run_script):
        """Tally declares 2, only one row is present, so one was dropped."""
        one_row_short = CUSTOM_NAME.replace(
            "| CI-1 | \u26a0\ufe0f Warning | a custom gate failed | look at CI |\n", "",
        )

        out = run_script(older=one_row_short, newer=one_row_short)

        assert "WARNING: tally declares 2 failing but 1 row(s) parsed" in out, out

    def test_no_warning_when_they_agree(self, run_script):
        out = run_script(older=CUSTOM_NAME, newer=CUSTOM_NAME)

        assert "something was dropped" not in out, out


class TestOnlyTheChecksTableIsParsed:
    def test_another_tables_header_is_not_reported_as_a_check(self, run_script):
        """`Layer / File(s) | Summary` is the walkthrough's own table. Reporting
        its header as a failing check is the false positive that widening the
        name cell introduced."""
        out = run_script(older=OTHER_TABLE, newer=OTHER_TABLE)

        assert "Layer / File(s)" not in out, out
        assert "FAILED -- look at these" not in out, out
        assert "something was dropped" not in out, out


class TestTheRegionEndsOnStructureNotOnLabelText:
    """Stop markers were matched as bare substrings, so a check named
    `Generate unit tests` cut the region at its own name and dropped its own
    row. A cell cannot contain a `<summary>` tag or open a markdown heading, so
    the boundary is anchored on those instead."""

    def test_a_check_named_after_a_stop_marker_is_still_reported(self, run_script):
        out = run_script(
            older=NAME_COLLIDES_WITH_STOP_MARKER,
            newer=NAME_COLLIDES_WITH_STOP_MARKER,
        )

        assert "Generate unit tests" in out, (
            f"the check truncated the region at its own name:\n{out}"
        )
        assert "something was dropped" not in out, out

    def test_the_finishing_touches_block_is_still_excluded(self, run_script):
        """The boundary must still do its job -- anchoring it must not widen the
        region to the whole comment."""
        out = run_script(
            older=NAME_COLLIDES_WITH_STOP_MARKER,
            newer=NAME_COLLIDES_WITH_STOP_MARKER,
        )

        assert "not part of the checks table" not in out, out


class TestTheImageFormat:
    """CodeRabbit's walkthrough now draws counts and statuses as images. A
    parser that knew only the text format saw no table at all (#824)."""

    def run(self, run_script, body=IMAGE_FORMAT):
        return run_script(older=body, newer=body)

    def test_the_tally_is_read(self, run_script):
        out = self.run(run_script)
        assert "no table does" not in out, out
        assert "tally: Passed 2 · Failed 1 · Inconclusive 1" in out, out

    def test_a_failing_and_an_inconclusive_check_are_reported(self, run_script):
        out = self.run(run_script)
        failed = out.split("FAILED -- look at these")[1]
        assert "Linked Issues check [Warning]" in failed, out
        assert "Title check [Inconclusive]" in failed, out

    def test_passed_rows_are_not_reported(self, run_script):
        out = self.run(run_script)
        assert "Description Check" not in out and "Out of Scope" not in out, out

    def test_the_count_agrees_with_the_tally(self, run_script):
        """Inconclusive has a counter of its own in this format, and counts
        towards what the tally declares as not passing."""
        out = self.run(run_script)
        assert "something was dropped" not in out, out
        assert "no rows parsed" not in out, out

    def test_a_dropped_row_is_still_caught(self, run_script):
        body = "\n".join(line for line in IMAGE_FORMAT.splitlines()
                         if not line.startswith("| Title check |"))
        out = self.run(run_script, body)
        assert "WARNING: tally declares 2 failing but 1 row(s) parsed" in out, out

    def test_the_table_ends_at_the_walkthrough_end_marker(self, run_script):
        """The text format ended at a `<summary>` naming Finishing Touches; in
        this one a `<strong>` sits between, so the end marker decides."""
        assert "NOT-IN-THE-CHECKS-TABLE" not in self.run(run_script)

    def test_an_all_passing_table_reports_no_failure(self, run_script):
        head, _ = IMAGE_FORMAT.split("<strong><sup>", 1)
        clean = head.replace(" · <sup>", "<!--", 1).replace(
            "</strong></summary>", "--></strong></summary>", 1)
        out = self.run(run_script, clean)
        assert "tally: Passed 2" in out, out
        assert "FAILED" not in out and "no table does" not in out, out


def _compact(tally: str, rows: list[tuple[str, str, str]]) -> str:
    """The compact layout, trimmed from #899's walkthrough (2026-12-18): two
    columns, the status image and the check's name sharing the first cell."""
    return "\n".join([
        "<!-- pre_merge_checks_walkthrough_start -->",
        "<details>",
        f"<summary><strong>Pre-merge checks: {tally}</strong></summary>",
        "<dl>", "<dd>", "<br>", "",
        "| Check | Explanation |",
        "| :- | :- |",
        *(f"| {_status(word)}&nbsp;{name} | {why} |" for word, name, why in rows),
        "",
        "</dd>", "</dl>", "</details>",
        "<!-- pre_merge_checks_walkthrough_end -->",
        "",
    ])


COMPACT_ALL_PASSED = _compact(f"{_counter('Passed')} 4", [
    ("Passed", "Description Check", "Check skipped - the summary is enabled."),
    ("Passed", "Title check", "The title states the main behavior change."),
    ("Passed", "Linked Issues check", "Check skipped: no linked issues."),
    ("Passed", "Out of Scope Changes check", "Check skipped: no linked issues."),
])

# Not yet seen in this layout: every failing table so far has used the
# four-column one. The rows are read the same way whatever the status, so a
# failure here must be reported rather than lost to the cell widths.
COMPACT_ONE_FAILED = _compact(f"{_counter('Passed')} 3 · {_counter('Failed')} 1", [
    ("Passed", "Description Check", "Check skipped - the summary is enabled."),
    ("Warning", "Out of Scope Changes check", "COMPACT-WARNING a hunk outside the issue"),
    ("Passed", "Title check", "The title states the main behavior change."),
    ("Passed", "Linked Issues check", "Check skipped: no linked issues."),
])


class TestTheCompactFormat:
    """When every check passes, CodeRabbit draws a two-column table. The cell
    patterns dropped every row of it and read its header as a check named
    "Check" with the status "Explanation", so every clean PR from about #891 on
    printed a failure (found on #899)."""

    def run(self, run_script, body):
        return run_script(older=body, newer=body)

    def test_an_all_passing_table_reports_no_failure(self, run_script):
        out = self.run(run_script, COMPACT_ALL_PASSED)
        assert "tally: Passed 4" in out, out
        assert "FAILED" not in out, out
        assert "Explanation" not in out, out

    def test_a_failing_row_is_reported_with_its_name_and_status(self, run_script):
        out = self.run(run_script, COMPACT_ONE_FAILED)
        failed = out.split("FAILED -- look at these")[1]
        assert "Out of Scope Changes check [Warning]" in failed, out
        assert "COMPACT-WARNING" in failed, out

    def test_the_count_agrees_with_the_tally(self, run_script):
        out = self.run(run_script, COMPACT_ONE_FAILED)
        assert "something was dropped" not in out, out
        assert "no rows parsed" not in out, out
