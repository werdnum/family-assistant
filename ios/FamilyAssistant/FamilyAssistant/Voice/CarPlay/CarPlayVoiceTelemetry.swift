import Foundation

/// Records CarPlay voice lifecycle breadcrumbs into the diagnostic telemetry
/// lane. Injected so coordinator tests can assert the lifecycle trail without
/// touching `ErrorReporter.shared`.
protocol CarPlayTelemetryRecording: Sendable {
    func record(_ event: String, component: String, extraData: [String: String])
}

extension CarPlayTelemetryRecording {
    func record(_ event: String, component: String) {
        record(event, component: component, extraData: [:])
    }
}

/// Telemetry components for the CarPlay voice-based conversation path.
/// Never record spoken words, transcripts, or user content here.
enum CarPlayTelemetryComponent {
    static let connected = "CarPlay.scene.connected"
    static let disconnected = "CarPlay.scene.disconnected"
    static let foreground = "CarPlay.scene.foreground"
    static let background = "CarPlay.scene.background"
    static let sessionStarted = "CarPlay.voice.sessionStarted"
    static let sessionEnded = "CarPlay.voice.sessionEnded"
    static let deferred = "CarPlay.voice.deferred"
    static let templateFailed = "CarPlay.voice.templateFailed"
}

struct CarPlayVoiceTelemetry: CarPlayTelemetryRecording {
    static let shared = CarPlayVoiceTelemetry()

    private let reporter: ErrorReporter

    init(reporter: ErrorReporter = .shared) {
        self.reporter = reporter
    }

    func record(_ event: String, component: String, extraData: [String: String]) {
        reporter.report(
            message: event,
            component: component,
            errorType: .component,
            extraData: extraData,
            bypassDedupe: true
        )
    }
}
