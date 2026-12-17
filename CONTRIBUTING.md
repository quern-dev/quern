# Contributing to Quern

Everything a person or an agent needs to work on Quern itself. Read this before
changing code here.

For using Quern from another project, see [`README.md`](README.md) and
[`docs/agent-guide.md`](docs/agent-guide.md) instead.

**Where a feature tells agents about itself.** First in its tool description and responses: that is what an agent sees at the moment of a call, so a rule it must follow lives there, never only in a guide. Then in the agent guide, which agents read over MCP: `docs/agent-guide.md` is `quern://guide`, an overview with a tool map by job, and the detail is in topic guides. Each topic, served as `quern://guide/<topic>` from `AGENT_GUIDE_TOPICS` in `mcp/src/index.ts`, is a contents page (`docs/agent-guide/<topic>.md`) listing short pages, one per subject, in `docs/agent-guide/<topic>/<page>.md`, each served as `quern://guide/<topic>/<page>`; a line of the contents page is what registers a page, and is its description. Keep pages to one subject: measured on 2026-11-09 over 18 agent runs, one page per section halved the guide text an agent read against whole-topic pages, with no loss in what it got right; cost fell far less than reading did (about 15%), and had already flattened between splitting only the long topics and splitting every section, so pages smaller than a section are unlikely to pay. The app knowledge base guide is laid out the same way: `quern://app-knowledge-guide` (`docs/app-knowledge-guide.md`) is its contents page, and its pages are `docs/app-knowledge-guide/<page>.md`. A feature adds a row to the overview's tool map if it is a new job, naming the exact page, and its detail to one page -- a new page if it is a new subject, with its line in the topic's contents. Link to other pages by `quern://` address or URL: a relative link resolves on GitHub and nowhere an agent reads it. `tests/test_agent_guide.py` checks the topics, files and addresses agree. Advice for the people writing the app under test, such as how to log, belongs in `docs/guides/`, which quern.dev publishes.

## What this project is

A debug server for AI-assisted iOS development. Captures device logs, intercepts network traffic, and controls simulators — all exposed through HTTP APIs and MCP tools so AI agents can see what your app is actually doing.

## Architecture

```text
AI Agent (Claude Code, Cursor, etc.)
    │
    ├── via MCP ──→ mcp/          (thin TypeScript stdio wrapper)
    │                  │
    └── via HTTP ──→ server/       (Python FastAPI, port 9110)
                       │
                       ├── device/      Device control: the controllers, with backends in ios/
                       │                (simctl, sim-bridge, idb, WDA, devicectl,
                       │                pymobiledevice3, tunneld, usbmux) and android/ (adb,
                       │                uiautomator2); media/ (preview windows, screenshots);
                       │                web/ (web content inside apps)
                       ├── knowledge/   App knowledge bases: landmarks, screen identification
                       ├── tooling/     The host's external tools: probing, versions, updates
                       ├── builds/      Android builds (Gradle, JDK discovery) and build
                       │                records, with the Mach-O and ELF readers that
                       │                symbolication uses
                       ├── sources/     Log and crash capture (simulator, device, syslog, oslog,
                       │                logcat, crash reports, symbolication)
                       ├── proxy/       Network interception (mitmproxy subprocess, port 9101),
                       │                certificates, local capture
                       ├── processing/  Classify, deduplicate, filter, summarize
                       ├── storage/     In-memory ring buffer and fan-out
                       ├── lifecycle/   Daemon, state.json, ports, setup, updates, watchdog
                       ├── api/         HTTP route handlers
                       ├── profiling/   Profiles: xctrace (iOS) and perfetto (Android),
                       │                summaries, `query_profile`, naming a stripped
                       │                build's frames
                       ├── recording/   Recording a run to disk: the recorder, simulator
                       │                video, the `quern record` CLI, and paths: the
                       │                steps a recording keeps, checks and the replayer
                       └── *.py         models, the app (main.py), CLI (__main__.py),
                                        trace attribution, screenshot timeline

macos/       Swift: the menu-bar app (QuernMenuBar) and the media engine (QuernMedia)
tools/       Native helpers and probe apps (sim-bridge, ios-preview, probe-app*)
templates/   The app-knowledge scaffold `init_app_knowledge` writes
scripts/     Review, merge and release tooling, and the git hooks
```

The MCP server is thin where it can be: device, proxy and log logic lives in the Python server. What only the agent's side can know lives in the MCP: which server it talks to (`use_remote`), which mocks and session capture *this* agent set -- the server could not tell one owner-key agent's from another's (#576); since #650 it records the held session behind each mock and intercept, and ends them with it -- and the project's knowledge base on the agent's disk (#560). `server/device/` has outgrown its name; #396 tracks splitting it.

