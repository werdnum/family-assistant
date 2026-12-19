// Ported from anomalyco/hex (MIT License, Copyright (c) 2026 Christopher Langton).
import CoreGraphics
import Darwin
import Foundation

/// The spatial decoder's word list and bigram language model, memory-mapped read-only from
/// a `.hextm` v3 file. Mapped pages are clean and file-backed, so watchOS can drop them under
/// pressure instead of holding a large heap table.
nonisolated final class TypingDecoderModel: @unchecked Sendable {
    let wordCount: Int
    let bigramCount: Int
    let byteCount: Int
    let language: String
    let codes: [Character: UInt8]
    let characters: [Character]
    let baseCodes: [UInt8]
    let apostropheCode: UInt8?
    private let base: UnsafeRawPointer
    private let offsetsAt: Int
    private let unigramAt: Int
    private let pairRowsAt: Int
    private let pairWordsAt: Int
    private let pairCostsAt: Int
    private let blobAt: Int

    init?(url: URL) {
        let fd = open(url.path, O_RDONLY)
        guard fd >= 0 else { return nil }
        defer { close(fd) }
        var info = stat()
        guard fstat(fd, &info) == 0, info.st_size >= 28 else { return nil }
        let size = Int(info.st_size)
        guard let mapped = mmap(nil, size, PROT_READ, MAP_PRIVATE, fd, 0), mapped != MAP_FAILED else { return nil }
        let base = UnsafeRawPointer(mapped)
        func u32(_ at: Int) -> Int { Int(base.loadUnaligned(fromByteOffset: at, as: UInt32.self)) }
        let magic = base.loadUnaligned(as: UInt32.self)
        guard magic == 0x4D54_5848, u32(4) == 3 else { munmap(mapped, size); return nil } // "HXTM" v3
        let words = u32(8), bigrams = u32(12), blob = u32(16), letters = u32(20)
        guard letters < 255, 28 + 8 * letters <= size else { munmap(mapped, size); return nil }
        let languageBytes = (0..<4).map { base.load(fromByteOffset: 24 + $0, as: UInt8.self) }.filter { $0 != 0 }
        var codes: [Character: UInt8] = [:]
        var characters = [Character](repeating: " ", count: letters + 1)
        var baseCodes = [UInt8](repeating: 0, count: letters + 1)
        for i in 0..<letters {
            let at = 28 + 8 * i
            guard let scalar = Unicode.Scalar(u32(at)) else { munmap(mapped, size); return nil }
            let code = Int(base.load(fromByteOffset: at + 4, as: UInt8.self))
            let baseCode = base.load(fromByteOffset: at + 5, as: UInt8.self)
            guard code >= 1, code <= letters, baseCode >= 1, Int(baseCode) <= letters else {
                munmap(mapped, size)
                return nil
            }
            codes[Character(scalar)] = UInt8(code)
            characters[code] = Character(scalar)
            baseCodes[code] = baseCode
        }
        let offsetsAt = 28 + 8 * letters
        let unigramAt = offsetsAt + 4 * (words + 1)
        var rowsAt = unigramAt + words
        rowsAt += (4 - rowsAt % 4) % 4
        let pairWordsAt = rowsAt + 4 * (words + 1)
        let pairCostsAt = pairWordsAt + 4 * bigrams
        let blobAt = pairCostsAt + bigrams
        guard blobAt + blob == size else { munmap(mapped, size); return nil }
        self.base = base
        self.byteCount = size
        self.language = String(decoding: languageBytes, as: UTF8.self)
        self.codes = codes
        self.characters = characters
        self.baseCodes = baseCodes
        self.apostropheCode = codes["'"]
        self.wordCount = words
        self.bigramCount = bigrams
        self.offsetsAt = offsetsAt
        self.unigramAt = unigramAt
        self.pairRowsAt = rowsAt
        self.pairWordsAt = pairWordsAt
        self.pairCostsAt = pairCostsAt
        self.blobAt = blobAt
    }

    deinit {
        munmap(UnsafeMutableRawPointer(mutating: base), byteCount)
    }

    @inline(__always) private func start(_ i: Int) -> Int {
        Int(base.loadUnaligned(fromByteOffset: offsetsAt + 4 * i, as: UInt32.self))
    }

    @inline(__always) func length(_ i: Int) -> Int { start(i + 1) - start(i) }

    @inline(__always) func byte(_ i: Int, _ depth: Int) -> Int {
        let s = start(i)
        guard depth < start(i + 1) - s else { return -1 }
        return Int(base.load(fromByteOffset: blobAt + s + depth, as: UInt8.self))
    }

    func word(_ i: Int) -> String {
        let s = start(i)
        return String((s..<start(i + 1)).map { characters[Int(base.load(fromByteOffset: blobAt + $0, as: UInt8.self))] })
    }

    func encode(_ word: String) -> [UInt8]? {
        var out: [UInt8] = []
        for c in word {
            guard let code = codes[c] else { return nil }
            out.append(code)
        }
        return out
    }

    @inline(__always) func unigramCost(_ i: Int) -> Double {
        Double(base.load(fromByteOffset: unigramAt + i, as: UInt8.self)) / 8
    }

    func bigramCost(_ a: Int, _ b: Int) -> Double? {
        guard a >= 0, a < wordCount else { return nil }
        var lo = Int(base.loadUnaligned(fromByteOffset: pairRowsAt + 4 * a, as: UInt32.self))
        let end = Int(base.loadUnaligned(fromByteOffset: pairRowsAt + 4 * (a + 1), as: UInt32.self))
        guard lo <= end, end <= bigramCount else { return nil }
        var hi = end
        let target = UInt32(b)
        while lo < hi {
            let mid = (lo + hi) / 2
            if base.loadUnaligned(fromByteOffset: pairWordsAt + 4 * mid, as: UInt32.self) < target {
                lo = mid + 1
            } else {
                hi = mid
            }
        }
        guard lo < end, base.loadUnaligned(fromByteOffset: pairWordsAt + 4 * lo, as: UInt32.self) == target else {
            return nil
        }
        return Double(base.load(fromByteOffset: pairCostsAt + lo, as: UInt8.self)) / 8
    }

    func index(of word: String) -> Int? {
        guard let bytes = encode(word) else { return nil }
        return index(ofCodes: bytes)
    }

    func hasPair(_ first: String, _ second: String) -> Bool {
        guard let a = index(of: first), let b = index(of: second) else { return false }
        return bigramCost(a, b) != nil
    }

    func cost(of word: String, after previous: String?) -> Double? {
        guard let i = index(of: word) else { return nil }
        let backoff = 0.92 + unigramCost(i)
        guard let previous, let a = index(of: previous), let pair = bigramCost(a, i) else { return backoff }
        return min(pair, backoff)
    }

    func nextWords(after previous: String, allowing: (String) -> Bool) -> [String] {
        guard let a = index(of: previous) else { return [] }
        let start = Int(base.loadUnaligned(fromByteOffset: pairRowsAt + 4 * a, as: UInt32.self))
        let end = Int(base.loadUnaligned(fromByteOffset: pairRowsAt + 4 * (a + 1), as: UInt32.self))
        guard start <= end, end <= bigramCount else { return [] }
        var best: [(rank: Int, text: String)] = []
        for i in start..<end {
            let cost = Int(base.load(fromByteOffset: pairCostsAt + i, as: UInt8.self))
            let b = Int(base.loadUnaligned(fromByteOffset: pairWordsAt + 4 * i, as: UInt32.self))
            guard b < wordCount else { continue }
            let rank = cost * 256 + Int(base.load(fromByteOffset: unigramAt + b, as: UInt8.self))
            if best.count == 3, rank >= best[2].rank { continue }
            let text = word(b)
            guard allowing(text) else { continue }
            let at = best.firstIndex { rank < $0.rank } ?? best.count
            best.insert((rank, text), at: at)
            if best.count > 3 { best.removeLast() }
        }
        return best.map(\.text)
    }

    func completions(
        of prefix: String,
        after previous: String?,
        allowing: (String) -> Bool
    ) -> [String] {
        guard let codes = encode(prefix), (1...6).contains(codes.count) else { return [] }
        var lo = 0, hi = wordCount
        for (depth, code) in codes.enumerated() {
            (lo, hi) = narrow(lo, hi, depth: depth, byte: Int(code))
            if lo == hi { return [] }
        }
        var link = 0, end = 0
        if let previous, let a = index(of: previous) {
            link = Int(base.loadUnaligned(fromByteOffset: pairRowsAt + 4 * a, as: UInt32.self))
            end = Int(base.loadUnaligned(fromByteOffset: pairRowsAt + 4 * (a + 1), as: UInt32.self))
            guard link <= end, end <= bigramCount else { return [] }
            var upper = end
            while link < upper {
                let mid = (link + upper) / 2
                if follower(mid) < lo { link = mid + 1 } else { upper = mid }
            }
        }
        let keep = 2
        var best: [(rank: Int, cost: Int, index: Int, text: String)] = []
        var next = link < end ? follower(link) : hi
        for i in lo..<hi {
            let unigram = Int(base.load(fromByteOffset: unigramAt + i, as: UInt8.self))
            var cost = unigram + 7
            if i == next {
                cost = min(cost, Int(base.load(fromByteOffset: pairCostsAt + link, as: UInt8.self)))
                link += 1
                next = link < end ? follower(link) : hi
            }
            let rank = cost * 256 + unigram
            guard length(i) > codes.count, length(i) <= codes.count + 8,
                  best.count < keep || rank < best[keep - 1].rank else { continue }
            let text = word(i)
            guard allowing(text) else { continue }
            let at = best.firstIndex { rank < $0.rank } ?? best.count
            best.insert((rank, cost, i, text), at: at)
            if best.count > keep { best.removeLast() }
        }
        return best.map(\.text)
    }

    @inline(__always) private func follower(_ link: Int) -> Int {
        Int(base.loadUnaligned(fromByteOffset: pairWordsAt + 4 * link, as: UInt32.self))
    }

    func index(ofCodes bytes: some Collection<UInt8>, extra: UInt8? = nil) -> Int? {
        var lo = 0, hi = wordCount
        for (depth, b) in bytes.enumerated() {
            (lo, hi) = narrow(lo, hi, depth: depth, byte: Int(b))
            if lo >= hi { return nil }
        }
        if let extra {
            (lo, hi) = narrow(lo, hi, depth: bytes.count, byte: Int(extra))
            if lo >= hi { return nil }
            return length(lo) == bytes.count + 1 ? lo : nil
        }
        return length(lo) == bytes.count ? lo : nil
    }
}

