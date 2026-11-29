// Settings window — surfaces full local state and the few user controls
// (update channel, launch-at-login, docs link). Built with SwiftUI hosted in
// a plain NSWindow so it works under a bare `swiftc` build (no SwiftPM).

import AppKit
import SwiftUI
import ServiceManagement

/// Observable model the SwiftUI view binds to. The AppDelegate pushes fresh
/// snapshots in as state changes.
final class SettingsModel: ObservableObject {
    @Published var snapshot = QuernSnapshot()
    @Published var loginEnabled = LoginItem.isEnabled()
    @Published var startOnLaunch = StartOnLaunch.isEnabled
    /// The update channel. Writes through the same path as the toggles below.
    ///
    /// Getting this one wrong costs more than a stale value: `set-channel`
    /// discards the cached update check as part of the same operation, because
    /// a verdict computed against the old channel is invalid. So a write the
    /// user did not ask for does not merely persist the wrong string, it also
    /// wipes the update hint.
    @Published var channel: String = "stable" {
        didSet {
            guard channel != oldValue else { return }
            // `oldValue`, not `channel`, when no snapshot has landed yet.
            // `?? channel` passed the new value as its own persisted value, so
            // the writer saw no difference and never wrote -- the picker moved
            // and `set-channel` never ran. `readChannel()` falls back to the
            // default rather than returning nil, so this window is only before
            // the first refresh, but StateReader polls every three seconds and
            // Settings can be opened inside it.
            channelWriter.set(channel, persisted: snapshot.update.channel ?? oldValue)
        }
    }

    /// How quern drives an iPhone: "coredevice" (without WDA, the default) or
    /// "wda". Written through `set-device-reader`, like the controls below.
    @Published var deviceReader: String = "coredevice" {
        didSet {
            guard deviceReader != oldValue else { return }
            readerWriter.set(deviceReader, persisted: snapshot.iphone.reader)
        }
    }

    /// Whether a full Xcode is installed: nil until asked, or when it could
    /// not be told. Asked when the window opens, like the version, because the
    /// answer is a subprocess.
    @Published var xcodeInstalled: Bool?

    var readXcode: (@escaping (Bool?) -> Void) -> Void = XcodeCheck.isInstalled

    func refreshXcode() {
        readXcode { [weak self] installed in self?.xcodeInstalled = installed }
    }

    /// Without Xcode, WDA is no choice at all: there is none to build or run.
    /// The picker is greyed out on Without WDA, whatever the file says, as
    /// the server sets a "wda" aside there too. Could not tell is no reason
    /// to refuse.
    var wdaUnavailable: Bool { xcodeInstalled == false }

    /// What the picker shows: what is in effect, not only what is written.
    var shownReader: String { wdaUnavailable ? "coredevice" : deviceReader }

    /// The line under the picker.
    static func iphoneControlNote(reader: String, xcodeInstalled: Bool?) -> String {
        switch (reader, xcodeInstalled) {
        case (_, false?):
            return "Xcode is not installed, so WebDriverAgent cannot be used. iPhones "
                + "before iOS 27 need it; later ones are driven without it."
        case ("wda", _):
            return "Every iPhone is driven through WebDriverAgent, which the "
                + "setup_wda tool builds with Xcode."
        default:
            return "iPhones on iOS 27 and later are driven without WebDriverAgent. "
                + "Earlier versions need it, and Xcode to build it."
        }
    }

    @Published var autoInstallCert: Bool = false {
        didSet {
            guard autoInstallCert != oldValue else { return }
            certWriter.set(autoInstallCert, persisted: snapshot.proxy.autoInstallCert)
        }
    }
    /// The checkbox's state, and the only thing the view binds to.
    ///
    /// The decision about whether a change should be written lives here rather
    /// than in the view's `.onChange`. Same behaviour, but `SettingsView`
    /// cannot be instantiated without SwiftUI rendering it, so logic in the
    /// view is logic no test can reach -- and a test rig that mirrors the
    /// wiring instead of calling it passes while the real thing is broken.
    /// Measured: two regressions here survived their own mutations until this
    /// moved.
    @Published var autoCheckUpdates: Bool = true {
        didSet {
            guard autoCheckUpdates != oldValue else { return }
            autoCheckWriter.set(
                autoCheckUpdates, persisted: snapshot.update.autoCheck
            )
        }
    }

