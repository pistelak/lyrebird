import AppKit

extension AppModel.Status {
    /// Bird outline when stopped or profile unknown, filled when a proxy is answering.
    var symbolName: String {
        let filled: Bool
        switch self {
        case .intercepting, .pacDisabled, .pacUnobserved, .foreignProfile, .unreadable: filled = true
        case .down, .profileUnknown: filled = false
        }
        #if DEBUG
            // A circle distinguishes local Debug builds from the installed Release app.
            return filled ? "bird.circle.fill" : "bird.circle"
        #else
            return filled ? "bird.fill" : "bird"
        #endif
    }

    /// Status-dot color, or nil (no dot) when stopped or profile unknown.
    var dotColor: NSColor? {
        switch self {
        case .intercepting: return .systemGreen
        case .pacDisabled, .pacUnobserved, .foreignProfile, .unreadable: return .systemOrange
        case .down, .profileUnknown: return nil
        }
    }
}
