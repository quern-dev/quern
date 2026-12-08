# More iOS presets: SwiftUI, concurrency, signposts, files, Core Data, power

*`quern://guide/performance/presets` -- part of `quern://guide/performance` in the Quern agent guide. Start from `quern://guide`.*

Each of these is one Instruments template, recorded like any profile (`start_profile` with `preset`, drive the app, `stop_profile`; on iOS it relaunches the app, unless `attach` on a simulator). The summary reads the template's key details with `xctrace show`, the way `query_profile` does. Each section has `about`, the first 20 `rows` with their columns by title, `rows_count` (how many there were), and `query`, the `query_profile` call that reads all of it. Add xctrace's `filters` or a time window to that call to narrow it. A section that couldn't be read is `null`, with the reason in `summary.unavailable` (xctrace's own words when it refused). A list row with a `|` inside a cell can't be split into its columns, since xctrace doesn't escape it, so it is counted in `rows_unreadable` instead of shown; the section's `query` prints it as it is.

| Preset | Template | The summary's sections | Where |
|---|---|---|---|
| `swiftui` | SwiftUI | `long_updates`: SwiftUI's long updates, longest first, with the view, module, update type and severity; plus `hangs`, `hitches` and `time_profile` | Physical iPhones only. Simulators record no SwiftUI data (measured), and the template's Hitches is refused there. Up to 60 s: ~200 MB per 35 s on an iPhone 11 |
| `concurrency` | Swift Concurrency | `task_states`: time Swift tasks spent in each state (creating, running, suspended...); `actors`: the actor classes that lived; plus `hangs` and `time_profile`, which the template records too | Simulators and iPhones |
| `signposts` | Logging | `intervals`: the app's own `os_signpost` intervals, longest first. Apple's `com.apple.*` subsystems are left out, since an app's process logs thousands of them (5,760 of 5,762 on the probe app) | Simulators and iPhones |
| `files` | File Activity | `suggestions`: what Instruments flags about the app's file use (failed calls, small writes); `syscalls`: each file system call with its count, bytes and time | Simulators and iPhones |
| `coredata` | Data Persistence | `fetches`, `saves`, `faults`: each slowest first, with the entity and count for a fetch | Simulators and iPhones |
| `power` | Power Profiler | `power`: average power impact by CPU, GPU, display and networking; `thermal`: the device's thermal state over the recording. It pairs with `set_device_condition`'s thermal states. Plus `time_profile` | Physical iPhones only: simulators refuse it |

`window_s` works with all but `swiftui`: a 5 s window kept 10 s of a 30 s recording for Swift Concurrency, File Activity, Logging and Data Persistence on a simulator, and a 10 s window 20 s of Power Profiler's on an iPhone 11. For SwiftUI it kept everything (all 32 s, 218 MB), so `window_s` is refused there.

The summary is a first look. For a SwiftUI update's causes, a task's creation call tree, or a file call's stack, use `query_profile` with `what="toc"` to list every detail the trace has, then `what="show"`.
