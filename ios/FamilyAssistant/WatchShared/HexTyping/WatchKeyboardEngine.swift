import CoreGraphics
import Foundation
import Observation

struct WatchLettersGeometry: Equatable, Sendable {
    struct LetterSpec: Equatable, Sendable {
        let character: Character
        let frame: CGRect
    }

    let letterSpecs: [LetterSpec]
    let shiftFrame: CGRect
    let backspaceFrame: CGRect
    let layerFrame: CGRect
    let spaceFrame: CGRect
    let periodFrame: CGRect
    let questionFrame: CGRect
    let decoderKeys: TypingDecoder.Keys

    private static let row0: [Character] = Array("qwertyuiop")
    private static let row1: [Character] = Array("asdfghjkl")
    private static let row2: [Character] = Array("zxcvbnm")

    init(size: CGSize) {
        let colGap: CGFloat = 2
        let rowGap: CGFloat = 3
        let rows: CGFloat = 4
        let keyHeight = max(18, floor((size.height - rowGap * (rows - 1)) / rows))
        let colWidth = max(12, (size.width - colGap * 9) / 10)
        let pitchX = colWidth + colGap
        let pitchY = keyHeight + rowGap

        var specs: [LetterSpec] = []
        var centres: [Character: CGPoint] = [:]

        for (i, ch) in Self.row0.enumerated() {
            let x = CGFloat(i) * pitchX
            let rect = CGRect(x: x, y: 0, width: colWidth, height: keyHeight)
            specs.append(LetterSpec(character: ch, frame: rect))
            centres[ch] = CGPoint(x: rect.midX, y: rect.midY)
        }

        let row1Inset = (size.width - (CGFloat(Self.row1.count) * colWidth + CGFloat(Self.row1.count - 1) * colGap)) / 2
        for (i, ch) in Self.row1.enumerated() {
            let x = row1Inset + CGFloat(i) * pitchX
            let rect = CGRect(x: x, y: pitchY, width: colWidth, height: keyHeight)
            specs.append(LetterSpec(character: ch, frame: rect))
            centres[ch] = CGPoint(x: rect.midX, y: rect.midY)
        }

        let row2LettersWidth = CGFloat(Self.row2.count) * colWidth + CGFloat(Self.row2.count - 1) * colGap
        let row2StartX = (size.width - row2LettersWidth) / 2
        let row2Y = 2 * pitchY
        for (i, ch) in Self.row2.enumerated() {
            let x = row2StartX + CGFloat(i) * pitchX
            let rect = CGRect(x: x, y: row2Y, width: colWidth, height: keyHeight)
            specs.append(LetterSpec(character: ch, frame: rect))
            centres[ch] = CGPoint(x: rect.midX, y: rect.midY)
        }

        let sideActionWidth = max(16, row2StartX - colGap)
        shiftFrame = CGRect(x: 0, y: row2Y, width: sideActionWidth, height: keyHeight)
        backspaceFrame = CGRect(x: size.width - sideActionWidth, y: row2Y, width: sideActionWidth, height: keyHeight)

        let row3Y = 3 * pitchY
        let layerWidth = max(28, floor(size.width * 0.20))
        let punctWidth = max(20, floor(size.width * 0.13))
        let spaceWidth = max(40, size.width - layerWidth - 2 * punctWidth - 3 * colGap)
        layerFrame = CGRect(x: 0, y: row3Y, width: layerWidth, height: keyHeight)
        spaceFrame = CGRect(x: layerWidth + colGap, y: row3Y, width: spaceWidth, height: keyHeight)
        periodFrame = CGRect(x: spaceFrame.maxX + colGap, y: row3Y, width: punctWidth, height: keyHeight)
        questionFrame = CGRect(
            x: periodFrame.maxX + colGap,
            y: row3Y,
            width: max(18, size.width - periodFrame.maxX - colGap),
            height: keyHeight
        )

        self.letterSpecs = specs
        self.decoderKeys = TypingDecoder.Keys(
            centres: centres,
            pitch: CGSize(width: pitchX, height: pitchY),
            bottomRowY: row2Y + keyHeight / 2,
            space: spaceFrame
        )
    }

