# What a tap can't reach

*`quern://guide/ui/occlusion` -- part of `quern://guide/ui` in the Quern agent guide. Start from `quern://guide`.*

An element can be in the tree and still not be tappable. A sheet, the keyboard, a menu or a floating search field can sit over it, and the screen beneath an overlay often stays in the tree. With Settings' search open, the root's rows are still listed behind the suggestions, so "General" is there twice over in effect: once in the tree, and once under the "Developer" suggestion that would take the tap.

`get_ui_tree` with `occlusion: true` says which (#816). It hit-tests each interactive element's tap point and places the answer in the tree, by the same rule `tap_element` uses to refuse a covered tap:

- `occluded: true` with `occluded_by` -- `{type, label, identifier}` of what would take the tap, or `"off_screen"` when the tap point is outside the app.
- `occluded: false` -- a tap there reaches the element.
- **No `occluded` field** -- the check could not tell: the hit-test failed or answered nothing at that point, a container around the element answered (which proves nothing either way), or the screen changed so the element was gone by the time it was judged. That is not a pass.

`occluded: false` is set only where the hit is shown to be the element's: the element itself, or one of its own parts. Each hit is judged against one read of the whole screen taken after the hit-tests, so with `children_of` an overlay outside the subtree still counts.

A page element in Safari near its toolbar or status bar is judged by the page's own viewport instead, which the hit-test cannot see (`quern://guide/ui/tapping`): asked once per read, it marks one outside `occluded_by` `Safari's toolbar` or `the status bar`, and leaves them unmarked when the page cannot say.

The answer's `occlusion` field counts `checked`, `occluded` and `could_not_check`. In `format: "text"` the header carries the same counts, and an occluded element's line ends `occluded_by=...`.

`tap_element` uses it to settle an ambiguous tap (`quern://guide/ui/tapping`), and `wait_for_element` with `condition: "visible"` uses the same check on its own matches, so a covered element is not visible (`quern://guide/ui/waiting`).

**Where and what it costs.** On an iOS simulator read through the accessibility tree only, where `tap_element` checks its landings too; anywhere else nothing is checked and `occlusion.note` says so. One hit-test per interactive element: measured on an iOS 27.2 simulator, Settings' 13 took about 3 s, against 0.15 s for a plain read. Ask for it when a tap or a wait surprises you, not on every read.

**What it can't see.** A tap through blank space that is no element -- an overlay's empty area over a row -- answers as the row, so the row reads as clear. Measured: with Settings' search open, Camera under the results' blank area reads `occluded: false`, and a tap there opens nothing. No tree can show this; `verify_changed: true` on the tap is the check after the fact.
