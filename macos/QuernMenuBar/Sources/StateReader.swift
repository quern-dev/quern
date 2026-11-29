// Reads Quern's on-disk state from ~/.quern and notifies on change.
//
// The menu bar deliberately uses the unauthenticated JSON files as its
// source of truth (no bearer token / HTTP needed):
//   • state.json        — written while the daemon runs, deleted on stop
//   • update-info.json   — the cached "update available" hint (24h refresh)
//   • active-device.json — the active device UDID and name
//   • config.json        — user preferences; the update channel lives here
//   • mcp-clients.json   — MCP clients whose registration will not start Quern
//   • pending-tool-upgrades.json — required tool upgrades an update could not
//                          finish, such as one needing sudo with no terminal (#725)
//
// Field names mirror what the server writes. That is checked, not asserted:
// tests/test_menubar_state_sync.py pins every key read here against the module
// that writes it. A rename is otherwise silent -- the key is absent, the read
// gives nil, and the menu says the daemon is stopped for good.

import Foundation

struct ServerState {
    var running = false
    var pid: Int?
    var host: String?
    var port: Int?
    var proxyEnabled = false
    var proxyStatus: String?
    var proxyPort: Int?
    var startedAt: Date?
}

struct ProxyPolicy {
    var autoInstallCert = false
}

/// How quern drives an iPhone (#664): "coredevice", without WebDriverAgent,
/// unless config.json says "wda" -- the server's rule in `get_device_ui_reader`.
struct IphoneControl {
    var reader = "coredevice"
}

struct UpdateInfo {
    var updateAvailable = false
    var currentVersion: String?
    var latestVersion: String?
    var message: String?
    var channel: String?
    /// Whether quern checks for updates on its own.
    ///
    /// Defaults to true, matching the server: this is the "check
    /// automatically" box and it starts ticked. It governs the automatic check
    /// alone -- Check for Updates… keeps working when it is off.
    var autoCheck = true
    /// Whether update checks go through quern.dev, which counts them, or to
    /// GitHub directly. Defaults to true, matching `get_usage_counts`.
    var usageCounts = true
}

struct ActiveDevice {
    var udid: String?
    var name: String?
    /// DeviceType from server/models.py: "simulator", "device",
    /// "android_emulator", "android_device". Absent when the server has not
    /// cached a type for this UDID, or when it predates the field.
    var kind: String?
}

/// One MCP client that cannot start Quern's MCP server, and why (#214).
struct McpClientProblem: Equatable {
    var client: String      // a display name: "Claude Desktop", "Claude Code (/src/app)"
    var reason: String
    var fix: String
    /// Whether `quern mcp-install` fixes it. A Claude Code project entry it
    /// does not, so that fix is spelled out instead.
    var fixable = true
    /// Kept from an earlier pass that could look, through one that could not
    /// (a config caught mid-rewrite). Still shown; never a reason to interrupt.
    var carried = false
}

/// What the server last found about the MCP clients it is registered with.
///
/// The app cannot run the checks itself -- they run each client's node -- so
/// the server writes the answer (at start, every ten minutes, and after
/// `mcp-install`, `doctor` and an update), and only failures it can know are
/// in it: plain `node` and a wrapper choose their own node, and a check that
/// could not be made is not a finding.
struct McpClientHealth: Equatable {
    var problems: [McpClientProblem] = []
    /// Clients `quern mcp-install` can fix. A Claude Code project entry is not
    /// among them: that command writes only the user-wide entry.
    var fixClients: [String] = []
    var checkedAt: Date?
}

/// A required tool upgrade an update could not finish (#725): below quern's
/// minimum, and either needing sudo with no terminal to ask on, or still
/// behind after it ran.
struct PendingTool: Equatable {
    var name: String
    var current: String?
    var floor: String?
    var command: [String] = []
    var needsRoot = false
}

struct QuernSnapshot {
    var server = ServerState()
    var update = UpdateInfo()
    var device = ActiveDevice()
    var proxy = ProxyPolicy()
    var iphone = IphoneControl()
    var mcpClients = McpClientHealth()
    var pendingTools: [PendingTool] = []
}

final class StateReader {
    static let quernDir = stateDir()

