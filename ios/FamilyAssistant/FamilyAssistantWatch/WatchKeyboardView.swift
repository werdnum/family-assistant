import SwiftUI
import WatchKit

struct WatchKeyboardView: View {
    @Binding var text: String
    var vocabulary: [String] = []
    var onSend: () -> Void

    @Environment(\.dismiss) private var dismiss
    @State private var engine: WatchKeyboardEngine
    @State private var highlightedKey: String?
    @State private var swipeBadge: String?
    @State private var crownAccumulator = 0.0
    @State private var lastCrownDetent = 0

    init(text: Binding<String>, vocabulary: [String] = [], onSend: @escaping () -> Void) {
        _text = text
        self.vocabulary = vocabulary
        self.onSend = onSend
        let eng = WatchKeyboardEngine(initialText: text.wrappedValue)
        if !vocabulary.isEmpty {
            eng.addVocabulary(vocabulary)
        }
        _engine = State(initialValue: eng)
    }

    var body: some View {
        VStack(spacing: 4) {
            topBar
            candidateStrip
            keyboardArea
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
        .padding(.horizontal, 2)
        .padding(.bottom, 2)
        .background(Color.black)
        .focusable()
        .digitalCrownRotation($crownAccumulator)
        .onChange(of: crownAccumulator) { _, newValue in
            let detent = Int((newValue * 2.0).rounded())
            let delta = detent - lastCrownDetent
            guard delta != 0 else { return }
            lastCrownDetent = detent
            if engine.cycleCandidate(delta: delta > 0 ? 1 : -1) {
                WKInterfaceDevice.current().play(.click)
            }
        }
        .onChange(of: engine.text) { _, newValue in
            if text != newValue {
                text = newValue
            }
        }
        .onChange(of: text) { _, newValue in
            if engine.text != newValue {
                engine.text = newValue
            }
        }
        .onAppear {
            engine.addVocabulary(vocabulary)
        }
    }

    private var topBar: some View {
        HStack(spacing: 4) {
            Button {
                dismiss()
            } label: {
                Image(systemName: "xmark")
                    .font(.caption2.weight(.semibold))
                    .frame(width: 24, height: 24)
                    .background(Color.gray.opacity(0.28), in: Circle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel("Done typing")

            ScrollViewReader { proxy in
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 0) {
                        if engine.text.isEmpty {
                            Text("Message…")
                                .font(.caption2)
                                .foregroundStyle(.secondary)
                        } else {
                            Text(engine.text)
                                .font(.caption2)
                                .foregroundStyle(.primary)
                        }
                        Color.clear
                            .frame(width: 1, height: 1)
                            .id("draft-end")
                    }
                    .padding(.horizontal, 6)
                }
                .frame(height: 24)
                .background(Color.gray.opacity(0.18), in: RoundedRectangle(cornerRadius: 8, style: .continuous))
                .onChange(of: engine.text) { _, _ in
                    proxy.scrollTo("draft-end", anchor: .trailing)
                }
            }

            let canSend = !engine.text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            Button {
                engine.finalizePendingWord()
                text = engine.text
                dismiss()
                onSend()
            } label: {
                Image(systemName: "arrow.up")
                    .font(.caption2.weight(.bold))
                    .foregroundStyle(.white)
                    .frame(width: 24, height: 24)
                    .background(canSend ? Color.blue : Color.gray.opacity(0.35), in: Circle())
            }
            .buttonStyle(.plain)
            .disabled(!canSend)
            .accessibilityLabel("Send")
        }
    }

    private var candidateStrip: some View {
        Group {
            if let swipeBadge {
                Text(swipeBadge)
                    .font(.caption2.weight(.semibold))
                    .foregroundStyle(.blue)
                    .frame(maxWidth: .infinity, alignment: .center)
            } else if !engine.candidates.isEmpty {
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 4) {
                        ForEach(Array(engine.candidates.enumerated()), id: \.offset) { index, candidate in
                            let selected = index == engine.selectedCandidateIndex
                            Button {
                                if engine.selectCandidate(at: index) {
                                    WKInterfaceDevice.current().play(.click)
                                }
                            } label: {
                                Text(candidate)
                                    .font(.caption2.weight(selected ? .semibold : .regular))
                                    .foregroundStyle(selected ? .white : .primary)
                                    .padding(.horizontal, 7)
                                    .padding(.vertical, 2)
                                    .background(
                                        selected ? Color.blue : Color.gray.opacity(0.28),
                                        in: Capsule()
                                    )
                            }
                            .buttonStyle(.plain)
                        }
                    }
                    .padding(.horizontal, 2)
                }
            } else {
                Text("Swipe → space · ← del word · Crown alt")
                    .font(.system(size: 10))
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                    .minimumScaleFactor(0.75)
            }
        }
        .frame(height: 20)
    }

    @ViewBuilder
    private var keyboardArea: some View {
        switch engine.layer {
        case .letters:
            lettersGrid
        case .numbers:
            symbolGrid(rows: Self.numberRows, switchLabel: "#+=", nextLayer: .symbols)
        case .symbols:
            symbolGrid(rows: Self.symbolRows, switchLabel: "123", nextLayer: .numbers)
        }
    }

    private var lettersGrid: some View {
        GeometryReader { geo in
            let layout = WatchLettersGeometry(size: geo.size)
            ZStack(alignment: .topLeading) {
                ForEach(layout.letterSpecs, id: \.character) { spec in
                    let label = engine.shiftState == .off
                        ? String(spec.character)
                        : String(spec.character).uppercased()
                    keyCap(
                        label: label,
                        frame: spec.frame,
                        isHighlighted: highlightedKey == String(spec.character),
                        isAction: false
                    )
                }

                keyCap(
                    systemImage: shiftSymbolName,
                    frame: layout.shiftFrame,
                    isHighlighted: highlightedKey == "shift" || engine.shiftState != .off,
                    isAction: true,
                    activeTint: engine.shiftState == .locked ? .blue : nil
                )
                keyCap(
                    systemImage: "delete.left",
                    frame: layout.backspaceFrame,
                    isHighlighted: highlightedKey == "backspace",
                    isAction: true
                )
                keyCap(
                    label: "123",
                    frame: layout.layerFrame,
                    isHighlighted: highlightedKey == "123",
                    isAction: true
                )
                keyCap(
                    label: "space",
                    frame: layout.spaceFrame,
                    isHighlighted: highlightedKey == "space",
                    isAction: false
                )
                keyCap(
                    label: ".",
                    frame: layout.periodFrame,
                    isHighlighted: highlightedKey == ".",
                    isAction: true
                )
                keyCap(
                    label: "?",
                    frame: layout.questionFrame,
                    isHighlighted: highlightedKey == "?",
                    isAction: true
                )
            }
            .contentShape(Rectangle())
            .gesture(
                DragGesture(minimumDistance: 0)
                    .onChanged { value in
                        let dx = value.translation.width
                        let dy = value.translation.height
                        if dx > 24, abs(dx) > abs(dy) * 1.3 {
                            swipeBadge = "Space →"
                            highlightedKey = nil
                        } else if dx < -24, abs(dx) > abs(dy) * 1.3 {
                            swipeBadge = "← Delete word"
                            highlightedKey = nil
                        } else {
                            swipeBadge = nil
                            highlightedKey = layout.hitLabel(at: value.location)
                        }
                    }
                    .onEnded { value in
                        defer {
                            highlightedKey = nil
                            swipeBadge = nil
                        }
                        let dx = value.translation.width
                        let dy = value.translation.height
                        if dx > 24, abs(dx) > abs(dy) * 1.3 {
                            engine.commitSpace()
                            WKInterfaceDevice.current().play(.click)
                            return
                        }
                        if dx < -24, abs(dx) > abs(dy) * 1.3 {
                            engine.deleteWord()
                            WKInterfaceDevice.current().play(.directionDown)
                            return
                        }
                        if dy < -24, abs(dy) > abs(dx) * 1.3 {
                            engine.toggleShift()
                            WKInterfaceDevice.current().play(.click)
                            return
                        }
                        handleLettersTap(at: value.location, layout: layout)
                    }
            )
            .onAppear {
                engine.updateGeometry(layout.decoderKeys)
            }
            .onChange(of: geo.size) { _, newSize in
                engine.updateGeometry(WatchLettersGeometry(size: newSize).decoderKeys)
            }
        }
    }

    private func handleLettersTap(at point: CGPoint, layout: WatchLettersGeometry) {
        if layout.shiftFrame.contains(point) {
            engine.toggleShift()
            WKInterfaceDevice.current().play(.click)
        } else if layout.backspaceFrame.contains(point) {
            engine.backspace()
            WKInterfaceDevice.current().play(.click)
        } else if layout.layerFrame.contains(point) {
            engine.layer = .numbers
            WKInterfaceDevice.current().play(.click)
        } else if layout.spaceFrame.contains(point) {
            engine.commitSpace()
            WKInterfaceDevice.current().play(.click)
        } else if layout.periodFrame.contains(point) {
            engine.tapSymbol(".")
            WKInterfaceDevice.current().play(.click)
        } else if layout.questionFrame.contains(point) {
            engine.tapSymbol("?")
            WKInterfaceDevice.current().play(.click)
        } else {
            engine.tapLetter(at: point)
            WKInterfaceDevice.current().play(.click)
        }
    }

    private func symbolGrid(rows: [[String]], switchLabel: String, nextLayer: WatchKeyboardLayer) -> some View {
        VStack(spacing: 3) {
            ForEach(Array(rows.enumerated()), id: \.offset) { _, row in
                HStack(spacing: 2) {
                    ForEach(row, id: \.self) { symbol in
                        Button {
                            engine.tapSymbol(symbol)
                            WKInterfaceDevice.current().play(.click)
                        } label: {
                            Text(symbol)
                                .font(.system(size: 14, weight: .medium))
                                .frame(maxWidth: .infinity, maxHeight: .infinity)
                                .background(Color.gray.opacity(0.28), in: RoundedRectangle(cornerRadius: 5, style: .continuous))
                        }
                        .buttonStyle(.plain)
                    }
                }
            }

            HStack(spacing: 2) {
                Button {
                    engine.layer = .letters
                    WKInterfaceDevice.current().play(.click)
                } label: {
                    Text("ABC")
                        .font(.system(size: 11, weight: .semibold))
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                        .background(Color.gray.opacity(0.42), in: RoundedRectangle(cornerRadius: 5, style: .continuous))
                }
                .buttonStyle(.plain)

                Button {
                    engine.layer = nextLayer
                    WKInterfaceDevice.current().play(.click)
                } label: {
                    Text(switchLabel)
                        .font(.system(size: 11, weight: .semibold))
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                        .background(Color.gray.opacity(0.42), in: RoundedRectangle(cornerRadius: 5, style: .continuous))
                }
                .buttonStyle(.plain)

                Button {
                    engine.commitSpace()
                    WKInterfaceDevice.current().play(.click)
                } label: {
                    Text("space")
                        .font(.system(size: 11))
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                        .background(Color.gray.opacity(0.28), in: RoundedRectangle(cornerRadius: 5, style: .continuous))
                }
                .buttonStyle(.plain)

                Button {
                    engine.backspace()
                    WKInterfaceDevice.current().play(.click)
                } label: {
                    Image(systemName: "delete.left")
                        .font(.system(size: 12))
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                        .background(Color.gray.opacity(0.42), in: RoundedRectangle(cornerRadius: 5, style: .continuous))
                }
                .buttonStyle(.plain)
            }
        }
        .padding(.top, 2)
    }

    private func keyCap(
        label: String? = nil,
        systemImage: String? = nil,
        frame: CGRect,
        isHighlighted: Bool,
        isAction: Bool,
        activeTint: Color? = nil
    ) -> some View {
        let fill: Color = if let activeTint {
            activeTint
        } else if isHighlighted {
            Color.blue.opacity(0.75)
        } else if isAction {
            Color.gray.opacity(0.42)
        } else {
            Color.gray.opacity(0.26)
        }

        return Group {
            if let systemImage {
                Image(systemName: systemImage)
                    .font(.system(size: 12, weight: .medium))
            } else if let label {
                Text(label)
                    .font(.system(size: label.count > 1 ? 11 : 14, weight: .medium))
            }
        }
        .foregroundStyle(.white)
        .frame(width: frame.width, height: frame.height)
        .background(fill, in: RoundedRectangle(cornerRadius: 5, style: .continuous))
        .position(x: frame.midX, y: frame.midY)
    }

    private var shiftSymbolName: String {
        switch engine.shiftState {
        case .off: "shift"
        case .once: "shift.fill"
        case .locked: "capslock.fill"
        }
    }

    private static let numberRows: [[String]] = [
        ["1", "2", "3", "4", "5", "6", "7", "8", "9", "0"],
        ["-", "/", ":", ";", "(", ")", "$", "&", "@"],
        ["\"", ".", ",", "?", "!", "'"],
    ]

    private static let symbolRows: [[String]] = [
        ["[", "]", "{", "}", "#", "%", "^", "*", "+", "="],
        ["_", "\\", "|", "~", "<", ">", "€", "£", "¥"],
        [".", ",", "?", "!", "'", "•"],
    ]
}