    func hitLabel(at point: CGPoint) -> String? {
        if shiftFrame.contains(point) { return "shift" }
        if backspaceFrame.contains(point) { return "backspace" }
        if layerFrame.contains(point) { return "123" }
        if spaceFrame.contains(point) { return "space" }
        if periodFrame.contains(point) { return "." }
        if questionFrame.contains(point) { return "?" }
        return letterSpecs.min { lhs, rhs in
            hypot(point.x - lhs.frame.midX, point.y - lhs.frame.midY)
                < hypot(point.x - rhs.frame.midX, point.y - rhs.frame.midY)
        }.map { String($0.character) }
    }
}

enum WatchKeyboardLayer: Equatable {
    case letters
    case numbers
    case symbols
}

enum WatchShiftState: Equatable {
    case off
    case once
    case locked
}

enum FamilyAssistantVocabulary {
    /// Proper names and Family Assistant / household terms seeded into `TypingDecoder.UserWords`.
    /// Proper-cased entries preserve their capitalization mid-sentence; lowercase entries stay lowercase.
    static let seededWords: [String] = [
        "Andrew", "Teija", "Aava", "Tuit", "CarPlay", "TestFlight", "WatchKit",
        "HomeKit", "Keycloak", "Tailscale", "thermostat", "bedroom", "kitchen",
        "garage", "bathroom", "hallway", "calendar", "schedule", "reminder",
        "reminders", "groceries", "shopping", "weather", "forecast", "lights",
        "vacuum", "aircon", "solar", "battery", "printer", "assistant", "family",
    ]
}

@MainActor
@Observable
final class WatchKeyboardEngine {
    var text: String {
        didSet {
            if text != oldValue {
                reconcileExternalTextChange()
            }
        }
    }

    var layer: WatchKeyboardLayer = .letters
    var shiftState: WatchShiftState = .once
    private(set) var candidates: [String] = []
    private(set) var selectedCandidateIndex = 0
    private(set) var activeWordText = ""

    @ObservationIgnored private var activeTaps: [CGPoint] = []
    @ObservationIgnored private var activeTyped = ""
    @ObservationIgnored private var activeUppercaseMask: [Bool] = []
    @ObservationIgnored private var activeStartsAtSentenceStart = true
    @ObservationIgnored private var activeStartIndex: String.Index?
    @ObservationIgnored private var hasExplicitCandidateSelection = false
    @ObservationIgnored private var suppressActiveAutocorrect = false

    @ObservationIgnored private var lastCommittedStartOffset: Int?
    @ObservationIgnored private var lastCommittedLength = 0
    @ObservationIgnored private var lastCommittedCandidates: [String] = []
    @ObservationIgnored private var lastCommittedIndex = 0
    @ObservationIgnored private var lastActionWasSpace = false

    @ObservationIgnored private var keys: TypingDecoder.Keys?
    @ObservationIgnored private var decoder: TypingDecoder?
    @ObservationIgnored private var validWords: HexWordList?
    @ObservationIgnored private var dynamicVocabulary: [String] = []
    @ObservationIgnored private var learnedWords: [String] = []
    @ObservationIgnored private var isMutatingInternally = false

    private static let learnedWordsDefaultsKey = "fa_watch_learned_words"
    private static let maxLearnedWords = 100

    private static let shorthandAllowlist: Set<String> = [
        "ok", "okay", "ty", "thx", "pls", "plz", "tmrw", "tbh", "idk", "imo", "imho",
        "brb", "btw", "fyi", "nvm", "rn", "pr", "ci", "ui", "api", "url", "json",
        "sql", "ssh", "cli", "ios", "watchos", "yeah", "yep", "nope", "nah", "hey",
    ]

    private static let unambiguousFixes: [String: String] = [
        "i": "I",
        "im": "I'm",
        "ive": "I've",
        "id": "I'd",
        "ill": "I'll",
        "dont": "don't",
        "cant": "can't",
        "wont": "won't",
        "didnt": "didn't",
        "doesnt": "doesn't",
        "isnt": "isn't",
        "arent": "aren't",
        "wasnt": "wasn't",
        "werent": "weren't",
        "hasnt": "hasn't",
        "havent": "haven't",
        "hadnt": "hadn't",
        "wouldnt": "wouldn't",
        "couldnt": "couldn't",
        "shouldnt": "shouldn't",
        "youre": "you're",
        "youve": "you've",
        "youd": "you'd",
        "youll": "you'll",
        "theyre": "they're",
        "theyve": "they've",
        "theyd": "they'd",
        "theyll": "they'll",
        "weve": "we've",
        "shes": "she's",
        "hes": "he's",
        "thats": "that's",
        "theres": "there's",
        "heres": "here's",
        "wheres": "where's",
        "whos": "who's",
        "whats": "what's",
        "hows": "how's",
        "whens": "when's",
        "whys": "why's",
        "lets": "let's",
        "i'm": "I'm",
        "i've": "I've",
        "i'd": "I'd",
        "i'll": "I'll",
    ]