    /// Where quern keeps its state, by the CLI's own rule (`CONFIG_DIR` in
    /// server/config.py): `QUERN_STATE_DIR` when set and non-empty, else
    /// ~/.quern.
    ///
    /// It has to be the CLI's rule because every write this app makes is a
    /// `quern set-...` child, and the child inherits this environment. The app
    /// used to read a fixed ~/.quern regardless (#721): launched from a shell
    /// that had exported a scratch QUERN_STATE_DIR, each channel click wrote
    /// the scratch config.json, exited 0, and the next poll read the real one
    /// and put the picker back. A relaunch from the Dock "fixed" it.
    static func stateDir(
        environment: [String: String] = ProcessInfo.processInfo.environment,
        home: URL = FileManager.default.homeDirectoryForCurrentUser
    ) -> URL {
        if let dir = environment["QUERN_STATE_DIR"], !dir.isEmpty {
            return URL(fileURLWithPath: dir, isDirectory: true)
        }
        return home.appendingPathComponent(".quern", isDirectory: true)
    }

    /// Called on the main thread whenever a fresh snapshot is read.
    var onChange: ((QuernSnapshot) -> Void)?

    private(set) var snapshot = QuernSnapshot()
    private var timer: Timer?
    private var dirSource: DispatchSourceFileSystemObject?
    private var dirFD: Int32 = -1

    func start() {
        refresh()
        // Backbone: a steady poll so we never miss a transition even if the
        // directory watcher misfires.
        timer = Timer.scheduledTimer(withTimeInterval: 3.0, repeats: true) { [weak self] _ in
            self?.refresh()
        }
        watchDirectory()
    }

    func stop() {
        timer?.invalidate()
        timer = nil
        dirSource?.cancel()
        dirSource = nil
    }

    // MARK: - Directory watch (responsiveness on top of the poll)

    private func watchDirectory() {
        let path = Self.quernDir.path
        dirFD = open(path, O_EVTONLY)
        guard dirFD >= 0 else { return }
        let source = DispatchSource.makeFileSystemObjectSource(
            fileDescriptor: dirFD,
            eventMask: [.write, .rename, .delete],
            queue: .main
        )
        source.setEventHandler { [weak self] in self?.refresh() }
        source.setCancelHandler { [weak self] in
            if let fd = self?.dirFD, fd >= 0 { close(fd) }
            self?.dirFD = -1
        }
        source.resume()
        dirSource = source
    }

    // MARK: - Reading

    func refresh() {
        var snap = QuernSnapshot()
        snap.server = Self.readServerState()
        snap.update = Self.readUpdateInfo()
        snap.device = Self.readActiveDevice()
        snap.proxy = ProxyPolicy(autoInstallCert: Self.readAutoInstallCert())
        snap.iphone = IphoneControl(reader: Self.readDeviceReader())
        snap.mcpClients = Self.readMcpClients()
        snap.pendingTools = Self.readPendingTools()
        snapshot = snap
        onChange?(snap)
    }

    private static func json(_ name: String) -> [String: Any]? {
        let url = quernDir.appendingPathComponent(name)
        guard let data = try? Data(contentsOf: url),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
        else { return nil }
        return obj
    }

    private static func readServerState() -> ServerState {
        var s = ServerState()
        guard let d = json("state.json") else { return s }
        s.pid = d["pid"] as? Int
        s.host = d["server_host"] as? String
        s.port = d["server_port"] as? Int
        s.proxyEnabled = d["proxy_enabled"] as? Bool ?? false
        s.proxyStatus = d["proxy_status"] as? String
        s.proxyPort = d["proxy_port"] as? Int
        if let started = d["started_at"] as? String {
            s.startedAt = Self.parseISO8601(started)
        }
        // state.json exists only while the daemon is up, but a stale file can
        // linger after a crash — confirm the PID is actually alive, and that
        // it is still the *same* process.
        if let pid = s.pid, pid > 0 {
            let alive = (kill(pid_t(pid), 0) == 0) || (errno == EPERM)
            s.running = alive && Self.pidPlausiblyOurs(pid_t(pid), startedAt: s.startedAt)
        }
        return s
    }

    /// Whether `pid` can still be the process that wrote this state.
    ///
    /// `kill(pid, 0)` only says some process holds that number. After a hard
    /// power-off the state file survives, and on the next boot the number
    /// belongs to something unrelated — at which point the menu says "Quern is
    /// running" with an uptime computed from a timestamp that describes a
    /// different process entirely. That used to only mis-colour an icon. It now
    /// decides whether the daemon gets started at all, so a false positive
    /// means no server and nothing saying why.
    ///
    /// The test is that a process cannot have started *after* the state
    /// describing it was written. Slack is one-directional and small: `pid`
    /// starting before `started_at` is normal, since the server records the
    /// time once it is up.
    private static func pidPlausiblyOurs(_ pid: pid_t, startedAt: Date?) -> Bool {
        // No recorded start time is "could not ask", not "failed" — fall back
        // to liveness rather than declaring a running server stopped.
        guard let startedAt, let launched = processStartTime(pid) else { return true }
        return launched <= startedAt.addingTimeInterval(60)
    }

