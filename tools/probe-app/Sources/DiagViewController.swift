//
//  DiagViewController.swift
//  QuernProbe
//
//  Terminal actions, on their own tab and behind explicit taps.
//
//  A crash ends the process and takes any in-progress test with it, so these
//  run in their own phase with a relaunch afterwards. That is an ordering
//  problem, not a reason for a separate app.
//

import UIKit

final class DiagViewController: UIViewController {
    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = .systemBackground
        // Scrolls, so the lower buttons can be reached in landscape, where a
        // phone is under 430 points tall (review). No inset adjustment: the
        // portrait positions stay what they were.
        let scroll = UIScrollView(frame: view.bounds)
        scroll.autoresizingMask = [.flexibleWidth, .flexibleHeight]
        scroll.contentInsetAdjustmentBehavior = .never
        view.addSubview(scroll)
        let width = view.bounds.width - 40
        var y: CGFloat = 120

        let caption = UILabel(frame: CGRect(x: 20, y: y, width: width, height: 40))
        caption.text = "These terminate, freeze or load the app on purpose."
        caption.numberOfLines = 2
        caption.font = .systemFont(ofSize: 14)
        caption.textColor = .secondaryLabel
        scroll.addSubview(caption)
        y += 56

        for (title, identifier, action) in [
            ("Crash (uncaught exception)", "diag_crash_uncaught", #selector(crashUncaught)),
            ("Crash (fatalError)", "diag_crash_fatal", #selector(crashFatal)),
            ("Hang main thread", "diag_hang", #selector(hang)),
            ("Leak memory", "diag_leak", #selector(leak)),
            ("Grow memory", "diag_grow", #selector(grow)),
            ("Run tasks", "diag_tasks", #selector(runTasks)),
            ("Signpost", "diag_signpost", #selector(signpost)),
            ("Write files", "diag_files", #selector(writeFiles)),
            ("Core Data", "diag_coredata", #selector(coreData)),
        ] {
            let button = UIButton(type: .system)
            button.frame = CGRect(x: 20, y: y, width: width, height: 40)
            button.setTitle(title, for: .normal)
            button.accessibilityIdentifier = identifier
            button.setTitleColor(.systemRed, for: .normal)
            button.addTarget(self, action: action, for: .touchUpInside)
            scroll.addSubview(button)
            y += 48
        }
        scroll.contentSize = CGSize(width: view.bounds.width, height: y + 20)
    }

    @objc private func crashUncaught() {
        NSException(name: .genericException,
                    reason: "QuernProbe deliberate crash (uncaught exception)",
                    userInfo: nil).raise()
    }

    @objc private func crashFatal() {
        fatalError("QuernProbe deliberate crash (fatalError)")
    }

    @objc private func hang() {
        Thread.sleep(forTimeInterval: 12)
    }

    /// A memory profile's fixtures (#616). A leak is memory nothing refers to
    /// any more: 100 pairs of objects that hold each other, each with 10 KB,
    /// dropped by the only reference from outside, so Leaks finds them as
    /// cycles of `ProbeLeakNode`.
    @objc private func leak() {
        for _ in 0..<100 {
            let a = ProbeLeakNode(), b = ProbeLeakNode()
            a.other = b
            b.other = a
        }
    }

    /// Growth that is not a leak: 10 MB kept by a reference the app still
    /// holds, so Allocations shows it persisting and Leaks does not.
    @objc private func grow() {
        for _ in 0..<10 {
            ProbeGrowth.kept.append([UInt8](repeating: 1, count: 1_048_576))
        }
    }

    // The profile presets' workloads (#616): ProbeWorkloads.swift.
    @objc private func runTasks() { ProbeWorkloads.runTasks() }
    @objc private func signpost() { ProbeWorkloads.signpost() }
    @objc private func writeFiles() { ProbeWorkloads.writeFiles() }
    @objc private func coreData() { ProbeWorkloads.coreData() }
}

final class ProbeLeakNode {
    var other: ProbeLeakNode?
    let payload = [UInt8](repeating: 2, count: 10_240)
}

enum ProbeGrowth {
    static var kept: [[UInt8]] = []
}
