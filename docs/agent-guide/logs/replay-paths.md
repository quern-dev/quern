# Keeping the path that found a bug

*`quern://guide/logs/replay-paths` -- part of `quern://guide/logs` in the Quern agent guide. Start from `quern://guide`.*

A path is the steps a recording saw, in a form that can be run again without an agent (#813). Read one with `get_recording_path(recording_id)`, and run it again with `replay_path`. A path is the record of what you did, the thing to attach to a bug, and once it reproduces the bug, a test.

**Steps are recorded only while a recording with actions is running.** Call `start_recording(udid=...)` before the path you want to keep, and `stop_recording` after. Nothing before the start is kept.

**Each step is stored by what you asked for and what answered, not by where the finger went:**
- **`tap_element`** keeps `select`, the fields you passed (`identifier`, `label`, `label_contains`, `label_prefix`, `element_type`, `value`). It also keeps `matched`, the element that answered, with the point it was tapped at. A replay looks for the element again. The point is evidence of where the element was, never a fallback.
- **`tap` and `swipe` by coordinates** keep the coordinates, plus `screen` (the screen size they were measured against) when quern has read one. There's no screen size on Android yet, and none before quern's first read of a device. Tap by element where you can.
- **`type_text`** keeps `text: "TEXT_1"`, its length and the field. The text itself goes to the recording's `params.json`, never into the path.
- **`open_url`** keeps the URL. When a #742 redaction rule hides part of it, the path gets `url_shown` (redacted) and `url: "URL_1"` instead.
- **`launch_app`** keeps the bundle id, plus the names of any `env` variables. The environment is kept like typed text, as `ENV_1`.
- **`clear_text`, `press_button` and `scroll_to_element`** keep what they were given. **`terminate_app`** keeps the bundle id and `was_running`. It's kept even when the app wasn't running, because a replay may find it running.

**The values stay on the server.** `params.json` sits beside the recording, readable only by its owner. `download_recording` doesn't copy it, and the path names those values without giving them. **The rest of the path is kept as given.** That includes the selectors you passed (a `value` too), the `label` and `identifier` of each matched element, and URLs with no secret in their query. So read a path before you share or commit it. An element's label can hold an account name or other personal text.

**A path says what it's missing.** If a path silently skipped an action, a replay would fail at some later step that has nothing to do with the missing one. So instead:
- **`gaps`** lists actions that changed the device and have no step yet, such as `gesture`, `set_location` and `grant_permission`, and device actions that were cancelled part-way. It also lists stretches the recording says it doesn't cover: dropped actions, or a pause across a quern restart.
- **`missing_values`** lists steps whose value isn't in `params.json`.
- **`complete`** is true only when there are no gaps and no missing values, and the recording stopped cleanly. `incomplete_because` says why it isn't. A recording still running is never complete.

**Steps are in the order the actions began**, not the order they finished.

**Steps are left out when the action didn't do what was asked.** A tap that found nothing, was ambiguous or was obstructed changed nothing, so it isn't a step. An action that failed isn't a step either, but it may still have taken effect: a write that timed out may have run on the device. So read the screen after a failure, as you would without a recording. A cancelled action is listed in `gaps`, since it may be half-done. A tap whose navigation check missed is kept: the tap happened. Typing quern couldn't verify (`outcome: "suspect"`) is kept with that outcome.

## Running a path again

**`replay_path(recording_id=...)`** runs a recording's path on the active device (or `udid`), with the values from its `params.json`. To run a path you kept elsewhere, such as one committed with a test, pass `path` (the object `get_recording_path` returned) and the values it names: `params` (`{"TEXT_1": "..."}`) or `params_file`, an absolute path to a params file on the server's Mac. Values by name in `params` replace a recording's own, so the same path can run with another account.

**Each step runs through the tool it records.** A `tap_element` step calls `tap_element` with the same selector, so it gets the same settle wait and obstruction check. The replay's taps, typing and launches are in the trace like any other actions. A recording running during the replay records them too.

**It checks the path before tapping anything.** A path that isn't complete is refused, with what's missing, because a replay with a hole in it fails somewhere that has nothing to do with the hole. Pass `allow_gaps` to run it anyway. Each gap is then listed in `gaps_passed`, with the step it came before. A path naming a value the replay wasn't given is refused either way, and so is one with a step whose fields can't be read, such as a path file edited by hand.

**Element steps wait for their element**, up to `wait_s` (default 10 s), since a replay runs faster than you did. Coordinate taps and swipes aren't moved to fit another screen. The screen is read fresh before each one, so a device rotated since quern last looked is caught. A step recorded on a different screen size stops the replay, and so does one whose screen size can't be read. A step that recorded no size (Android, for now) runs with `screen_checked: null`.

**The replay stops at the first step that doesn't do what the recording saw**, and `outcome` is `diverged`. `divergence` says:
- **why**: `reason`, plus the step's own `status_code` and `answer` (a `not_found` with what was on screen, an `obstructed` with what was in the way);
- **the screen**: `screen`, which names the screen when a knowledge base is loaded. Its `summary` says when the keyboard or a system alert is up;
- **the app**: `app`, with the bundle the path last launched (`expected`), what's in `front`, `in_front`, and on a simulator whether it's `running`. A null means quern couldn't tell, not "no";
- **the recorded point**: `at_point` lists the elements now where the recorded element was, smallest first. A screen whose layout moved shows here as a different element at the same point;
- **a screenshot**: attached to `replay_path`'s answer as an image, and kept in `screenshot_url` while the replay is among the newest 20.

`outcome: "passed"` means every step did what it did when recorded. On its own it says nothing about the bug: a path replayed after the fix passes just as it did before. Checks say that.

## Checks: bug or fixed

**A check is a step that looks instead of acting.** While the bug is on screen and the recording is running, call `add_check(recording_id, check, condition, ...)`. The check goes into the path at that point, and every replay reads it there:
- **`element`**: an element's `condition`, as `wait_for_element` takes it (`exists`, `not_exists`, `visible`, `enabled`, `disabled`, `value_equals`, `value_contains`), by `label`, `label_contains`, `label_prefix`, `identifier` and `element_type`, with `value` for the `value_*` conditions;
- **`screen`**: `is` or `is_not` the screen named `screen_name`, by the loaded knowledge base (optionally `app`);
- **`app`**: `running` or `not_running`, by `bundle_id`. A crash is `not_running`. On Android this finds the process named after the package, so an app whose main process is named otherwise (`android:process`) reads as not running;
- **`flow`**: `seen` or `not_seen`, a request matching `flow` (`host`, `path_contains`, `method`, `status_min`, `status_max`, `has_error`, `scheme`). In a replay it looks from the replay's start, so a request left over from before doesn't count. The proxy must be running. Absence counts only when the proxy could have seen the request: a simulator whose HTTPS is passed through or failing, flows evicted in the window, a matching request quern couldn't put to any device, or a proxy stopped by the end of the wait all read `held: null`. For the first of those, a check with `"scheme": "http"` is the exception: the proxy sees a simulator's plain-http requests whether or not it trusts the CA, so their absence is an answer. A phone's flows aren't told apart from other devices' here, so on a phone a match reads `held: null` too, and only "no such request from anywhere" is an answer.

**A check says what the bug looks like.** With `means: "bug"` (the default), the condition holding is the bug showing. `replay_path` then gives a `verdict`:
- **`bug`** when any bug check held;
- **`fixed`** when every bug check was read and none held;
- **`inconclusive`** when the replay stopped before a bug check, a check couldn't tell (`held: null`), or a bug check read `fixed` after gaps an `allow_gaps` replay skipped (`after_gaps` on its reading): the skipped actions may be what made the bug. Never `fixed` on a check that didn't run.

`checks` lists each reading: `held`, `says` and what was `seen`. A path with no bug check has `verdict: null`.

**`add_check` reads the check before writing it**, and refuses it (409) unless it reads as the bug now. A check that doesn't show the bug on the screen you wrote it for could only ever say `fixed`, which is a test that can't fail. If the refusal surprises you, the selector doesn't match what you see: fix it, or pass `record_anyway` to write it as it is.

**A checkpoint, `means: "reached"`, guards the bug checks after it.** If it doesn't hold, the replay stops there as diverged, with the usual report, and the verdict is `inconclusive`, unless a bug check before it already held, which makes it `bug`. Without one, a replay that wandered onto another screen would find no error message there and say `fixed`. Use a `screen is` check where a knowledge base is loaded.

**Each check waits up to `timeout`** (default 5 s, at most 60) for its condition, when written and in every replay. A check written by hand without one waits 5 s too, not `wait_s`. A check that is fixed waits out its whole timeout, so keep it short where the bug shows at once. A flow check with `not_seen` always watches for the whole timeout.

**A check's strings go into the path file**, which is meant to be shared. So `add_check` refuses one that names text typed during the recording (kept only as `TEXT_1`...), or that reads as a secret by #742's rules: check for something the app shows instead, or match a URL without its query. A text field's value never appears in what a check saw.

**Checks can be written by hand too.** In a path file, a check is a step like the others: `{"kind": "check", "v": 1, "check": "element", "condition": "visible", "select": {"label": "Couldn't save"}, "means": "bug", "timeout": 5}`. A replay refuses a check it can't read, by step and field, and a path whose screen or flow checks this server can't read now (no knowledge base, or the proxy stopped) before anything runs.

