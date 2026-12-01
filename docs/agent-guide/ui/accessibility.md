# Accessibility problems on a screen

*`quern://guide/ui/accessibility` -- part of `quern://guide/ui` in the Quern agent guide. Start from `quern://guide`.*

`get_screen_summary` checks each whole screen it reads for two problems, from the tree it already has, so it doesn't read the tree again. On Android it also reads the screen's density: a reading is kept for up to a minute (less if the density is changed through quern or the phone reconnects), and one that fails isn't kept, so it may be tried again at once:

- **Controls with no name:** a tappable element with no label of its own and no labelled element inside it, so VoiceOver or TalkBack has nothing to say for it. A text field named only by its placeholder counts as named, and a control covering most of the screen (a background tap area) is not asked for one.
- **Small touch targets:** under 44 pt on iOS (Apple's guideline) or 48 dp on Android (Material's). On Android, quern reads the screen's density to turn pixels into dp; when it can't, the answer says sizes were not checked, rather than saying nothing.

The answer carries an `accessibility` field when something is found: up to four of each kind, with their type, label and centre (`x`, `y`, in the read's own coordinates, as `tap` takes them), the total count, and a `note`. On Android, when the density can't be read, the field is there with `sizes_checked: false` even on a clean screen. Otherwise a clean screen adds nothing, but only for a whole read: a partial one carries no check (see below), and neither does a read where the check itself fails (it is logged, and the read still answers), so a missing field there is not a pass.

It is a prompt to look, not a verdict. Confirm each one on a screenshot before reporting it, report each kind once with the screens it was seen on, and call it minor unless it stops a task.

What is left out on purpose:

- **iOS controls whose tap area is larger than their frame:** switches (which quern calls `CheckBox`), cells, sliders and text fields aren't size-checked. In Settings a switch reads as 28 pt inside the 52 pt row that takes the tap.
- **Partial elements:** an element cut by the screen edge along its short side, and on Android one at the edge of a scrolling area, are partly scrolled off rather than small. Android reports bounds clipped to what is visible, so a control flush with a scrolling area's edge isn't size-checked either, even when it is fully visible. For the same reason such a control isn't asked for a name on Android: its text may be clipped out of the tree.
- **The keyboard and system bars:** they're the system's, not the app's. On iOS the keyboard is found by its keys (`shift`, `delete`, `space`...), with the predictive bar over it. On Android it's found by the phone's default input method (Gboard, or an LG's `com.lge.ime`), along with the status and navigation bars. Measured: with the keyboard up, iOS's 26 letter keys at 39–40 pt and Gboard's 39 keys were all reported before this.
- **Disabled controls** and controls off screen.
- **Partial reads:** a `strategy: "skeleton"` read and a read that timed out carry no check, since they aren't the whole screen.

The rules follow [mobile-agent-testers](https://github.com/pierridotite/mobile-agent-testers)' check, which its agents run on every screen they read.