    /// Assign from what is on disk, rather than relaying a click.
    ///
    /// No suppression flag, and none needed: every caller passes the value
    /// already in `snapshot`, so `didSet` hands `set()` a value equal to the
    /// `persisted` it also hands over, and the writer's own guard stops there.
    /// That is why `apply()` assigns `snapshot` before calling this.
    ///
    /// A flag did live here. It survived being deleted with the suite green,
    /// which is this project's definition of dead code -- see the same note in
    /// TestScheduler.advance(by:). The invariant it protected is stated above
    /// instead, because the next reader will otherwise put it back.
    private func reconcile(_ value: Bool) {
        autoCheckUpdates = value
    }

    /// The view's toggle, in the form a test can call.
    func userSetAutoCheck(_ value: Bool) {
        autoCheckUpdates = value
    }

    /// Whether update checks go through quern.dev, which counts them.
    ///
    /// Written and reconciled exactly as `autoCheckUpdates` is, through a
    /// writer of its own: the two are separate keys written by separate
    /// commands, and one in flight must not hold up or echo into the other.
    @Published var usageCounts: Bool = true {
        didSet {
            guard usageCounts != oldValue else { return }
            usageCountsWriter.set(usageCounts, persisted: snapshot.update.usageCounts)
        }
    }

    private func reconcileUsageCounts(_ value: Bool) { usageCounts = value }

    /// The view's toggle, in the form a test can call.
    func userSetUsageCounts(_ value: Bool) {
        usageCounts = value
    }

    /// Writes `autoCheckUpdates`, one at a time, keeping the last answer.
    ///
    /// Unlike this window's other two toggles, which write user defaults and
    /// cannot fail, this one writes a file the server owns. A failed write
    /// snaps the checkbox back rather than leaving it showing a setting that
    /// was never written -- the next refresh would undo it anyway, which reads
    /// as the app forgetting.
    var writeChannel: (String, @escaping (Int32, String) -> Void) -> Void = { value, done in
        QuernCLI.setChannel(value) { code, output in done(code, output) }
    }

    var writeAutoInstallCert: (Bool, @escaping (Int32, String) -> Void) -> Void = { value, done in
        QuernCLI.setAutoInstallCert(value) { code, output in done(code, output) }
    }

    var writeDeviceReader: (String, @escaping (Int32, String) -> Void) -> Void = { value, done in
        QuernCLI.setDeviceReader(value) { code, output in done(code, output) }
    }

    lazy var readerWriter: SettingWriter<String> = {
        let writer = SettingWriter<String>(name: "iPhone control") { [weak self] value, done in
            self?.writeDeviceReader(value, done)
        }
        writer.onFailure = { [weak self] in
            guard let self else { return }
            self.reconcileReader(self.snapshot.iphone.reader)
        }
        writer.onSuccess = { [weak self] in self?.snapshot.iphone.reader = $0 }
        writer.log = { [weak self] in self?.logSettings($0) }
        return writer
    }()

    lazy var channelWriter: SettingWriter<String> = {
        let writer = SettingWriter<String>(name: "the update channel") { [weak self] value, done in
            self?.writeChannel(value, done)
        }
        writer.onFailure = { [weak self] in
            guard let self else { return }
            // The default rather than giving up when no snapshot has landed.
            // A failed write leaves config.json without a channel, and the
            // server reads that absence as the default -- so showing it is
            // showing what is in effect, and returning early would leave the
            // picker on a value nothing wrote.
            self.reconcileChannel(
                self.snapshot.update.channel ?? StateReader.defaultChannel
            )
        }
        writer.onSuccess = { [weak self] in self?.snapshot.update.channel = $0 }
        writer.log = { [weak self] in self?.logSettings($0) }
        return writer
    }()

    lazy var certWriter: SettingWriter<Bool> = {
        let writer = SettingWriter<Bool>(
            name: "automatic certificate install"
        ) { [weak self] value, done in
            self?.writeAutoInstallCert(value, done)
        }
        writer.onFailure = { [weak self] in
            guard let self else { return }
            self.reconcileCert(self.snapshot.proxy.autoInstallCert)
        }
        writer.onSuccess = { [weak self] in self?.snapshot.proxy.autoInstallCert = $0 }
        writer.log = { [weak self] in self?.logSettings($0) }
        return writer
    }()