    init(
        initialText: String = "",
        bundle: Bundle = .main,
        parameters: TypingDecoder.Parameters? = nil
    ) {
        self.text = initialText
        if let stored = UserDefaults.standard.stringArray(forKey: Self.learnedWordsDefaultsKey) {
            self.learnedWords = stored
        }
        if let model = TypingDecoderModel.bundled("en", bundle: bundle) {
            var dec = TypingDecoder(model: model, parameters: parameters ?? .watchOS(for: model.language))
            dec.properNouns = HexWordList.bundled("en", "names", bundle: bundle)
            self.decoder = dec
            self.validWords = HexWordList.bundled("en", "valid", bundle: bundle)
            rebuildUserWords()
        }
        updateShiftForContext()
    }

    var hasModel: Bool {
        decoder != nil
    }

    func updateGeometry(_ keys: TypingDecoder.Keys) {
        self.keys = keys
    }

    func addVocabulary(_ words: [String]) {
        var added = false
        for raw in words {
            for token in raw.split(whereSeparator: { !$0.isLetter && $0 != "'" }) {
                let word = String(token)
                guard word.count >= 2 else { continue }
                if !dynamicVocabulary.contains(where: { $0.caseInsensitiveCompare(word) == .orderedSame }) {
                    dynamicVocabulary.append(word)
                    added = true
                }
            }
        }
        if added {
            rebuildUserWords()
        }
    }

    func nearestLetter(to point: CGPoint) -> Character? {
        guard let keys else { return nil }
        return keys.centres.min { lhs, rhs in
            let dl = hypot(point.x - lhs.value.x, point.y - lhs.value.y)
            let dr = hypot(point.x - rhs.value.x, point.y - rhs.value.y)
            return dl < dr
        }?.key
    }

    func tapLetter(at point: CGPoint) {
        guard let letter = nearestLetter(to: point) else { return }
        tapLetter(letter, at: point)
    }

    func tapLetter(_ letter: Character, at point: CGPoint? = nil) {
        reconcilePreviewedActiveTextBeforeEdit()
        let lower = Character(letter.lowercased())
        let tapPoint = point ?? keys?.centres[lower] ?? .zero
        lastActionWasSpace = false
        clearLastCommitted()

        if activeTyped.isEmpty {
            resumeTrailingWordIfNeeded()
        }

        let isUpper = shiftState != .off
        activeTaps.append(tapPoint)
        activeTyped.append(lower)
        activeUppercaseMask.append(isUpper)

        let displayChar = isUpper ? String(lower).uppercased() : String(lower)
        mutateText { $0.append(displayChar) }

        if shiftState == .once {
            shiftState = .off
        }

        activeWordText = currentActiveSlice()
        refreshActiveCandidates()
    }

    func commitSpace() {
        clearLastCommitted()

        if !activeTyped.isEmpty {
            commitActiveWord(chosen: resolvedActiveCandidate(), appendSpace: true, learnIfLiteral: false)
            return
        }

        if lastActionWasSpace,
           text.hasSuffix(" "),
           text.count >= 2,
           let beforeSpace = text.dropLast().last,
           !beforeSpace.isWhitespace,
           !".?!".contains(beforeSpace)
        {
            mutateText {
                $0.removeLast()
                $0.append(". ")
            }
            shiftState = .once
            lastActionWasSpace = false
            return
        }

        mutateText { $0.append(" ") }
        lastActionWasSpace = true
        updateShiftForContext()
    }

    @discardableResult
    func finalizePendingWord() -> Bool {
        clearLastCommitted()
        guard !activeTyped.isEmpty else { return false }
        commitActiveWord(chosen: resolvedActiveCandidate(), appendSpace: false, learnIfLiteral: false)
        return true
    }

