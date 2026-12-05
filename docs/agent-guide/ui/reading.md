# Reading the screen

*`quern://guide/ui/reading` -- part of `quern://guide/ui` in the Quern agent guide. Start from `quern://guide`.*

Use `get_screen_summary` for a curated text description or `get_ui_tree` for the full accessibility hierarchy. These are cheaper, faster, and easier to reason about programmatically than screenshots.

Screenshots are still useful — for verifying visual layout, catching rendering bugs, documenting state for humans, or when you need to see something the accessibility tree doesn't capture. Use both, but reach for structured data first when you need to make decisions or find elements to interact with.

Both `take_screenshot` and `take_annotated_screenshot` support a `save_path` parameter to write the image to disk instead of returning base64 — useful when handing off files to other tools (e.g., opening in Preview) or attaching to reports.

**UI Tree**: Use `get_screen_summary` with a reasonable `max_elements` limit. If you need detail, scope `get_ui_tree` with `children_of` to a specific container rather than fetching the full 500+ element hierarchy.

**The tree as text.** `get_ui_tree` with `format: "text"` returns the same elements as one line each, indented one space per level of nesting -- about a third of the JSON's size or less, measured on simulator screens (#636):

```text
udid: A93F1EE7-4D72-4CF5-9C7E-B320E74A0BB0
backend: sim-bridge
interface orientation: portrait
elements: 16
---
Application [0,0 402x874] label="Settings" tap=201,437
 Group [0,0 402x874] id="com.apple.settings.sidebar.collectionView" tap=201,437
  Button [16,380.3 370x52] id="com.apple.settings.general" label="General" tap=201,406.3
```

- The frame is `[x,y widthxheight]` in the screen's coordinates: points on iOS, device pixels on Android. Only the fields an element has are printed (`id`, `label`, `value`, JSON-quoted), then `disabled`, and `offscreen` where the read knows it (WDA only).
- `tap` is the point the tree gives `tap_element` for that element as it sits now: the frame's centre, or 85% across a switch, where the knob is. On Android, `tap_element` by exact identifier alone goes through a uiautomator selector, which presses the frame's centre. It is not XCTest's `hitPoint`.
- `interface orientation` is what the screen shows, read through sim-bridge on an iOS simulator. On a physical iPhone, on Android, and on a simulator without sim-bridge it reads `unknown`, with why. The device's own physical orientation is not reported.
- Warnings the JSON answer carries (`warning`, `degraded`) are header lines here.
- A read with no nesting -- `backend: coredevice`, `mode: "flat"` -- is listed flat, and the header says so. Elements read by `get_web_content`, and those idb finds by probing, follow the tree under a `not placed` line, because those reads do not place them. The web pages sim-bridge adds on a simulator are placed under the app, in the tree.

**Bars the tree lists empty.** On a simulator, some bars come with no children although their items are on screen: tab bars, nav bars, toolbars, Safari's Start Page tabs. quern finds their items by hit-testing along each bar, and marks them `probed: true` in the JSON. Through sim-bridge they sit under their bar, and `get_ui_tree`'s `probing` field says what the pass did: how many bars it found (`candidates`) and reached (`swept`), its hit tests, what it added, and whether its cap or time limit stopped it (`capped`, `timed_out`). When one did, the answer carries a `warning` too. The bar it was sweeping, and those it did not reach, may hold items the tree is missing, so a lookup's miss there is not an answer: read again, or tap by coordinates from a screenshot. A finished pass is not proof of absence either: it hit-tests every 20 points, so a control narrower than that can fall between two.

**Web pages.** On a simulator the tree walk never reaches a web view's page: Safari's tree is its toolbar, and a `WKWebView` in any other app is missing from the tree altogether, its own identifier included. Through sim-bridge, quern adds the page by hit test -- a coarse grid of points no native element covers; one point landing in the page brings all of it -- under the app, every node marked `web_page: true`. These are ordinary elements: tap them, wait for them and type into them by label. Nothing in the tree says a screen has a page, and the grid costs 36-254 ms on a screen with none, so it is not on every read. It runs in Safari, in an app where it last found a page, and when a lookup misses (`tap_element`, `wait_for_element`, `get_element_state`, `type_text`), which then looks once more. So in another app the first `get_ui_tree` on a page leaves it out; after a lookup has found it, reads include it until the app shows no page. `get_ui_tree`'s `web_pages` field describes the read that made the tree it returns -- on a cache hit, the earlier read -- and says whether it looked (`ran`), why (`reason`: `safari`, `remembered` or `asked`), and what it found (`pages`, `added`); `ran: false` is a read that did not look, so a page's absence there is no answer. The look is best-effort: a page small enough to fall between the grid's points is not seen, even by a pass that ran to the end, and the pass stops at 2 s, saying `timed_out: true` -- a lookup that misses after a pass that timed out looks again, and a `not_exists` wait does not pass on a poll whose look timed out (its timeout carries `web_pages_note`). A `tap_element`, `get_element_state` or `type_text` that still misses after a look that timed out says so -- `web_pages_note` on a tap, a sentence in the others' not-found error -- so read it as "not looked for in full", not "absent", and look again. The text form of `get_ui_tree` carries the same report on a `web_pages` header line. Through idb there is no page search at all; use `get_web_content`. One known gap: in Safari, a page element in the strip just below the toolbar can answer `ok` to `tap_element` while the toolbar takes the touch -- the hit test sees through the strip and the touch does not -- so after tapping there, check the screen changed before going on.
- `drop_structural: true` leaves out elements with no label, identifier or value that are neither interactive nor navigation chrome -- the anonymous containers -- and moves their children up a level. The header counts what it dropped.
- `children_of` and `snapshot_depth` apply as they do to the JSON tree. It is a read format only: keep naming elements to `tap_element` by label or identifier.

**"I need to see what's on screen"**
- Quick overview: `get_screen_summary`
- Full detail: `get_ui_tree`, or `get_ui_tree` with `format: "text"` to read it at a fraction of the size
- Visual for humans: `take_screenshot`
- Accessibility overlay: `take_annotated_screenshot` — draws bounding boxes on interactive elements, useful for debugging why `tap_element` can't find an element

**"The screen looks empty, or I know it's a web view"**
- On a simulator, try the lookup first: `tap_element` and the other lookups look in the page when they miss (see **Web pages** above)
- `get_web_content` — reads `WKWebView` content through the Web Inspector, with real screen coordinates and what the accessibility tree does not name: DOM ids, tags, icon-only controls with only an aria-label
- iOS simulators, and physical iPhones on iOS 27+ read without WDA (#708), where it goes through the phone's Web Inspector -- turn on Settings > Apps > Safari > Advanced > Web Inspector first. On Android, and a phone WDA reads, the normal `get_ui_tree` already covers web views
- Optional `bundle_id` when more than one app has a web page on screen, and `udid` to target a specific simulator. Without it, the app that lists a page is read; background services the Inspector also lists are not counted
- `route: "probe"` means the slower hit-test sweep answered, label-only; `inspector_reason` says why the Inspector did not
- Re-read after every interaction; the merged results are dropped when the screen changes
