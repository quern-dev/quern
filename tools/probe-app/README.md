# QuernProbe

A deterministic, offline UIKit playground app for exercising, testing, and
demoing Quern's device-automation features. No Xcode project — it compiles
with bare `swiftc` into a hand-assembled `.app` bundle, the same
compile-on-demand philosophy as `tools/sim-bridge.swift`.

## Why

Verifying Quern features against OS apps (Safari, Settings) is fragile:
address-bar focus behavior, autofill prompts, and web-view hit testing all
shift between iOS versions. QuernProbe is a fixed target — every interactive
element carries a stable accessibility identifier, content is deterministic,
and nothing touches the network. It was born as the controlled fixture that
isolated the HID shift-drop bug (see `fix/sim-bridge-keyboard-modifier-drop`).

## Build & install

```sh
./build.sh                    # build only → build/QuernProbe.app
./build.sh --install          # build + install on the booted simulator
./build.sh --install <udid>   # build + install on a specific simulator
./build.sh --scene            # the scene-lifecycle bundle (see below)
./build.sh --hosted           # the same screens in a SwiftUI TabView, for no-WDA phones
```

Bundle id: `com.quern.probe`.

### On a real iPhone

```sh
./build.sh --device <device-udid>            # build + sign
./build.sh --device <device-udid> --install  # and install it
```

`<device-udid>` is the hardware udid from `xcrun devicectl list devices`, not
the identifier Quern shows for the same phone.

Same sources and same `Info.plist` as the simulator build, so a test means the
same thing on both; the build adds `MinimumOSVersion` and
`CFBundleSupportedPlatforms`, which only device installs require.

Signing needs a **development** provisioning profile that lists the device.
`find-profile.py` finds one, preferring a profile issued for `com.quern.probe`
over a wildcard `PREFIX.*` team profile (the App ID prefix, which an older account has apart from its team id), and rejecting any profile with no device
list — that is a distribution profile, which signs and installs and then fails
to launch. If nothing matches it says so and tells you the fix: open any iOS
project in Xcode once with your account signed in, which is enough to get a
wildcard team profile covering your registered devices.

Nothing here is checked in or configured: the profile, the team and the signing
certificate are all discovered at build time, because a pasted team id and
profile uuid both go stale — profiles expire yearly and Xcode reissues them
with a new uuid.

Why it was simulator-only until now: the build targeted the `iphonesimulator`
SDK with an `-ios16.0-simulator` triple and never signed anything. That suffix
is the whole difference between a bundle the simulator loads and one a phone
does, and the mismatch surfaces at install as a signature error.

## Tabs