    func tapSymbol(_ symbol: String) {
        lastActionWasSpace = false
        clearLastCommitted()

        if symbol == "'" {
            reconcilePreviewedActiveTextBeforeEdit()
            if activeTyped.isEmpty {
                resumeTrailingWordIfNeeded()
            }
            if !activeTyped.isEmpty {
                // Keep contractions/possessives together so the suffix isn't decoded as a separate word.
                activeTaps.append(.zero)
                activeTyped.append("'")
                activeUppercaseMask.append(false)
                mutateText { $0.append("'") }
                activeWordText = currentActiveSlice()
                refreshActiveCandidates()
            } else {
                clearActiveWord()
                mutateText { $0.append("'") }
            }
            return
        }

        if !activeTyped.isEmpty {
            replaceActiveWord(with: resolvedActiveCandidate())
            clearActiveWord()
        }

        mutateText { $0.append(symbol) }
        updateShiftForContext()
    }

    func backspace() {
        lastActionWasSpace = false
        clearLastCommitted()

        reconcilePreviewedActiveTextBeforeEdit()

        if !activeTyped.isEmpty {
            activeTaps.removeLast()
            activeTyped.removeLast()
            activeUppercaseMask.removeLast()
            mutateText {
                if !$0.isEmpty { $0.removeLast() }
            }
            if activeTyped.isEmpty {
                clearActiveWord()
                updateShiftForContext()
            } else {
                activeWordText = currentActiveSlice()
                refreshActiveCandidates()
            }
            return
        }

        guard !text.isEmpty else { return }
        mutateText { $0.removeLast() }
        updateShiftForContext()
    }

    func deleteWord() {
        lastActionWasSpace = false
        clearLastCommitted()

        if !activeTyped.isEmpty {
            let start = activeStartIndex ?? text.endIndex
            mutateText {
                if start <= $0.endIndex {
                    $0.removeSubrange(start..<$0.endIndex)
                }
            }
            clearActiveWord()
            updateShiftForContext()
            return
        }

        guard !text.isEmpty else { return }
        mutateText { str in
            while let last = str.last, last.isWhitespace {
                str.removeLast()
            }
            while let last = str.last, !last.isWhitespace {
                str.removeLast()
            }
        }
        updateShiftForContext()
    }

    func toggleShift() {
        switch shiftState {
        case .off: shiftState = .once
        case .once: shiftState = .locked
        case .locked: shiftState = .off
        }
    }

    @discardableResult
    func cycleCandidate(delta: Int) -> Bool {
        guard delta != 0, candidates.count > 1 else { return false }
        let next = (selectedCandidateIndex + delta + candidates.count) % candidates.count
        return applyCandidateIndex(next, commitWithSpace: false)
    }

    @discardableResult
    func selectCandidate(at index: Int) -> Bool {
        applyCandidateIndex(index, commitWithSpace: !activeTyped.isEmpty)
    }

    // MARK: - Private

    @discardableResult
    private func applyCandidateIndex(_ index: Int, commitWithSpace: Bool) -> Bool {
        guard candidates.indices.contains(index) else { return false }
        let chosen = candidates[index]

        if !activeTyped.isEmpty {
            selectedCandidateIndex = index
            hasExplicitCandidateSelection = true
            if commitWithSpace {
                commitActiveWord(chosen: chosen, appendSpace: true, learnIfLiteral: true)
            } else {
                replaceActiveWord(with: chosen)
                activeWordText = currentActiveSlice()
            }
            return true
        }

        if let offset = lastCommittedStartOffset,
           offset + lastCommittedLength <= text.count,
           lastCommittedCandidates.indices.contains(index)
        {
            let start = text.index(text.startIndex, offsetBy: offset)
            let end = text.index(start, offsetBy: lastCommittedLength)
            mutateText {
                $0.replaceSubrange(start..<end, with: chosen)
            }
            lastCommittedLength = chosen.count
            lastCommittedIndex = index
            selectedCandidateIndex = index
            return true
        }

        return false
    }

