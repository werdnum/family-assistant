import XCTest

@testable import FamilyAssistant

final class SSEParserTests: XCTestCase {
    func testParsesChunkBoundariesAndMultilineData() {
        let parser = SSEParser()

        XCTAssertTrue(parser.append("event: text\n").isEmpty)
        let events = parser.append("data: first\ndata: second\n\n")

        XCTAssertEqual(events, [
            ServerSentEvent(event: "text", data: "first\nsecond"),
        ])
    }

    func testDecodesTextToolCallToolResultAndTurnEnded() {
        let parser = SSEParser()
        let rawEvents = parser.append(
            """
            event: text
            data: {"content":"Hello"}

            event: tool_call
            data: {"tool_call":{"id":"call_1","type":"function","function":{"name":"search_notes","arguments":"{\\"q\\":\\"school\\"}"}}}

            event: tool_result
            data: {"tool_call_id":"call_1","result":"Found it","attachments":[{"attachment_id":"att-1","name":"result.pdf","content_url":"/api/attachments/att-1","mime_type":"application/pdf"}]}

            event: turn_ended
            data: {"turn_id":"turn-1","status":"complete","seq":7}

            """
        ) + parser.flush()
        let decoded = rawEvents.map(parser.decode)

        XCTAssertEqual(decoded.map(\.type), [.text, .toolCall, .toolResult, .turnEnded])
        XCTAssertEqual(decoded[0].text, "Hello")
        XCTAssertEqual(decoded[1].toolCall?.displayName, "search_notes")
        XCTAssertEqual(decoded[2].toolCallID, "call_1")
        XCTAssertEqual(decoded[2].toolResult, "Found it")
        XCTAssertEqual(decoded[2].attachments.first?.name, "result.pdf")
        XCTAssertEqual(decoded[3].seq, 7)
        XCTAssertEqual(decoded[3].status, "complete")
    }

