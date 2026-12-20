import CoreGraphics
import Foundation
import XCTest

@testable import FamilyAssistant

@MainActor
final class WatchHexKeyboardTests: XCTestCase {
    private var testBundle: Bundle {
        Bundle(for: Self.self)
    }

    private func makeEngine(initialText: String = "") throws -> (WatchKeyboardEngine, WatchLettersGeometry) {
        UserDefaults.standard.removeObject(forKey: "fa_watch_learned_words")
        let engine = WatchKeyboardEngine(initialText: initialText, bundle: testBundle)
        XCTAssertTrue(engine.hasModel, "Bundled en.hextm should load in test bundle")
        let geometry = WatchLettersGeometry(size: CGSize(width: 176, height: 124))
        engine.updateGeometry(geometry.decoderKeys)
        return (engine, geometry)
    }

    private func typeWord(
        _ word: String,
        into engine: WatchKeyboardEngine,
        geometry: WatchLettersGeometry,
        jitterBy: [Int: CGVector] = [:]
    ) {
        let centres = geometry.decoderKeys.centres
        for (index, ch) in word.lowercased().enumerated() {
            let base = centres[ch]!
            let delta = jitterBy[index] ?? .zero
            let point = CGPoint(x: base.x + delta.dx, y: base.y + delta.dy)
            engine.tapLetter(at: point)
        }
    }

    func testExactTapsKeepValidWordsAndShorthand() throws {
        let (engine, geometry) = try makeEngine()

        typeWord("hello", into: engine, geometry: geometry)
        engine.commitSpace()
        typeWord("tmrw", into: engine, geometry: geometry)
        engine.commitSpace()
        typeWord("ok", into: engine, geometry: geometry)
        engine.commitSpace()

        XCTAssertEqual(engine.text, "Hello tmrw ok ")
    }

    func testSloppyWatchTapsDecodeIntendedWordWithBigramContext() throws {
        let (engine, geometry) = try makeEngine()
        let centres = geometry.decoderKeys.centres

        typeWord("check", into: engine, geometry: geometry)
        engine.commitSpace()
        typeWord("the", into: engine, geometry: geometry)
        engine.commitSpace()

        // Tap "weather" with noisy taps drifting past adjacent key boundaries:
        // 'w' pulled toward 'q', 'a' pulled toward 's', 'r' pulled toward 't'
        let target = Array("weather")
        let drifts: [Int: Character] = [0: "q", 2: "s", 6: "t"]
        for (i, ch) in target.enumerated() {
            let c = centres[ch]!
            if let neighbor = drifts[i], let nc = centres[neighbor] {
                // 60% of the way to the neighbor (nearest key would misclassify!)
                let point = CGPoint(x: c.x + (nc.x - c.x) * 0.60, y: c.y + (nc.y - c.y) * 0.60)
                engine.tapLetter(at: point)
            } else {
                engine.tapLetter(at: c)
            }
        }
        engine.commitSpace()

        XCTAssertEqual(engine.text, "Check the weather ")
    }

    func testContractionsAndPersonalVocabularyArePreserved() throws {
        let (engine, geometry) = try makeEngine()

        typeWord("im", into: engine, geometry: geometry)
        engine.commitSpace()
        typeWord("asking", into: engine, geometry: geometry)
        engine.commitSpace()
        typeWord("andrew", into: engine, geometry: geometry)
        engine.commitSpace()
        typeWord("about", into: engine, geometry: geometry)
        engine.commitSpace()
        typeWord("tuit", into: engine, geometry: geometry)
        engine.commitSpace()

        XCTAssertEqual(engine.text, "I'm asking Andrew about Tuit ")
    }

    func testMissedSpaceSplitsIntoTwoWords() throws {
        let (engine, geometry) = try makeEngine()

        typeWord("seehow", into: engine, geometry: geometry)
        engine.commitSpace()

        XCTAssertEqual(engine.text, "See how ")
    }