    private func refreshActiveCandidates() {
        hasExplicitCandidateSelection = false
        let literal = currentActiveSlice()
        guard !activeTyped.isEmpty else {
            candidates = []
            selectedCandidateIndex = 0
            return
        }

        var list: [String] = []
        if let decision = decodeActiveWord() {
            if let replacement = decision.replacement {
                list.append(applyCasing(replacement))
            }
            for reading in decision.readings {
                let cased = applyCasing(reading.text)
                if !list.contains(where: { $0.caseInsensitiveCompare(cased) == .orderedSame }) {
                    list.append(cased)
                }
            }
            for nearMiss in decision.nearMisses {
                let cased = applyCasing(nearMiss.text)
                if !list.contains(where: { $0.caseInsensitiveCompare(cased) == .orderedSame }) {
                    list.append(cased)
                }
            }
        }

        if let fix = Self.unambiguousFixes[activeTyped] {
            let cased = applyCasing(fix, forceExactCase: true)
            if !list.contains(where: { $0.caseInsensitiveCompare(cased) == .orderedSame }) {
                list.insert(cased, at: 0)
            }
        } else if let custom = matchingCustomWord(for: activeTyped), custom != literal {
            let cased = applyCasing(custom, forceExactCase: true)
            if !list.contains(where: { $0 == cased }) {
                list.insert(cased, at: 0)
            }
        }

        // Align candidates[0] with resolvedActiveCandidate() so Crown cycling and default commit agree.
        if let preferred = preferredAutocorrectCandidate() {
            if let existing = list.firstIndex(where: { $0 == preferred }) {
                list.remove(at: existing)
            }
            list.insert(preferred, at: 0)
            if !list.contains(where: { $0 == literal }) {
                list.insert(literal, at: min(1, list.count))
            }
        } else {
            if let existing = list.firstIndex(where: { $0 == literal }) {
                list.remove(at: existing)
            }
            list.insert(literal, at: 0)
        }

        candidates = Array(list.prefix(4))
        selectedCandidateIndex = 0
    }

    private func resolvedActiveCandidate() -> String {
        if hasExplicitCandidateSelection, candidates.indices.contains(selectedCandidateIndex) {
            return candidates[selectedCandidateIndex]
        }
        return preferredAutocorrectCandidate() ?? currentActiveSlice()
    }

    private func commitActiveWord(chosen: String, appendSpace: Bool, learnIfLiteral: Bool) {
        let startOffset = activeStartIndex.map { text.distance(from: text.startIndex, to: $0) }
            ?? max(0, text.count - currentActiveSlice().count)
        let committedCandidates = buildCommittedCandidates(chosen: chosen)
        let matchesTyped = chosen.caseInsensitiveCompare(activeTyped) == .orderedSame
        replaceActiveWord(with: chosen)
        if learnIfLiteral && matchesTyped {
            learnUserWordIfCustom(chosen)
        }

        clearActiveWord()
        if appendSpace {
            mutateText { $0.append(" ") }
            lastActionWasSpace = true
        } else {
            lastActionWasSpace = false
        }
        updateShiftForContext()

        lastCommittedStartOffset = startOffset
        lastCommittedLength = chosen.count
        lastCommittedCandidates = committedCandidates
        lastCommittedIndex = committedCandidates.firstIndex(of: chosen) ?? 0
        candidates = committedCandidates
        selectedCandidateIndex = lastCommittedIndex
    }

    /// Reconciles active tap/letter buffers if a multi-word or substituted Crown preview is edited.
    private func reconcilePreviewedActiveTextBeforeEdit() {
        guard !activeTyped.isEmpty, hasExplicitCandidateSelection else { return }
        hasExplicitCandidateSelection = false

        let previewed = currentActiveSlice()
        if previewed.lowercased() == activeTyped {
            // Same letters (at most case differed): keep original spatial taps intact.
            activeUppercaseMask = previewed.map(\.isUppercase)
            activeWordText = previewed
            return
        }

        let tail: String
        if let sepIdx = previewed.lastIndex(where: { !(($0.isASCII && $0.isLetter) || $0 == "'") }) {
            let tailStart = previewed.index(after: sepIdx)
            let advance = previewed.distance(from: previewed.startIndex, to: tailStart)
            if let currentStart = activeStartIndex {
                activeStartIndex = text.index(currentStart, offsetBy: advance, limitedBy: text.endIndex)
            }
            tail = String(previewed[tailStart...])
        } else {
            tail = previewed
        }

        guard !tail.isEmpty else {
            clearActiveWord()
            return
        }

        let newTyped = tail.lowercased()
        if activeTyped.hasSuffix(newTyped), activeTaps.count >= newTyped.count {
            activeTaps = Array(activeTaps.suffix(newTyped.count))
        } else {
            activeTaps = newTyped.map { keys?.centres[$0] ?? .zero }
        }
        activeTyped = newTyped
        activeUppercaseMask = tail.map(\.isUppercase)
        activeStartsAtSentenceStart = activeStartIndex.map { isAtSentenceStart(String(text[..<$0])) }
            ?? isAtSentenceStart(text)
        activeWordText = tail
    }

