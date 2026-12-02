//
//  ProbeWorkloads.swift
//  QuernProbe
//
//  Work for the profile presets to see (#616): Swift tasks and an actor, a
//  signposted interval, small file writes on the main thread, and a Core Data
//  save and fetch. Each runs once per tap, briefly, and leaves the app as it
//  was, so a profile records a known amount of known work.
//

import CoreData
import Foundation
import os

enum ProbeWorkloads {
    static let log = Logger(subsystem: "com.quern.probe", category: "workload")
    static let signposts = OSSignposter(subsystem: "com.quern.probe", category: "workload")

    /// 20 child tasks, each awaiting the same actor 50 times: Swift
    /// Concurrency sees the tasks, their states, and the actor's queue.
    static func runTasks() {
        Task {
            let counter = ProbeCounter()
            await withTaskGroup(of: Void.self) { group in
                for _ in 0..<20 {
                    group.addTask {
                        for _ in 0..<50 {
                            await counter.increment()
                        }
                    }
                }
            }
            let total = await counter.value
            log.info("probe tasks finished: \(total)")
        }
    }

    /// One "probe work" interval on the main thread, ~200 ms, with an event
    /// inside it and a log line after: Logging sees all three.
    static func signpost() {
        let id = signposts.makeSignpostID()
        let state = signposts.beginInterval("probe work", id: id, "tap")
        var sum = 0
        let end = Date().addingTimeInterval(0.2)
        while Date() < end { sum &+= 1 }
        signposts.emitEvent("probe midpoint", id: id)
        signposts.endInterval("probe work", state, "spun \(sum)")
        log.notice("probe signpost done")
    }

    /// 200 files of 4 KB written and read back one at a time, on the main
    /// thread, then removed: the small, synchronous I/O File Activity flags.
    static func writeFiles() {
        let dir = FileManager.default.temporaryDirectory
            .appendingPathComponent("probe-files", isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let bytes = Data(repeating: 7, count: 4096)
        for i in 0..<200 {
            let file = dir.appendingPathComponent("f\(i).bin")
            try? bytes.write(to: file)
            _ = try? Data(contentsOf: file)
        }
        try? FileManager.default.removeItem(at: dir)
    }

    /// 100 objects saved and fetched back on the main thread, in an in-memory
    /// store: Data Persistence sees the saves and the fetches. They are
    /// deleted again, so every tap is the same work: 100 in, 50 found (review).
    static func coreData() {
        let context = ProbeStore.shared.viewContext
        for i in 0..<100 {
            let item = NSEntityDescription.insertNewObject(forEntityName: "ProbeItem", into: context)
            item.setValue(Int64(i), forKey: "index")
        }
        try? context.save()
        let request = NSFetchRequest<NSManagedObject>(entityName: "ProbeItem")
        request.predicate = NSPredicate(format: "index >= %d", 50)
        let found = (try? context.fetch(request))?.count ?? -1
        log.info("probe core data fetched \(found)")
        context.registeredObjects.forEach(context.delete)
        try? context.save()
    }
}

actor ProbeCounter {
    private(set) var value = 0

    func increment() {
        value += 1
    }
}

/// A one-entity model built in code, so the probe needs no .xcdatamodeld and
/// stays buildable with swiftc alone.
enum ProbeStore {
    static let shared: NSPersistentContainer = {
        let entity = NSEntityDescription()
        entity.name = "ProbeItem"
        entity.managedObjectClassName = NSStringFromClass(NSManagedObject.self)
        let index = NSAttributeDescription()
        index.name = "index"
        index.attributeType = .integer64AttributeType
        entity.properties = [index]
        let model = NSManagedObjectModel()
        model.entities = [entity]
        let container = NSPersistentContainer(name: "Probe", managedObjectModel: model)
        let store = NSPersistentStoreDescription()
        store.type = NSInMemoryStoreType
        container.persistentStoreDescriptions = [store]
        container.loadPersistentStores { _, _ in }
        return container
    }()
}
