# Keeping the path that found a bug

*`quern://guide/logs/replay-paths` -- part of `quern://guide/logs` in the Quern agent guide. Start from `quern://guide`.*

A path is the steps a recording saw, in a form that can be run again without an agent (#813). Read one with `get_recording_path(recording_id)`. A replayer that runs paths is the next part of #813 and isn't built yet. For now, the path is the record of what you did, and the thing to attach to a bug.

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