    private func preferredAutocorrectCandidate() -> String? {
        guard !suppressActiveAutocorrect, !Self.shorthandAllowlist.contains(activeTyped) else { return nil }
        if let fix = Self.unambiguousFixes[activeTyped] {
            return applyCasing(fix, forceExactCase: true)
        }
        if let decision = decodeActiveWord(), let replacement = decision.replacement {
            return applyCasing(replacement)
        }
        if let custom = matchingCustomWord(for: activeTyped) {
            let cased = applyCasing(custom, forceExactCase: true)
            if cased != currentActiveSlice() {
                return cased
            }
        }
        return nil
    }

    private func decodeActiveWord() -> TypingDecoder.Decision? {
        guard !suppressActiveAutocorrect,
              let decoder, let keys, !activeTyped.isEmpty, activeTaps.count == activeTyped.count
        else {
            return nil
        }
        let previous = previousCommittedWord()
        let literalValid = isWordValid(activeTyped)
        return decoder.decide(
            taps: activeTaps,
            typed: activeTyped,
            previous: previous,
            literalIsValid: literalValid,
            keys: keys
        )
    }

    private func buildCommittedCandidates(chosen: String) -> [String] {
        var out: [String] = [chosen]
        for candidate in candidates where !out.contains(candidate) {
            out.append(candidate)
        }
        let literal = applyCasing(activeTyped)
        if !out.contains(literal) {
            out.append(literal)
        }
        return Array(out.prefix(4))
    }

    private func isWordValid(_ word: String) -> Bool {
        if Self.shorthandAllowlist.contains(word) { return true }
        if decoder?.model.index(of: word) != nil { return true }
        if validWords?.contains(word) == true { return true }
        if let model = decoder?.model, let codes = model.encode(word), decoder?.userWords.index(of: codes) != nil {
            return true
        }
        return false
    }

    private func applyCasing(_ word: String, forceExactCase: Bool = false) -> String {
        if forceExactCase {
            if activeStartsAtSentenceStart, let first = word.first, first.isLowercase {
                return first.uppercased() + word.dropFirst()
            }
            return word
        }

        // Preserve UserWords proper casing (e.g. Andrew, Teija, CarPlay, Tuit) mid-sentence.
        if let custom = matchingCustomWord(for: word) {
            return custom
        }

        if let fix = Self.unambiguousFixes[word.lowercased()], fix.first?.isUppercase == true {
            return fix
        }

        if word.count >= 2, !activeUppercaseMask.isEmpty, activeUppercaseMask.allSatisfy({ $0 }) {
            return word.uppercased()
        }

        if activeStartsAtSentenceStart || activeUppercaseMask.first == true {
            guard let first = word.first else { return word }
            return first.uppercased() + word.dropFirst()
        }
        return word
    }

    private func matchingCustomWord(for lowerOrMixed: String) -> String? {
        let allCustom = FamilyAssistantVocabulary.seededWords + dynamicVocabulary + learnedWords
        return allCustom.first {
            $0.caseInsensitiveCompare(lowerOrMixed) == .orderedSame
                && $0.contains(where: \.isUppercase)
        }
    }

    private func learnUserWordIfCustom(_ word: String) {
        let lower = word.lowercased()
        guard lower.count >= 3,
              decoder?.model.index(of: lower) == nil,
              validWords?.contains(lower) != true,
              !learnedWords.contains(where: { $0.caseInsensitiveCompare(word) == .orderedSame })
        else {
            return
        }
        learnedWords.insert(word, at: 0)
        if learnedWords.count > Self.maxLearnedWords {
            learnedWords.removeLast(learnedWords.count - Self.maxLearnedWords)
        }
        UserDefaults.standard.set(learnedWords, forKey: Self.learnedWordsDefaultsKey)
        rebuildUserWords()
    }

