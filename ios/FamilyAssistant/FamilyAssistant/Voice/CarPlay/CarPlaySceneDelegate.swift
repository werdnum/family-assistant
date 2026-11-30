import CarPlay
import UIKit

/// Process-scope bridge between `FamilyAssistantApp` (which creates the shared
/// `AuthManager`, `VoiceCallStarter`, and `CarPlayVoiceCoordinator` at launch)
/// and `CarPlaySceneDelegate` (which UIKit instantiates on demand when a
/// CarPlay display connects).
@MainActor
final class CarPlayRuntime {
    static let shared = CarPlayRuntime()

    var coordinator: CarPlayVoiceCoordinator?

    private init() {}
}

/// CarPlay template application scene delegate for the
/// `com.apple.developer.carplay-voice-based-conversation` capability.
@MainActor
final class CarPlaySceneDelegate: UIResponder, CPTemplateApplicationSceneDelegate {
    private var surface: SystemCarPlayVoiceSurface?

    func templateApplicationScene(
        _ templateApplicationScene: CPTemplateApplicationScene,
        didConnect interfaceController: CPInterfaceController
    ) {
        #if DEBUG
        if UITestConfiguration.isHostingUnitTests {
            return
        }
        #endif
        let surface = SystemCarPlayVoiceSurface(interfaceController: interfaceController)
        self.surface = surface
        CarPlayRuntime.shared.coordinator?.connect(surface: surface)
    }

    func templateApplicationScene(
        _ templateApplicationScene: CPTemplateApplicationScene,
        didDisconnectInterfaceController interfaceController: CPInterfaceController
    ) {
        CarPlayRuntime.shared.coordinator?.disconnect()
        surface = nil
    }

    func sceneWillEnterForeground(_ scene: UIScene) {
        #if DEBUG
        if UITestConfiguration.isHostingUnitTests {
            return
        }
        #endif
        CarPlayRuntime.shared.coordinator?.sceneWillEnterForeground()
    }

    func sceneDidEnterBackground(_ scene: UIScene) {
        #if DEBUG
        if UITestConfiguration.isHostingUnitTests {
            return
        }
        #endif
        CarPlayRuntime.shared.coordinator?.sceneDidEnterBackground()
    }
}
