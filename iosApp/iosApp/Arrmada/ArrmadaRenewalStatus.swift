import Foundation

/// The home server uses this receipt to defer an in-place update while Arrmada is active.
enum ArrmadaRenewalStatus {
    private struct Receipt: Encodable {
        let build: String
        let backgrounded: Bool
    }

    static func markBackgrounded(_ backgrounded: Bool) {
        guard let build = Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion") as? String
        else { return }

        let files = FileManager.default
        guard let directory = try? files.url(
            for: .applicationSupportDirectory,
            in: .userDomainMask,
            appropriateFor: nil,
            create: true
        ) else { return }

        let receipt = directory.appendingPathComponent("arrmada-renewal-status.json")
        do {
            let data = try JSONEncoder().encode(Receipt(build: build, backgrounded: backgrounded))
            try data.write(to: receipt, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
        } catch {
            // A stale background receipt could let an upgrade interrupt an active session.
            try? files.removeItem(at: receipt)
            NSLog("Unable to record Arrmada's renewal status")
        }
    }
}
