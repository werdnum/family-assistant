// Ported from anomalyco/hex (MIT License, Copyright (c) 2026 Christopher Langton).
import Darwin
import Foundation

/// Memory-mapped read-only sorted word list beside a language's typing model:
/// `<code>.valid` (real words outside the model) and `<code>.names` (capitalisation shares).
nonisolated final class HexWordList: @unchecked Sendable {
    let byteCount: Int
    private let base: UnsafePointer<UInt8>
    private let compact: CompactValidWords?

    init?(url: URL) {
        let fd = open(url.path, O_RDONLY)
        guard fd >= 0 else { return nil }
        defer { close(fd) }
        var info = stat()
        guard fstat(fd, &info) == 0, info.st_size > 0 else { return nil }
        let size = Int(info.st_size)
        guard let mapped = mmap(nil, size, PROT_READ, MAP_PRIVATE, fd, 0), mapped != MAP_FAILED else { return nil }
        let bytes = UnsafePointer(mapped.assumingMemoryBound(to: UInt8.self))
        if size >= 4, Array(UnsafeBufferPointer(start: bytes, count: 4)) == Array("HXVB".utf8) {
            guard let compact = CompactValidWords(base: bytes, byteCount: size) else {
                munmap(mapped, size)
                return nil
            }
            self.compact = compact
        } else {
            guard bytes[size - 1] == 10 else {
                munmap(mapped, size)
                return nil
            }
            self.compact = nil
        }
        base = bytes
        byteCount = size
    }

    deinit {
        munmap(UnsafeMutableRawPointer(mutating: base), byteCount)
    }

    func contains(_ word: String) -> Bool {
        compact?.contains(word) ?? (line(of: word) != nil)
    }

    func value(of word: String) -> Int? {
        guard let (end, next) = line(of: word), end < next else { return nil }
        var value = 0
        for i in (end + 1)..<next {
            let digit = Int(base[i]) - 48
            guard (0...9).contains(digit) else { return nil }
            value = value * 10 + digit
        }
        return value
    }

    private func line(of word: String) -> (end: Int, next: Int)? {
        guard compact == nil else { return nil }
        var word = word
        return word.withUTF8 { key -> (Int, Int)? in
            guard !key.isEmpty else { return nil }
            var lo = 0, hi = byteCount
            while lo < hi {
                var start = (lo + hi) / 2
                while start > lo, base[start - 1] != 10 { start -= 1 }
                var end = start
                while base[end] != 10, base[end] != 9 { end += 1 }
                var next = end
                while base[next] != 10 { next += 1 }
                var order = 0
                var k = 0
                while order == 0, k < key.count, start + k < end {
                    order = Int(base[start + k]) - Int(key[k])
                    k += 1
                }
                if order == 0 { order = (end - start) - key.count }
                if order == 0 { return (end, next) }
                if order < 0 { lo = next + 1 } else { hi = start }
            }
            return nil
        }
    }

    @MainActor static func bundled(
        _ language: String,
        _ kind: String = "valid",
        bundle: Bundle = .main
    ) -> HexWordList? {
        let key = "\(bundle.bundlePath)|\(language).\(kind)"
        if let cached = loaded[key] { return cached }
        let extensions = kind == "valid" ? ["validb", "valid"] : [kind]
        let url = extensions.lazy.compactMap { bundle.url(forResource: language, withExtension: $0) }.first
        let list = url.flatMap { HexWordList(url: $0) }
        loaded[key] = list
        return list
    }

    @MainActor private static var loaded: [String: HexWordList?] = [:]
}