    /// Wall-clock start time of `pid`, or nil if it cannot be read.
    private static func processStartTime(_ pid: pid_t) -> Date? {
        var info = kinfo_proc()
        var size = MemoryLayout<kinfo_proc>.stride
        var mib: [Int32] = [CTL_KERN, KERN_PROC, KERN_PROC_PID, pid]
        let ok = mib.withUnsafeMutableBufferPointer { buf in
            sysctl(buf.baseAddress, u_int(buf.count), &info, &size, nil, 0) == 0
        }
        // size == 0 means the pid vanished between the liveness check and here.
        guard ok, size > 0 else { return nil }
        let tv = info.kp_proc.p_starttime
        return Date(timeIntervalSince1970: Double(tv.tv_sec) + Double(tv.tv_usec) / 1_000_000)
    }


    /// Parse an ISO-8601 timestamp with or without fractional seconds.
    ///
    /// A bare `ISO8601DateFormatter()` rejects fractional seconds, and quern
    /// writes them: `2026-09-09T00:21:34.042778+00:00`. So `startedAt` was
    /// always nil and uptime silently never appeared — the menu header already
    /// asked for it. Enabling `.withFractionalSeconds` alone would invert the
    /// bug, since that variant rejects timestamps *without* them, so both are
    /// tried.
    static func parseISO8601(_ value: String) -> Date? {
        let withFraction = ISO8601DateFormatter()
        withFraction.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let d = withFraction.date(from: value) { return d }
        let plain = ISO8601DateFormatter()
        plain.formatOptions = [.withInternetDateTime]
        return plain.date(from: value)
    }

    private static func readUpdateInfo() -> UpdateInfo {
        var u = UpdateInfo()
        u.channel = readChannel()
        u.autoCheck = readAutoCheck()
        u.usageCounts = readUsageCounts()
        guard let d = json("update-info.json") else { return u }
        u.updateAvailable = d["update_available"] as? Bool ?? false
        u.currentVersion = d["current_version"] as? String
        u.latestVersion = d["latest_version"] as? String
        u.message = d["message"] as? String
        return u
    }

    /// The update channel, read from config.json — where the server keeps it.
    ///
    /// Not from update-info.json, which only caches the *result* of a check.
    /// That file is deleted when the channel changes (the cached verdict was
    /// measured against the old channel's pointer branch and would be wrong
    /// for a day), so reading the channel from it showed the default right
    /// after a switch — exactly when the user was looking.
    ///
    /// Mirrors `get_update_channel()`: an unrecognised value falls back to the
    /// default rather than being displayed, so a hand-edited typo in
    /// config.json cannot put the picker in a state the user can't get out of.
    static let validChannels = ["stable", "beta"]
    static let defaultChannel = "stable"

    /// Whether Quern installs the mitmproxy CA by itself when capture needs
    /// it. Read from config.json rather than the server, so it is correct
    /// even when the daemon is stopped -- the same reason the channel is.
    ///
    /// Anything other than a real boolean reads as off. A malformed config
    /// should mean "ask me", never consent to installing a root CA.
    /// The automatic update check, read from config.json where the server
    /// keeps it. Not from update-info.json, which caches only a check's result.
    ///
    /// Note the asymmetry with `readAutoInstallCert` below, which insists on a
    /// literal `true`. Here only a literal `false` turns it off, because that
    /// is the rule the server applies (`is not False` in server/config.py) and
    /// the two must not disagree -- a config the app showed as unticked while
    /// the server kept checking would be worse than either behaviour alone.
    /// The defaults differ for the same reason the rules do: the cost of
    /// guessing wrong there is a root CA installed without consent, and here it
    /// is one HTTPS request a day.
    private static func readAutoCheck() -> Bool {
        autoCheck(from: json("config.json")?["update_check"])
    }

