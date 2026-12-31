import XCTest

/// Drives an app on the simulator by the words on its screen, for machine_prove.py. The steps are a repo's own: `extension Walk { static let bundle; func steps() }`.
/// Each step waits for its words. When they do not come it fails, leaves a picture and prints what stood there.
final class Walk: XCTestCase {
    let app = XCUIApplication(bundleIdentifier: Walk.bundle)
    let out = ProcessInfo.processInfo.environment["OUT"] ?? NSTemporaryDirectory()
    let start = Date()

    func say(_ text: String) { print("WALK \(Int(Date().timeIntervalSince(start))) s \(text)") }

    func shot(_ name: String) throws {
        try XCUIScreen.main.screenshot().pngRepresentation.write(to: URL(fileURLWithPath: "\(out)/\(name).png"))
    }

    /// The last thing on the screen now whose words match and that can be touched, or nil: for what comes only sometimes.
    func now(_ words: String) -> XCUIElement? {
        let match = NSPredicate(format: "label MATCHES[c] %@ OR placeholderValue MATCHES[c] %@", words, words)
        return app.descendants(matching: .any).matching(match).allElementsBoundByIndex.last { $0.exists && $0.isHittable }
    }

    /// The same, waited for.
    @discardableResult func see(_ words: String, _ seconds: TimeInterval = 60) throws -> XCUIElement {
        let end = Date().addingTimeInterval(seconds)
        repeat {
            if let hit = now(words) { say("sees \(words)"); return hit }
            usleep(300_000)
        } while Date() < end
        try shot("iphone-missing")
        print(app.debugDescription)
        throw NSError(domain: "walk", code: 1, userInfo: [NSLocalizedDescriptionKey: "not on the screen after \(Int(seconds)) s: \(words)"])
    }

    func tap(_ words: String, _ seconds: TimeInterval = 60) throws { try see(words, seconds).tap() }

    /// Types once the keyboard stands: keys that come before it are lost. A page that is still loading ignores a tap, so the field is tapped again.
    func type(_ text: String, into field: XCUIElement? = nil) throws {
        let keys = app.keyboards.firstMatch
        for _ in 1...6 where !keys.exists {
            field?.tap()
            _ = keys.waitForExistence(timeout: 8)
        }
        guard keys.exists else { throw NSError(domain: "walk", code: 2, userInfo: [NSLocalizedDescriptionKey: "no keyboard for: \(text)"]) }
        let hint = app.buttons["Continue"]  // a new phone explains its keyboard once, over the keys
        if hint.exists, hint.isHittable, hint.frame.minY > keys.frame.minY { hint.tap() }
        app.typeText(text)
    }

    @MainActor func testWalk() throws {
        continueAfterFailure = false
        app.activate()
        XCTAssertTrue(app.wait(for: .runningForeground, timeout: 60))
        say("ready")  // the film starts here, not with the build of this test
        for _ in 1...60 where !FileManager.default.fileExists(atPath: "\(out)/film-on") { usleep(500_000) }
        try steps()
        sleep(2)
        say("done")
    }
}