    private func reconcileChannel(_ value: String) { channel = value }
    private func reconcileReader(_ value: String) { deviceReader = value }
    private func reconcileCert(_ value: Bool) { autoInstallCert = value }

    /// Where the settings writers send their account.
    ///
    /// Injected at the model rather than on each writer so a test can silence
    /// all three at once. Without it the test binary writes into the real
    /// system log, which is both noise in someone's Console and a trap: a run
    /// of the suite leaves lines that look exactly like the app's, and reading
    /// them back as evidence of the app working is a mistake I made while
    /// verifying this feature.
    var logSettings: (String) -> Void = { Log.settings.notice("\($0, privacy: .public)") }

    /// Runs the CLI. Injected only so a test can stand in for the subprocess.
    ///
    /// Deliberately the lowest seam there is. Replacing the whole writer, or
    /// the failure handler, would leave the production wiring untested -- and
    /// measured: two regressions survived their own mutations that way,
    /// because the mutation landed in code the test had substituted out.
    var writeAutoCheck: (Bool, @escaping (Int32, String) -> Void) -> Void = { value, done in
        QuernCLI.setUpdateCheck(value) { code, output in done(code, output) }
    }

    var writeUsageCounts: (Bool, @escaping (Int32, String) -> Void) -> Void = { value, done in
        QuernCLI.setUsageCounts(value) { code, output in done(code, output) }
    }

    lazy var usageCountsWriter: SettingWriter<Bool> = {
        let writer = SettingWriter<Bool>(name: "usage counts") { [weak self] value, done in
            self?.writeUsageCounts(value, done)
        }
        writer.onFailure = { [weak self] in
            guard let self else { return }
            self.reconcileUsageCounts(self.snapshot.update.usageCounts)
        }
        writer.onSuccess = { [weak self] in self?.snapshot.update.usageCounts = $0 }
        writer.log = { [weak self] in self?.logSettings($0) }
        return writer
    }()

    lazy var autoCheckWriter: SettingWriter<Bool> = {
        let writer = SettingWriter<Bool>(
            name: "the automatic update check"
        ) { [weak self] value, done in
            self?.writeAutoCheck(value, done)
        }
        writer.onFailure = { [weak self] in
            // The snapshot, not the negation of the failed write: a failed
            // write leaves the file untouched, so the last value read from it
            // is the right one to show. Through `reconcile` so the revert
            // cannot itself become a write.
            guard let self else { return }
            self.reconcile(self.snapshot.update.autoCheck)
        }
        writer.onSuccess = { [weak self] in self?.snapshot.update.autoCheck = $0 }
        writer.log = { [weak self] in self?.logSettings($0) }
        return writer
    }()
    /// What the version row knows, which is not the same as what it can show.
    ///
    /// Three states, because two were not enough. The row used to fall back to
    /// `current_version` from update-info.json whenever the live read failed --
    /// a value only the *server* ever rewrites, and only when it runs an update
    /// check. On a machine where the CLI could not be found it therefore showed
    /// a version from days earlier, under a heading that says "Server", with
    /// nothing marking it as a cache. It read 0.15.0 for an 0.16.1 install and
    /// was believed, which is the whole problem with a stale value that looks
    /// live.
    enum VersionReading: Equatable {
        /// Not asked yet. The read is a subprocess, so there is a real moment
        /// before the answer arrives, and it should not look like an answer.
        case pending
        case live(String)
        /// Asked, could not tell. Distinct from pending, and from any cache.
        case unavailable

        var display: String {
            switch self {
            case .pending: return "checking…"
            case .live(let version): return version
            case .unavailable: return "unavailable"
            }
        }
    }

    /// Asked for when the window opens rather than read during `body`: the
    /// answer comes from a subprocess, and SwiftUI re-evaluates `body` often
    /// enough that doing it there would spawn one per redraw.
    @Published var version: VersionReading = .pending

    /// Git checkout or release, so the Update item's behaviour is explicable
    /// from here. Read on demand: it is a couple of file checks.
    var readInstall: () -> InstallKind = { InstallKind.current }
    var install: InstallKind { readInstall() }

    /// How the version is read. Injected for the same reason `Updater` injects
    /// its own: without a seam here the only production caller of
    /// `apply(version:)` was untested, and reinstating a `guard let version
    /// else { return }` inside this function left all 27 tests green -- which
    /// makes `.unavailable` unreachable and parks the row on "checking…"
    /// forever, for exactly the user this was written for.
    var readVersion: (@escaping (String?, String) -> Void) -> Void = Updater.installedVersion

