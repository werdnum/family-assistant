import CarPlay
import os
import UIKit

/// Abstracts `CPInterfaceController` and its templates so
/// ``CarPlayVoiceCoordinator`` can be unit-tested without a CarPlay display.
@MainActor
protocol CarPlayVoiceSurface: AnyObject {
    var onAction: ((CarPlayVoiceAction) -> Void)? { get set }
    var onVoicePresentationFailed: ((String) -> Void)? { get set }
    func showVoiceControl(initialStage: CarPlayVoiceControlStage, animated: Bool)
    func activateVoiceControlStage(_ stage: CarPlayVoiceControlStage)
    func showStatus(_ status: CarPlayStatusScreen, animated: Bool)
}

/// Real CarPlay surface backed by `CPInterfaceController`.
///
/// Uses a single-template root hierarchy (depth 1, well within Apple's 3-screen
/// cap for `com.apple.developer.carplay-voice-based-conversation` apps):
/// `CPVoiceControlTemplate` while a live voice conversation is running, and
/// `CPInformationTemplate` whenever no voice session is active.
@MainActor
final class SystemCarPlayVoiceSurface: NSObject, CarPlayVoiceSurface {
    var onAction: ((CarPlayVoiceAction) -> Void)?
    var onVoicePresentationFailed: ((String) -> Void)?

    private let interfaceController: CPInterfaceController
    private let telemetry: VoiceCallTelemetryRecording
    private let logger = Logger(subsystem: "com.familyassistant.app", category: "carplay-voice")

    private var voiceTemplate: CPVoiceControlTemplate?
    private var isVoiceTemplatePresented = false
    private var pendingVoiceStage: CarPlayVoiceControlStage?
    /// Monotonic token so a late `setRootTemplate` completion from a superseded
    /// screen cannot mark a newer voice template as ready.
    private var rootGeneration = 0

    init(
        interfaceController: CPInterfaceController,
        telemetry: VoiceCallTelemetryRecording = VoiceCallTelemetry.shared
    ) {
        self.interfaceController = interfaceController
        self.telemetry = telemetry
        super.init()
    }

    func showVoiceControl(initialStage: CarPlayVoiceControlStage, animated: Bool) {
        let template = makeVoiceControlTemplate()
        voiceTemplate = template
        isVoiceTemplatePresented = false
        pendingVoiceStage = initialStage
        rootGeneration += 1
        let generation = rootGeneration

        interfaceController.setRootTemplate(template, animated: animated) { [weak self] success, error in
            Task { @MainActor [weak self] in
                guard let self, self.rootGeneration == generation else { return }
                if !success {
                    self.voiceTemplate = nil
                    self.isVoiceTemplatePresented = false
                    self.pendingVoiceStage = nil
                    self.recordTemplateFailure(template: "CPVoiceControlTemplate", error: error)
                    self.onVoicePresentationFailed?(
                        error?.localizedDescription ?? "Could not display CarPlay voice controls."
                    )
                    return
                }
                self.isVoiceTemplatePresented = true
                if let stage = self.pendingVoiceStage {
                    self.pendingVoiceStage = nil
                    if template.activeStateIdentifier != stage.rawValue {
                        template.activateVoiceControlState(withIdentifier: stage.rawValue)
                    }
                }
            }
        }
    }

    func activateVoiceControlStage(_ stage: CarPlayVoiceControlStage) {
        guard let template = voiceTemplate else { return }
        guard isVoiceTemplatePresented else {
            pendingVoiceStage = stage
            return
        }
        if template.activeStateIdentifier != stage.rawValue {
            template.activateVoiceControlState(withIdentifier: stage.rawValue)
        }
    }

    func showStatus(_ status: CarPlayStatusScreen, animated: Bool) {
        voiceTemplate = nil
        isVoiceTemplatePresented = false
        pendingVoiceStage = nil
        rootGeneration += 1
        let generation = rootGeneration

        let item = CPInformationItem(title: status.headline, detail: status.detail)
        let actionStyle: CPTextButtonStyle = status == .callInProgress ? .cancel : .confirm
        let button = CPTextButton(title: status.primaryActionTitle, textStyle: actionStyle) { [weak self] _ in
            self?.onAction?(status.primaryAction)
        }
        let template = CPInformationTemplate(
            title: status.title,
            layout: .leading,
            items: [item],
            actions: [button]
        )
        interfaceController.setRootTemplate(template, animated: animated) { [weak self] success, error in
            Task { @MainActor [weak self] in
                guard let self, self.rootGeneration == generation else { return }
                if !success {
                    self.recordTemplateFailure(template: "CPInformationTemplate", error: error)
                }
            }
        }
    }

    private func makeVoiceControlTemplate() -> CPVoiceControlTemplate {
        let traits = interfaceController.carTraitCollection
        let states = CarPlayVoiceControlStage.allCases.map { stage -> CPVoiceControlState in
            let (image, repeats) = CarPlayVoiceArtwork.stateImage(for: stage, traitCollection: traits)
            let state = CPVoiceControlState(
                identifier: stage.rawValue,
                titleVariants: stage.titleVariants,
                image: image,
                repeats: repeats
            )
            if #available(iOS 26.4, *) {
                state.actionButtons = makeActionButtons(for: stage, traitCollection: traits)
            }
            return state
        }

        let template = CPVoiceControlTemplate(voiceControlStates: states)
        if #available(iOS 26.4, *) {
            let endBarButton = CPBarButton(title: "End") { [weak self] _ in
                self?.onAction?(.endSession)
            }
            template.trailingNavigationBarButtons = [endBarButton]
        }
        return template
    }

    @available(iOS 26.4, *)
    private func makeActionButtons(
        for stage: CarPlayVoiceControlStage,
        traitCollection: UITraitCollection
    ) -> [CPButton] {
        var buttons: [CPButton] = []
        if stage.supportsMuteToggle {
            let isMuted = stage == .muted
            let muteImage = CarPlayVoiceArtwork.buttonImage(
                isMuted ? .unmute : .mute,
                traitCollection: traitCollection
            )
            let muteButton = CPButton(image: muteImage) { [weak self] _ in
                self?.onAction?(.toggleMute)
            }
            muteButton.title = isMuted ? "Unmute" : "Mute"
            buttons.append(muteButton)
        }

        let endImage = CarPlayVoiceArtwork.buttonImage(.end, traitCollection: traitCollection)
        let endButton = CPButton(image: endImage) { [weak self] _ in
            self?.onAction?(.endSession)
        }
        endButton.title = "End"
        buttons.append(endButton)

        let maxCount = max(0, CPVoiceControlState.maximumActionButtonCount)
        return Array(buttons.prefix(maxCount))
    }

    private func recordTemplateFailure(template: String, error: Error?) {
        let message = error?.localizedDescription ?? "unknown"
        logger.error("CarPlay setRootTemplate failed for \(template, privacy: .public): \(message, privacy: .public)")
        telemetry.record(
            "CarPlay failed to present template",
            component: CarPlayTelemetryComponent.templateFailed,
            extraData: [
                "template": template,
                "error": message,
            ]
        )
    }
}
