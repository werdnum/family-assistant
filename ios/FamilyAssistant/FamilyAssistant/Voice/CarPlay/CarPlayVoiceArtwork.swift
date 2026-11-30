import CarPlay
import UIKit

/// Renders display-ready artwork for CarPlay voice control states and supplies
/// native SF Symbols for CarPlay voice action buttons.
enum CarPlayVoiceArtwork {
    /// CarPlay caps `CPVoiceControlState` images at 150×150 pt.
    static let stateImageSize = CGSize(width: 140, height: 140)

    /// Returns a display-ready image (animated when `repeats` is true) sized
    /// for `traitCollection`.
    static func stateImage(
        for stage: CarPlayVoiceControlStage,
        traitCollection: UITraitCollection
    ) -> (image: UIImage, repeats: Bool) {
        let scale = resolvedScale(from: traitCollection)
        switch stage {
        case .connecting:
            return (
                dynamicOrbImage(
                    symbolName: "waveform",
                    lightFill: UIColor.systemBlue.withAlphaComponent(0.6),
                    darkFill: UIColor.systemBlue.withAlphaComponent(0.7),
                    ringAlpha: 0.16,
                    orbScale: 0.78,
                    scale: scale
                ),
                false
            )
        case .listening:
            return (
                animatedOrbImage(
                    symbolName: "mic.fill",
                    fill: UIColor.systemBlue,
                    orbScales: [0.78, 0.85, 0.78],
                    ringAlphas: [0.18, 0.30, 0.18],
                    duration: 1.6,
                    scale: scale
                ),
                true
            )
        case .working:
            return (
                animatedOrbImage(
                    symbolName: "sparkles",
                    fill: UIColor.systemIndigo,
                    orbScales: [0.76, 0.83, 0.76],
                    ringAlphas: [0.18, 0.30, 0.18],
                    duration: 1.4,
                    scale: scale
                ),
                true
            )
        case .speaking:
            return (
                animatedOrbImage(
                    symbolName: "waveform",
                    fill: UIColor.systemTeal,
                    orbScales: [0.78, 0.86, 0.78],
                    ringAlphas: [0.18, 0.34, 0.18],
                    duration: 1.0,
                    scale: scale
                ),
                true
            )
        case .muted:
            return (
                dynamicOrbImage(
                    symbolName: "mic.slash.fill",
                    lightFill: UIColor.systemRed.withAlphaComponent(0.85),
                    darkFill: UIColor.systemRed.withAlphaComponent(0.9),
                    ringAlpha: 0.20,
                    orbScale: 0.78,
                    scale: scale
                ),
                false
            )
        }
    }

    enum ButtonIcon: CaseIterable {
        case mute
        case unmute
        case end

        var symbolName: String {
            switch self {
            case .mute: "mic.fill"
            case .unmute: "mic.slash.fill"
            case .end: "phone.down.fill"
            }
        }
    }

    /// Returns a native SF Symbol image (`isSymbolImage == true`) for
    /// `CPVoiceControlState.actionButtons`.
    ///
    /// CarPlay renders symbol images inside voice action pills with system
    /// padding, `.fit` aspect ratio, and adaptive tinting; rasterized bitmaps
    /// bypass that path and are stretched with `.fill`, clipping the icon.
    static func buttonImage(
        _ icon: ButtonIcon,
        traitCollection _: UITraitCollection
    ) -> UIImage {
        let config = UIImage.SymbolConfiguration(pointSize: 22, weight: .semibold)
        return UIImage(systemName: icon.symbolName, withConfiguration: config) ?? UIImage()
    }

    private static func resolvedScale(from traitCollection: UITraitCollection) -> CGFloat {
        traitCollection.displayScale > 0 ? traitCollection.displayScale : 2.0
    }

    private static func animatedOrbImage(
        symbolName: String,
        fill: UIColor,
        orbScales: [CGFloat],
        ringAlphas: [CGFloat],
        duration: TimeInterval,
        scale: CGFloat
    ) -> UIImage {
        let frames = zip(orbScales, ringAlphas).map { orbScale, ringAlpha in
            renderOrb(
                symbolName: symbolName,
                fill: fill,
                ringAlpha: ringAlpha,
                orbScale: orbScale,
                scale: scale
            )
        }
        return UIImage.animatedImage(with: frames, duration: duration) ?? frames[0]
    }

    private static func dynamicOrbImage(
        symbolName: String,
        lightFill: UIColor,
        darkFill: UIColor,
        ringAlpha: CGFloat,
        orbScale: CGFloat,
        scale: CGFloat
    ) -> UIImage {
        let light = renderOrb(
            symbolName: symbolName,
            fill: lightFill,
            ringAlpha: ringAlpha,
            orbScale: orbScale,
            scale: scale
        )
        let dark = renderOrb(
            symbolName: symbolName,
            fill: darkFill,
            ringAlpha: ringAlpha,
            orbScale: orbScale,
            scale: scale
        )
        return combineLightAndDark(light: light, dark: dark, scale: scale)
    }

    private static func renderOrb(
        symbolName: String,
        fill: UIColor,
        ringAlpha: CGFloat,
        orbScale: CGFloat,
        scale: CGFloat
    ) -> UIImage {
        let format = UIGraphicsImageRendererFormat()
        format.scale = scale
        format.opaque = false
        let renderer = UIGraphicsImageRenderer(size: stateImageSize, format: format)
        return renderer.image { _ in
            let bounds = CGRect(origin: .zero, size: stateImageSize)
            let outerInset = bounds.width * (1.0 - min(0.96, orbScale + 0.14)) / 2
            let outerRect = bounds.insetBy(dx: outerInset, dy: outerInset)
            fill.withAlphaComponent(ringAlpha).setFill()
            UIBezierPath(ovalIn: outerRect).fill()

            let innerInset = bounds.width * (1.0 - orbScale) / 2
            let innerRect = bounds.insetBy(dx: innerInset, dy: innerInset)
            fill.setFill()
            UIBezierPath(ovalIn: innerRect).fill()

            let config = UIImage.SymbolConfiguration(pointSize: 44, weight: .semibold)
            if let symbol = UIImage(systemName: symbolName, withConfiguration: config)?
                .withTintColor(.white, renderingMode: .alwaysOriginal)
            {
                let symbolSize = symbol.size
                let origin = CGPoint(
                    x: (bounds.width - symbolSize.width) / 2,
                    y: (bounds.height - symbolSize.height) / 2
                )
                symbol.draw(in: CGRect(origin: origin, size: symbolSize))
            }
        }
    }

    private static func combineLightAndDark(
        light: UIImage,
        dark: UIImage,
        scale: CGFloat
    ) -> UIImage {
        let asset = UIImageAsset()
        asset.register(light, with: UITraitCollection { traits in
            traits.userInterfaceStyle = .light
            traits.displayScale = scale
        })
        asset.register(dark, with: UITraitCollection { traits in
            traits.userInterfaceStyle = .dark
            traits.displayScale = scale
        })
        return asset.image(with: UITraitCollection(userInterfaceStyle: .dark))
    }
}