    func testDigitalCrownCyclesCandidatesBothBeforeAndAfterCommit() throws {
        let (engine, geometry) = try makeEngine()
        let centres = geometry.decoderKeys.centres

        // Tap "hte" -> literal "hte", replacement "the"
        typeWord("hte", into: engine, geometry: geometry)
        XCTAssertGreaterThan(engine.candidates.count, 1)
        let initialFirst = engine.candidates[0]
        XCTAssertEqual(initialFirst.lowercased(), "the")

        // Cycle before commit
        XCTAssertTrue(engine.cycleCandidate(delta: 1))
        let second = engine.candidates[engine.selectedCandidateIndex]
        XCTAssertNotEqual(second, initialFirst)

        // Reset back to best and commit with space, then cycle after commit
        XCTAssertTrue(engine.cycleCandidate(delta: -1))
        engine.commitSpace()
        XCTAssertEqual(engine.text, "The ")

        let committedCount = engine.candidates.count
        XCTAssertGreaterThan(committedCount, 1)
        XCTAssertTrue(engine.cycleCandidate(delta: 1))
        XCTAssertNotEqual(engine.text, "The ")
        XCTAssertTrue(engine.text.hasSuffix(" "))
        _ = centres
    }

    func testSwipeLeftDeleteWordAndDoubleSpacePeriod() throws {
        let (engine, geometry) = try makeEngine()

        typeWord("hello", into: engine, geometry: geometry)
        engine.commitSpace()
        typeWord("world", into: engine, geometry: geometry)
        // Delete active word
        engine.deleteWord()
        XCTAssertEqual(engine.text, "Hello ")

        // Delete committed word
        engine.deleteWord()
        XCTAssertEqual(engine.text, "")

        // Double space inserts period and arms sentence capitalization
        typeWord("done", into: engine, geometry: geometry)
        engine.commitSpace()
        engine.commitSpace()
        XCTAssertEqual(engine.text, "Done. ")
        XCTAssertEqual(engine.shiftState, .once)
    }

    func testWatchOSAccuracyBenchmarkAcrossPromptCorpus() throws {
        let (engine, geometry) = try makeEngine()
        let centres = geometry.decoderKeys.centres
        let pitchX = geometry.decoderKeys.pitch.width
        let pitchY = geometry.decoderKeys.pitch.height

        let prompts = [
            "check my calendar for tomorrow",
            "turn off the kitchen lights",
            "remind me to buy milk",
            "what is the weather like",
            "send a message to andrew",
            "set a timer for ten minutes",
        ]

        // Deterministic PRNG for repeatable noisy watch-finger taps (~0.35 pitch std-dev).
        var seed: UInt64 = 0x5EED_2026_1219
        func nextGaussian() -> Double {
            func nextUnit() -> Double {
                seed = seed &* 6364136223846793005 &+ 1442695040888963407
                let u = Double((seed >> 11) & ((1 << 53) - 1)) / Double(1 << 53)
                return max(1e-9, u)
            }
            return sqrt(-2.0 * log(nextUnit())) * cos(2.0 * .pi * nextUnit())
        }

        var totalWords = 0
        var exactWords = 0

        for sentence in prompts {
            engine.text = ""
            let expected = sentence.split(separator: " ").map(String.init)
            for word in expected {
                for ch in word {
                    let c = centres[ch]!
                    let dx = CGFloat(nextGaussian() * 0.34) * pitchX
                    let dy = CGFloat(nextGaussian() * 0.30) * pitchY
                    engine.tapLetter(at: CGPoint(x: c.x + dx, y: c.y + dy))
                }
                engine.commitSpace()
            }
            let decoded = engine.text.lowercased().split(separator: " ").map(String.init)
            totalWords += expected.count
            for (exp, got) in zip(expected, decoded) where exp == got {
                exactWords += 1
            }
        }

        let accuracy = Double(exactWords) / Double(totalWords)
        XCTAssertGreaterThanOrEqual(
            accuracy,
            0.85,
            "Expected >=85% watch spatial decoding accuracy on noisy taps, got \(exactWords)/\(totalWords)"
        )
    }

    func testFinalizePendingWordAppliesAutocorrectBeforeSend() throws {
        let (engine, geometry) = try makeEngine()

        typeWord("im", into: engine, geometry: geometry)
        XCTAssertEqual(engine.text, "Im")
        XCTAssertTrue(engine.finalizePendingWord())
        XCTAssertEqual(engine.text, "I'm")
        XCTAssertFalse(engine.finalizePendingWord())
    }

