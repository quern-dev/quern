// The "Include this Mac in usage counts" box. Read and written like the
// automatic update check, through its own writer, so these cover what is
// specific to it: the default, the reading rule the server shares, and that
// it never writes or reverts the other box.

import Foundation

enum UsageCountsTests {
    private final class Rig {
        let model = SettingsModel()
        private(set) var requested: [Bool] = []
        private(set) var autoCheckWrites: [Bool] = []
        private var pending: [(Int32, String) -> Void] = []
        var persisted: Bool

        init(persisted: Bool) {
            self.persisted = persisted
            model.logSettings = { _ in }
            model.writeUsageCounts = { [unowned self] value, done in
                self.requested.append(value)
                self.pending.append(done)
            }
            model.writeAutoCheck = { [unowned self] value, _ in
                self.autoCheckWrites.append(value)
            }
            refresh()
        }

        func refresh() {
            var snap = QuernSnapshot()
            var info = UpdateInfo()
            info.usageCounts = persisted
            snap.update = info
            model.apply(snap)
        }

        func completeFirst(_ code: Int32, persisting: Bool? = nil) {
            let done = pending.removeFirst()
            if code == 0, let persisting { persisted = persisting }
            done(code, "")
        }
    }

    static func all() {
        Harness.test("usage counts default to on, matching the server") {
            // A fresh install has no `usage_counts` key, and quern counts
            // there; showing the box unticked would claim it did not.
            Harness.expect(UpdateInfo().usageCounts, true, "UpdateInfo default")
            Harness.expect(StateReader.usageCounts(from: nil), true, "missing key")
            let rig = Rig(persisted: true)
            Harness.expect(rig.model.usageCounts, true, "model")
        }

        Harness.test("usage counts are read by the server's rule") {
            // Only a literal JSON false turns it off, as `get_usage_counts`
            // reads it. Anything else must show ticked, because quern will
            // still be sending checks to quern.dev.
            // Parsed from real JSON, as config.json is read: JSONSerialization
            // hands back NSNumber for booleans and numbers alike, and a Swift
            // literal 0 is not one, so it would not exercise the case at all.
            func parsed(_ json: String) -> Any? {
                let data = Data("{\"usage_counts\": \(json)}".utf8)
                let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
                return obj?["usage_counts"]
            }
            Harness.expect(StateReader.usageCounts(from: parsed("false")), false, "false")
            Harness.expect(StateReader.usageCounts(from: parsed("true")), true, "true")
            Harness.expect(StateReader.usageCounts(from: parsed("0")), true, "zero")
            Harness.expect(StateReader.usageCounts(from: parsed("\"false\"")), true, "\"false\"")
        }

        Harness.test("unticking usage counts writes off, and only that") {
            let rig = Rig(persisted: true)
            rig.model.userSetUsageCounts(false)
            Harness.expect(rig.requested, [false], "the write")
            rig.completeFirst(0, persisting: false)
            rig.refresh()
            Harness.expect(rig.model.usageCounts, false, "after the write landed")
            Harness.expect(rig.autoCheckWrites.isEmpty,
                           "the automatic-check box was written too")
        }

        Harness.test("a refresh never writes usage counts back") {
            let rig = Rig(persisted: false)
            for _ in 0..<5 { rig.refresh() }
            Harness.expect(rig.requested.isEmpty, "a refresh wrote usage counts")
            Harness.expect(rig.model.usageCounts, false, "the box followed the file")
        }

        Harness.test("a second click after a write lands, before the next poll, is written") {
            // The snapshot still says the pre-click value until a poll lands.
            // Compared against it, the second click matched and was dropped:
            // the box showed counts off while the file kept them on, so the
            // opt-out was lost (CodeRabbit on #804).
            let rig = Rig(persisted: false)
            rig.model.userSetUsageCounts(true)
            rig.completeFirst(0, persisting: true)   // landed; no poll yet
            rig.model.userSetUsageCounts(false)
            Harness.expect(rig.requested, [true, false], "the second click was dropped")
            // Only if it was queued: completing a write that never started
            // would end the whole run rather than fail this test.
            guard rig.requested.count == 2 else { return }
            rig.completeFirst(0, persisting: false)
            rig.refresh()
            Harness.expect(rig.model.usageCounts, false, "the box after the poll")
            Harness.expect(rig.persisted, false, "the file after both writes")
        }

        Harness.test("the same holds for the automatic check, which shares the writer") {
            let rig = Rig(persisted: true)
            var asked: [Bool] = []
            rig.model.writeAutoCheck = { value, done in asked.append(value); done(0, "") }
            rig.model.userSetAutoCheck(false)
            rig.model.userSetAutoCheck(true)
            Harness.expect(asked, [false, true], "the second click was dropped")
        }

        Harness.test("a failed usage-counts write snaps back to the file") {
            let rig = Rig(persisted: true)
            rig.model.userSetUsageCounts(false)
            rig.completeFirst(1)
            Harness.expect(rig.model.usageCounts, true,
                           "the box kept a setting that was never written")
            Harness.expect(rig.requested, [false], "the revert became a write")
        }
    }
}