nonisolated protocol TypingDecoderWords {
    var wordCount: Int { get }
    func length(_ i: Int) -> Int
    func byte(_ i: Int, _ depth: Int) -> Int
}

extension TypingDecoderWords {
    func narrow(_ lo: Int, _ hi: Int, depth: Int, byte target: Int) -> (Int, Int) {
        var a = lo, b = hi
        while a < b {
            let mid = (a + b) / 2
            if byte(mid, depth) < target { a = mid + 1 } else { b = mid }
        }
        var c = a, d = hi
        while c < d {
            let mid = (c + d) / 2
            if byte(mid, depth) <= target { c = mid + 1 } else { d = mid }
        }
        return (a, c)
    }
}

extension TypingDecoderModel: TypingDecoderWords {}

extension TypingDecoder {
    struct UserWords: TypingDecoderWords, Sendable {
        private(set) var codes: [[UInt8]] = []
        private(set) var texts: [String] = []
        private var lookup: [[UInt8]: Int] = [:]

        init() {}

        init(_ words: [String], model: TypingDecoderModel) {
            var byCodes: [[UInt8]: String] = [:]
            for word in words {
                guard word.count >= 2, word.allSatisfy({ $0.isLetter || $0 == "'" }),
                      let encoded = model.encode(word.lowercased()) else { continue }
                if byCodes[encoded] == nil { byCodes[encoded] = word }
            }
            codes = byCodes.keys.sorted { $0.lexicographicallyPrecedes($1) }
            texts = codes.map { byCodes[$0]! }
            for (i, c) in codes.enumerated() { lookup[c] = i }
        }