    func testExplicitCrownSelectionOfCandidateZeroIsHonored() throws {
        let (engine, geometry) = try makeEngine()

        typeWord("im", into: engine, geometry: geometry)
        XCTAssertGreaterThan(engine.candidates.count, 1)
        let first = engine.candidates[0]
        XCTAssertEqual(first, "I'm")

        // Cycle forward then back to index 0, then commit with space and symbol.
        XCTAssertTrue(engine.cycleCandidate(delta: 1))
        XCTAssertTrue(engine.cycleCandidate(delta: -1))
        XCTAssertEqual(engine.selectedCandidateIndex, 0)
        engine.commitSpace()
        XCTAssertEqual(engine.text, "\(first) ")

        typeWord("im", into: engine, geometry: geometry)
        XCTAssertTrue(engine.cycleCandidate(delta: 1))
        XCTAssertTrue(engine.cycleCandidate(delta: -1))
        XCTAssertEqual(engine.selectedCandidateIndex, 0)
        let secondFirst = engine.candidates[0]
        engine.tapSymbol("!")
        XCTAssertEqual(engine.text, "\(first) \(secondFirst)!")
    }

    func testBackspaceAfterMultiWordCrownPreviewReconcilesTapHistory() throws {
        let (engine, geometry) = try makeEngine()

        typeWord("seehow", into: engine, geometry: geometry)
        XCTAssertGreaterThan(engine.candidates.count, 1)
        guard let splitIndex = engine.candidates.firstIndex(where: { $0.contains(" ") }) else {
            XCTFail("Expected split candidate in \(engine.candidates)")
            return
        }
        // Cycle with Crown onto the split candidate (matching "See how").
        for _ in 0..<engine.candidates.count where engine.selectedCandidateIndex != splitIndex || engine.text != engine.candidates[splitIndex] {
            _ = engine.cycleCandidate(delta: 1)
            if engine.selectedCandidateIndex == splitIndex {
                break
            }
        }
        XCTAssertEqual(engine.text, "See how")

        engine.backspace()
        XCTAssertEqual(engine.text, "See ho")

        engine.commitSpace()
        XCTAssertTrue(engine.text.hasPrefix("See "), "Expected 'See ' prefix preserved, got '\(engine.text)'")
        XCTAssertFalse(engine.text.lowercased().contains("servo"))
    }

    func testExplicitApostropheKeepsContractionTogetherOnSpaceAndSend() throws {
        let (engine, geometry) = try makeEngine()

        typeWord("you", into: engine, geometry: geometry)
        engine.tapSymbol("'")
        typeWord("ll", into: engine, geometry: geometry)
        engine.commitSpace()
        XCTAssertEqual(engine.text, "You'll ")

        typeWord("i", into: engine, geometry: geometry)
        engine.tapSymbol("'")
        typeWord("ll", into: engine, geometry: geometry)
        XCTAssertTrue(engine.finalizePendingWord())
        XCTAssertEqual(engine.text, "You'll I'll")

        // Backspacing back through the apostrophe keeps the prefix active cleanly.
        engine.commitSpace()
        typeWord("you", into: engine, geometry: geometry)
        engine.tapSymbol("'")
        typeWord("ll", into: engine, geometry: geometry)
        engine.backspace()
        engine.backspace()
        engine.backspace()
        engine.commitSpace()
        XCTAssertEqual(engine.text, "You'll I'll you ")
    }

    func testResumingExistingDraftOrEditedWordPreservesWordBoundaries() throws {
        // Reopening a draft ending in an unfinished word ("set a t") + "im" decodes the whole
        // resumed token ("tim" -> "tin") instead of splitting "t" + "I'm".
        let (draftEngine, geometry) = try makeEngine(initialText: "set a t")
        typeWord("im", into: draftEngine, geometry: geometry)
        draftEngine.commitSpace()
        XCTAssertEqual(draftEngine.text, "set a tin ")
        XCTAssertFalse(draftEngine.text.contains("I'm"))

        let (timeEngine, _) = try makeEngine(initialText: "set a t")
        typeWord("ime", into: timeEngine, geometry: geometry)
        timeEngine.commitSpace()
        XCTAssertEqual(timeEngine.text, "set a time ")

        // Backspacing a committed space ("go " -> "go") and typing "ing" restores "going".
        let (editEngine, _) = try makeEngine()
        typeWord("go", into: editEngine, geometry: geometry)
        editEngine.commitSpace()
        XCTAssertEqual(editEngine.text, "Go ")
        editEngine.backspace()
        XCTAssertEqual(editEngine.text, "Go")
        typeWord("ing", into: editEngine, geometry: geometry)
        editEngine.commitSpace()
        XCTAssertEqual(editEngine.text, "Going ")

        // Suffix after a non-boundary digit ("1" + "st") should not independently autocorrect.
        let (numEngine, _) = try makeEngine(initialText: "1")
        typeWord("st", into: numEngine, geometry: geometry)
        numEngine.commitSpace()
        XCTAssertEqual(numEngine.text, "1st ")
    }
}
