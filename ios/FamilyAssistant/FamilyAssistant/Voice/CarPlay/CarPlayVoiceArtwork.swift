import CarPlay
import UIKit

/// Renders display-ready light/dark images for CarPlay voice control states and
/// action buttons at the car screen's display scale.
enum CarPlayVoiceArtwork {
    /// CarPlay caps `CPVoiceControlState` images at 150×150 pt.
    static let stateImageSize = CGSize(width: 120, height: 120)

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
                    lightFill: UIColor.systemBlue.withAlphaComponent(0.55),
                    darkFill: UIColor.systemBlue.withAlphaComponent(0.65),
                    ringAlpha: 0.14,
                    orbScale: 0.72,
                    scale: scale
                ),
                false
            )
        case .listening:
            return (
                animatedOrbImage(
                    symbolName: "mic.fill",
                    lightFill: UIColor.systemBlue,
                    darkFill: UIColor.systemBlue,
                    orbScales: [0.74, 0.80, 0.74],
                    ringAlphas: [0.16, 0.28, 0.16],
                    duration: 1.6,
                    scale: scale
                ),
                true
            )
        case .working:
            return (
                animatedOrbImage(
                    symbolName: "sparkles",
                    lightFill: UIColor.systemIndigo,
                    darkFill: UIColor.systemIndigo,
                    orbScales: [0.72, 0.78, 0.72],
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
                    lightFill: UIColor.systemTeal,
                    darkFill: UIColor.systemTeal,
                    orbScales: [0.74, 0.84, 0.74],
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
                    ringAlpha: 0.18,
                    orbScale: 0.74,
                    scale: scale
                ),
                false
            )
        }
    }

    enum ButtonIcon {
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

        var lightTint: UIColor {
            switch self {
            case .mute: .label
            case .unmute: .systemRed
            case .end: .systemRed
            }
        }

        var darkTint: UIColor {
            switch self {
            case .mute: .white
            case .unmute: .systemRed
            case .end: .systemRed
            }
        }
    }

    /// Returns a static display-ready image sized within `CPButtonMaximumImageSize`.
    static func buttonImage(
        _ icon: ButtonIcon,
        traitCollection: UITraitCollection
    ) -> UIImage {
        let scale = resolvedScale(from: traitCollection)
        let maxSize = CPButtonMaximumImageSize
        let size = CGSize(
            width: min(maxSize.width, 32),
            height: min(maxSize.height, 32)
        )
        let light = renderSymbol(
            name: icon.symbolName,
            tint: icon.lightTint,
            size: size,
            scale: scale
        )
        let dark = renderSymbol(
            name: icon.symbolName,
            tint: icon.darkTint,
            size: size,
            scale: scale
        )
        return combineLightAndDark(light: light, dark: dark, scale: scale)
    }

    private static func resolvedScale(from traitCollection: UITraitCollection) -> CGFloat {
        traitCollection.displayScale > 0 ? traitCollection.displayScale : 2.0
    }

    private static func animatedOrbImage(
        symbolName: String,
        lightFill: UIColor,
        darkFill: UIColor,
        orbScales: [CGFloat],
        ringAlphas: [CGFloat],
        duration: TimeInterval,
        scale: CGFloat
    ) -> UIImage {
        let lightFrames = zip(orbScales, ringAlphas).map { orbScale, ringAlpha in
            renderOrb(
                symbolName: symbolName,
                fill: lightFill,
                ringAlpha: ringAlpha,
                orbScale: orbScale,
                scale: scale
            )
        }
        let darkFrames = zip(orbScales, ringAlphas).map { orbScale, ringAlpha in
            renderOrb(
                symbolName: symbolName,
                fill: darkFill,
                ringAlpha: ringAlpha,
                orbScale: orbScale,
                scale: scale
            )
        }
        let lightAnimated = UIImage.animatedImage(with: lightFrames, duration: duration) ?? lightFrames[0]
        let darkAnimated = UIImage.animatedImage(with: darkFrames, duration: duration) ?? darkFrames[0]
        return combineLightAndDark(light: lightAnimated, dark: darkAnimated, scale: scale)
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

            let config = UIImage.SymbolConfiguration(pointSize: 38, weight: .semibold)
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

    private static func renderSymbol(
        name: String,
        tint: UIColor,
        size: CGSize,
        scale: CGFloat
    ) -> UIImage {
        let format = UIGraphicsImageRendererFormat()
        format.scale = scale
        format.opaque = false
        let renderer = UIGraphicsImageRenderer(size: size, format: format)
        return renderer.image { _ in
            let config = UIImage.SymbolConfiguration(pointSize: size.height * 0.68, weight: .semibold)
            if let symbol = UIImage(systemName: name, withConfiguration: config)?
                .withTintColor(tint, renderingMode: .alwaysOriginal)
            {
                let aspect = min(size.width / max(symbol.size.width, 1), size.height / max(symbol.size.height, 1))
                let drawSize = CGSize(width: symbol.size.width * aspect, height: symbol.size.height * aspect)
                let origin = CGPoint(
                    x: (size.width - drawSize.width) / 2,
                    y: (size.height - drawSize.height) / 2
                )
                symbol.draw(in: CGRect(origin: origin, size: drawSize))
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