    /// The rule, separated from the file so it can be tested.
    ///
    /// It has to match `get_update_check` in server/config.py exactly. A config
    /// the app showed as unticked while the server carried on checking is worse
    /// than either behaviour on its own, and nothing else would catch the two
    /// drifting apart.
    static func autoCheck(from raw: Any?) -> Bool {
        guard let raw else { return true }
        // A literal JSON `false`, not merely something falsy. JSONSerialization
        // hands back NSNumber for both booleans and numbers, and `as? Bool`
        // accepts a numeric 0 -- so without this check a config holding 0 would
        // show checking disabled here while the server carried on checking.
        guard CFGetTypeID(raw as CFTypeRef) == CFBooleanGetTypeID() else { return true }
        return (raw as? Bool) != false
    }

    /// `usage_counts`, read by the same rule as `update_check`, because the
    /// server reads both that way (`is not False` in server/config.py): only a
    /// literal JSON `false` turns it off. A box shown unticked while quern
    /// kept sending checks to quern.dev would be a privacy claim it does not
    /// keep.
    private static func readUsageCounts() -> Bool {
        usageCounts(from: json("config.json")?["usage_counts"])
    }

    static func usageCounts(from raw: Any?) -> Bool {
        autoCheck(from: raw)
    }

    private static func readAutoInstallCert() -> Bool {
        guard let d = json("config.json"), let raw = d["auto_install_cert"] else {
            return false
        }
        // A literal JSON `true`, not merely something truthy.
        //
        // JSONSerialization hands back NSNumber for both booleans and numbers,
        // and `as? Bool` accepts a numeric 1 -- measured: `{"x": 1}` reads as
        // true. The server requires a real boolean (`is True` in
        // server/config.py), so without this check a config holding 1 would
        // show the policy enabled here while the server refused capture,
        // which is a worse failure than either behaviour alone.
        guard CFGetTypeID(raw as CFTypeRef) == CFBooleanGetTypeID() else { return false }
        return (raw as? Bool) == true
    }

    /// Anything but the literal "wda" is the default, as on the server: a
    /// typo there drives the phone without WDA, so it must read that way here.
    private static func readDeviceReader() -> String {
        guard let d = json("config.json"), d["device_ui_reader"] as? String == "wda" else {
            return "coredevice"
        }
        return "wda"
    }

    private static func readChannel() -> String {
        guard let d = json("config.json"),
              let raw = d["update_channel"] as? String,
              validChannels.contains(raw)
        else { return defaultChannel }
        return raw
    }

    /// `contents` is for tests; the app reads the file. Anything it cannot
    /// make sense of reads as no problems -- an unreadable warning file must
    /// not put a warning on the menu that nothing can clear.
    static func readMcpClients(contents: [String: Any]?? = nil) -> McpClientHealth {
        var h = McpClientHealth()
        guard let d = contents ?? json("mcp-clients.json") else { return h }
        h.checkedAt = (d["checked_at"] as? String).flatMap(Self.parseISO8601)
        h.fixClients = (d["fix_clients"] as? [String]) ?? []
        let problems = d["problems"] as? [[String: Any]] ?? []
        h.problems = problems.compactMap { d in
            guard let client = d["client"] as? String, let reason = d["reason"] as? String
            else { return nil }
            return McpClientProblem(client: client, reason: reason,
                                    fix: d["fix"] as? String ?? "",
                                    fixable: d["fixable"] as? Bool ?? true,
                                    carried: d["carried"] as? Bool ?? false)
        }
        return h
    }

    /// `contents` is for tests; the app reads the file. Anything it cannot
    /// make sense of reads as nothing pending -- the file is a reminder, and an
    /// unreadable one must not put an item on the menu that does nothing.
    static func readPendingTools(contents: [String: Any]?? = nil) -> [PendingTool] {
        guard let d = contents ?? json("pending-tool-upgrades.json") else { return [] }
        let pending = d["pending"] as? [[String: Any]] ?? []
        return pending.compactMap { d in
            guard let name = d["name"] as? String else { return nil }
            return PendingTool(name: name,
                               current: d["current"] as? String,
                               floor: d["floor"] as? String,
                               command: d["command"] as? [String] ?? [],
                               needsRoot: d["needs_root"] as? Bool ?? false)
        }
    }

    private static func readActiveDevice() -> ActiveDevice {
        var a = ActiveDevice()
        guard let d = json("active-device.json") else { return a }
        a.udid = d["udid"] as? String
        a.name = d["name"] as? String
        a.kind = d["type"] as? String
        return a
    }
}
