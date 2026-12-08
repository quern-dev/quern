# Which tool to reach for

*`quern://guide/performance/which-tool` -- part of `quern://guide/performance` in the Quern agent guide. Start from `quern://guide`.*

| Question | Tool | Where it works |
|---|---|---|
| How hard is the app working right now? | `get_performance` | iOS simulators, physical iPhones, Android |
| What did each step of a run cost? | `start_recording(gauges=...)`, then `get_trace` | iOS simulators, physical iPhones, Android |
| Why did it freeze or stutter? | `start_profile`, drive the app, `stop_profile` | iOS simulators, physical iPhones, Android |
| Is it leaking, and what memory keeps growing? | `start_profile(preset="memory")`, drive the app, wait 10 s, `stop_profile` (see `quern://guide/performance/profiles`) | iOS simulators and physical iPhones; not Android |
| Which SwiftUI views update too much or too slowly? What do my Swift tasks wait on? Which signposted step is slow? Is it doing file I/O or Core Data work on the main thread? What does it cost in power? | `start_profile(preset="swiftui" / "concurrency" / "signposts" / "files" / "coredata" / "power")` (see `quern://guide/performance/presets`) | iOS simulators and physical iPhones; `swiftui` and `power` physical iPhones only; not Android |
| It froze once, and I can't make it happen on cue | `start_profile(window_s=..., time_limit_s=...)`, drive the app until it happens, `stop_profile` (`quern://guide/performance/profiles`) | iOS simulators and physical iPhones; not Android |
| What was the app doing in that profile, past its summary? | `query_profile` (see `quern://guide/performance/profiles`) | iOS simulators and physical iPhones; Android profiles are perfetto traces, for `download_profile` |
| Where is the main thread stuck right now? | `get_thread_stacks` | iOS simulators and physical iPhones; not Android (use `start_profile` with the `hangs` preset) |
| How does it cope with a bad network or a hot phone? | `set_device_condition` | Physical iPhones |

A number that couldn't be read is `null` with the reason, never a `0`, across all of these. Read the reason before reading a gap as "nothing happened".