    func refreshInstalledVersion() {
        readVersion { [weak self] version, _ in
            self?.apply(version: version)
        }
    }

    /// The app's own version, in its own box so it cannot be read as the
    /// server's -- which is what the Server box's Version row was taken for.
    static func appRows(version: String?) -> [(String, String)] {
        [("Version", version ?? "unknown")]
    }

    /// The Server section, as label/value pairs.
    ///
    /// Built here rather than inline in `body` so a test can read it. The
    /// defect this file is about was a fallback written into the view -- and a
    /// test of the model alone still passed with it reinstated, measured. The
    /// rule it enforces is that nothing but a live reading may appear in the
    /// version row: update-info.json answers a different question at a
    /// different time, and showing it under "Server" was believed.
    func serverRows(now: Date) -> [(String, String)] {
        let s = snapshot.server
        return [
            ("Status", s.running ? "Running" : "Stopped"),
            ("Address", s.host != nil ? "\(s.host!):\(s.port ?? 0)" : "—"),
            ("Version", version.display),
            ("Install", install.display),
            ("Uptime", Self.uptime(since: s.startedAt, now: now)),
        ]
    }

    static func uptime(since: Date?, now: Date) -> String {
        guard let since else { return "—" }
        let secs = Int(now.timeIntervalSince(since))
        if secs < 60 { return "\(secs)s" }
        if secs < 3600 { return "\(secs / 60)m" }
        if secs < 86400 { return "\(secs / 3600)h \((secs % 3600) / 60)m" }
        return "\(secs / 86400)d \((secs % 86400) / 3600)h"
    }

    /// The decision, separated from the subprocess that feeds it.
    ///
    /// Keeps the last *live* answer through a transient failure -- the CLI is
    /// briefly unrunnable mid-update, and blanking the field then would be a
    /// worse reading than a slightly old one. That is only true of a value this
    /// app read itself; it is not a licence to show someone else's cache.
    ///
    /// A test that re-implements this rather than calling it proves nothing --
    /// which is what the first version of SettingsModelTests did.
    func apply(version: String?) {
        if let version {
            self.version = .live(version)
            return
        }
        if case .live = self.version {
            return  // hold the last live reading through a transient failure
        }
        self.version = .unavailable
    }

    func apply(_ snap: QuernSnapshot) {
        // Assigned first, always. Every `reconcile` below passes the value now
        // in this snapshot, so `didSet` hands `set()` a value equal to the
        // `persisted` it also hands over and the writer's own guard stops
        // there. Assign the snapshot afterwards and every refresh writes the
        // file back to what it already holds, three times a second.
        snapshot = snap
        // None of these while a write is outstanding. The file still holds the
        // old value until the write lands, so assigning from it would push the
        // control back to where the user just moved it from -- and, worse,
        // queue that echo as a fresh request. The next refresh reconciles.
        if let c = snap.update.channel, !channelWriter.isBusy { reconcileChannel(c) }
        if !certWriter.isBusy { reconcileCert(snap.proxy.autoInstallCert) }
        if !readerWriter.isBusy { reconcileReader(snap.iphone.reader) }
        // Not while a write is outstanding. This runs on every refresh, and the
        // file still holds the old value until the write lands -- so assigning
        // from it mid-write pushes the checkbox back to where the user just
        // moved it from. The old snapshot guard in `.onChange` absorbed that
        // echo; comparing against the in-flight value instead does not, and it
        // queued the echo as a fresh request that wrote the change straight
        // back off. Leaving the property alone until the writer settles is the
        // narrower fix: the next refresh reconciles it either way.
        if !autoCheckWriter.isBusy {
            reconcile(snap.update.autoCheck)
        }
        if !usageCountsWriter.isBusy {
            reconcileUsageCounts(snap.update.usageCounts)
        }
    }
}