    func testDecodesToolResultOutcome() {
        let parser = SSEParser()

        let failed = parser.decode(
            ServerSentEvent(
                event: "tool_result",
                data: #"{"tool_call_id":"call_1","result":"Error: Database temporarily unavailable","outcome":"failed"}"#
            )
        )
        let declined = parser.decode(
            ServerSentEvent(
                event: "tool_result",
                data: #"{"tool_call_id":"call_2","result":"OK. Action cancelled by user for tool 'x'.","outcome":"rejected"}"#
            )
        )
        let unlabelled = parser.decode(
            ServerSentEvent(event: "tool_result", data: #"{"tool_call_id":"call_3","result":"ok"}"#)
        )

        XCTAssertEqual(failed.toolOutcome, .failed)
        XCTAssertEqual(failed.toolResult, "Error: Database temporarily unavailable")
        XCTAssertEqual(declined.toolOutcome, .rejected)
        XCTAssertNil(unlabelled.toolOutcome)
    }

    func testDecodesUserInputEcho() {
        let parser = SSEParser()

        let decoded = parser.decode(
            ServerSentEvent(
                event: "user_input",
                data: #"{"turn_id":"turn-1","content":"focus on tomorrow","input_id":"in-1","seq":4}"#
            )
        )

        XCTAssertEqual(decoded.type, .userInput)
        XCTAssertEqual(decoded.turnID, "turn-1")
        XCTAssertEqual(decoded.text, "focus on tomorrow")
        XCTAssertEqual(decoded.inputID, "in-1")
        XCTAssertEqual(decoded.seq, 4)
    }

    func testDecodesSteerQueuedEvent() {
        let parser = SSEParser()

        let decoded = parser.decode(
            ServerSentEvent(
                event: "steer_queued",
                data: #"{"turn_id":"turn-1","prompt":"focus on tomorrow","input_id":"in-1","seq":3}"#
            )
        )

        XCTAssertEqual(decoded.type, .steerQueued)
        XCTAssertEqual(decoded.turnID, "turn-1")
        XCTAssertEqual(decoded.text, "focus on tomorrow")
        XCTAssertEqual(decoded.inputID, "in-1")
        XCTAssertEqual(decoded.seq, 3)
    }

    func testFailedTurnEndedDispatchesOnEventNameNotErrorPayload() {
        let parser = SSEParser()

        let decoded = parser.decode(
            ServerSentEvent(
                event: "turn_ended",
                data: #"{"turn_id":"turn-1","status":"failed","error":"boom","seq":9}"#
            )
        )

        // A named turn_ended is authoritative even when its payload carries an
        // `error` string: it must route to the live-events reload path, not the
        // generic error renderer.
        XCTAssertEqual(decoded.type, .turnEnded)
        XCTAssertEqual(decoded.errorMessage, "boom")
        XCTAssertEqual(decoded.status, "failed")
        XCTAssertEqual(decoded.seq, 9)
    }

    func testAttachmentSourceDistinguishesTriggerFromResponse() {
        let parser = SSEParser()

        let response = parser.decode(
            ServerSentEvent(
                event: "attachment",
                data: #"{"attachment_id":"att-r","name":"reply.pdf","content_url":"/api/attachments/att-r","source":"response"}"#
            )
        )
        let trigger = parser.decode(
            ServerSentEvent(
                event: "attachment",
                data: #"{"attachment_id":"att-t","name":"upload.pdf","content_url":"/api/attachments/att-t","source":"trigger"}"#
            )
        )
        let absent = parser.decode(
            ServerSentEvent(
                event: "attachment",
                data: #"{"attachment_id":"att-a","name":"legacy.pdf","content_url":"/api/attachments/att-a"}"#
            )
        )

        XCTAssertEqual(response.attachmentSource, .response)
        XCTAssertEqual(trigger.attachmentSource, .trigger)
        XCTAssertEqual(absent.attachmentSource, .response)
    }

    func testCRLFNormalizedAcrossByteAtATimeFeed() {
        let parser = SSEParser()
        let raw = "event: text\r\ndata: {\"content\":\"Hi\"}\r\n\r\n"

        var events: [ServerSentEvent] = []
        for character in raw {
            events.append(contentsOf: parser.append(String(character)))
        }
        events.append(contentsOf: parser.flush())

        XCTAssertEqual(events.count, 1)
        XCTAssertEqual(parser.decode(events[0]).type, .text)
        XCTAssertEqual(parser.decode(events[0]).text, "Hi")
    }

    func testDecodesConfirmationEvents() {
        let parser = SSEParser()
        let rawEvents = parser.append(
            """
            event: tool_confirmation_request
            data: {"request_id":"req-1","tool_name":"calendar","tool_call_id":"call-1","confirmation_prompt":"Approve?","timeout_seconds":60,"args":{"title":"Dentist"}}

            event: tool_confirmation_result
            data: {"request_id":"req-1","approved":true}

            """
        ) + parser.flush()
        let decoded = rawEvents.map(parser.decode)

        XCTAssertEqual(decoded.first?.confirmation?.requestID, "req-1")
        XCTAssertEqual(decoded.first?.confirmation?.args["title"]?.displayString, "Dentist")
        XCTAssertEqual(decoded.last?.confirmationResult, ChatConfirmationResult(requestID: "req-1", approved: true))
    }

    func testMalformedJSONBecomesErrorEvent() {
        let parser = SSEParser()
        let event = ServerSentEvent(event: "text", data: "{broken")

        let decoded = parser.decode(event)

        XCTAssertEqual(decoded.type, .error)
        XCTAssertTrue(decoded.errorMessage?.contains("Malformed stream event") == true)
    }

    func testMessageEventWithContentStaysMessageForLiveUpdates() {
        let parser = SSEParser()
        let event = ServerSentEvent(event: "message", data: #"{"content":"new message"}"#)

        let decoded = parser.decode(event)

        XCTAssertEqual(decoded.type, .message)
        XCTAssertNil(decoded.text)
    }

    func testLifecycleEventsDecodeWithoutPayload() {
        let parser = SSEParser()

        XCTAssertEqual(parser.decode(ServerSentEvent(event: "connected", data: "{}")).type, .connected)
        XCTAssertEqual(parser.decode(ServerSentEvent(event: "heartbeat", data: "{}")).type, .heartbeat)
        XCTAssertEqual(parser.decode(ServerSentEvent(event: "stream_dropped", data: "{}")).type, .streamDropped)
    }

    func testDataAppendHandlesSplitCRLFAndMixedLineEndings() {
        let parser = SSEParser()
        let raw = Data(
            (
                "event: text\r\ndata: {\"content\":\"One\"}\r\n\r\n"
                    + "event: text\r\ndata: {\"content\":\"Two\"}\r\n\n"
                    + "event: text\ndata: {\"content\":\"Three\"}\n\r\n"
            ).utf8
        )

        var events: [ServerSentEvent] = []
        for byte in raw {
            events.append(contentsOf: parser.append(Data([byte])))
        }
        events.append(contentsOf: parser.flush())

        XCTAssertEqual(events.map { parser.decode($0).text }, ["One", "Two", "Three"])
    }

    func testDataAppendHandlesSplitMultiByteUTF8AcrossChunkBoundaries() {
        let parser = SSEParser()
        let message = "Hello 🎉 世界 café — résumé"
        let frame = Data("event: text\ndata: {\"content\":\"\(message)\"}\n\n".utf8)

        // Feed 1 byte at a time so every 2-, 3-, and 4-byte UTF-8 sequence is
        // split across consecutive Data chunks.
        var events: [ServerSentEvent] = []
        for index in frame.indices {
            events.append(contentsOf: parser.append(frame[index ..< frame.index(after: index)]))
        }
        events.append(contentsOf: parser.flush())

        XCTAssertEqual(events.count, 1)
        XCTAssertEqual(parser.decode(events[0]).text, message)
    }

    func testSmallFramesEmitImmediatelyWithoutExtraBuffering() {
        let parser = SSEParser()

        XCTAssertTrue(parser.append(Data("event: heartbeat\n".utf8)).isEmpty)
        XCTAssertTrue(parser.append(Data("data: {}\n".utf8)).isEmpty)
        let heartbeat = parser.append(Data("\n".utf8))
        XCTAssertEqual(heartbeat, [ServerSentEvent(event: "heartbeat", data: "{}")])

        // Verify CRLF terminator also emits immediately on the final LF byte.
        XCTAssertTrue(parser.append(Data("event: text\r\ndata: {\"content\":\"Hi\"}\r\n\r".utf8)).isEmpty)
        let token = parser.append(Data("\n".utf8))
        XCTAssertEqual(token.count, 1)
        XCTAssertEqual(parser.decode(token[0]).text, "Hi")
    }

    func testLargeEventThroughputAndCorrectnessInSmallChunks() {
        let parser = SSEParser()
        // 64 KiB single-line JSON tool result fed in 64-byte chunks (1024+ appends).
        // With O(N^2) buffer rescanning this did ~64 MiB of work; incremental byte
        // framing finishes in a few milliseconds.
        let largePayload = String(repeating: "a", count: 65_536)
        let raw = Data("event: tool_result\ndata: {\"tool_call_id\":\"call_big\",\"result\":\"\(largePayload)\"}\n\n".utf8)

        let started = Date()
        var events: [ServerSentEvent] = []
        var offset = raw.startIndex
        while offset < raw.endIndex {
            let end = raw.index(offset, offsetBy: 64, limitedBy: raw.endIndex) ?? raw.endIndex
            events.append(contentsOf: parser.append(raw[offset..<end]))
            offset = end
        }
        events.append(contentsOf: parser.flush())
        let elapsed = Date().timeIntervalSince(started)

        XCTAssertEqual(events.count, 1)
        let decoded = parser.decode(events[0])
        XCTAssertEqual(decoded.type, .toolResult)
        XCTAssertEqual(decoded.toolCallID, "call_big")
        XCTAssertEqual(decoded.toolResult, largePayload)
        XCTAssertLessThan(elapsed, 1.0, "64 KiB incremental SSE framing should be O(N) and sub-second")
    }

    func testOutOfRangeAndFractionalSeqDoNotTrapOrTruncate() {
        let parser = SSEParser()
        let raw = """
        event: text
        data: {"turn_id":"turn-1","content":"too-big","seq":1e30}

        event: text
        data: {"turn_id":"turn-1","content":"too-small","seq":-1e30}

        event: text
        data: {"turn_id":"turn-1","content":"above-int-max","seq":9223372036854775808}

        event: text
        data: {"turn_id":"turn-1","content":"fractional","seq":7.5}

        event: text
        data: {"turn_id":"turn-1","content":"negative-fractional","seq":-1.5}

        event: text
        data: {"turn_id":"turn-1","content":"string-seq","seq":"7"}

        event: text
        data: {"turn_id":"turn-1","content":"zero","seq":0}

        event: turn_ended
        data: {"turn_id":"turn-1","status":"complete","seq":12}

        event: text
        data: {"turn_id":"turn-1","content":"no-seq"}

        """

        let events = (parser.append(raw) + parser.flush()).map(parser.decode)

        XCTAssertEqual(events.map(\.type), [.text, .text, .text, .text, .text, .text, .text, .turnEnded, .text])
        XCTAssertEqual(
            events.map(\.text),
            ["too-big", "too-small", "above-int-max", "fractional", "negative-fractional", "string-seq", "zero", nil, "no-seq"]
        )
        XCTAssertEqual(events.map(\.seq), [nil, nil, nil, nil, nil, nil, 0, 12, nil])
        XCTAssertEqual(events[7].status, "complete")
    }

    func testIgnoresCommentOnlyAndEmptyHeartbeatsWhilePreservingNamedFramesAndMultilineData() {
        let chunks = [
            "\r\n\r",
            "\n: keep",
            "alive\r\n\r",
            "\n   \n\n",
            "data:\n\n",
            "id: 42\nretry: 5000\n\n",
            "event:\n\n",
            "event: heart",
            "beat\n\n",
            "event: connected\r\n\r\n",
            ": comment before\nevent: stream_",
            "dropped\ndata:\n\n",
            "data: first line\ndata:",
            "\ndata: third line\r\n\r\n",
            ": inline comment\nevent: text\ndata: {\"turn_id\":\"t1\",\n",
            "data: \"content\":\"ok\",\"seq\":3}\n\n",
            ": trailing comment\n",
        ]

        let stringParser = SSEParser()
        var stringRawEvents: [ServerSentEvent] = []
        for chunk in chunks {
            stringRawEvents.append(contentsOf: stringParser.append(chunk))
        }
        stringRawEvents.append(contentsOf: stringParser.flush())

        let dataParser = SSEParser()
        var dataRawEvents: [ServerSentEvent] = []
        for chunk in chunks {
            dataRawEvents.append(contentsOf: dataParser.append(Data(chunk.utf8)))
        }
        dataRawEvents.append(contentsOf: dataParser.flush())

        let expectedRaw = [
            ServerSentEvent(event: "heartbeat", data: ""),
            ServerSentEvent(event: "connected", data: ""),
            ServerSentEvent(event: "stream_dropped", data: ""),
            ServerSentEvent(event: "message", data: "first line\n\nthird line"),
            ServerSentEvent(event: "text", data: "{\"turn_id\":\"t1\",\n\"content\":\"ok\",\"seq\":3}"),
        ]

        XCTAssertEqual(stringRawEvents, expectedRaw)
        XCTAssertEqual(dataRawEvents, expectedRaw)

        let decodedNamedAndMultilineJSON = [
            dataRawEvents[0],
            dataRawEvents[1],
            dataRawEvents[2],
            dataRawEvents[4],
        ].map(dataParser.decode)
        XCTAssertEqual(decodedNamedAndMultilineJSON.map(\.type), [.heartbeat, .connected, .streamDropped, .text])
        XCTAssertEqual(decodedNamedAndMultilineJSON[3].turnID, "t1")
        XCTAssertEqual(decodedNamedAndMultilineJSON[3].text, "ok")
        XCTAssertEqual(decodedNamedAndMultilineJSON[3].seq, 3)
    }
}