        var wordCount: Int { codes.count }
        var isEmpty: Bool { codes.isEmpty }
        func length(_ i: Int) -> Int { codes[i].count }
        func byte(_ i: Int, _ depth: Int) -> Int { depth < codes[i].count ? Int(codes[i][depth]) : -1 }
        func index(of encoded: [UInt8]) -> Int? { lookup[encoded] }
    }
}

extension TypingDecoderModel {
    @MainActor static func bundled(_ language: String, bundle: Bundle = .main) -> TypingDecoderModel? {
        let key = "\(bundle.bundlePath)|\(language)"
        if let cached = loaded[key] { return cached }
        let url = bundle.url(forResource: language, withExtension: "hextm")
        let model = url.flatMap { TypingDecoderModel(url: $0) }
        loaded[key] = model
        return model
    }

    @MainActor private static var loaded: [String: TypingDecoderModel?] = [:]
}

/// Classical probabilistic noisy-channel word decoder from Hex:
/// 2D Gaussian tap likelihoods + beam search over `TypingDecoderModel` + bigram LM.
nonisolated struct TypingDecoder: Sendable {
    struct Parameters: Equatable, Sendable {
        var sigmaX = 0.29
        var sigmaY = 0.26
        var lmWeight = 1.25
        var deletionCost = 7.0
        var insertionCost = 7.0
        var transpositionCost = 5.0
        var spaceOmissionCost = 6.0
        var spaceTapCost = 5.0
        var spaceTapWeight = 0.25
        var mergeReach = 3.0
        var maxEdits = 1
        var beam = 48
        var nearMissBeam = 96
        var candidates = 5
        var autoMargin = 2.0
        var validMargin = 7.0
        var contextualValidMargin = 5.5
        var unknownValidCost = 15.0
        var unknownCost = 22.0
        var maxTapCost = 9.0
        var splits = true
        var accentCost = 1.0
        var oneLetterWordCost = 7.0
        var userWordCost = 11.0
        var accentMargin = 2.0
        var properNounPenalty = 3.5
        var nearMissSlack = 8.0

        static func tuned(for language: String) -> Parameters {
            var p = Parameters()
            if language == "en" { p.lmWeight = 1.5 }
            if language == "es" { p.spaceTapCost = .infinity }
            return p
        }

        /// Wider spatial spread for ~17–20pt watchOS keys relative to fingertip size.
        static func watchOS(for language: String = "en") -> Parameters {
            var p = tuned(for: language)
            p.sigmaX = 0.44
            p.sigmaY = 0.40
            p.maxTapCost = 12.0
            p.validMargin = 5.5
            p.contextualValidMargin = 4.2
            return p
        }
    }

    struct Keys: Equatable, Sendable {
        var centres: [Character: CGPoint]
        var pitch: CGSize
        var bottomRowY: CGFloat
        var space: CGRect?

        init(
            centres: [Character: CGPoint],
            pitch: CGSize,
            bottomRowY: CGFloat,
            space: CGRect? = nil
        ) {
            self.centres = centres
            self.pitch = pitch
            self.bottomRowY = bottomRowY
            self.space = space
        }
    }

    struct Reading: Equatable, Sendable {
        var text: String
        var cost: Double
    }

    struct Decision: Equatable, Sendable {
        var replacement: String?
        var readings: [Reading]
        var literalCost: Double
        var nearMisses: [Reading] = []
    }

    struct NeverSuggest: Equatable, Sendable {
        struct Pair: Hashable, Sendable {
            var first: Int
            var second: Int
        }

        var words: Set<Int> = []
        var pairs: Set<Pair> = []

        init() {}

        func follows(_ word: Int, after previous: Int?) -> Bool {
            guard let previous, !pairs.isEmpty else { return false }
            return pairs.contains(Pair(first: previous, second: word))
        }

        init(_ blocked: [String], model: TypingDecoderModel) {
            for entry in blocked {
                let parts = entry.split(separator: " ").map(String.init)
                switch parts.count {
                case 1:
                    if let i = model.index(of: entry) { words.insert(i) }
                case 2:
                    if let a = model.index(of: parts[0]), let b = model.index(of: parts[1]) {
                        pairs.insert(Pair(first: a, second: b))
                    }
                default:
                    break
                }
            }
        }
    }

    let model: TypingDecoderModel
    var parameters = Parameters()
    var userWords = UserWords()
    var neverSuggest = NeverSuggest()
    static let strongProperNounShare = 90
    var properNouns: HexWordList?

    init(model: TypingDecoderModel, parameters: Parameters? = nil) {
        self.model = model
        self.parameters = parameters ?? Parameters.tuned(for: model.language)
    }

    private func properNounCost(for word: String) -> Double {
        guard parameters.properNounPenalty > 0, let properNouns else { return 0 }
        let lower = word.lowercased()
        if let codes = model.encode(lower), userWords.index(of: codes) != nil { return 0 }
        guard let share = properNouns.value(of: lower), share >= Self.strongProperNounShare else { return 0 }
        return parameters.properNounPenalty
    }

    func decide(taps: [CGPoint], typed: String, previous: String?, literalIsValid: Bool, keys: Keys) -> Decision? {
        guard taps.count == typed.count, !typed.isEmpty, let letters = model.encode(typed),
              !letters.contains(where: { $0 == model.apostropheCode }),
              let costs = Self.tapCostMatrix(taps: taps, model: model, keys: keys, parameters: parameters) else { return nil }
        let prev = previous.flatMap { model.index(of: $0) }

        var literalCost = 0.0
        for (i, code) in letters.enumerated() {
            let c = costs[i][Int(code)]
            guard c.isFinite else { return nil }
            literalCost += c
        }
        let literalIndex = model.index(ofCodes: letters)
        let literalIsYours = userWords.index(of: letters) != nil
        let literalLM = calibratedLiteralLM(
            index: literalIndex, letters: letters, valid: literalIsValid, isYours: literalIsYours, prev: prev
        )
        literalCost += parameters.lmWeight * literalLM
        let isKnownWord = literalIndex != nil || literalIsValid || literalIsYours

        var readings: [Reading] = []
        for (word, spatial) in search(
            model,
            costs,
            range: 0..<costs.count,
            limit: parameters.candidates,
            maxEdits: parameters.maxEdits,
            skipping: neverSuggest.words
        ) where word != literalIndex && !neverSuggest.follows(word, after: prev) {
            let text = model.word(word)
            let lm = lmCost(word, after: prev)
            readings.append(Reading(
                text: text,
                cost: spatial + parameters.lmWeight * lm + properNounCost(for: text)
            ))
        }
        if !userWords.isEmpty {
            for (word, spatial) in search(userWords, costs, range: 0..<costs.count, limit: 3, maxEdits: parameters.maxEdits)
            where userWords.codes[word] != letters {
                readings.append(Reading(text: userWords.texts[word], cost: spatial + parameters.lmWeight * parameters.userWordCost))
            }
        }
        if parameters.splits, letters.count >= 3 {
            readings += splitReadings(costs, taps: taps, letters: letters, keys: keys, prev: prev)
        }

        func ranked(_ list: [Reading]) -> [Reading] {
            var seen = Set<String>()
            return list.sorted { $0.cost < $1.cost }.filter {
                $0.text.lowercased() != typed && $0.cost < literalCost && seen.insert($0.text.lowercased()).inserted
            }
        }

        func choice(_ list: [Reading]) -> String? {
            guard let best = list.first else { return nil }
            let accentOnly = Self.withoutAccents(best.text.lowercased()) == Self.withoutAccents(typed)
            var margin = isKnownWord ? parameters.validMargin : parameters.autoMargin
            if isKnownWord, !literalIsYours {
                margin = contextualMargin(
                    margin,
                    typed: typed,
                    reading: best.text,
                    previous: previous,
                    literalLM: literalLM,
                    costs: costs,
                    taps: taps,
                    keys: keys
                )
            }
            if accentOnly {
                margin = min(margin, parameters.accentMargin)
            } else if isKnownWord, list.count >= 2, list[1].cost - best.cost < 0.75 {
                margin += 0.75
            }
            return literalCost - best.cost >= margin ? best.text : nil
        }

        let every = readings
        readings = ranked(every)
        var replacement = choice(readings)

        if replacement == nil, literalIndex == nil, !literalIsValid, !literalIsYours,
           model.language != "de", parameters.splits, letters.count >= 5,
           let fallback = missedSpaceReading(costs: costs, letters: letters, prev: prev, literalCost: literalCost) {
            let best = readings.first
            if best == nil || fallback.cost <= best!.cost
                || best!.text.lowercased() == fallback.text.lowercased() {
                replacement = fallback.text
                readings.removeAll { $0.text.lowercased() == fallback.text.lowercased() }
                readings.insert(fallback, at: 0)
            }
        }

        var nearMisses: [Reading] = []
        if !isKnownWord, parameters.nearMissSlack > 0 {
            var seen = Set(readings.map { $0.text.lowercased() })
            seen.insert(typed)
            var pool = every
            if readings.isEmpty,
               !pool.contains(where: { !$0.text.contains(" ") && $0.cost <= literalCost + parameters.nearMissSlack }),
               parameters.nearMissBeam > parameters.beam {
                for (word, spatial) in search(
                    model,
                    costs,
                    range: 0..<costs.count,
                    limit: parameters.candidates,
                    maxEdits: parameters.maxEdits,
                    skipping: neverSuggest.words,
                    beam: parameters.nearMissBeam
                ) where word != literalIndex && !neverSuggest.follows(word, after: prev) {
                    let text = model.word(word)
                    let lm = lmCost(word, after: prev)
                    pool.append(Reading(text: text, cost: spatial + parameters.lmWeight * lm + properNounCost(for: text)))
                }
            }
            nearMisses = Array(
                pool.filter {
                    !$0.text.contains(" ")
                        && $0.cost <= literalCost + parameters.nearMissSlack
                }
                .sorted { $0.cost < $1.cost }
                .filter { seen.insert($0.text.lowercased()).inserted }
                .prefix(2)
            )
        }
        return Decision(
            replacement: replacement,
            readings: Array(readings.prefix(3)),
            literalCost: literalCost,
            nearMisses: nearMisses
        )
    }

    static func withoutAccents(_ text: String) -> String {
        let marks: ClosedRange<UInt32> = 0x300...0x308
        let scalars = text.decomposedStringWithCanonicalMapping.unicodeScalars
            .filter { !(marks.contains($0.value) && $0.value != 0x303) }
        return String(String.UnicodeScalarView(scalars)).precomposedStringWithCanonicalMapping
    }

    private func lmCost(_ word: Int, after prev: Int?) -> Double {
        let backoff = 0.92 + model.unigramCost(word)
        guard let prev, let bigram = model.bigramCost(prev, word) else { return backoff }
        return min(bigram, backoff)
    }

    private func calibratedLiteralLM(index: Int?, letters: [UInt8], valid: Bool, isYours: Bool, prev: Int?) -> Double {
        var lm = index.map { lmCost($0, after: prev) }
            ?? (valid ? parameters.unknownValidCost : parameters.unknownCost)
        if valid, letters.count >= 4 {
            lm = min(lm, parameters.unknownValidCost)
            if model.language == "en", letters.count >= 5, let stemLM = inflectedStemLM(letters) {
                lm = min(lm, stemLM)
            }
        }
        if isYours { lm = min(lm, parameters.userWordCost) }
        return lm
    }

    private func inflectedStemLM(_ letters: [UInt8]) -> Double? {
        func code(_ ch: Character) -> UInt8? { model.codes[ch] }
        guard let s = code("s"), let e = code("e"), let d = code("d"),
              let i = code("i"), let n = code("n"), let g = code("g"),
              let l = code("l"), let y = code("y"), let r = code("r") else { return nil }
        var best: Double?
        func tryStem(_ stem: ArraySlice<UInt8>, extra: UInt8? = nil, penalty: Double) {
            guard stem.count + (extra == nil ? 0 : 1) >= 3,
                  let idx = model.index(ofCodes: stem, extra: extra) else { return }
            let c = 0.92 + model.unigramCost(idx) + penalty
            if c < best ?? .infinity { best = c }
        }
        if letters.last == s {
            tryStem(letters.dropLast(1), penalty: 1.4)
            if letters.count >= 6, letters[letters.count - 2] == e {
                tryStem(letters.dropLast(2), penalty: 1.6)
            }
        } else if letters.count >= 6, letters.suffix(2).elementsEqual([e, d]) {
            tryStem(letters.dropLast(2), penalty: 1.6)
            tryStem(letters.dropLast(1), penalty: 1.6)
        } else if letters.count >= 6, letters.suffix(2).elementsEqual([l, y]) || letters.suffix(2).elementsEqual([e, r]) {
            tryStem(letters.dropLast(2), penalty: 1.8)
        } else if letters.count >= 7, letters.suffix(3).elementsEqual([i, n, g]) {
            let root = letters.dropLast(3)
            tryStem(root, penalty: 1.8)
            tryStem(root, extra: e, penalty: 1.8)
        }
        return best
    }

    static func tapCostMatrix(
        taps: [CGPoint],
        model: TypingDecoderModel,
        keys: Keys,
        parameters: Parameters
    ) -> [[Double]]? {
        let sx = Double(keys.pitch.width) * parameters.sigmaX
        let sy = Double(keys.pitch.height) * parameters.sigmaY
        guard sx > 0, sy > 0 else { return nil }
        var centres = [CGPoint?](repeating: nil, count: model.characters.count)
        for (c, p) in keys.centres {
            if let code = model.codes[c] { centres[Int(code)] = p }
        }
        return taps.map { p in
            var out = centres.map { centre -> Double in
                guard let c = centre else { return .infinity }
                let dx = (Double(p.x) - Double(c.x)) / sx
                let dy = (Double(p.y) - Double(c.y)) / sy
                return 0.5 * (dx * dx + dy * dy)
            }
            let raw = out
            for code in out.indices where code > 0 {
                let base = Int(model.baseCodes[code])
                if base != code, raw[base].isFinite {
                    out[code] = min(raw[code], raw[base] + parameters.accentCost)
                }
            }
            let best = out.filter(\.isFinite).min() ?? 0
            for i in out.indices { out[i] -= best }
            return out
        }
    }

    private struct State {
        var lo: Int32
        var hi: Int32
        var tap: Int16
        var edits: Int8
        var cost: Float
    }

    private func search<Words: TypingDecoderWords>(
        _ words: Words,
        _ costs: [[Double]],
        range: Range<Int>,
        limit: Int,
        maxEdits: Int,
        skipping: Set<Int> = [],
        beam: Int? = nil
    ) -> [(Int, Double)] {
        let n = range.count
        let maxDepth = n + maxEdits + 2
        var layers = [[State]](repeating: [], count: maxDepth + 2)
        layers[0] = [State(lo: 0, hi: Int32(words.wordCount), tap: 0, edits: 0, cost: 0)]
        var found: [Int: Double] = [:]
        var sameLength: [Int: Double] = [:]
        let letterChoices: [[(Int, Double)]] = range.map { i in
            costs[i].enumerated().filter { $0.offset > 0 && $0.element <= parameters.maxTapCost }
                .sorted { $0.element < $1.element }.map { ($0.offset, $0.element) }
        }
        let extraTapCosts: [Double] = maxEdits == 0 ? [] : letterChoices.indices.map { tap in
            guard let code = letterChoices[tap].first?.0 else { return parameters.insertionCost }
            let key = model.baseCodes[code]
            for neighbor in [tap - 1, tap + 1] where letterChoices.indices.contains(neighbor) {
                if let other = letterChoices[neighbor].first?.0, model.baseCodes[other] == key {
                    return parameters.insertionCost
                }
            }
            let gap = letterChoices[tap].first { model.baseCodes[$0.0] != key }?.1 ?? parameters.maxTapCost
            return parameters.insertionCost + min(4, gap)
        }
        let apostrophe = model.apostropheCode.map(Int.init)
        let allCodes = (1..<model.characters.count).filter { $0 != apostrophe }
        for depth in 0...maxDepth {
            var layer = layers[depth]
            let beamLimit = beam ?? parameters.beam
            if layer.count > beamLimit {
                layer.sort { $0.cost < $1.cost }
                layer.removeLast(layer.count - beamLimit)
            }
            var k = 0
            while k < layer.count {
                let s = layer[k]
                k += 1
                let lo = Int(s.lo), hi = Int(s.hi), tap = Int(s.tap)
                if tap == n, words.length(lo) == depth, !skipping.contains(lo) {
                    let c = Double(s.cost)
                    if c < found[lo] ?? .infinity { found[lo] = c }
                    if maxEdits > 0, s.edits == 0, c < sameLength[lo] ?? .infinity { sameLength[lo] = c }
                }
                guard depth < maxDepth else { continue }
                func push(_ code: Int, tap nextTap: Int, edits: Int8, cost: Double) {
                    let (a, b) = words.narrow(lo, hi, depth: depth, byte: code)
                    guard a < b else { return }
                    layers[depth + 1].append(State(lo: Int32(a), hi: Int32(b), tap: Int16(nextTap), edits: edits, cost: Float(cost)))
                }
                let base = Double(s.cost)
                if tap < n {
                    for (code, c) in letterChoices[tap] {
                        push(code, tap: tap + 1, edits: s.edits, cost: base + c)
                    }
                }
                if depth > 0, let apostrophe { push(apostrophe, tap: tap, edits: s.edits, cost: base) }
                guard Int(s.edits) < maxEdits else { continue }
                let e = s.edits + 1
                for code in allCodes {
                    push(code, tap: tap, edits: e, cost: base + parameters.deletionCost)
                }
                if tap < n {
                    layer.append(State(lo: s.lo, hi: s.hi, tap: s.tap + 1, edits: e, cost: Float(base + extraTapCosts[tap])))
                }
                if tap + 1 < n, depth + 2 <= maxDepth {
                    for (a, ca) in letterChoices[tap + 1].prefix(3) {
                        let (lo2, hi2) = words.narrow(lo, hi, depth: depth, byte: a)
                        guard lo2 < hi2 else { continue }
                        for (b, cb) in letterChoices[tap].prefix(3) where b != a {
                            let (lo3, hi3) = words.narrow(lo2, hi2, depth: depth + 1, byte: b)
                            guard lo3 < hi3 else { continue }
                            layers[depth + 2].append(State(
                                lo: Int32(lo3), hi: Int32(hi3), tap: Int16(tap + 2), edits: e,
                                cost: Float(base + ca + cb + parameters.transpositionCost)
                            ))
                        }
                    }
                }
            }
        }
        func rank(_ entries: [Int: Double]) -> [(Int, Double)] {
            entries.sorted { $0.value == $1.value ? Self.tieOrder($0.key) < Self.tieOrder($1.key) : $0.value < $1.value }
                .prefix(limit).map { ($0.key, $0.value) }
        }
        var top = rank(found)
        if maxEdits > 0, !sameLength.isEmpty {
            var seen = Set(top.map(\.0))
            for (word, cost) in rank(sameLength) where seen.insert(word).inserted {
                top.append((word, found[word] ?? cost))
            }
        }
        return top
    }

    private static func tieOrder(_ index: Int) -> UInt32 {
        UInt32(truncatingIfNeeded: index) &* 2_654_435_761
    }

    private func splitReadings(_ costs: [[Double]], taps: [CGPoint], letters: [UInt8], keys: Keys, prev: Int?) -> [Reading] {
        let n = costs.count
        var out: [Reading] = []
        func pair(left: Range<Int>, right: Range<Int>, extra: Double, exact: Bool = false) {
            guard !left.isEmpty, !right.isEmpty else { return }
            let never = neverSuggest
            func halves(_ range: Range<Int>) -> [(Int, Double)] {
                guard exact else { return search(model, costs, range: range, limit: 3, maxEdits: 0, skipping: never.words) }
                guard let word = model.index(ofCodes: Array(letters[range])), !never.words.contains(word) else { return [] }
                return [(word, range.reduce(0) { $0 + costs[$1][Int(letters[$1])] })]
            }
            let lefts = halves(left).filter { canStandAlone($0.0) }
            guard !lefts.isEmpty else { return }
            let rights = halves(right).filter { canStandAlone($0.0) }
            for (l, ls) in lefts {
                let lcost = ls + parameters.lmWeight * lmCost(l, after: prev)
                for (r, rs) in rights where !never.follows(r, after: l) {
                    let cost = lcost + rs + parameters.lmWeight * lmCost(r, after: l) + extra
                    out.append(Reading(text: model.word(l) + " " + model.word(r), cost: cost))
                }
            }
        }
        for k in 1..<n {
            pair(left: 0..<k, right: k..<n, extra: parameters.spaceOmissionCost)
            guard k < n - 1 else { continue }
            if taps[k].y > keys.bottomRowY {
                pair(left: 0..<k, right: (k + 1)..<n, extra: parameters.spaceOmissionCost)
            } else if let extra = spaceCost(of: taps[k], keys: keys) {
                pair(left: 0..<k, right: (k + 1)..<n, extra: extra, exact: true)
            }
        }
        return out
    }

    private func spaceCost(of tap: CGPoint, keys: Keys) -> Double? {
        guard parameters.spaceTapCost.isFinite, let bar = keys.space, bar.width > 0 else { return nil }
        let slack = keys.pitch.width / 2
        guard tap.x >= bar.minX - slack, tap.x <= bar.maxX + slack,
              tap.y > keys.bottomRowY - keys.pitch.height / 2 else { return nil }
        let sy = Double(keys.pitch.height) * parameters.sigmaY
        let toBar = (Double(tap.y) - Double(bar.midY)) / sy
        let toRow = (Double(tap.y) - Double(keys.bottomRowY)) / sy
        let likelierRow = max(0, 0.5 * (toBar * toBar - toRow * toRow))
        return parameters.spaceTapCost + parameters.spaceTapWeight * likelierRow
    }

    private func rowCost(of tap: CGPoint, keys: Keys) -> Double? {
        guard let bar = keys.space, bar.width > 0 else { return nil }
        let slack = keys.pitch.width / 2
        guard tap.x >= bar.minX - slack, tap.x <= bar.maxX + slack else { return nil }
        let sy = Double(keys.pitch.height) * parameters.sigmaY
        let toBar = (Double(tap.y) - Double(bar.midY)) / sy
        let toRow = (Double(tap.y) - Double(keys.bottomRowY)) / sy
        return max(0, 0.5 * (toRow * toRow - toBar * toBar))
    }

    func merge(
        first: String, firstTaps: [CGPoint], space: CGPoint, second: String, secondTaps: [CGPoint],
        previous: String?, firstIsValid: Bool, secondIsValid: Bool, keys: Keys
    ) -> String? {
        guard firstTaps.count == first.count, secondTaps.count == second.count, !second.isEmpty,
              let firstCodes = model.encode(first.lowercased()), let secondCodes = model.encode(second.lowercased()),
              let reach = rowCost(of: space, keys: keys), reach <= parameters.mergeReach else { return nil }
        let taps = firstTaps + [space] + secondTaps
        guard let costs = Self.tapCostMatrix(taps: taps, model: model, keys: keys, parameters: parameters) else { return nil }
        let prev = previous.flatMap { model.index(of: $0) }
        func reading(_ codes: [UInt8], at range: Range<Int>, after before: Int?, valid: Bool) -> (cost: Double, word: Int?) {
            let typed = model.index(ofCodes: codes)
            var spatial = 0.0
            for (i, code) in codes.enumerated() { spatial += costs[range.lowerBound + i][Int(code)] }
            var best = (cost: spatial + parameters.lmWeight * (typed.map { lmCost($0, after: before) }
                ?? (valid ? parameters.unknownValidCost : parameters.unknownCost)), word: typed)
            for (word, s) in search(model, costs, range: range, limit: 3, maxEdits: parameters.maxEdits, skipping: neverSuggest.words) {
                let cost = s + parameters.lmWeight * lmCost(word, after: before)
                if cost < best.cost { best = (cost, word) }
            }
            return best
        }
        let firstRange = 0..<firstCodes.count
        let firstReading = reading(firstCodes, at: firstRange, after: prev, valid: firstIsValid)
        let secondReading = reading(secondCodes, at: (firstCodes.count + 1)..<taps.count, after: firstReading.word, valid: secondIsValid)
        let split = firstReading.cost + secondReading.cost
        guard split.isFinite else { return nil }
        var best: (word: Int, cost: Double)?
        for (word, spatial) in search(model, costs, range: 0..<costs.count, limit: 3, maxEdits: parameters.maxEdits, skipping: neverSuggest.words)
        where model.length(word) > max(first.count, second.count) && !neverSuggest.follows(word, after: prev) {
            let cost = spatial + parameters.lmWeight * lmCost(word, after: prev) + reach
            if cost < best?.cost ?? .infinity { best = (word, cost) }
        }
        guard let best else { return nil }
        let margin = firstIsValid && secondIsValid ? parameters.validMargin : parameters.autoMargin
        return split - best.cost >= margin ? model.word(best.word) : nil
    }

    private func canStandAlone(_ i: Int) -> Bool {
        model.length(i) >= 2 || model.unigramCost(i) < parameters.oneLetterWordCost
    }

    private func missedSpaceReading(costs: [[Double]], letters: [UInt8], prev: Int?, literalCost: Double) -> Reading? {
        let slipped = slippedSecondWord(costs, letters: letters, prev: prev)
        let segmented = exactSegmentation(costs, letters: letters, prev: prev)
        func affordable(_ reading: Reading?) -> Reading? {
            guard let reading else { return nil }
            let words = reading.text.split(separator: " ").count
            let wordsCost = reading.cost - parameters.spaceOmissionCost * Double(words - 1)
            return wordsCost <= literalCost ? reading : nil
        }
        switch (affordable(slipped), affordable(segmented)) {
        case let (slipped?, segmented?): return segmented.cost < slipped.cost ? segmented : slipped
        case let (slipped?, nil): return slipped
        case let (nil, segmented?): return segmented
        case (nil, nil): return nil
        }
    }

    private func slippedSecondWord(_ costs: [[Double]], letters: [UInt8], prev: Int?) -> Reading? {
        let n = letters.count
        guard n >= 5 else { return nil }
        var best: Reading?
        for k in 2...(n - 3) {
            guard let left = model.index(ofCodes: Array(letters[0..<k])),
                  canStandAlone(left), !neverSuggest.words.contains(left),
                  !neverSuggest.follows(left, after: prev),
                  model.index(ofCodes: Array(letters[k...])) == nil else { continue }
            var leftSpatial = 0.0, rightLiteral = 0.0
            for i in 0..<k { leftSpatial += costs[i][Int(letters[i])] }
            for i in k..<n { rightLiteral += costs[i][Int(letters[i])] }
            rightLiteral += parameters.lmWeight * parameters.unknownCost
            let leftCost = leftSpatial + parameters.lmWeight * lmCost(left, after: prev)
            for (right, spatial) in search(model, costs, range: k..<n, limit: 5, maxEdits: parameters.maxEdits, skipping: neverSuggest.words)
            where !neverSuggest.follows(right, after: left) {
                let rightCost = spatial + parameters.lmWeight * lmCost(right, after: left)
                guard rightLiteral - rightCost >= parameters.autoMargin else { continue }
                let cost = leftCost + rightCost + parameters.spaceOmissionCost
                if best == nil || cost < best!.cost {
                    best = Reading(text: model.word(left) + " " + model.word(right), cost: cost)
                }
            }
        }
        return best
    }

    private struct SegmentPath {
        var words: [Int]
        var cost: Double
    }

    private struct SegmentKey: Hashable {
        var last: Int
        var count: Int
    }

    private func exactSegmentation(_ costs: [[Double]], letters: [UInt8], prev: Int?) -> Reading? {
        let n = letters.count
        guard n >= 5, n <= 32 else { return nil }
        var spatial = [Double](repeating: 0, count: n + 1)
        for i in 0..<n { spatial[i + 1] = spatial[i] + costs[i][Int(letters[i])] }
        var states = [[SegmentKey: SegmentPath]](repeating: [:], count: n + 1)
        states[0][SegmentKey(last: -1, count: 0)] = SegmentPath(words: [], cost: 0)
        var best: SegmentPath?
        for start in 0..<n {
            guard !states[start].isEmpty else { continue }
            var ends: [(end: Int, word: Int)] = []
            var lo = 0, hi = model.wordCount
            for end in (start + 1)...n {
                (lo, hi) = model.narrow(lo, hi, depth: end - start - 1, byte: Int(letters[end - 1]))
                guard lo < hi else { break }
                if model.length(lo) == end - start, canStandAlone(lo), !neverSuggest.words.contains(lo) {
                    ends.append((end, lo))
                }
            }
            guard !ends.isEmpty else { continue }
            for (key, path) in states[start].sorted(by: { ($0.key.last, $0.key.count) < ($1.key.last, $1.key.count) }) {
                for (end, word) in ends {
                    if neverSuggest.follows(word, after: key.last >= 0 ? key.last : prev) { continue }
                    var words = path.words
                    words.append(word)
                    let cost = path.cost + (spatial[end] - spatial[start])
                        + parameters.lmWeight * lmCost(word, after: key.last >= 0 ? key.last : prev)
                        + (key.count == 0 ? 0 : parameters.spaceOmissionCost)
                    if end == n {
                        if words.count >= 3, words.count <= 6, best == nil || cost < best!.cost {
                            best = SegmentPath(words: words, cost: cost)
                        }
                        continue
                    }
                    guard words.count < 6 else { continue }
                    let next = SegmentKey(last: word, count: words.count)
                    if let known = states[end][next], known.cost <= cost { continue }
                    states[end][next] = SegmentPath(words: words, cost: cost)
                }
            }
        }
        return best.map { Reading(text: $0.words.map { model.word($0) }.joined(separator: " "), cost: $0.cost) }
    }

    static func areCentered(_ taps: [CGPoint], on word: String, keys: Keys) -> Bool {
        guard !taps.isEmpty, taps.count == word.count else { return false }
        return zip(taps, word.lowercased()).allSatisfy { tap, letter in
            guard let center = keys.centres[letter] else { return false }
            return hypot(tap.x - center.x, tap.y - center.y) <= 0.01
        }
    }

    func contextualMargin(
        _ margin: Double,
        typed: String,
        reading: String,
        previous: String?,
        literalLM: Double,
        costs: [[Double]],
        taps: [CGPoint],
        keys: Keys
    ) -> Double {
        guard model.language == "en", typed.count >= 3, reading.count == typed.count,
              let previous, model.hasPair(previous, reading),
              let candidateLM = model.cost(of: reading, after: previous), literalLM - candidateLM >= 3,
              let literal = model.encode(typed), let candidate = model.encode(reading),
              !Self.areCentered(taps, on: typed, keys: keys) else { return margin }
        let differences = literal.indices.filter { literal[$0] != candidate[$0] }
        guard differences.count == 1, let changed = differences.first,
              costs[changed][Int(candidate[changed])] - costs[changed][Int(literal[changed])] <= 1.5 else { return margin }
        return min(margin, parameters.contextualValidMargin)
    }
}