/// Whether launching the app should start the daemon.
///
/// Lives in UserDefaults rather than ~/.quern/config.json because the server
/// has no use for it -- it describes what this app does, like the login-item
/// registration next to it, not how Quern behaves. Defaults to on: you opened
/// the Quern app, and a menu that greets you with "stopped" and a button to
/// press is a step that did not need to exist.
///
/// It is a setting rather than unconditional behaviour because the app also
/// registers itself as a login item, so "on launch" includes every login. That
/// is a daemon running because you installed a menu bar app, which is worth
/// being able to decline. Starting the server opens the HTTP listener and a
/// crash-report watcher; syslog and OSLog capture stay off, and the proxy and
/// its certificate stay behind their own consent gates.
enum StartOnLaunch {
    static let key = "quern.startServerOnLaunch"

    static func registerDefault() {
        UserDefaults.standard.register(defaults: [key: true])
    }

    static var isEnabled: Bool {
        get { UserDefaults.standard.bool(forKey: key) }
        set { UserDefaults.standard.set(newValue, forKey: key) }
    }
}

/// Wraps SMAppService.mainApp registration. A stable code-signing identity
/// (Developer ID) is what keeps this registration durable across launches.
enum LoginItem {
    static func isEnabled() -> Bool {
        if #available(macOS 13.0, *) {
            return SMAppService.mainApp.status == .enabled
        }
        return false
    }

    @discardableResult
    static func setEnabled(_ enabled: Bool) -> Bool {
        guard #available(macOS 13.0, *) else { return false }
        do {
            if enabled {
                if SMAppService.mainApp.status != .enabled {
                    try SMAppService.mainApp.register()
                }
            } else {
                try SMAppService.mainApp.unregister()
            }
            return true
        } catch {
            Log.settings.error("Login item toggle failed: \(error.localizedDescription, privacy: .public)")
            return false
        }
    }
}

struct SettingsView: View {
    @ObservedObject var model: SettingsModel

    private var s: ServerState { model.snapshot.server }
    private var u: UpdateInfo { model.snapshot.update }
    private var d: ActiveDevice { model.snapshot.device }

    /// Padding inside a GroupBox, on top of whatever the box insets itself.
    ///
    /// Applied by hand because the boxes have to agree and SwiftUI will not
    /// make them. Before this there were three different gutters in one
    /// window: one box padded by 6, another not padded at all, and the three
    /// built from `grid()` not padded either.
    private static let contentInset: CGFloat = 6

    /// How far the bottom group sits in, to line its checkboxes up with the
    /// ones inside the boxes above.
    ///
    /// A separate number from `contentInset`, and larger, because it covers a
    /// different distance: a GroupBox's own inset *plus* the padding we add on
    /// top of it. The two toggles and the button down there sit outside any
    /// box, so nothing aligns them for free -- and being the only controls in
    /// the window without a container makes a shallower gutter obvious rather
    /// than subtle.
    ///
    /// Measured, not derived: a GroupBox's own inset is not a published
    /// constant, and reading it out of SwiftUI at runtime would be a worse
    /// dependency than a number with a comment.
    ///
    /// 11 is the gap between the checkbox glyphs, taken off a screenshot by
    /// finding the leftmost blue pixel of each one: those inside a box start
    /// at x=54, these started at x=43.
    ///
    /// Three earlier guesses -- 6, 12, 15 -- all appeared to do nothing, and
    /// the reason was not the number. A stray brace had attached this padding
    /// to the whole body rather than to this group, so every value shifted the
    /// entire window and left the gap exactly where it was. Worth remembering
    /// that "the fix had no effect" is evidence about the wiring at least as
    /// often as it is about the value.
    private static let outsideBoxInset: CGFloat = 11

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("Quern").font(.title2).bold()

            GroupBox("Server") {
                grid("Server", model.serverRows(now: Date()))
            }

            GroupBox("Quern app") {
                grid("Quern app", SettingsModel.appRows(version: AppVersion.current))
            }

            GroupBox("Proxy") {
                grid("Proxy", [
                    ("Status", s.proxyStatus?.capitalized ?? (s.proxyEnabled ? "Enabled" : "Disabled")),
                    ("Port", s.proxyPort.map(String.init) ?? "—"),
                ])
            }

            GroupBox("Active device") {
                grid("Active device", [
                    ("Name", d.name ?? "—"),
                    ("UDID", d.udid ?? "—"),
                ])
            }

