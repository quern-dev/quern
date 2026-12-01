# Waiting for the screen

*`quern://guide/ui/waiting` -- part of `quern://guide/ui` in the Quern agent guide. Start from `quern://guide`.*

Use `wait_for_settle` when you are waiting for the screen to stop changing rather than for a specific element — after a navigation, an animation, or before interacting with a web view, whose content is invisible to the accessibility tree so nothing else can tell you it has finished drawing.

It answers "has drawing stopped", not "has content arrived". A blank page still loading is perfectly still, and will be called settled in under two seconds. Raising the timeout does not help, because nothing is moving. So for a slow load, wait for the content first — poll `get_web_content` until it returns elements, or `wait_for_element` for a native one — and use `wait_for_settle` afterwards to let the result stop moving.

Check the `settled` field before acting on the result. `settled: false` means something is animating rather than loading — a spinner, a video, a carousel — and will never settle. Treat that as a fact about the screen, not a failed wait.

**Several matches.** `wait_for_element` judges the first element in tree order that matches, and when there is more than one its answer carries `match_count` (#816), as `get_element_state`'s does. With an overlay open, the screen beneath it can still be in the tree, so the first match may be a copy behind it: Settings' rows stay in the tree under an open search. Read `match_count` before trusting a match, and name the element by `identifier` when there is one. It counts the read the wait judged. On a simulator that is usually a read that skips probing tab bars and toolbars, so an item only probing finds isn't counted. When the wait probes again -- the static read missed, a web overlay is held, or the match is of an equivalent type rather than the one asked for -- the probed read is judged and counts it.