    private func rebuildUserWords() {
        guard var decoder else { return }
        let combined = FamilyAssistantVocabulary.seededWords + dynamicVocabulary + learnedWords
        decoder.userWords = TypingDecoder.UserWords(combined, model: decoder.model)
        self.decoder = decoder
    }

    private func previousCommittedWord() -> String? {
        guard let start = activeStartIndex, start > text.startIndex else { return nil }
        let prefix = text[..<start]
        let trimmed = prefix.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let lastToken = trimmed.split(whereSeparator: \.isWhitespace).last else { return nil }
        let cleaned = lastToken.trimmingCharacters(in: .punctuationCharacters).lowercased()
        return cleaned.isEmpty ? nil : cleaned
    }

    private func currentActiveSlice() -> String {
        guard let start = activeStartIndex, start <= text.endIndex else {
            return activeTyped
        }
        return String(text[start..<text.endIndex])
    }

    private func replaceActiveWord(with replacement: String) {
        let start = activeStartIndex ?? text.index(text.endIndex, offsetBy: -min(text.count, currentActiveSlice().count))
        mutateText {
            if start <= $0.endIndex {
                $0.replaceSubrange(start..<$0.endIndex, with: replacement)
            }
        }
    }

    private func resumeTrailingWordIfNeeded() {
        var tokenStart = text.endIndex
        while tokenStart > text.startIndex {
            let prevIdx = text.index(before: tokenStart)
            let ch = text[prevIdx]
            guard (ch.isASCII && ch.isLetter) || ch == "'" else { break }
            tokenStart = prevIdx
        }

        let token = String(text[tokenStart..<text.endIndex])
        let hasLetters = token.contains { $0.isASCII && $0.isLetter }

        if hasLetters, Self.isWordBoundaryBefore(text[..<tokenStart]) {
            let lowerToken = token.lowercased()
            activeStartIndex = tokenStart
            activeStartsAtSentenceStart = isAtSentenceStart(String(text[..<tokenStart]))
            activeTyped = lowerToken
            activeUppercaseMask = token.map(\.isUppercase)
            activeTaps = lowerToken.map { $0 == "'" ? .zero : (keys?.centres[$0] ?? .zero) }
            suppressActiveAutocorrect = false
        } else {
            activeStartIndex = text.endIndex
            activeStartsAtSentenceStart = isAtSentenceStart(text)
            suppressActiveAutocorrect = !Self.isWordBoundaryBefore(text[..<text.endIndex])
        }
    }

    private static func isWordBoundaryBefore(_ prefix: Substring) -> Bool {
        guard let prev = prefix.last else { return true }
        if prev.isWhitespace { return true }
        return "([{\"'“‘-–—".contains(prev)
    }

    private func clearActiveWord() {
        activeTaps.removeAll()
        activeTyped = ""
        activeUppercaseMask.removeAll()
        activeStartIndex = nil
        activeWordText = ""
        hasExplicitCandidateSelection = false
        suppressActiveAutocorrect = false
        candidates = []
        selectedCandidateIndex = 0
    }

    private func clearLastCommitted() {
        lastCommittedStartOffset = nil
        lastCommittedLength = 0
        lastCommittedCandidates = []
        lastCommittedIndex = 0
    }

    private func isAtSentenceStart(_ string: String) -> Bool {
        let trimmed = string.trimmingCharacters(in: CharacterSet(charactersIn: " "))
        if trimmed.isEmpty { return true }
        if string.hasSuffix("\n") { return true }
        if string.hasSuffix(" "), let prev = trimmed.last, ".?!".contains(prev) {
            return true
        }
        return false
    }

    private func updateShiftForContext() {
        if shiftState == .locked { return }
        shiftState = isAtSentenceStart(text) ? .once : .off
    }

    private func mutateText(_ body: (inout String) -> Void) {
        isMutatingInternally = true
        defer { isMutatingInternally = false }
        body(&text)
    }

    private func reconcileExternalTextChange() {
        guard !isMutatingInternally else { return }
        clearActiveWord()
        clearLastCommitted()
        lastActionWasSpace = false
        updateShiftForContext()
    }
}