            GroupBox("iPhone control") {
                VStack(alignment: .leading, spacing: 8) {
                    HStack(alignment: .firstTextBaseline) {
                        // The same label column as the Channel row below.
                        Text("Drive")
                            .foregroundColor(.secondary)
                            .frame(width: 90, alignment: .leading)
                        Picker("iPhone control", selection: Binding(
                            get: { model.shownReader },
                            set: { model.deviceReader = $0 })) {
                            Text("Without WDA").tag("coredevice")
                            Text("Through WDA").tag("wda")
                        }
                        .labelsHidden()
                        .pickerStyle(.segmented)
                        // The whole control, not the one segment: a segmented
                        // picker has no per-segment disable, and without WDA
                        // the other segment is the only choice there is.
                        .disabled(model.wdaUnavailable)
                        .frame(maxWidth: 240, alignment: .leading)
                        .accessibilityLabel("iPhone control")
                        .accessibilityValue(model.shownReader == "wda" ? "Through WDA" : "Without WDA")
                        Spacer()
                    }
                    Text(SettingsModel.iphoneControlNote(
                        reader: model.deviceReader, xcodeInstalled: model.xcodeInstalled))
                        .foregroundColor(.secondary)
                        .font(.callout)
                        .fixedSize(horizontal: false, vertical: true)
                }
                .padding(Self.contentInset)
                .frame(maxWidth: .infinity, alignment: .leading)
            }

            GroupBox("Network capture") {
                VStack(alignment: .leading, spacing: 8) {
                    Toggle(isOn: $model.autoInstallCert) {
                        Text("Install the capture certificate automatically")
                    }
                    .accessibilityLabel("Install the capture certificate automatically")

                    // Says what it costs, not just what it does. This installs
                    // a root certificate authority, which is a longer-lived
                    // commitment than enabling capture, and the whole reason
                    // the setting is surfaced here rather than left in a file.
                    Text(model.autoInstallCert
                         ? "Quern will install its certificate on a device when capture needs it."
                         : "Quern will ask before installing its certificate on a device.")
                        .foregroundColor(.secondary)
                        .font(.callout)
                        .fixedSize(horizontal: false, vertical: true)
                }
                .padding(Self.contentInset)
                .frame(maxWidth: .infinity, alignment: .leading)
            }

            GroupBox("Updates") {
                VStack(alignment: .leading, spacing: 8) {
                    // Above the channel, because it is the more general
                    // setting: whether quern looks at all, then what it looks
                    // against, then what it last found.
                    //
                    // No explanatory line under it, unlike the certificate
                    // toggle. That one describes a security cost. This one
                    // describes a convention -- an automatic check and a
                    // manual one are different things in every updater -- and
                    // a sentence explaining a convention the reader already
                    // holds reads as the app being unsure of itself. The
                    // adverb carries it.
                    Toggle(isOn: $model.autoCheckUpdates) {
                        Text("Check for updates automatically")
                    }
                    .accessibilityLabel("Check for updates automatically")

                    // Unlike the box above, this one gets a line under it:
                    // it is a privacy choice, and the label alone does not
                    // say what changes -- that unticking it still checks,
                    // just somewhere that does not count.
                    Toggle(isOn: $model.usageCounts) {
                        Text("Include this Mac in usage counts")
                    }
                    .accessibilityLabel("Include this Mac in usage counts")
                    Text(model.usageCounts
                         ? "Update checks go through quern.dev, which counts them."
                         : "Update checks go to GitHub directly. quern.dev is not contacted.")
                        .foregroundColor(.secondary)
                        .font(.callout)
                        .fixedSize(horizontal: false, vertical: true)

                    HStack(alignment: .firstTextBaseline) {
                        // Same 90pt label column as grid(), so this row lines
                        // up with every other label in the window. A Picker
                        // renders its own label instead, which indented the
                        // control and left it as the one row not flush left.
                        Text("Channel")
                            .foregroundColor(.secondary)
                            .frame(width: 90, alignment: .leading)
                        Picker("Channel", selection: $model.channel) {
                            Text("Stable").tag("stable")
                            Text("Beta").tag("beta")
                        }
                        .labelsHidden()
                        .pickerStyle(.segmented)
                        // `.leading`, because frame(maxWidth:) centres by
                        // default. The segmented control is about 115 wide in
                        // a 220 box, so it sat ~50pt right of where the label
                        // column ends -- clear of the value column every row
                        // above lines up on. Centred was always wrong here; it
                        // only became obvious once this box gained padding.
                        .frame(maxWidth: 220, alignment: .leading)
                        .accessibilityLabel("Update channel")
                        .accessibilityValue(model.channel)
                        Spacer()
                    }
                    Text(UpdateMenuItem.settingsLine(updateAvailable: u.updateAvailable))
                        .foregroundColor(.secondary).font(.callout)
                }
                .padding(Self.contentInset)
                .frame(maxWidth: .infinity, alignment: .leading)
            }