One answer is deliberately built on both sides: `list_remotes` asks each server from the MCP itself (`mcp/src/remote-status.ts`, #605), so it works without the `quern` CLI on the agent's machine, and `quern remote list` builds the same rows in `server/remote/status.py`. They are kept in step by one fixture, `tests/fixtures/remote-status.json`, which both suites run; a change to either side changes the fixture and the other side with it.

## Running it

Use the `./quern` wrapper script:

```shell
./quern setup          # First-time setup
./quern start          # Start as daemon
./quern start -f       # Foreground (for debugging the server itself)
./quern status         # Check status
./quern stop           # Stop daemon
```

The wrapper resolves its own directory, through symlinks, and runs
`.venv/bin/python -m server` from there. It does that rather than calling
`python3` because `-m` puts the *caller's* working directory on the import
path, not the script's: a cwd-dependent wrapper works inside the clone and
fails everywhere else, and the failure reads `No module named server` prefixed
with whichever `python3` was first on `PATH`. That names the reader's
interpreter and says nothing about the wrapper, so the report arrives pointing
at the wrong thing. It cost a session to diagnose once.

Before setup has run there is no venv, so the wrapper falls back to `python3`.
Selecting the project environment then happens one level down, in
`_maybe_reexec_in_venv` (`server/__main__.py`): if the current interpreter is
not already in a virtualenv, the bootstrap `os.execv`s itself under
`.venv/bin/python` before doing anything that needs project dependencies. That
fallback is what makes `./quern setup` work on a fresh clone; it is not a
general-purpose path, and it will not help a command that bypasses the
bootstrap.

Note that re-exec trusts `.venv/bin/python` to be a working venv. If it is not
— a deleted `pyvenv.cfg` is enough, and Python then reports the *base*
interpreter's path rather than the venv's — the re-exec lands in the same
state and repeats. Recreate the venv rather than patching around it.

`quern setup` also writes a `~/.local/bin/quern` with the project path baked
in. Two copies can therefore be on `PATH` at once, and zsh caches the first one
it resolves: `type -a` re-scans `PATH` and shows what *should* run, while the
shell keeps running what it hashed earlier. `rehash` after setup, or read a
stale wrapper as the answer.

State lives at `~/.quern/state.json`, the API key at `~/.quern/api-key`, logs at
`~/.quern/server.log`. The full command list is in [`docs/cli.md`](docs/cli.md), which
`tests/test_readme_sync.py` checks against the actual CLI dispatch — so that is
the copy to trust, and the one to update.

### Git hooks

`scripts/git-hooks/` is versioned, so the hooks travel with the repo — but git
does not pick them up automatically. Point your clone at them once:

```bash
git config core.hooksPath scripts/git-hooks
```

| Hook | Does |
|------|------|
| `pre-commit` | Runs `ruff check` on staged Python files |
| `commit-msg` | Rejects `Co-Authored-By:` trailers and AI-attribution lines, per the Code Conventions in `CLAUDE.md` |

The message rule lives in `commit-msg` rather than `pre-commit` because
`pre-commit` runs before the commit message exists and cannot see trailers at
all. Both hooks are bypassable with `git commit --no-verify` when you genuinely
need to — that is intentional, but it means the hooks are a guardrail rather
than a guarantee.

## Code conventions

- Python: `async`/`await` throughout. Type hints on all signatures. Pydantic models for API schemas.
- Imports: stdlib → third-party → local, separated by blank lines.
- Source adapters: Inherit from `BaseSourceAdapter` (`server/sources/__init__.py`). Must implement `start()`, `stop()`, emit entries via callback. Must not crash the server.
- Testing: pytest with `pytest-asyncio`. Fixtures in `tests/fixtures/`. Mock subprocesses — never call real simctl/idb in tests.
- Git: No `Co-Authored-By` lines. No AI attribution in commits. Enforced by the `commit-msg` hook in `scripts/git-hooks/` — enable with `git config core.hooksPath scripts/git-hooks`.
- **Error paths get the same scrutiny as the happy path, on the first pass.** Every one of the nine review findings across #106 and #107 was in failure handling; not one touched feature logic. The recurring shapes, each of which cost a review round:
  - **Catch base classes, not the subclasses you have seen.** `except (OSError, subprocess.SubprocessError)`, not `except FileNotFoundError`. Three rounds went to adding one subclass at a time: `FileNotFoundError` missed `TimeoutExpired`, adding that missed `PermissionError` — which was propagating uncaught into the start path, so the failure was a crash rather than the stale state being fixed.
  - **A failed check must never read as a passing one.** Distinguish "asked, got nothing" from "could not ask" — `{}` vs `None`, not both as empty. Reporting something healthy on the strength of a lookup that never ran is a false all-clear, which is worse than no check.
  - **Every failure reaches the exit code.** A printed warning followed by `return 0` tells a script the opposite of what happened. If a step can fail, its result goes into the return value — and name the step, because "dependencies could not be installed" after a failed restart sends the reader to the wrong place.
  - **A success marker must not survive a failure.** Stamps and caches are written only on success *and* cleared on every failure path, including the one that raises. Not writing it is insufficient wherever the marker may already be current from an earlier success.
  - **Tests never touch the real machine.** `QUERN_STATE_DIR` redirects
    `~/.quern` and `setup.WRAPPER_PATH` redirects the wrapper; a path with no
    redirect wants one adding rather than a `Path.home` patch at the call site.
    An autouse fixture in `tests/conftest.py` is the backstop, failing any test
    that changes a known install path -- including other tools' config, which
    `_remove_mcp_registrations` legitimately rewrites in production and no test
    has business touching. It is a backstop rather than the mechanism: it knows
    only the paths someone listed, so redirection is still the thing to get
    right. This is not hypothetical. The uninstall tests patched six things and
    not `Path.home`, so every full run deleted the developer's own `quern`
    command, and it presented as the CLI working intermittently for months.

    **A branch that predates the fix still has the bug.** The guard lives in
    `tests/conftest.py`, so it only protects branches that contain it, and
    running an older branch's suite deletes the wrapper exactly as before --
    silently, with every test passing. Merge or rebase `main` into a branch
    *before* running its full suite, and especially before handing it to
    review agents, which run the suite many times over. Measured: three
    passing uninstall tests on a branch forked one commit early removed
    `~/.local/bin/quern`, and the first sign of it was the menu-bar app
    reporting it could not find the command.
  - **Setup's bootstrap imports only the standard library.** `quern setup`
    on a fresh install, and install.sh's first run, execute in the base
    interpreter before quern's venv exists, so anything that path imports --
    at module level or lazily in a function it calls -- must be stdlib. A
    third-party import there fails every first install, and no ordinary test
    sees it, because the suite runs in the venv: #546 broke fresh installs for
    nine hours that way. `tests/test_bootstrap_stdlib_only.py` runs the path
    up to the re-exec into the venv, in a stock interpreter that can import
    nothing else, and names the import that broke it (#550).
  - **Tests inject every external lookup.** A test that reaches PyPI, brew or the network is a bug — slow, nondeterministic, broken offline. Pass the fetcher in, the way `probe_container` takes `describe_point`. When a call site moves, re-audit every test that reaches it; moving one report ahead of a return turned two passing tests into network calls.
  - **Mutation-test the guard.** Revert the fix and confirm a test actually fails. Two tests here passed against the bug they claimed to cover — one injected a fake at the wrong layer, one asserted on empty input.
- **A stacked PR is never auto-reviewed.** CodeRabbit skips any pull request whose base is not the default branch — it posts "Auto reviews are disabled on base/target branches other than the default branch" and does nothing else. Retargeting does not wake it up either: measured twice, a PR retargeted to `main` when its parent merged sat 13–14 minutes with no review and no bot activity until asked explicitly. So on a stack, the `@coderabbitai review` that `merge-pr.sh --ask` sends is not a belt-and-braces re-check, it is the *only* review that will ever happen. #108 sat open for 15 hours with 968 unreviewed lines because of this, and the first look it got found a real bug. Ask at every level, or don't stack.

- **Not every CodeRabbit finding is a review thread.** Inline comments are, and
  those are what the GraphQL `reviewThreads` query returns. *Outside diff
  range*, *Additional*, *Nitpick* and *Duplicate* findings are not: they live
  in the review **body**, inside collapsed `<details>` blocks. So a check that
  walks review threads reports "1 finding" on a review that made two, with
  nothing to indicate the gap. Run `scripts/cr-findings.sh <number>`, which
  reads both. Measured on #145: the thread list showed one finding while a
  second, rated Major, sat unread in the body — a queued value equal to the one
  just written was written again, which for the update channel discards the
  cached update check a second time. It was found by a person scrolling the
  page, and it was also the finding that exposed one of our own tests asserting
  the bug as expected behaviour.

  **The headings change format, and the script has to follow.** The count was
  written "Nitpick comments (4)", then "🧹 Nitpick comments: 4" (#472), and
  since December 2026 a body section can be only a badge image and a count, its
  name in the image's `alt` text (#886: a nitpick on #885, and three more on
  #876 and #878, printed as an empty section). The script reads all three and
  prints any badge it does not know rather than skipping it. When a review's
  headline counts more findings than the script lists, read the raw body.

- **A draft PR is never reviewed either, and it hangs the merge.** CodeRabbit
  does not auto-review a draft, and `gh pr merge` cannot merge one, so
  `merge-pr.sh` asks for a review that never arrives and waits indefinitely. The
  tell is misleading in the same way as the stacked case: `scripts/cr-findings.sh`
  returns *completely empty*, which is indistinguishable from "reviewed, found
  nothing". Measured on #176 — zero reviews, two bot acknowledgements, and a
  merge script killed after minutes of silence; `gh pr ready 176` produced a
  review in about two minutes, and it found two real defects. Check
  `gh pr view <n> --json isDraft` before starting a merge, and treat an empty
  findings list as a question rather than an answer.

- **Merging a PR: use `scripts/merge-pr.sh <number>`**, not `gh pr merge`. `.coderabbit.yaml` sets `auto_review.enabled: true` with `auto_incremental_review: false`, so a review fires when a PR is *opened* and never again — **pushing to an open PR does not trigger one**. That is deliberate: review runs are rate limited, and re-reviewing every push spends the budget on intermediate states nobody merges. The consequence is that an "0 unresolved threads" reading goes stale the moment you push, not because a new review contradicted it but because the code moved out from under it, and it still reads exactly like all-clear. The script refuses to merge unless the newest review is newer than the newest commit, and internally runs `pr-review-status.py --ask`, which requests the missing review when the head has moved past it. `--force` overrides deliberately. `scripts/pr-review-status.py` is the same check on its own; don't pipe it if you care about the exit code — `| sed` or `| tee` reports the pipe's status, not the script's, which reads as success.

  **When reviews are rate limited, it says so and stops.** CodeRabbit answers the request with "Review rate limited" within seconds. The script used to treat that as no answer, poll out its whole ten-minute timeout in silence, and report only "still awaiting review" — twice on #202 (#207). It now reports the limit and when it lifts, reads the summary comment first so a limit already on the page costs no comment, and does not ask again before that time. Note what a rate-limited head looks like: CodeRabbit still resolves the threads whose fixes it can see, so the PR shows zero open findings on a commit no review has read. #199 and #202 both merged in that state.

  **The allowance is a rolling budget, and CodeRabbit states it.** This was recorded here as one review per hour, which is wrong. Every review comment carries a *Recent review info* block giving both the remaining budget and the current rate — measured 2026-09-24: "3 reviews are currently available. Your included PR review attempts over the past 7 days set your current allowance at 5 reviews per hour." So the rate is derived from recent usage rather than fixed, which is why observed intervals varied wildly that week (a refusal quoting 25 minutes, a banner quoting 39, two grants eleven minutes apart, one granted immediately).

  Read the number rather than inferring it. Note what "attempts" means in that sentence: the reviews CodeRabbit *accepted*, not the requests it turned away. A refused ask is free and does not meter, so retry rather than computing when a window *should* have reopened, and read the acknowledgement body — `Action not completed` is the refusal, and the walkthrough's "Review limit reached" banner is a stale edit that lies. The budget is shared across PRs and across agents, so never ask on two at once, and ask the sessions working other open PRs before taking a slot.

  **A clean-looking PR page is not evidence of a review.** Three PRs opened during a limited window on 2026-09-23 showed `CLEAN` with zero unresolved threads and had never been reviewed at all — the auto-review-on-open was refused and nothing said so. The reliable check is the coverage marker, which must equal your head:

  ```sh
  gh api "repos/quern-dev/quern/issues/<N>/comments?per_page=100" --paginate \
    -q '.[] | select(.user.login=="coderabbitai[bot]") | .body' \
    | grep -oE 'coveredCommitId":"[a-f0-9]+' | tail -1
  ```

  If it does not match, ask for `@coderabbitai full review` rather than the plain form, which reviews forward from the last commit it saw. Measured: the plain form did cover a four-commit gap on #164. The case to distrust is a force-push, where the commit the last review covered no longer exists in the branch — re-read the marker afterwards rather than assuming.

  **The marker matching is not the same as "no findings", and a green
  CodeRabbit status is not either.** There is a third place findings live,
  besides inline threads and review bodies: the **pre-merge checks** table in
  the walkthrough *issue comment*. A PR can have zero reviews and zero review
  comments and still be carrying findings there. Measured on #309 — a coverage
  marker equal to head, `cr-findings.sh` printing two empty sections, and a
  table reading `❌ 2` with a real out-of-scope finding in it. Running the
  script against #306 as a control (14 reviews, 14 review comments) is what
  established the empty output was a blind spot rather than a clean bill.
  `scripts/cr-findings.sh` now reads that table too.

  Two things make this hard to notice from the PR page. First, **CodeRabbit
  reports through the legacy commit-status API, not check-runs**, so
  `commits/<sha>/check-runs` — the right query for CI — never returns a
  CodeRabbit row at all, and reading its absence as "no review" is wrong. Use
  `commits/<sha>/status` for CodeRabbit and `check-runs` for CI; `gh pr checks`
  merges both and shows them as one list.

  Second, and worse: **that status says `success` / `Review completed` even when
  CodeRabbit's own pre-merge checks failed.** It is a genuine, current status on
  that exact commit — not a stale row carried from an earlier push — it simply
  does not depend on the checks. Measured twice: #309's `72faef2` carried
  `❌ 2` and got `success` two seconds after the table was published, and
  #305 merged on a head with `❌ 1`. So `CodeRabbit pass` is not a statement
  about findings.

  **But treat a failing table as a question, not a wall.** Measured over the 28
  most recently merged PRs (2026-09-25): 23 merged with a failing tally, and
  **Docstring Coverage was failing in all 23** — against an 80% threshold
  nothing in this repo meets. Only two carried anything else: #277 (Out of Scope
  Changes) and #275 (Title check, *Inconclusive*). So 21 of the 23 were the
  noise alone. A signal red on four of every five merges carries no information,
  and that is exactly why the two real ones went unseen — one of them merged past
  the same day by a session that correctly reported "zero open findings" from
  every check then available to it. `cr-findings.sh` sorts Docstring Coverage
  under its own heading rather than hiding it, because hiding it would be a
  fourth blind spot.

  Note the status column has at least three values — `⚠️ Warning`,
  `❓ Inconclusive`, `✅ Passed`. #275 is the reason that matters: a tally of
  `❌ 2` with only one Warning row means the other failure is spelled
  differently, and a parser matching one spelling drops it. Treat anything that
  is not a pass as worth reading.

## Design decisions worth knowing

- **State file is the contract.** All consumers discover the server via `~/.quern/state.json`. Never hardcode ports.
- **Cursor-based summaries.** `/logs/summary` and `/proxy/flows/summary` return a `cursor` for delta updates. Critical for token-efficient AI workflows.
- **Template-based summaries, not LLM-generated.** No external API calls needed.
- **A warning only the server log carries has not been delivered.** The caller
  driving quern over MCP sees the JSON body and nothing else, so a condition
  that changes what a result *means* belongs on the response. Quern detected
  Xcode 27's Device Hub taking a simulator's input services, and logged it —
  while returning `{"status": "ok"}` for taps that were accepted and
  discarded, to the one audience that could act on it and could not see it.
  The log line is for the person reading afterwards; the response field is for
  the agent deciding what to do next. A check worth making is worth
  delivering.
- **Report the outcome, not the request.** `simctl launch` reports the launch
  it was *asked* for and hands back a pid, so `launch_app` reported success
  for apps that never started -- on iOS 27, any app that has not adopted the
  UIScene lifecycle. The failure then surfaced several calls later as
  `tap_element` finding no element, which sends the reader somewhere unrelated
  to the cause. Where a tool can confirm the state it claims to have produced,
  confirm it.
- **What quern sets on a device, quern undoes.** A condition it puts on a phone (#245) slows the whole device for whoever holds it next, with nothing to say why, so it is cleared when asked, when the hold that set it ends, when the server stops, and at the next start from a record written *before* the set (`~/.quern/device-conditions.json`), since a crash between set and record would otherwise leave nothing to undo. Installs follow the same rule on release (#581). And hold what the condition needs: measured on an iPhone 11, a network profile ends the moment the Instruments connection that set it closes, so quern keeps that connection open for the condition's life and reads the phone every 10 s, reporting a condition that ended on its own rather than showing it as active. Simulator appearance and language (#811) are the exception: they are what the caller set out to change, and a simulator holds them until it is erased, so each answer's `changed` says what the value was before and `default` restores a new simulator's, rather than quern putting them back.
- **Hybrid proxy storage.** Summary log entries go in the ring buffer (so log queries include network events). Full flow records go in a separate FlowStore.
- **Secrets are redacted in what quern shows, never in what it stores or sends** (#742, #749, #751). The FlowStore keeps real values. Every answer that shows a flow, and every log line, trace or recording, goes through `server/proxy/redact.py`. A placeholder that comes back as an input is put back to its real value before anything is sent. A new surface that shows a flow must go through it too, and a new input that sends one must restore placeholders, or an agent copying what it was shown sends text that fails auth like an app bug. Under blind sharing, a placeholder is restored only for a caller whose view still shows where it came from. A recording's path is stricter, since it is meant to be committed (#813): the text a `type_text` step typed, a launch's environment and a URL a redact rule would hide never enter it. Each is named (`TEXT_1`, `ENV_1`, `URL_1`) into the recording's `params.json`, owner-only and never served by its file routes, and a replay puts the values back by name. `add_check` refuses a check that names typed text (a typed value under four characters only when whole, so `Order 123` passes after typing `123`) or reads as a secret. With `proxy.redact: false` a URL is kept as it is; a URL's fragment is not redacted; `add_check`'s secret test catches only what the redact rules change, not any credential a `value_equals` names; and a matched element's label and a selector's value are kept as given, so typed text an element shows can reach the path: that is the limit of the rule, and why the replay guide tells a reader to look before committing one.
- **A guard needs evidence to refuse; a report needs evidence to clear** (#816). A check in front of an action that cannot run lets the action go ahead as before, and says so on the answer (`landing_unchecked`, a `warning`). The same check used as a report leaves the field unset and counts it (`could_not_check`), never `false`. One helper serves both, so its None is read by the caller's purpose: a report that took it as clear was a review finding on #834. Where a tap lands is judged once (`_covering_element`, `_safari_landing`), and every place that asks -- a tap, a scroll's stop, an occlusion mark, a `visible` wait -- calls it; a new site calls the same code, or it disagrees with the tap it predicts.
- **A replay is a test, and gets this file's rules for tests** (#813). Each step and check runs through the handler an agent's call reaches, so a replay meets every guard an agent does; the exception is the `app` check, which asks the controller directly. A bug check that does not read as the bug when it is written, or a checkpoint that does not read as reached, is refused unless the caller passes `record_anyway`: the product's form of "mutation-test the guard". A bug check that could not tell keeps the verdict from being `fixed` (a checkpoint's reading decides `outcome`, not `verdict`). And a path never silently loses an action: one that may have taken effect is a step or a `gap` (except, for now, an action that failed part-way, which is skipped like any failure), so an outcome that means "maybe done", such as the disconnect guard's 499, is `cancelled`, not `failed` (#848). A new device-changing action needs the `device.action` or `device.lifecycle` category, or a path cannot tell it is missing.
- **A connection over a Wi-Fi phone's tunnel goes through `server/device/ios/native_tunnel.py`** (#781). quern rides the tunnel macOS keeps to the phone, and every connection on it must present remoted's handshake identity. One with quern's ordinary identity is accepted, and then the phone closes every service listener on the tunnel for about 3 s, which reads as the phone going away. So a new place that connects to a phone uses `rsd_for` / `rsd_args` and holds the tunnel with `lease` / `holding`, and `tests/test_native_tunnel.py` fails on one that bypasses it.
- **Mock/intercept patterns use mitmproxy filter syntax.** Valid operators: `~d` (domain), `~u` (URL), `~m` (method), `~c` (status code), `~b` (body), etc. Note: `~p` (path) does NOT exist — use `~u` for path matching.
- **Server-side filter validation.** Invalid mitmproxy filter patterns are rejected with 400 before reaching the addon.

## Proxy behaviour

The proxy follows an **opt-in capture** model:
1. Proxy server runs in background (always ready after `./quern start`)
2. System proxy is OFF by default — user's browser works normally
3. Agents call `configure_system_proxy` when ready to capture, `unconfigure_system_proxy` when done

Never auto-configure the system proxy. Never leave it configured when not actively testing.

**The proxy never intercepts quern's own traffic.** `ALWAYS_BYPASS` in
`server/proxy/addon.py` passes `quern.dev` through at `tls_clienthello`, before
TLS is terminated, so no certificate is replaced and there is nothing to fail.
Without it, configuring the system proxy made quern man-in-the-middle its own
update check: urllib honours the macOS system proxy, the certificate stopped
verifying, and the update check failed on precisely the machines running quern.
It is deliberately *not* seeded into the user's bypass list — `clear_bypass`
empties that, so a seed there would be silently removable, which is the same
failure with one more step in front of it. The cost is that quern's own site
cannot be captured through quern, which is not what this proxy is for.

**The same rule governs the CA.** Installing a MITM root certificate authority
is a *larger* commitment than a system-proxy toggle, not a smaller one: it
persists across sessions, outlives the capture window that motivated it, and
the user has to know it happened in order to undo it. So enabling the system
proxy refuses with 428 when a booted simulator does not trust the CA, names the
devices, and offers ways out that do not trust anything as well as the install
-- offering only "install the certificate" railroads every user into trusting a
CA, which is the outcome the refusal exists to make deliberate. Those are local
capture, which passes such a simulator through, and shutting it down;
`skip_cert_check`, which used to be the third, is deprecated (#414). (Local capture used to refuse too, and
now passes such a simulator through instead -- see below.)

Every path that begins routing a device's traffic through the proxy shares one
`_ensure_ca_is_trusted` helper: `configure_system_proxy`, `set_local_capture`,
and `start_proxy` when `system_proxy` is set. The second had no gate at all
until 0.18.0, which is how a field report reached exactly the failure the first
one exists to prevent -- and the third was found during that work, reachable in
one call from the tool the refusal had just told the caller to stop using. A
guard on one path does not cover its siblings, twice over now, so a new capture
path calls the helper rather than repeating the block. Local capture now calls
it in a non-refusing mode, for the reason below, but it still calls it -- so
`auto_install_cert` keeps meaning the same thing there.

Only *enabling* is gated. Refusing to disable capture would trap someone in the
state they are trying to leave, and starting the bare listener routes nothing.

**Local capture passes an untrusting simulator through instead of refusing**
(#354). It spans every simulator on the Mac, so a refusal over one simulator
withheld capture from all the others, and the only way past it
(`skip_cert_check`) broke the one it was about. Now the addon decrypts TLS only
from simulators the server has confirmed trust the CA, and sets
`ignore_connection` for the rest in `tls_clienthello` -- the same passthrough
`ALWAYS_BYPASS` uses -- so their apps work and their HTTPS is simply not seen.
The system proxy has no equivalent, because its connections' pids are found
too late for the TLS hook, so it still refuses.

The rule that makes this safe is directional: **the addon is given the
simulators that *do* trust the CA, never the ones that don't.** Trust changes
under a running proxy -- a simulator boots, is created, or is erased -- and
anything not yet checked must land on the side that costs visibility rather
than the side that breaks it. With a trusted list a stale answer means "passed
through until the next check"; with an untrusted list it would mean "decrypted
and failing, silently", which is the state the gate exists to prevent. Every
"could not tell" follows the same rule: an unchecked or unreadable simulator, a
UDID not yet cached, a failed device listing (trusts nobody, not the previous
set), a malformed command, a parent walk that cannot finish, a redirected
connection with no pid, an exception inside the hook. `server/proxy/sim_tls.py`
holds the rest, and `tests/test_sim_tls.py` pins each direction.

**Trust is bound to a boot, not a UDID.** That is what makes the list safe
against an erase quern did not see. An erase keeps the UDID and empties the
TrustStore, and the simulator has to boot again to be used -- so the addon
records the `launchd_sim` pid each trusted UDID was running as when the list
arrived, and a simulator rebooted since (erased or not) is a new instance it
will not decrypt until the server checks it again. The first version bound only
the UDID, and an independent review found the gap: erase from Simulator.app,
reboot inside the 15s refresh, and the simulator came back trusted with an
empty TrustStore. The re-check happens on the simulator's first passed-through
connection (`on_passthrough`), which also covers every boot path, in quern or
out, without the server having to see the boot. What remains is the time
between the server reading a TrustStore and the addon binding the result --
an erase and reboot inside that window would be bound as trusted. It is the
length of one `ps` call, not a polling interval.

Passthrough is only safe if it is visible, because zero HTTPS flows from a
simulator reads exactly like an app making no requests. So it is reported
where the caller looks: `simulator_tls` on `proxy_status` and the
`set_local_capture` response, and `simulator_tls_note` on any flow result
filtered to a passed-through simulator -- on the empty result most of all,
except one filtered to `scheme: "http"`, which the proxy sees either way, so
its absence is an answer (#850) --
and on `start_capture_session`, where it arrives before anything is captured.

Two surfaces cannot use the helper and are handled in kind. `quern
enable-local-capture` writes `config.json` in one process and the lifespan
starts routing from it in another, so it runs the same preflight in-process --
a `DeviceController` needs no server. Since #354 it no longer refuses: it
installs when `auto_install_cert` says to, and otherwise names the simulators
whose TLS will be passed through and how to change that, because the terminal
is the only report that person gets. Server startup cannot refuse at all: the decision was made in an
earlier process and failing to boot over one device's certificate is worse than
the state it prevents, so it warns, and installs when `auto_install_cert` says
to.

**Starting a capture of one simulator is gated too** (#414). A recording with
flows, a capture session with `simulator_udid`, or session capture for one
simulator (`add_session_capture`, #558) asks that simulator whether
it trusts the CA before saying started -- under local capture, where it would
otherwise be passed through and record nothing, and under the system proxy,
where every request from it would fail. `sim_tls.ensure_capturable` holds it.
It installs when `auto_install_cert` says to, refuses with 428 otherwise unless
the caller passes `allow_passthrough`, and answers 500 for a failed install, as
`_ensure_ca_is_trusted` does. It is a second implementation rather than a call
to that helper because it decides about one simulator, not every booted one,
and reports what the addon confirmed for it -- which is why it is named here:
a change to one must be weighed against the other. `skip_cert_check` is
deprecated, and no longer decrypts a simulator known not to trust the CA.
Because the check may install a CA, whatever the start would refuse anyway --
a relative `output_dir`, a directory that holds a recording, a simulator
already being filmed -- is refused before it (`RecordingManager.check_start`).
A start refused after the check installed a CA for a recording that never ran.

**`auto_install_cert` means the same thing at all five.** A setting honoured in
four of five places is worse than one honoured nowhere: it works until the day
the user takes the fifth path. What it does not buy is a failed install
succeeding -- that is reported everywhere, because enabling capture that cannot
work is the state all of this exists to prevent.

**A trust record is not trust.** `is_cert_installed` always asks the device;
there is no cache in front of it, and the `verify` parameter is gone. The cache
it replaced saved 0.11 ms and cost an hour in which an erased simulator went on
reporting `cert_installed: true`. A reader may report the record *as* the
record -- `/proxy/cert/status` does, and says so -- but rendering it as current
fact is the defect. `cert_trust_stale` in `proxy_status` is how a contradicted
record is reported without the stored field disagreeing with the file.

`update_cert_state` merges per field: **omission preserves, naming overwrites
even with None.** So a caller writes what it actually learned, never a whole
`model_dump()` -- naming a field is how you clear it, and a verification that
dumps the model erases the fields it has no opinion about.

That is the repo's rule for every partial update, not just this one. A
Pydantic model with defaults cannot tell "not given" from "given as the
default", so read what was named from `model_fields_set` (or dump with
`exclude_unset`). `update_mock` broke it: a body-only update reset the status
code and headers to the spec's defaults (#574, fixed in #578).

**A session proxy only ever captures simulators** (#558). Session capture names
processes, and a process name matches any executable path on the Mac, so a
client's name could otherwise route the owner's own apps through a decrypting
proxy. The mirror of the trusted-list rule above: whatever cannot be shown to
be a simulator's -- including "could not tell" -- is passed through.

`auto_install_cert` in `~/.quern/config.json` answers the question once. It is
surfaced in `proxy_status` and in the menu-bar app's Settings pane on purpose:
a silent, persistent CA-install policy would be worse than the failure it
prevents. Anything other than a literal boolean reads as unset, on both sides
-- a typo should mean "ask me", never consent.

## Verifying, reviewing, and mutation testing

Three rules, each of which exists because skipping it cost a release cycle.

### Live-test before opening a PR

A green suite says the tests agree with the code. It does not say the thing
works. Every expensive find in the 0.18.0 cycle came from running the software,
and none of them would have been caught by any test that existed or that anyone
would have thought to write:

- The beta channel offered every tarball user a **downgrade** to a release three
  minor versions old, and pinned them there. Found by resolving the channel
  against the real GitHub API after the release was cut.
- WDA's `/source` took **7.52s** on an iPhone 11 against a 6s budget, and the
  response to a timeout is to destroy the runner — so one second of latency made
  a physical device unautomatable. Found by timing the call. Three plausible
  theories (USB re-enumeration, tunnel rotation, a broken WDA) were each
  disproved by measurement first.
- The `am start` failure markers were taken from an issue report and were
  **wrong**: the spelling they used never appears on Android 10, and one was
  unanchored enough to match a URL. Found by running it against a real device.

So: exercise the actual path on the actual hardware, with an isolated
`QUERN_STATE_DIR`, before the PR. Prove the failure exists before the fix and is
gone after. If that is impossible, say so in the PR rather than leaving the
reader to assume it was done.

**An isolated `QUERN_STATE_DIR` does not isolate ports.** A test server on
the default port (9110) meets the daemon of whoever is at the keyboard. Since
#405 `quern start` leaves a working quern alone and moves to the next free
port, but a wedged one is still killed as stale, and a branch from before the
fix kills either. Pass `--port` and `--proxy-port`.

**For the CLI there is a script.** `scripts/cli-live-test.sh [ref]` runs every
command for real in a sandbox -- its own `HOME` and state, `brew`, `pipx`,
`defaults`, `sudo` and friends stubbed, ports 9197/9198 -- and checks what each
one did, not only its exit code; it fails if anything outside the sandbox
changed or the developer's own server lost its pid. It sees no devices --
`xcrun` and `adb` are stubbed -- and runs offline after setup. Run it before any PR that
touches `server/lifecycle/`, `server/__main__.py` or the CLI in
`server/main.py`, which the suite covers worst (#406). It writes a normalised
transcript named by commit, so a refactor is checked by diffing a run of
`main` against a run of the branch. It tests committed work, and takes a few
minutes -- most of it `setup` building a venv, about one with a warm pip
cache. It is mutation-tested: ten deliberate CLI breakages, each caught.

### Mutation-test, and never restore with `git checkout`

A test that passes against the bug is worse than no test, and this repo ships
them regularly — several commits exist only to fix tests that were green against
the defect they named. Mutating the fix and watching the test fail is the only
cheap proof.

**Restore from a copy, not from git.** `git checkout -- <path>` restores to HEAD
and silently deletes uncommitted work in that path. It happened twice in one
session, each time destroying a fix that had just been written:

```sh
tmp=$(mktemp -d); git archive --format=tar HEAD | tar -x -C "$tmp"
# run the suite from inside $tmp with this checkout's .venv/bin/python
```

**`HEAD` is the commit you are standing on, which on a fix branch is the
fix.** This line used to say only `HEAD`, and following it literally on
`fix/296-...` extracted the *fixed* source, ran the new tests against it, and
reported 5/5 green — read as "these tests do not detect the bug" when the truth
was "this copy does not contain the bug". It cost a round of disbelief before a
review agent reproduced the same false reading from the same line.

To mutate *against the pre-fix state*, take the branch point rather than
counting commits back:

```sh
base=$(git merge-base origin/main HEAD)
tmp=$(mktemp -d); git archive --format=tar "$base" | tar -x -C "$tmp"
```

`HEAD~1` is **not** it, except by luck. The first version of this very
paragraph said `HEAD~1`, and CodeRabbit pointed out on the PR carrying it that
the branch had two commits by then — so `HEAD~1` was the fix commit and the
advice reproduced the bug it was written to prevent. Third time the same
mistake was made in one change, which is the argument for a form that does not
depend on how many commits you happen to have.

So assert the copy is what you think before believing a green run — grep the
extract for a symbol the fix introduced and stop if it is there. A mutation
harness that cannot tell "the bug is absent" from "the test is blind" is the
same can't-fail check this file warns about, aimed at the check itself.

Clear `__pycache__` between mutations: a same-size swap can leave stale bytecode,
and the false result reads as "my fix does not work" while the source in front of
you says otherwise.

And note the archive root wins over cwd. `tests/__init__.py` exists, so pytest
puts the extract's root on `sys.path` ahead of the directory you launched from
— which is what makes this recipe work at all. It does **not** hold for a
script run by path: `python /abs/path/script.py` puts the *script's* directory
at `sys.path[0]`, and the editable install then resolves `server` to the
primary checkout rather than to the tree you meant.

### Agent review runs in a worktree

Launch any review agent that mutates code with `isolation: "worktree"`. A shared
tree means two mutating agents cannot run at once, a mutating agent invalidates
anything else being measured at the same time, and the agent is handed
`git checkout` on a tree that may hold uncommitted work. Warning it off in the
prompt is a workaround for shared state, not a safeguard.

A worktree has no `.venv`, and does not need one: run with cwd inside it and the
main checkout's venv imports `server` from the worktree, because cwd precedes
site-packages on `sys.path`. Measured — 103 tests in 1.9s, and the TS-parsing
tests work because they read `mcp/src/*.ts` rather than `node_modules`. The
exception is a test that starts a *separate* pytest, below.

It isolates **source only**. `~/.quern`, `~/.local/bin/quern`, MCP registrations
and the Swift build cache under `CONFIG_DIR/bin` are shared from every checkout,
so an agent that runs the app rather than the tests still needs
`QUERN_STATE_DIR` and usually a sandboxed `HOME`.

`QUERN_STATE_DIR` redirects `~/.quern` and **not** `~/.mitmproxy`. The proxy CA
is shared from every checkout, which cuts both ways: live-testing capture from
a worktree works against an already-trusted simulator without installing a
second root CA, and a worktree cannot be assumed to have a CA of its own.

**The media suite runs `--no-parallel`, and that is not caution.** CI runners
are VMs where VideoToolbox falls back to software encoding, and 72 tests at
once on three cores made every real-time deadline in the suite miss. The
failures read as corruption rather than contention -- the tell was a
diagnostic message naming a timeout, not the assertion that fired. Keep the
flag, and suspect contention before correctness when a timing test fails only
on CI.

Nor does it isolate the **SwiftPM build lock**. A `swift test` that is killed
can leave `swift-test` and `swiftpm-testing-helper` processes holding the lock
on a shared `--scratch-path`, and the next run then blocks for its full 600s
timeout -- which looks exactly like the hang you were trying to fix. Before
believing a Swift hang:

```sh
pgrep -fl "swift-test|swiftpm-testing-helper"
```

**`git worktree remove` can half-succeed, and only its exit code says so.** It
deregisters the worktree, deletes most of the tree, and then refuses a
directory something else has written into -- a Finder `.DS_Store` is enough.
What is left is files with no git record of them: `git worktree list` shows the
worktree gone and `git worktree prune` finds nothing to do, because there is
nothing left to prune. Measured once at 85 files and 6.7MB. So check the
directory, not the registration:

```sh
git worktree remove --force "$d"; [ -d "$d" ] && echo "STILL THERE: $d"
```

That only helps the session doing the removing. To audit afterwards -- or when
someone else removed it and nobody saw the exit code -- the three checks
disagree, which is the point:

```sh
git worktree list                 # the registration
ls -A .claude/worktrees/          # the directory
ls -A .git/worktrees/             # git's admin dirs, one per live worktree
```

A `.DS_Store` in the *parent* is harmless; the hazard needs one inside the tree
being removed. Expect them either way -- Finder writes them wherever anyone
looks, so the trigger is ambient rather than unlucky.

**None of those find a `git archive` copy.** Mutation testing works from
extracted tarballs, which are not worktrees and never appear in any of the
three. A cleanup sweep that reports "none of the worktrees are mine" can be
true and incomplete at the same time; scratch copies want their own pass.

**Nor do they find a process the removed tree left running.** Deleting a
worktree does not stop what it started, and a `mitmdump` outlives its tree
happily: one was found here still serving an addon from
`quern-dev69-274-.../server/proxy/addon.py` **two days** after that directory
ceased to exist, holding port 9301. Nothing in `worktree list`, the directory
listing, `.git/worktrees/`, or a `quern-scratch` pass can see it, and it
occupies a port a later session may pick.

```sh
pgrep -fl "mitmdump|swift-test|swiftpm-testing-helper"
lsof -a -p <pid> -d cwd -Fn          # the process's cwd
```

A process whose **cwd no longer exists** is a strong orphan signal on its own,
and it catches shell loops, which have no `-s <addon>` path to check. Two
lessons came out of the same find, both worth more than the cleanup:

- **A running process is not evidence of a live session.** A listening port
  feels like stronger proof than a stale directory name because it is present
  tense; it is the same creation-time hint with a PID attached. Reading one as a
  live peer led to deferring to a session that had ended days earlier. Ask
  `ListAgents`, which is the only signal about *now*.
- **A monitor must not treat "I don't know" as "not yet".** A second orphan was
  a poll loop watching two PRs, using `gh pr view` with no `--repo` — so it
  resolved the repository from a cwd that cleanup had deleted underneath it.
  Every query failed, every failure counted as "still open", and the loop could
  never conclude: ~1,500 iterations over two days for PRs that had merged.
  **Removing the worktree is what made it immortal.** So always pass `--repo`
  rather than depending on cwd, and count consecutive failures and exit
  non-zero — a monitor that dies complaining beats one that never returns. The
  same rule as "a failed check must never read as a passing one", one level up.

And keep the sweep narrow. Globbing `quern-*` under `/tmp` returns log files,
`QUERN_STATE_DIR` directories and stray markdown, which reads as a pile of
findings and is an artefact of the question. The one that answers it is "a
directory with `server/` and `tests/` and no registration".

**A test that starts its own pytest imports the primary checkout's `server`.**
Run from inside a worktree, cwd precedes site-packages, so the suite itself
imports the worktree's code without help. But `tests/test_hardware_guard.py`
starts sub-sessions with pytester's `runpytest_subprocess`, whose cwd is a
temporary directory: there `server` resolves through the editable install, to
the primary checkout -- while the `conftest.py` it loads is the worktree's.
Measured on `fix/214-node-check`: 20 failures, `module 'server.lifecycle.node_env'
has no attribute 'node_for_clients'`, because the branch's conftest stubbed a
function `main` did not have yet; all 20 passed with `PYTHONPATH=$PWD`. It
reads as a broken branch and is a broken import, and CI, which runs one
checkout, never sees it.

So `PYTHONPATH=$PWD` is not redundant: it is what makes those sub-sessions test
the tree in front of you. Use it for full-suite runs from a worktree, and pass it
to review agents. On a branch that changes nothing the conftest names, the two
trees agree and it makes no difference -- which is why it looked unnecessary.

### Naming a worktree

`~/Dev/quern-<session>-<what>` for worktrees, `~/Dev/quern-scratch/<session>-<what>/`
for mutation copies. The reasoning, and how to move or sweep them, is in
[`.claude/skills/quern-worktrees/SKILL.md`](.claude/skills/quern-worktrees/SKILL.md)
-- read it before creating, moving or deleting one.

Give reviewers the failure mode to hunt, not just the diff. The briefs that found
real defects named this repo's habit — tests that pass for the wrong reason — and
listed concrete recent examples to calibrate against.

### The primary checkout stays on `main`

`/Volumes/Home/jham/Dev/quern` is the venv host and the reference tree. Branch
work happens in worktrees -- there are usually a dozen -- and the primary is
not one of them. Several sessions share this machine, and whoever checks a
branch out there silently changes the ground under everyone else.

The reason is not tidiness. `~/.local/bin/quern` is
`exec <primary>/.venv/bin/python -m server "$@"`, and `-m` puts the *caller's*
cwd ahead of the editable install on `sys.path`. So resolution follows the
directory you are standing in:

```text
from /tmp                 -> <primary>/server/__init__.py
from ~/Dev/quern-hid      -> ~/Dev/quern-hid/server/__init__.py
```

Two things follow, and they pull in opposite directions.

**The primary is what `quern` means when you are not standing in a worktree**,
which is where a person invokes it from -- their own terminal, their own
daemon. A branch left checked out there is running on their machine, as the
command they type and the server they have up. That is the state to avoid.

**A worktree needs no exception for live-testing.** `cd <worktree> && quern
start -f` runs *that* worktree's server on the primary's venv, no venv of its
own. So "live-test before opening a PR" is satisfied without ever moving the
primary, which is the objection this rule otherwise invites.

**And the same command in two directories runs different code, with nothing
to say so.** `quern status` from a worktree and from `~` are not the same
program. That is this project's recurring shape -- working and broken look
identical -- so when a result surprises you, check where you are standing
before you believe it.

The corollary for anything that is *not* source: a worktree isolates the tree
and nothing else, so `~/.quern`, `~/.local/bin/quern` and the MCP
registrations are still shared. See the worktree notes above.

### A pull request tests one Python version, main tests them all

The macOS runners are the scarce part of CI: the free plan runs about five at
once, shared by every run, and a full matrix is one job per supported Python.
So a PR into `main` tests on one version, picked from its head commit: the same
commit always draws the same version, and successive pushes move through the
list. A push to `main`, and a PR into a `stabilize/` branch, runs every
version. A failure on a version a PR did not draw shows up on `main`'s run
after the merge. When a PR is about a version (adding one to the list, say),
run every version on it before merging: `gh workflow run CI --ref <branch>`
reports on the same commit, so `merge-pr.sh` sees it. The job log's first step says which version it drew
(`versions` in `.github/workflows/ci.yml`, where the list lives). A new push to
a PR also cancels that PR's run still in progress.

### The Linux job is a backstop, not a readiness signal

CI runs the suite on `ubuntu-latest` as well as macOS. Two things to know, and
the full reasoning is in the job's own comment in `.github/workflows/ci.yml`
and in [`docs/linux-support-plan.md`](docs/linux-support-plan.md).

**It catches tests that reach the real machine.** The first Linux run failed 44,
and 41 were one bug: `list_devices` caught `DeviceError` but not the `OSError` a
missing binary actually raises. On a Mac those tests shelled out to a real
`xcrun`, got a list their fake UDID was not in, and passed regardless — the
house habit, caught by a runner that simply does not have the tool. When this
job goes red it is usually right, and usually about a macOS assumption that has
just entered shared code. Fix the assumption. A platform skip is correct only
when the thing under test is genuinely macOS-only; `tests/test_release_source.py`
holds the one precedent and states the bar.

**Green does not mean quern runs on Linux.** Most of the suite mocks its
subprocesses, so a pass says the Python is portable, not the product. The server
has never been started on Linux. Do not cite a green matrix as evidence the port
works.

## Where the API is documented

Deliberately not restated here. [`docs/api-reference.md`](docs/api-reference.md)
is the reference, and `tests/test_readme_sync.py` checks it against the routes
and MCP tools actually registered — a hand-maintained summary in a third file
would drift silently, with nothing to catch it.
