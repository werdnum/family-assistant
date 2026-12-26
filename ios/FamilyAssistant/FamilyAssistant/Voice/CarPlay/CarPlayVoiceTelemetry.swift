import Foundation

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