            // The toggles and the button below sit outside any GroupBox, so
            // they align with the box *frames* rather than with the content
            // inside them -- a second gutter about six points shallower than
            // the one every row above uses. Grouped and inset by hand to put
            // them on the same line.
            VStack(alignment: .leading, spacing: 16) {
                // No .accessibilityLabel here, and not for want of trying. In an
                // NSHostingController the modifier reaches Text but is dropped by
                // Toggle, Button and GroupBox's label -- measured: the checkbox
                // ends up with no AXTitle and no AXDescription attribute at all,
                // and neither .accessibilityLabel nor .accessibilityElement
                // (children: .combine) changes that. So VoiceOver announces this
                // as a bare "checkbox". Left unfixed rather than papered over with
                // a modifier that does nothing.
                Toggle("Launch at login", isOn: $model.loginEnabled)
                    .onChange(of: model.loginEnabled) { newValue in
                        if !LoginItem.setEnabled(newValue) {
                            // Revert the toggle if the OS refused.
                            model.loginEnabled = LoginItem.isEnabled()
                        }
                    }

                Toggle("Start the server when Quern launches", isOn: $model.startOnLaunch)
                    .onChange(of: model.startOnLaunch) { newValue in
                        StartOnLaunch.isEnabled = newValue
                    }

                HStack {
                    Button("Documentation") {
                        // Not /docs, which the site does not have: it answered 404.
                        NSWorkspace.shared.open(URL(string: "https://quern.dev/getting-started/installation-and-setup/")!)
                    }
                    Spacer()
                }
            }
            .padding(.leading, Self.outsideBoxInset)
        }
        .padding(20)
        .frame(width: 420)
    }

    /// A label/value table. `section` is not shown -- it exists only to
    /// disambiguate the accessible names.
    ///
    /// Each row is exposed as a single element rather than two loose strings,
    /// because read individually they lose their pairing: the Server and Proxy
    /// boxes both contain a "Status" and a "Running", so a screen reader
    /// walking the window heard the same two words twice with nothing to say
    /// which was which. Qualifying with the section makes each name unique.
    private func grid(_ section: String, _ rows: [(String, String)]) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            ForEach(rows, id: \.0) { row in
                HStack(alignment: .top) {
                    Text(row.0)
                        .foregroundColor(.secondary)
                        .frame(width: 90, alignment: .leading)
                        .accessibilityLabel("\(section) \(row.0)")
                    Text(row.1)
                        .textSelection(.enabled)
                        // Let the row grow instead of spilling out of the box.
                        //
                        // A 36-character simulator UDID does not fit the value
                        // column, so it wrapped to a second line -- but nothing
                        // told the row to reserve the height for it, so the
                        // tail rendered past the GroupBox and over the section
                        // below. Selecting the text made it obvious because
                        // that re-laid it out; the overflow was there either
                        // way. Same modifier, for the same reason, as the
                        // certificate explanation further down.
                        .fixedSize(horizontal: false, vertical: true)
                    Spacer()
                }
            }
        }
        // The same inset the other two boxes apply to their own content. All
        // five boxes now share one gutter, and the value column here lines up
        // with the channel picker below, which sits after a label column of
        // the same width.
        .padding(Self.contentInset)
        .frame(maxWidth: .infinity, alignment: .leading)
    }

}

/// Owns the settings NSWindow and keeps it alive while shown.
final class SettingsWindowController {
    let model = SettingsModel()
    private var window: NSWindow?

    func show() {
        if window == nil {
            let hosting = NSHostingController(rootView: SettingsView(model: model))
            let win = NSWindow(contentViewController: hosting)
            win.title = "Quern Settings"
            win.styleMask = [.titled, .closable, .miniaturizable]
            win.isReleasedWhenClosed = false
            window = win
        }
        model.refreshInstalledVersion()
        model.refreshXcode()
        NSApp.activate(ignoringOtherApps: true)
        window?.center()
        window?.makeKeyAndOrderFront(nil)
    }

    func update(_ snap: QuernSnapshot) {
        model.apply(snap)
    }
}
