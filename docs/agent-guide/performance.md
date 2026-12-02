# Performance: how hard an app works, and why it stalls

*`quern://guide/performance` -- part of the Quern agent guide. Start from `quern://guide`.*

Measuring an app, finding where it hangs, and testing it under a bad network or a hot phone.

This topic is split into pages, one per subject. Read the one you need:

- `quern://guide/performance/which-tool` -- Which tool to reach for: which performance tool answers which question
- `quern://guide/performance/snapshot` -- A snapshot: `get_performance`, CPU, memory and threads now
- `quern://guide/performance/per-action` -- Per-action costs: gauges on a recording, what each action cost
- `quern://guide/performance/profiles` -- Profiles: `start_profile` for hangs, hitches, hot functions and (iOS) leaks and memory growth, and `query_profile` to dig into an iOS trace
- `quern://guide/performance/presets` -- More iOS presets: SwiftUI view updates, Swift concurrency, signposts, file activity, Core Data and power
- `quern://guide/performance/thread-stacks` -- Where the main thread is: `get_thread_stacks`, what a hung app is doing
- `quern://guide/performance/device-conditions` -- A slow network or a hot phone: `set_device_condition` on a physical iPhone
