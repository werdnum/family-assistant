import AVFoundation
import Foundation
import Observation

@MainActor
@Observable
final class WatchSpeechSpeaker: NSObject {
    private static let autoSpeakKey = "fa_watch_auto_speak"

    private let synthesizer = AVSpeechSynthesizer()
    private(set) var speakingMessageID: String?
    var autoSpeak: Bool {
        didSet {
            UserDefaults.standard.set(autoSpeak, forKey: Self.autoSpeakKey)
        }
    }

    override init() {
        autoSpeak = UserDefaults.standard.bool(forKey: Self.autoSpeakKey)
        super.init()
        synthesizer.delegate = self
    }

    var isSpeaking: Bool {
        speakingMessageID != nil
    }

    func toggleSpeak(markdown: String, messageID: String) {
        if speakingMessageID == messageID {
            stop()
        } else {
            speak(markdown: markdown, messageID: messageID)
        }
    }

    func speak(markdown: String, messageID: String) {
        let plain = WatchMarkdownPlainText.plainText(from: markdown)
        guard !plain.isEmpty else { return }

        stop()
        configurePlaybackSession()
        speakingMessageID = messageID

        let utterance = AVSpeechUtterance(string: plain)
        utterance.rate = AVSpeechUtteranceDefaultSpeechRate
        synthesizer.speak(utterance)
    }

    func stop() {
        if synthesizer.isSpeaking {
            synthesizer.stopSpeaking(at: .immediate)
        }
        speakingMessageID = nil
        deactivateSessionIfIdle()
    }

    private func configurePlaybackSession() {
        let session = AVAudioSession.sharedInstance()
        try? session.setCategory(.playback, mode: .spokenAudio, options: [.duckOthers])
        try? session.setActive(true)
    }

    private func deactivateSessionIfIdle() {
        let session = AVAudioSession.sharedInstance()
        try? session.setActive(false, options: [.notifyOthersOnDeactivation])
    }
}

extension WatchSpeechSpeaker: AVSpeechSynthesizerDelegate {
    nonisolated func speechSynthesizer(_: AVSpeechSynthesizer, didFinish _: AVSpeechUtterance) {
        Task { @MainActor [weak self] in
            self?.speakingMessageID = nil
            self?.deactivateSessionIfIdle()
        }
    }

    nonisolated func speechSynthesizer(_: AVSpeechSynthesizer, didCancel _: AVSpeechUtterance) {
        Task { @MainActor [weak self] in
            self?.speakingMessageID = nil
            self?.deactivateSessionIfIdle()
        }
    }
}
