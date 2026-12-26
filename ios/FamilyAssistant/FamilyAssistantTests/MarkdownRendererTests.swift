import XCTest

@testable import FamilyAssistant

final class MarkdownRendererTests: XCTestCase {
    func testMalformedMarkdownKeepsVisibleTextThroughAppPath() {
        let markdown = "[unterminated link"
        let text = visibleText(from: MarkdownRenderBudget.renderPlan(for: markdown, pages: 1))

        XCTAssertTrue(
            text.contains("unterminated link"),
            "Expected malformed markdown text to remain visible, got: \(text)"
        )
    }

    func testNativeRendererProducesBlockNodes() throws {
        let markdown = """
        ## Heading

        See [docs](https://example.test) and `code`.

        - one
        - `two`

        ```swift
        let value = 1
        ```

        | Name | Value |
        | --- | --- |
        | A | B |

        > quoted
        """

        let blocks = NativeMarkdownRenderer.blocks(from: markdown)

        XCTAssertTrue(blocks.contains(.heading(level: 2, text: "Heading")))
        XCTAssertTrue(blocks.contains(.paragraph("See [docs](https://example.test) and `code`.")))
        XCTAssertTrue(blocks.contains(.unorderedList([
            NativeMarkdownListItem(checkbox: nil, blocks: [.paragraph("one")]),
            NativeMarkdownListItem(checkbox: nil, blocks: [.paragraph("`two`")]),
        ])))
        XCTAssertTrue(blocks.contains(.codeBlock(language: "swift", code: "let value = 1")), "\(blocks)")
        XCTAssertTrue(blocks.contains(.table(header: ["Name", "Value"], rows: [["A", "B"]])), "\(blocks)")
        XCTAssertTrue(blocks.contains(.blockQuote([.paragraph("quoted")])), "\(blocks)")
    }

    func testTableCellsKeepInlineMarkdown() throws {
        let markdown = """
        | Place | Notes |
        | --- | --- |
        | [Cafe](https://example.test/cafe) | **open** until `5pm` |
        """

        let blocks = NativeMarkdownRenderer.blocks(from: markdown)

        XCTAssertEqual(blocks, [.table(
            header: ["Place", "Notes"],
            rows: [["[Cafe](https://example.test/cafe)", "**open** until `5pm`"]]
        )])
        let cell = try XCTUnwrap(NativeMarkdownRenderer.inlineAttributedString(from: "[Cafe](https://example.test/cafe)"))
        XCTAssertEqual(cell.runs.first?.link, URL(string: "https://example.test/cafe"))
    }

    func testNativeRendererKeepsInlineMarkdownAttributes() throws {
        let attributed = try XCTUnwrap(
            NativeMarkdownRenderer.inlineAttributedString(from: "See [docs](https://example.test) and `code`.")
        )

        XCTAssertEqual(String(attributed.characters), "See docs and code.")

        let linkRuns = attributed.runs.filter { $0.link != nil }
        XCTAssertEqual(linkRuns.count, 1)
        let linkRun = try XCTUnwrap(linkRuns.first)
        XCTAssertEqual(String(attributed[linkRun.range].characters), "docs")
        XCTAssertEqual(linkRun.link, URL(string: "https://example.test"))

        let codeRuns = attributed.runs.filter { $0.inlinePresentationIntent?.contains(.code) == true }
        XCTAssertEqual(codeRuns.count, 1)
        let codeRun = try XCTUnwrap(codeRuns.first)
        XCTAssertEqual(String(attributed[codeRun.range].characters), "code")
    }

    func testBlockParsingIsStableAcrossRepeatedCalls() throws {
        // Parsing is memoized; repeated calls for the same source must return the
        // same blocks, and a different source must parse independently.
        let source = """
        ## Title

        Some **bold** text with a `code` span.

        - a
        - b
        """

        let first = NativeMarkdownRenderer.blocks(from: source)
        let second = NativeMarkdownRenderer.blocks(from: source)
        XCTAssertEqual(first, second)
        XCTAssertEqual(NativeMarkdownRenderer.blocks(from: source + "\n\nmore"), NativeMarkdownRenderer.blocks(from: source + "\n\nmore"))
        XCTAssertNotEqual(first, NativeMarkdownRenderer.blocks(from: source + "\n\nmore"))
    }

    func testContainsMarkdownSyntaxTakesFastPathOnlyForPlainProse() {
        // Plain prose — even with numbers, hyphens mid-sentence, and punctuation —
        // takes the no-parse fast path.
        XCTAssertFalse(containsMarkdownSyntax("Just a plain sentence."))
        XCTAssertFalse(containsMarkdownSyntax("I have 3 cats and 2 dogs; that's 5 pets."))
        XCTAssertFalse(containsMarkdownSyntax("Line one\nLine two\nno markup here"))

        // Anything that could format must render through the parser.
        XCTAssertTrue(containsMarkdownSyntax("Some **bold** text"))
        XCTAssertTrue(containsMarkdownSyntax("An _italic_ word"))
        XCTAssertTrue(containsMarkdownSyntax("Inline `code` span"))
        XCTAssertTrue(containsMarkdownSyntax("A [link](https://example.test)"))
        XCTAssertTrue(containsMarkdownSyntax("| a | b |\n| - | - |"))
        XCTAssertTrue(containsMarkdownSyntax("# Heading"))
        XCTAssertTrue(containsMarkdownSyntax("> quote"))
        XCTAssertTrue(containsMarkdownSyntax("- bullet\n- list"))
        XCTAssertTrue(containsMarkdownSyntax("1. first\n2. second"))
        XCTAssertTrue(containsMarkdownSyntax("  - indented bullet"))
    }

    private func visibleText(from plan: MarkdownRenderBudget.RenderPlan) -> String {
        switch plan {
        case let .plain(text, _):
            return text
        case let .markdown(blocks, _, _):
            return blocks.map(visibleText(from:)).joined(separator: "\n")
        }
    }

    private func visibleText(from block: NativeMarkdownBlock) -> String {
        switch block {
        case let .paragraph(markdown), let .fallback(markdown):
            return inlineVisibleText(from: markdown)
        case let .heading(_, text):
            return text
        case let .codeBlock(_, code):
            return code
        case let .unorderedList(items), let .orderedList(_, items):
            return items.map { $0.blocks.map(visibleText(from:)).joined(separator: "\n") }.joined(separator: "\n")
        case let .blockQuote(blocks):
            return blocks.map(visibleText(from:)).joined(separator: "\n")
        case let .table(header, rows):
            let headerText = header.map(inlineVisibleText(from:)).joined(separator: " ")
            let rowsText = rows.map { $0.map(inlineVisibleText(from:)).joined(separator: " ") }.joined(separator: "\n")
            return [headerText, rowsText].filter { !$0.isEmpty }.joined(separator: "\n")
        case .thematicBreak:
            return ""
        }
    }

    private func inlineVisibleText(from markdown: String) -> String {
        if let attributed = NativeMarkdownRenderer.inlineAttributedString(from: markdown) {
            return String(attributed.characters)
        }
        return markdown
    }
}
