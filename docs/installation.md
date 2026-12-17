# Installing Quern

The one-line install in the [README](../README.md#install) covers most people. This page has the rest: what setup installs besides the server, how to install by hand or without a terminal, and how to remove it all again.

## What the installer does

This downloads the latest release to `~/.local/share/quern`, creates a virtualenv, installs dependencies, checks system tools, registers the MCP server with Claude Code, installs a Claude Code pre-commit checklist hook (see below), and adds `quern` to `~/.local/bin` on your PATH.

**After this, run `quern` from anywhere** — you do not need to be in the install directory, and you do not need to know where it is. Everything below is written that way. If your shell reports `command not found: quern` in the session you installed from, run `rehash` (zsh) or open a new terminal: the shell caches where commands live and does not notice a new one appearing.

### Without Xcode

Setup works on a Mac without Xcode. On Apple Silicon it works without the Command Line Tools too: Homebrew installs what setup asks of it from prebuilt bottles. On an Intel Mac Homebrew needs them, so install them first with `xcode-select --install`: Homebrew no longer builds new prebuilt packages for Intel, so many dependencies build from source there. Expect setup to take much longer -- libimobiledevice alone took about 22 minutes on a 2018 MacBook Pro -- and setup says so before its first install and waits for each build rather than giving up on it (#757). It skips what needs Xcode -- iOS simulators, and the simulator certificate. Screen Mirror and recorded video don't need the developer tools on a release install: it ships both pre-built, signed and notarized, and setup installs them. A git checkout builds them from source, so there they need the Command Line Tools. It still sets up what a physical iPhone needs: pymobiledevice3 and its `tunneld` LaunchDaemon, which asks for your password. An iPhone on iOS 27 or later is then read, tapped, typed into, screenshotted, and has apps installed, launched and stopped, all without Xcode.

For each iPhone plugged in over USB, setup then checks three things, and says what to do about each:

- **Trust:** whether the phone trusts this Mac. If not, unlock it and tap **Trust** when it asks.
- **Developer Mode** (iOS 16 and later): in Settings > Privacy & Security > Developer Mode. iOS hides the switch until a developer tool asks for it, so setup offers to show it. Turning it on restarts the phone.
- **The developer disk image:** taps, typing and app control need it; screen reads and screenshots do not. Xcode mounts it when it first meets a phone, and on iOS 27 it stays mounted across restarts. With no Xcode, setup offers to mount it with pymobiledevice3, which downloads Apple's image from its GitHub repository and has Apple's signing server personalize it for the phone.

`quern doctor` reports the same three for any phone plugged in later, and `quern doctor --fix` mounts a missing image and shows the Developer Mode switch. A phone with no image is not stuck until then: the first tap, typing or app call that needs it mounts it, which took about 2 s on an iPhone 11.

### Pre-commit checklist hook

Setup also installs a Claude Code `PreToolUse` hook into `~/.claude/settings.json` that surfaces a short checklist whenever an agent runs `git commit` in a project that uses Quern (signaled by a `.quern/knowledge/` directory at the project root). The reminder covers KB drift, landmark verification, and other discipline that's easy to forget when committing app or KB changes. It stays silent in projects that don't use Quern.

To re-install or refresh the hook (for example after updating Quern), run `quern install-precommit-hook`. To disable it, remove the matching entry from `~/.claude/settings.json` under `hooks.PreToolUse`.

## Manual install

Download the latest release tarball from [GitHub Releases](https://github.com/quern-dev/quern/releases/latest), then:

```bash
mkdir -p ~/.local/share
tar -xzf quern-*.tar.gz -C ~/.local/share
mv ~/.local/share/quern-* ~/.local/share/quern
cd ~/.local/share/quern
./quern setup
./quern mcp-install
```

`./quern` here because you are standing in the extracted directory and there is
nothing on your PATH yet. Setup is what puts `quern` there; afterwards, run it
from anywhere as `quern`.

This install never contacts quern.dev: the tarball comes from GitHub. To keep
it that way, run `quern set-usage-counts off` after setup, and update checks
ask GitHub directly too. See [Update checks](updates.md#update-checks).

## Unattended setup

```bash
quern setup -y
quern setup --yes          # the same thing, spelled out
```

`-y` (or `--yes`) answers setup's prompts with their default instead of asking,
for a provisioning script, a Dockerfile, or anything else with no terminal.

Without it and with no terminal to ask on, setup still completes the install
itself — the virtualenv, the dependencies, the MCP wrapper and the `quern`
command — and declines the optional extras it would otherwise have asked about,
listing them at the end.

Five prompts are not covered by `-y`, and are listed at the end of the run:

| Prompt | Why `-y` leaves it |
|---|---|
| Install the capture CA into booted simulators | A certificate authority outlives the session that wanted it and has to be removed deliberately. Answer it once with `quern set-auto-install-cert`. |
| Install the tunneld LaunchDaemon | Runs as root at boot and survives reboots. Needs sudo. |
| `sudo pipx install --global pymobiledevice3` | Writes outside your home directory. Needs sudo. |
| Disable the macOS crash reporter dialog | A user-wide setting that `quern uninstall` does not put back. |
| Open the Xcode Command Line Tools installer | Hands off to a macOS dialog someone has to click. |

Three of those need a sudo password or a click that no flag can supply, so
answering yes on your behalf would leave the run waiting on something that
never comes. The other two outlive Quern itself.

## When Homebrew removes the venv's Python

Quern's venv runs on the Python it was built with. Homebrew removes a Python
that was installed only as another formula's dependency when `brew autoremove`
runs after a minor-version bump, and the venv stops working with it.

`quern` then says so on every command and names the interpreter that is gone:

```text
quern: the Python this install's venv was built on is missing: /opt/homebrew/opt/python@3.13/bin/python3.13
       (a package manager upgrade probably removed it).
       Run 'quern setup' to rebuild the venv.
```

`quern setup` still runs in that state and rebuilds the venv on a Python that
exists. A `quern` command installed by 0.28.0 or earlier runs the venv's Python
directly, so it fails with "No such file or directory" instead, and `quern
setup` with it. Run setup by its path once, `<install>/quern setup` (where
`<install>` is the folder Quern is installed in), and it replaces that command
with the one that copes. That runs `python3`, so if yours is older than 3.11
(macOS's own is 3.9), name a supported one instead:

```sh
PYTHONPATH=<install> python3.13 -P -m server setup
```

To stop it happening, setup checks whether Homebrew keeps the venv's Python,
and offers to mark it installed on request, which `brew autoremove` leaves
alone. You can do the same by hand, naming the formula setup reports on its
"Venv Python" line. That is the Python the venv runs on now, which after a
rebuild is not the one the message above named:

```sh
brew tab --installed-on-request python@3.14
```

## Uninstall

```bash
quern uninstall
```

Removes Homebrew packages, pipx packages, MCP registrations, the wrapper script, and the virtualenv. It also takes quern's two entries out of Claude Code's `~/.claude/settings.json`: the pre-commit checklist hook and the `mcp__quern-debug` rule `quern grant-full-perms` adds. Everything else in that file stays. Only removes packages that were installed by `quern setup` — pre-existing tools (like Node.js) are left untouched. The source code directory and quern's state directory (`~/.quern`: config, logs, the API key and the checklist script) are kept; the command prints how to remove each.