| Tab | Identifier | Exercises |
|---|---|---|
| Text | `tab_text` | Typing fidelity per keyboard type (`field_default`, `field_url`, `field_email`, `field_secure`), all with iOS's text rewriting turned off; `field_natural` leaves every text trait at its default, so auto-capitalization, auto-correction and smart punctuation apply (for checking simulator settings); `text_event_log` echoes the last UITextField delegate event |
| Controls | `tab_controls` | Element state and value-aware taps: `control_switch`, `control_slider`, `control_segment`, `control_stepper`; alert/sheet dismissal via `control_show_alert` / `control_show_sheet` |
| Scroll | `tab_scroll` | Scroll/swipe and scroll-to-element against 200 stable rows (`row_0` … `row_199`) |
| Links | `tab_links` | Deep link landing surface — `link_count`, `link_last_uri` |
| Logs | `tab_logs` | Every iOS logging path (`print`, `NSLog`, `os_log` at four levels and with a subsystem, Swift `Logger` at four levels), idle until `log_start` |
| Location | *(in More)* | `set_location` / simulated movement — live lat/lon/speed labels and an update counter |
| Web | *(in More)* | `WKWebView` with fixed local content and named DOM ids; `isInspectable` on 16.4+ |
| Diag | *(in More)* | Crash (uncaught exception, `fatalError`), main-thread hang, a leak (100 retain cycles of `ProbeLeakNode`, `diag_leak`) growth that is kept (10 MB, `diag_grow`), and work for the template presets (#616): 20 Swift tasks on an actor (`diag_tasks`), a 200 ms `os_signpost` interval (`diag_signpost`), 200 small file writes and reads on the main thread (`diag_files`), and a Core Data save and fetch of 100 objects in memory (`diag_coredata`) |
| State | *(in More)* | The only persistent surface: UserDefaults keys `probe.greeting` (string), `probe.counter` (int) and `probe.flag` (bool), mirrored in `state_greeting` / `state_counter` / `state_flag`; `state_increment`, `state_toggle_flag`, `state_reload`, `state_reset`. An absent key shows `—`, not its zero value |
| Widgets | *(in More)* | One of each standard control the other tabs lack — search bar, progress and activity indicators, page control, image, menu button, colour well, compact date picker, text view, picker wheel, toolbar (`widget_*`) — all on screen at once, for comparing how the accessibility tree and XCUITest name each type ([landmark-conventions](../../docs/proposals/landmark-conventions.md)) |
| Gestures | *(in More)* | What a pinch, rotation, two-finger pan, scroll, double tap, two-finger tap and long press actually did, as the app's recognisers saw it: `gesture_pinch` (`pinch 5.00 ended`), `gesture_rotate` (degrees), `gesture_pan` and `gesture_scroll` (translation), and counters `gesture_tap`, `gesture_double_tap`, `gesture_two_finger_tap`, `gesture_long_press`, all on `gesture_pad`; `gesture_reset` clears them. A single tap waits for the double tap and the long press to fail, and a two-finger tap for the moving gestures, so each label means one thing (#252) |
| Lists | *(in More)* | A table with a section header, footer and three accessory types (`lists_row_0`…`2`), and a collection view (`lists_tile_0`…`5`), for the same comparison |
| Lazy | *(in More)* | A long list the way iOS 26 draws one: a `UICollectionView` list (`lazy_list`) of 200 rows (`lazy_row_0` … `lazy_row_199`) that is **lazy** — only the rows on screen are in the tree, where the Scroll tab's table reports all 200 — and **deep**: through WDA the rows appear from depth 14 here (18 on the tab bar). `get_ui_tree` reads at 25 by default and sees every row on screen; an action reads at 12 first and, on a miss, looks again at 25 -- `tap_element`, `get_element` and `wait_for_element` since #470, the scroll sweep since #475 -- so a row here costs a second query, not a failure. Settings, a SwiftUI `List` and any `UICollectionView` list measured the same way; the Scroll tab's rows are all present at 12 and cannot show it. Even the More list's own "Lazy" row is found only on the second look |
| Taps | *(in More)* | Every button counts its own taps into a label beneath it, `<id>_count` (`target 1`), so a test reads which element a tap reached rather than inferring it (#511): `tap_target` beside `tap_decoy`; twins `tap_twin_a` and `tap_twin_b`, both labelled "Twin"; `tap_slider` over `tap_slide_behind`, which after `tap_slide_arm` slides back and forth between its start and the spot below the arm button, one round trip every 1.2 s, until reset or the tab is left (continuous, not a toggle: a toggle on a fixed beat read as settled to screenshot-based checks, #529), so a tap aimed at a stale position counts on the behind button or reaches nothing; `tap_remount`, which `tap_remount_arm` removes and replaces 1.5 s later with a new button a column over and a row down; and `tap_overlay`, which covers the middle of `tap_overlay_target` 500 ms after `tap_overlay_arm` until `tap_overlay_clear`. `tap_reset` clears every counter and puts every cell back. Same identifiers, labels and layout on both probes, all within 512 points, so `tests/conformance/test_taps.py` reads both |

The tab bar itself doubles as a fixture for hidden tab-bar-children probing.

**Tab order is load bearing.** An iPhone tab bar shows five items and moves the
rest into a More list, which keeps its own navigation stack and is markedly
harder to drive. The five the self-test exercises on every run are on the bar;
Location, Web, Diag, State, Widgets, Lists, Gestures, Lazy and Taps are reached through More by
`goto()`, which handles the list, the nav stack, and the fact that "More" names
two different elements — the tab (a `RadioButton`) and the back button (a
`Button`).

That distinction holds on the accessibility tree only. Through WDA both are
`Button "More"`: from a bar tab, asking for the `RadioButton` still finds the
tab (it matches the `Button` by equivalence), but once a More sub-screen is
pushed, both requests are ambiguous — measured on iOS 18.6, tab at y≈770 and
back button at y≈53. On WDA, tell them apart by position instead.

## Logging

Absorbed from the standalone LogTester app, which lived outside version control
while `server/sources/device_log.py` documented its parsing regex against
LogTester's output. Emitters are idle until started: a fixture that logs
continuously pollutes the log stream during every other test in the same app,
and log volume is itself under test.

## Deep links

`quernprobe://` is registered in `Info.plist`. `link_count` is the assertion
target rather than the tool's response, for the reason spelled out in
`DeepLinkStore.swift`: on Android `open_url` reports success regardless (#78),
and even on iOS a link that opens Safari instead of the app still "succeeds".

Two things the fixture made visible that are worth knowing before writing deep
link automation:

* **iOS puts up a confirmation alert** — *Open in "QuernProbe"?* — for a
  custom-scheme link. Until it is answered it blocks every other query, so a run
  that dies mid-test leaves the simulator wedged behind it.
* **A cold-launch link arrives differently.** It comes through
  `launchOptions[.url]`, not `application(_:open:options:)`, which only fires
  for an already-running app. Handling one and not the other loses the link
  silently.

## Self-test

Drives the app through Quern's REST API — identifier-based interaction only,
no coordinates:

```sh
python3 selftest.py [--udid UDID]
```

Covers: shift-character typing fidelity, `set_hardware_keyboard` toggling,
tab navigation, switch state via value-aware tap, scroll-tab row presence.
Requires a running Quern server (`quern start`) and a booted simulator.

## Roadmap

- Hidden tab-bar/menu children probe coverage (idb #767 regression fixture)
- Location movement assertions (update counter + coordinate deltas)
- Alert/sheet dismissal flows in the self-test
- Scripted demo tour of Quern features against this app

## Knowledge base

`knowledge/` is this app's knowledge base: a screen file per tab, with the
conformance contract's landmarks and `leads_to` edges, and the tabs declared
once in `app.md`'s `global_leads_to` (#503). `tap_element` checks those edges, so it is the fixture for #491's
navigation check. `tests/test_navigation_check.py` keeps the landmarks in step
with `tests/conformance/probe.py`. Load it with
`load_landmarks(path=<this folder>/knowledge, app="com.quern.probe")` (or `com.quern.probe.scene`, or `com.quern.probe.hosted`, for whichever bundle runs).

## The hosted bundle (`--hosted`)

`./build.sh --hosted` builds `QuernProbeHosted` (`com.quern.probe.hosted`): the same view controllers, each in a `UINavigationController`, inside a SwiftUI `TabView` (`Sources/Hosted/HostedApp.swift`, which replaces `main.swift` and `SceneDelegate.swift`). It exists for a physical iPhone read with no WDA (#664). On iOS 27 that read crashes a UIKit app on a tab rooted in a navigation controller and reached through a `UITabBarController`'s More list (#669), which is every More screen of the other two bundles. Under SwiftUI's tab bar the same screens are read without a crash: all nine on an iPhone 11, iOS 27.2.1. The tab items get the same `tab_<title>` identifiers, set on the tab bar SwiftUI builds, since SwiftUI drops `.accessibilityIdentifier` on a tab. Deep links arrive through `onOpenURL` and `onContinueUserActivity`, recorded as `swiftui:…`. The conformance suite installs it when `QUERN_CONFORMANCE_NO_WDA` is set.
