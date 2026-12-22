import Foundation
import UniformTypeIdentifiers

/// The processing profile the user last chose in the chat composer, which a new
/// chat starts from. Voice does not follow it; see ``VoiceProfile``.
enum PreferredProfile {
    /// The profile id a fresh session runs under. `default_assistant` until the
    /// user picks something else, matching the backend's own default.
    static var id: String {
        UserDefaults.standard.string(forKey: storageKey) ?? fallbackID
    }

    static func store(_ profileID: String) {
        UserDefaults.standard.set(profileID, forKey: storageKey)
    }

    static let fallbackID = "default_assistant"
    private static let storageKey = "selectedProfileId"
}

/// The profile every voice session asks for: the Voice tab and Siri, CallKit
/// and CarPlay calls alike.
///
/// None, so the server runs the session on its configured default profile and
/// reports which one in the token response; the session files its tool calls
/// and transcript under that. Not the chat composer's choice: the picker
/// remembers whatever was last used, and nothing in a voice session shows which
/// profile it is on or lets the user change it, so a profile picked for one
/// chat would silently follow them into the car.
enum VoiceProfile {
    static let id: String? = nil
}

enum ChatConstants {
    static let interfaceType = "web"
    static let conversationPrefix = "web_conv_"

    /// Written without dashes so a double-click selects the whole id.
    static func newConversationID() -> String {
        conversationPrefix + UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased()
    }
    static let maxAttachmentSizeBytes = 100 * 1024 * 1024
    static let photoPickerTranscodedMIMETypes: Set<String> = [
        "image/heic",
        "image/heif",
    ]
    /// Image types the photo picker hands over as-is. HEIC/HEIF are transcoded
    /// to JPEG on the way out, so they are admitted separately.
    static let directPhotoPickerMIMETypes: Set<String> = [
        "image/jpeg",
        "image/png",
        "image/gif",
        "image/webp",
    ]

    static let allowedPhotoPickerMIMETypes = directPhotoPickerMIMETypes.union(photoPickerTranscodedMIMETypes)

    static func uploadMIMEType(forPickedPhotoMIMEType mimeType: String) -> String {
        photoPickerTranscodedMIMETypes.contains(mimeType) ? "image/jpeg" : mimeType
    }

    static func uploadFilenameExtension(forPickedPhotoMIMEType mimeType: String, fallback: String?) -> String {
        photoPickerTranscodedMIMETypes.contains(mimeType) ? "jpg" : fallback ?? "jpg"
    }
}

struct ChatConversationSummary: Codable, Equatable, Identifiable {
    let conversationID: String
    let lastMessage: String
    let lastTimestamp: Date
    let messageCount: Int
    /// Generated one-line summary; absent until the server has summarized the
    /// conversation, when the list falls back to the last message.
    var summary: String?
    /// Present only on search results: a snippet of a message that matched.
    var matchExcerpt: String?
    /// `home`, `thread` or `conversation`; absent from a server without threads.
    var kind: String?

    var id: String { conversationID }

    /// What the conversation list labels this row with.
    var displayTitle: String {
        if let summary, !summary.isEmpty {
            return summary
        }
        return lastMessage.isEmpty ? "New chat" : lastMessage
    }

    enum CodingKeys: String, CodingKey {
        case conversationID = "conversation_id"
        case lastMessage = "last_message"
        case summary
        case lastTimestamp = "last_timestamp"
        case messageCount = "message_count"
        case matchExcerpt = "match_excerpt"
        case kind
    }
}

struct ChatConversationListResponse: Decodable {
    let conversations: [ChatConversationSummary]
    /// Null when the request asked the server not to count (`include_count=false`).
    let count: Int?
}

/// One page of a conversation search, and whether another page may follow.
struct ChatConversationSearchPage {
    let conversations: [ChatConversationSummary]
    let hasMore: Bool
}

/// A query's server matches so far. The first page is shown as soon as it
/// arrives; later pages load as the list scrolls to its end.
struct ChatConversationSearchResults {
    let query: String
    private(set) var conversations: [ChatConversationSummary]
    private(set) var hasMore: Bool
    /// Where the next page starts in the server's ordering. Counted from the
    /// rows the server returned, not the ones kept after de-duplication.
    private(set) var nextOffset: Int
    var loadMoreFailed = false

    init(query: String, firstPage: ChatConversationSearchPage) {
        self.query = query
        conversations = firstPage.conversations
        hasMore = firstPage.hasMore
        nextOffset = firstPage.conversations.count
    }

    /// Appends the next page. A conversation that changed while paging can
    /// move across a page boundary; it keeps its first place so list rows stay
    /// unique.
    mutating func append(_ page: ChatConversationSearchPage) {
        let known = Set(conversations.map(\.conversationID))
        conversations.append(contentsOf: page.conversations.filter { !known.contains($0.conversationID) })
        hasMore = page.hasMore
        nextOffset += page.conversations.count
    }
}

/// One frame from the account-global conversation-activity stream
/// (`GET /api/v1/chat/activity/stream`). Advisory only: the fields are not
/// required to act on — any frame means "some conversation you own changed, go
/// refresh the list" — but the id/reason are carried for logging and tests.
struct ChatConversationActivity: Equatable {
    let conversationID: String?
    let reason: String?
}

/// A decoded frame from the account-global activity stream. Control frames are
/// surfaced so connection health can recover on an otherwise-idle stream without
/// treating heartbeats as conversation-list changes.
enum ChatActivityStreamEvent: Equatable {
    case activity(ChatConversationActivity)
    case control
}

/// One intelligence level a profile can be run at: a named model recipe the
/// user may select per request, not a model id.
struct ChatModelTier: Codable, Equatable, Identifiable {
    let id: String
    let label: String
    let tierDescription: String?

    enum CodingKeys: String, CodingKey {
        case id
        case label
        case tierDescription = "description"
    }

    init(id: String, label: String, tierDescription: String?) {
        self.id = id
        self.label = label
        self.tierDescription = tierDescription
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        id = try container.decode(String.self, forKey: .id)
        // The server always sends a label (falling back to the id itself), but a
        // tier that names no level is worse than one named by its id.
        label = try container.decodeIfPresent(String.self, forKey: .label) ?? id
        tierDescription = try container.decodeIfPresent(String.self, forKey: .tierDescription)
    }
}

struct ChatProfile: Codable, Equatable, Identifiable {
    let id: String
    let description: String
    let llmModel: String?
    let availableTools: [String]
    let enabledMCPServers: [String]
    let delegationOnly: Bool
    /// Whether the profile picker offers this profile. False for internal
    /// profiles such as delegation targets and background tasks.
    let userSelectable: Bool
    /// Tiers this profile permits the user to choose between, in configuration
    /// order. Empty for a profile pinned to one model, which is how the client
    /// knows to offer no intelligence control for it.
    let modelTiers: [ChatModelTier]
    /// Specific models the profile may also run on, sent as a model tier like
    /// any other. Not capability levels, so the picker keeps them in a submenu
    /// apart from `modelTiers`.
    let modelPresets: [ChatModelTier]
    /// The tier the profile runs at when a request names none. Nil for a pinned
    /// profile.
    let defaultModelTier: String?
    /// Whether Home's turns may enter this profile: a thread on it can be
    /// continued from Home with context, or have a Home turn moved into it.
    /// Elsewhere the server refuses both, so the client does not offer them.
    var receivesHouseholdContext = false
    /// Whether this profile drives a local or remote browser that emits live screenshots.
    var hasBrowserView = false

    enum CodingKeys: String, CodingKey {
        case id
        case description
        case llmModel = "llm_model"
        case availableTools = "available_tools"
        case enabledMCPServers = "enabled_mcp_servers"
        case delegationOnly = "delegation_only"
        case userSelectable = "user_selectable"
        case modelTiers = "model_tiers"
        case modelPresets = "model_presets"
        case defaultModelTier = "default_model_tier"
        case receivesHouseholdContext = "receives_household_context"
        case hasBrowserView = "has_browser_view"
    }

    init(
        id: String,
        description: String,
        llmModel: String?,
        availableTools: [String],
        enabledMCPServers: [String],
        delegationOnly: Bool,
        userSelectable: Bool? = nil,
        modelTiers: [ChatModelTier] = [],
        modelPresets: [ChatModelTier] = [],
        defaultModelTier: String? = nil,
        receivesHouseholdContext: Bool = false,
        hasBrowserView: Bool = false
    ) {
        self.id = id
        self.description = description
        self.llmModel = llmModel
        self.availableTools = availableTools
        self.enabledMCPServers = enabledMCPServers
        self.delegationOnly = delegationOnly
        self.userSelectable = userSelectable ?? !delegationOnly
        self.modelTiers = modelTiers
        self.modelPresets = modelPresets
        self.defaultModelTier = defaultModelTier
        self.receivesHouseholdContext = receivesHouseholdContext
        self.hasBrowserView = hasBrowserView
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        id = try container.decode(String.self, forKey: .id)
        description = try container.decode(String.self, forKey: .description)
        llmModel = try container.decodeIfPresent(String.self, forKey: .llmModel)
        availableTools = try container.decode([String].self, forKey: .availableTools)
        enabledMCPServers = try container.decode([String].self, forKey: .enabledMCPServers)
        delegationOnly = try container.decode(Bool.self, forKey: .delegationOnly)
        // Absent against a server that predates the flag, which listed every
        // profile it did not mark delegation-only.
        userSelectable = try container.decodeIfPresent(Bool.self, forKey: .userSelectable)
            ?? !delegationOnly
        // Absent against a server that predates tier selection: no tiers means no
        // control, which is the same thing a pinned profile reports.
        modelTiers = try container.decodeIfPresent([ChatModelTier].self, forKey: .modelTiers) ?? []
        // Absent against a server that predates offering specific models.
        modelPresets = try container.decodeIfPresent([ChatModelTier].self, forKey: .modelPresets) ?? []
        defaultModelTier = try container.decodeIfPresent(String.self, forKey: .defaultModelTier)
        // Absent against a server that predates the context gate: offering
        // nothing is what the server would then refuse anyway.
        receivesHouseholdContext = try container.decodeIfPresent(
            Bool.self,
            forKey: .receivesHouseholdContext
        ) ?? false
        hasBrowserView = try container.decodeIfPresent(
            Bool.self,
            forKey: .hasBrowserView
        ) ?? false
    }

    /// Every tier the user may send for this profile: the intelligence levels,
    /// then the specific models.
    var selectableModelTiers: [ChatModelTier] {
        modelTiers + modelPresets
    }

    /// Whether this profile gives the user something to decide. One tier is not a
    /// choice, so the intelligence control is hidden rather than shown dead.
    var offersModelTierChoice: Bool {
        selectableModelTiers.count > 1
    }
}

/// How far the client has got with the profile list.
enum ProfileListState: Equatable {
    case loading
    case ready
    /// The last load failed or found nothing, and none is running.
    case unavailable
}

struct ChatProfilesResponse: Decodable {
    let profiles: [ChatProfile]
    let defaultProfileID: String

    enum CodingKeys: String, CodingKey {
        case profiles
        case defaultProfileID = "default_profile_id"
    }
}

struct ChatAttachment: Codable, Equatable, Identifiable {
    let id: String
    var attachmentID: String?
    var type: ChatAttachmentType
    var name: String
    var contentURL: String?
    var mimeType: String?
    var size: Int?
    var localFileURL: URL?
    var uploadState: ChatAttachmentUploadState
    var errorMessage: String?

    enum CodingKeys: String, CodingKey {
        case id
        case attachmentID = "attachment_id"
        case type
        case name
        case contentURL = "content_url"
        case mimeType = "mime_type"
        case size
        case uploadState
        case errorMessage
    }
}

enum ChatAttachmentType: String, Codable, Equatable {
    case image
    case document
    case file

    /// Anything that is not an image is a document: that is the label the
    /// backend keeps in message history, so a file of a type this client has
    /// no case for still reaches the model and survives into later turns.
    /// `.file` remains for attachments the server labels that way.
    static func from(mimeType: String) -> ChatAttachmentType {
        if mimeType.hasPrefix("image/") {
            return .image
        }
        return .document
    }
}

enum ChatAttachmentUploadState: String, Codable, Equatable {
    case local
    case uploading
    case uploaded
    case failed
}

enum ChatAttachmentPreviewKind: String, Equatable {
    case image
    case video
    case audio
    case pdf
    case markdown
    case csv
    case json
    case text
    case quickLook
    case file
}

enum ChatDelimitedTableParser {
    struct Result: Equatable {
        let rows: [[String]]
        let truncated: Bool
        let truncatedColumns: Bool
    }

    /// Lightweight RFC 4180 CSV/TSV parser bounded so large spreadsheets stay
    /// responsive on device.
    static func parse(
        _ text: String,
        delimiter: Character = ",",
        maxRows: Int = 200,
        maxCols: Int = 50
    ) -> Result {
        var rows: [[String]] = []
        var row: [String] = []
        var field = ""
        var inQuotes = false
        var truncated = false
        var truncatedColumns = false

        func pushRow() {
            if row.count < maxCols {
                row.append(field)
            } else {
                truncatedColumns = true
            }
            field = ""
            if row.count == 1, row[0].isEmpty, !rows.isEmpty {
                row = []
                return
            }
            rows.append(row)
            row = []
        }

        let chars = Array(text)
        var index = 0
        while index < chars.count {
            let ch = chars[index]
            if inQuotes {
                if ch == "\"" {
                    if index + 1 < chars.count, chars[index + 1] == "\"" {
                        field.append("\"")
                        index += 2
                        continue
                    }
                    inQuotes = false
                } else {
                    field.append(ch)
                }
                index += 1
                continue
            }

            if ch == "\"" {
                inQuotes = true
            } else if ch == delimiter {
                if row.count < maxCols {
                    row.append(field)
                } else {
                    truncatedColumns = true
                }
                field = ""
            } else if ch == "\r\n" || ch == "\r" || ch == "\n" {
                if ch == "\r", index + 1 < chars.count, chars[index + 1] == "\n" {
                    index += 1
                }
                if rows.count >= maxRows {
                    truncated = true
                    break
                }
                pushRow()
            } else {
                field.append(ch)
            }
            index += 1
        }

        if !truncated, !field.isEmpty || !row.isEmpty {
            if rows.count >= maxRows {
                truncated = true
            } else {
                pushRow()
            }
        }

        return Result(rows: rows, truncated: truncated, truncatedColumns: truncatedColumns)
    }
}

extension ChatAttachment {
    private static let markdownExtensions: Set<String> = ["md", "markdown", "mdx"]
    private static let csvExtensions: Set<String> = ["csv", "tsv"]
    private static let jsonExtensions: Set<String> = ["json", "jsonl", "ndjson"]
    private static let videoExtensions: Set<String> = ["mp4", "mov", "m4v", "webm"]
    private static let audioExtensions: Set<String> = ["mp3", "m4a", "wav", "aac", "ogg", "flac"]
    private static let quickLookExtensions: Set<String> = [
        "doc", "docx", "xls", "xlsx", "ppt", "pptx", "rtf", "pages", "numbers", "key",
    ]
    private static let quickLookMIMETypes: Set<String> = [
        "application/msword",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.ms-excel",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.ms-powerpoint",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "application/rtf",
        "text/rtf",
    ]
    private static let textExtensions: Set<String> = [
        "txt", "log", "py", "ts", "tsx", "js", "jsx", "mjs", "cjs", "swift",
        "rs", "go", "java", "kt", "c", "cc", "cpp", "h", "hpp", "sh", "bash",
        "zsh", "yaml", "yml", "toml", "ini", "cfg", "conf", "xml", "html",
        "htm", "css", "scss", "sql", "diff", "patch", "env", "ics",
    ]
    private static let textMIMETypes: Set<String> = [
        "application/xml",
        "application/xhtml+xml",
        "application/javascript",
        "application/x-javascript",
        "application/typescript",
        "application/x-yaml",
        "application/yaml",
        "application/toml",
        "application/sql",
        "application/x-sh",
        "application/x-python-code",
    ]

    /// Normalized MIME type (lowercased, stripped of parameters like `; charset=utf-8`).
    var normalizedMIMEType: String {
        guard let mimeType else { return "" }
        return mimeType.split(separator: ";", maxSplits: 1).first?
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased() ?? ""
    }

    private var nameExtension: String {
        let base = name.split(whereSeparator: { $0 == "?" || $0 == "#" }).first.map(String.init) ?? name
        let ext = (base as NSString).pathExtension.lowercased()
        return ext
    }

    var previewKind: ChatAttachmentPreviewKind {
        let mime = normalizedMIMEType
        let ext = nameExtension

        if type == .image || mime.hasPrefix("image/") {
            return .image
        }
        if mime.hasPrefix("video/") {
            return .video
        }
        if mime.hasPrefix("audio/") {
            return .audio
        }
        if mime == "application/pdf" {
            return .pdf
        }
        if mime == "text/markdown" || mime == "text/x-markdown" {
            return .markdown
        }
        if mime == "text/csv" || mime == "text/tab-separated-values" {
            return .csv
        }
        if mime == "application/json" || mime.hasSuffix("+json") {
            return .json
        }
        if Self.quickLookMIMETypes.contains(mime) {
            return .quickLook
        }
        if mime.hasPrefix("text/") || mime.hasSuffix("+xml") || Self.textMIMETypes.contains(mime) {
            if Self.markdownExtensions.contains(ext) {
                return .markdown
            }
            if Self.csvExtensions.contains(ext) {
                return .csv
            }
            if Self.jsonExtensions.contains(ext) {
                return .json
            }
            return .text
        }

        // Fallback to filename extension when MIME type is generic or absent.
        if ext == "pdf" { return .pdf }
        if Self.markdownExtensions.contains(ext) { return .markdown }
        if Self.csvExtensions.contains(ext) { return .csv }
        if Self.jsonExtensions.contains(ext) { return .json }
        if Self.quickLookExtensions.contains(ext) { return .quickLook }
        if Self.textExtensions.contains(ext) { return .text }
        if Self.videoExtensions.contains(ext) { return .video }
        if Self.audioExtensions.contains(ext) { return .audio }
        return .file
    }

    var isVideo: Bool { previewKind == .video }
    var isAudio: Bool { previewKind == .audio }
    var isTSV: Bool { normalizedMIMEType == "text/tab-separated-values" || nameExtension == "tsv" }

    var previewKindLabel: String {
        switch previewKind {
        case .image: "Image"
        case .video: "Video"
        case .audio: "Audio"
        case .pdf: "PDF"
        case .markdown: "Markdown"
        case .csv: isTSV ? "TSV" : "CSV"
        case .json: "JSON"
        case .text: "Text"
        case .quickLook: "Document"
        case .file: "File"
        }
    }

    var previewSystemImageName: String {
        switch previewKind {
        case .image: "photo"
        case .video: "play.rectangle.fill"
        case .audio: "waveform"
        case .pdf: "doc.richtext"
        case .markdown: "doc.text"
        case .csv: "tablecells"
        case .json, .text: "doc.plaintext"
        case .quickLook: "doc.text"
        case .file: type == .document ? "doc.text" : "paperclip"
        }
    }

    var formattedFileSize: String? {
        guard let size, size > 0 else { return nil }
        if size < 1024 {
            return "\(size) B"
        }
        if size < 1024 * 1024 {
            return String(format: "%.1f KB", Double(size) / 1024.0)
        }
        return String(format: "%.1f MB", Double(size) / (1024.0 * 1024.0))
    }

    /// Identity for de-duplicating the same attachment reported through more
    /// than one channel. The server-side id is authoritative; the fallbacks only
    /// matter for locally-built attachments that never had one.
    var dedupeKey: String {
        attachmentID ?? contentURL ?? id
    }

    /// A copy that is renderable as an image, or nil when this attachment is not
    /// a displayable image.
    ///
    /// The content URL is derived from the attachment id when the metadata
    /// carries none: a persisted tool-result row records the mime type but not
    /// always a URL, and `/api/attachments/{id}` is the canonical route for a
    /// known id.
    ///
    /// A missing mime type is a different matter — nothing on the client can
    /// prove such an attachment is an image, so it is left alone rather than
    /// guessed at. Resolving it belongs to the server: the messages endpoint
    /// fills in the mime type of persisted attachments from the attachment
    /// registry on read, which is what turns a bare `attachment_reference` (an
    /// id and nothing else) into something displayable here.
    var displayableImage: ChatAttachment? {
        guard type == .image else {
            return nil
        }
        guard let url = contentURL ?? Self.canonicalContentURL(forAttachmentID: attachmentID) else {
            return nil
        }
        var image = self
        image.contentURL = url
        return image
    }

    /// A copy that is renderable as an inline video card, or nil otherwise.
    var displayableVideo: ChatAttachment? {
        guard previewKind == .video else {
            return nil
        }
        guard let url = contentURL ?? Self.canonicalContentURL(forAttachmentID: attachmentID) else {
            return nil
        }
        var video = self
        video.contentURL = url
        return video
    }

    /// A copy that is renderable as an inline audio player card, or nil otherwise.
    var displayableAudio: ChatAttachment? {
        guard previewKind == .audio else {
            return nil
        }
        guard let url = contentURL ?? Self.canonicalContentURL(forAttachmentID: attachmentID) else {
            return nil
        }
        var audio = self
        audio.contentURL = url
        return audio
    }

    /// Server-side JPEG poster-frame URL for a backend-hosted video attachment.
    var videoThumbnailURL: String? {
        guard previewKind == .video else {
            return nil
        }
        let resolvedURL = contentURL ?? Self.canonicalContentURL(forAttachmentID: attachmentID)
        guard let resolvedURL else {
            return nil
        }
        let pathOnly = resolvedURL.split(whereSeparator: { $0 == "?" || $0 == "#" }).first.map(String.init) ?? resolvedURL
        let trimmed = pathOnly.hasSuffix("/") ? String(pathOnly.dropLast()) : pathOnly
        let parts = trimmed.split(separator: "/")
        let isRegularAttachment = parts.count == 3 && parts[0] == "api" && parts[1] == "attachments"
        let isSharedAttachment = parts.count == 6
            && parts[0] == "api"
            && parts[1] == "v1"
            && parts[2] == "shared-conversations"
            && parts[4] == "attachments"
        guard isRegularAttachment || isSharedAttachment else {
            return nil
        }
        return "\(trimmed)/thumbnail"
    }

    /// Synthetic image attachment referencing the video's JPEG poster frame so
    /// the existing authenticated image cache/view pipeline can load it directly.
    var videoThumbnailAttachment: ChatAttachment? {
        guard let thumbnailURL = videoThumbnailURL else {
            return nil
        }
        return ChatAttachment(
            id: "\(id)-thumbnail",
            attachmentID: attachmentID,
            type: .image,
            name: name,
            contentURL: thumbnailURL,
            mimeType: "image/jpeg",
            size: nil,
            localFileURL: nil,
            uploadState: uploadState,
            errorMessage: nil
        )
    }

    /// Safe local filename with a proper media/document extension derived from
    /// MIME type so `AVPlayer`, `PDFKit`, `QLPreviewController`, and `ShareSheet`
    /// ("Save Video" to Photos) recognize the file format even when `name` is a
    /// prose description like `"Generated video: ..."`.
    func resolvedDownloadFilename(contentTypeHeader: String? = nil) -> String {
        Self.resolvedDownloadFilename(
            name: name,
            mimeType: mimeType,
            contentTypeHeader: contentTypeHeader
        )
    }

    static func resolvedDownloadFilename(
        name: String,
        mimeType: String?,
        contentTypeHeader: String? = nil
    ) -> String {
        let cleaned = name
            .replacingOccurrences(of: "/", with: "-")
            .replacingOccurrences(of: "\\", with: "-")
            .replacingOccurrences(of: ":", with: "-")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let withoutLeadingDots = String(cleaned.drop(while: { $0 == "." }))
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let baseName = withoutLeadingDots.isEmpty ? "Attachment" : withoutLeadingDots

        let rawMIME = [mimeType, contentTypeHeader]
            .compactMap { $0?.split(separator: ";", maxSplits: 1).first }
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() }
            .first { !$0.isEmpty && $0 != "application/octet-stream" }

        let preferredExt: String? = rawMIME.flatMap { mime in
            if mime == "video/mp4" { return "mp4" }
            if mime == "video/quicktime" { return "mov" }
            if mime == "video/webm" { return "webm" }
            if mime == "audio/mpeg" { return "mp3" }
            if mime == "audio/mp4" || mime == "audio/x-m4a" { return "m4a" }
            if mime == "audio/wav" || mime == "audio/x-wav" { return "wav" }
            if mime == "text/markdown" || mime == "text/x-markdown" { return "md" }
            if mime == "text/csv" { return "csv" }
            if mime == "text/tab-separated-values" { return "tsv" }
            return UTType(mimeType: mime)?.preferredFilenameExtension
        }

        let existingExt = (baseName as NSString).pathExtension.lowercased()
        let hasUsableExtension: Bool = {
            guard !existingExt.isEmpty, existingExt.count <= 8,
                  existingExt.allSatisfy({ $0.isASCII && ($0.isLetter || $0.isNumber) })
            else {
                return false
            }
            // If we know the MIME type, make sure an arbitrary word after a dot
            // in a prose description (e.g. "video... ") doesn't suppress `.mp4`.
            if let rawMIME, let expectedType = UTType(mimeType: rawMIME),
               let extType = UTType(filenameExtension: existingExt)
            {
                return extType.conforms(to: expectedType) || expectedType.conforms(to: extType)
            }
            return UTType(filenameExtension: existingExt)?.isDeclared == true
        }()

        let stemMaxLength = 80
        if hasUsableExtension {
            let extSuffix = ".\(existingExt)"
            let rawStem = (baseName as NSString).deletingPathExtension
            let stem = String(rawStem.prefix(stemMaxLength)).trimmingCharacters(in: .whitespacesAndNewlines)
            return "\(stem.isEmpty ? "Attachment" : stem)\(extSuffix)"
        }

        let trimmedStem = String(baseName.prefix(stemMaxLength))
            .trimmingCharacters(in: CharacterSet.whitespacesAndNewlines.union(CharacterSet(charactersIn: ".")))
        let safeStem = trimmedStem.isEmpty ? "Attachment" : trimmedStem
        if let preferredExt, !preferredExt.isEmpty {
            return "\(safeStem).\(preferredExt)"
        }
        return safeStem
    }

    /// A copy with a resolved download URL when one is present or can be
    /// derived from the server attachment id.
    var withResolvedContentURL: ChatAttachment {
        guard contentURL == nil,
              let url = Self.canonicalContentURL(forAttachmentID: attachmentID)
        else {
            return self
        }
        var copy = self
        copy.contentURL = url
        return copy
    }

    private static func canonicalContentURL(forAttachmentID attachmentID: String?) -> String? {
        guard let attachmentID,
              let encoded = attachmentID.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed)
        else {
            return nil
        }
        return "/api/attachments/\(encoded)"
    }
}

extension ChatMessage {
    /// How many images one reply may render inline.
    ///
    /// A bubble is a whole agentic turn — `groupToolCallTurns` folds every tool
    /// call of the turn into one — so a turn that took thirty camera snapshots
    /// would otherwise stack thirty full-width images into a single bubble and
    /// fetch them all eagerly, which is exactly the unbounded per-message layout
    /// the watchdog work exists to prevent. Images past the cap are not lost:
    /// they stay on the attachment strip they came from, as thumbnails.
    static let maxInlineImages = 6
    static let maxInlineVideos = 4

    /// The reply's image attachments, to be shown inline in the bubble rather
    /// than inside the tool group.
    ///
    /// The same image reaches the client in two shapes. Live, it arrives as an
    /// `attachment` stream event and lands on the message's own attachments; on
    /// reload it comes back on the tool row that produced it, which
    /// `renderMessages` folds into the tool call. Both are collected here and
    /// de-duplicated by attachment id, so a turn reporting an image through both
    /// paths renders it once — and an image stays put when a live turn is
    /// replaced by its persisted rows.
    ///
    /// User uploads are excluded: they already render as thumbnails on the user
    /// bubble's own attachment strip.
    var inlineImageAttachments: [ChatAttachment] {
        guard role != .user else {
            return []
        }
        var seen: Set<String> = []
        var images: [ChatAttachment] = []
        let candidates = attachments
            + toolCalls.flatMap(\.attachments).filter {
                !suppressedHoistedAttachmentKeys.contains($0.dedupeKey)
            }
        for attachment in candidates {
            guard images.count < Self.maxInlineImages else {
                break
            }
            guard let image = attachment.displayableImage,
                  seen.insert(image.dedupeKey).inserted
            else {
                continue
            }
            images.append(image)
        }
        return images
    }

    /// The reply's video attachments, shown inline as full-width playable poster
    /// cards instead of generic document icons on a horizontal strip.
    var inlineVideoAttachments: [ChatAttachment] {
        guard role != .user else {
            return []
        }
        var seen: Set<String> = []
        var videos: [ChatAttachment] = []
        let candidates = attachments
            + toolCalls.flatMap(\.attachments).filter {
                !suppressedHoistedAttachmentKeys.contains($0.dedupeKey)
            }
        for attachment in candidates {
            guard videos.count < Self.maxInlineVideos else {
                break
            }
            guard let video = attachment.displayableVideo,
                  seen.insert(video.dedupeKey).inserted
            else {
                continue
            }
            videos.append(video)
        }
        return videos
    }

    /// The reply's audio attachments, shown inline as compact playable cards.
    var inlineAudioAttachments: [ChatAttachment] {
        guard role != .user else {
            return []
        }
        var seen: Set<String> = []
        var audios: [ChatAttachment] = []
        let candidates = attachments
            + toolCalls.flatMap(\.attachments).filter {
                !suppressedHoistedAttachmentKeys.contains($0.dedupeKey)
            }
        for attachment in candidates {
            guard let audio = attachment.displayableAudio,
                  seen.insert(audio.dedupeKey).inserted
            else {
                continue
            }
            audios.append(audio)
        }
        return audios
    }

    /// Non-media file attachments to show visibly on the assistant bubble (with
    /// native preview and share/download) rather than leaving them hidden inside
    /// a collapsed tool group.
    ///
    /// Mirrors `inlineImageAttachments`: collects from both the bubble's own
    /// attachments and its tool calls (skipping tool-call attachments already
    /// carried by a later bubble of the same turn), de-duplicated by attachment
    /// id. User uploads and inline media (images, hoisted videos, audio) are
    /// excluded.
    var hoistedFileAttachments: [ChatAttachment] {
        guard role != .user else {
            return []
        }
        let inlineMediaKeys = Set(inlineVideoAttachments.map(\.dedupeKey))
            .union(inlineAudioAttachments.map(\.dedupeKey))
        var seen: Set<String> = []
        var files: [ChatAttachment] = []
        let candidates = attachments
            + toolCalls.flatMap(\.attachments).filter {
                !suppressedHoistedAttachmentKeys.contains($0.dedupeKey)
            }
        for attachment in candidates {
            guard attachment.type != .image,
                  !inlineMediaKeys.contains(attachment.dedupeKey)
            else {
                continue
            }
            let resolved = attachment.withResolvedContentURL
            guard resolved.contentURL != nil,
                  seen.insert(resolved.dedupeKey).inserted
            else {
                continue
            }
            files.append(resolved)
        }
        return files
    }
}

struct ChatUploadResponse: Decodable, Equatable {
    let attachmentID: String
    let filename: String
    let contentType: String
    let size: Int
    let url: String

    enum CodingKeys: String, CodingKey {
        case attachmentID = "attachment_id"
        case filename
        case contentType = "content_type"
        case size
        case url
    }
}

struct ChatMessage: Identifiable, Equatable {
    let id: String
    var role: ChatMessageRole
    var text: String
    var createdAt: Date
    var toolCalls: [ChatToolCall]
    var attachments: [ChatAttachment]
    /// Attachment dedupe keys already carried by a later assistant bubble in
    /// the same turn (such as the closing reply). Tool-call bubbles suppress
    /// hoisting those keys so one attachment is not rendered on both bubbles.
    var suppressedHoistedAttachmentKeys: Set<String> = []
    var isLoading: Bool
    var status: ChatMessageStatus
    var processingProfileID: String?
    var errorTraceback: String?
    // The turn that produced this message, when known. Persisted rows carry it
    // (from the messages API); it lets a live-follow bubble (`local_follow_<turn>`)
    // be reconciled to its canonical persisted row precisely instead of by
    // heuristic. Nil for optimistic local bubbles and pre-turn_id backends.
    var turnID: String? = nil
    // The intelligence level this reply was produced at, from the persisted
    // message's `reasoning_info`. Nil on user messages, on a profile pinned to a
    // single model, and on an optimistic bubble that its persisted row has not
    // replaced yet — the badge appears when the turn settles.
    var modelTier: String? = nil
    // Who chose that tier: `user`, `model` (another profile), `auto` (the
    // router), `experiment` (a live experiment's draw), or `default` for the
    // profile's own. What ran and who asked for it are separate questions.
    var modelTierSource: String? = nil
    // The tier the person chose when an experiment served the turn on another:
    // it is still the conversation's choice, and the server continues it.
    var modelTierRequested: String? = nil
    // What served the reply: the model the provider reported (or the
    // configured one when it reported none) and the provider behind it.
    var servedModel: String? = nil
    var servedProvider: String? = nil
    // The live experiment that drew this turn, and the arm (tier) it drew.
    // Hidden until the turn is rated; see `canRevealServedBy`.
    var experimentID: String? = nil
    var experimentArm: String? = nil
    /// On a Home message echoing a finished thread's outcome: the thread's
    /// conversation id, so the message is shown as coming from it.
    var echoedFromThread: String? = nil
    /// On a Home message marking a turn the user moved into a thread: that
    /// thread's conversation id. Shown as "Moved to …" in place of its text.
    var movedToThread: String? = nil
    /// On a Home message marking a thread the user started: that thread's
    /// conversation id. Shown as the thread's card in place of its text.
    var startedThread: String? = nil
    /// On a message telling the user script review refused to run one of their
    /// automations: what to review. Shown as a card in place of its text.
    var reviewRejection: ChatReviewRejection? = nil
    /// The user's thumbs up or down on the turn this message belongs to.
    var feedback: ChatTurnRating? = nil
    /// Optional one-tap suggested follow-up chips attached via suggest_responses.
    var suggestedResponses: [String]? = nil
    /// Durable AskUserQuestion id for a question-bearing terminal assistant message.
    var userQuestionID: String? = nil
    /// Hydrated AskUserQuestion payload for interactive rendering.
    var userQuestion: ChatUserQuestion? = nil
}

struct ChatUserQuestionOption: Codable, Equatable {
    let label: String
    let description: String?
}

struct ChatUserQuestionItem: Codable, Equatable, Identifiable {
    let id: String
    let header: String
    let question: String
    let options: [ChatUserQuestionOption]
    let multiSelect: Bool
    let allowOther: Bool

    enum CodingKeys: String, CodingKey {
        case id
        case header
        case question
        case options
        case multiSelect = "multi_select"
        case allowOther = "allow_other"
    }

    init(
        id: String,
        header: String,
        question: String,
        options: [ChatUserQuestionOption],
        multiSelect: Bool = false,
        allowOther: Bool = true
    ) {
        self.id = id
        self.header = header
        self.question = question
        self.options = options
        self.multiSelect = multiSelect
        self.allowOther = allowOther
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        id = try container.decode(String.self, forKey: .id)
        header = try container.decodeIfPresent(String.self, forKey: .header) ?? ""
        question = try container.decode(String.self, forKey: .question)
        options = try container.decode([ChatUserQuestionOption].self, forKey: .options)
        multiSelect = try container.decodeIfPresent(Bool.self, forKey: .multiSelect) ?? false
        allowOther = try container.decodeIfPresent(Bool.self, forKey: .allowOther) ?? true
    }
}

enum ChatUserQuestionStatus: String, Codable, Equatable {
    case pending
    case answered
    case superseded
    case cancelled
    case unknown

    init(from decoder: Decoder) throws {
        let raw = try decoder.singleValueContainer().decode(String.self)
        self = ChatUserQuestionStatus(rawValue: raw) ?? .unknown
    }
}

struct ChatUserQuestion: Codable, Equatable, Identifiable {
    let requestID: String
    let status: ChatUserQuestionStatus
    let conversationID: String
    let turnID: String?
    let toolCallID: String?
    let processingProfileID: String?
    let title: String?
    let questions: [ChatUserQuestionItem]
    let answers: [String: [String]]?
    let answerText: String?
    let answerTurnID: String?
    let answeredAt: Date?
    let answeredViaInterface: String?
    let createdAt: Date?
    let updatedAt: Date?

    var id: String { requestID }

    enum CodingKeys: String, CodingKey {
        case requestID = "request_id"
        case status
        case conversationID = "conversation_id"
        case turnID = "turn_id"
        case toolCallID = "tool_call_id"
        case processingProfileID = "processing_profile_id"
        case title
        case questions
        case answers
        case answerText = "answer_text"
        case answerTurnID = "answer_turn_id"
        case answeredAt = "answered_at"
        case answeredViaInterface = "answered_via_interface"
        case createdAt = "created_at"
        case updatedAt = "updated_at"
    }
}

struct ChatPendingUserQuestionsResponse: Decodable {
    let questions: [ChatUserQuestion]
}

struct ChatAnswerQuestionRequest: Encodable {
    let answers: [String: [String]]?
    let freeText: String?
    let optionIndex: Int?
    let interface: String

    enum CodingKeys: String, CodingKey {
        case answers
        case freeText = "free_text"
        case optionIndex = "option_index"
        case interface
    }
}

struct ChatAnswerQuestionResponse: Decodable, Equatable {
    let status: String
    let question: ChatUserQuestion
    let turnID: String?
    let conversationID: String

    enum CodingKeys: String, CodingKey {
        case status
        case question
        case turnID = "turn_id"
        case conversationID = "conversation_id"
    }
}

/// Script review refused to run an automation: why, and the artifacts whose
/// review lets it run. `reviewURL` is app-relative, opened through the router.
struct ChatReviewRejection: Decodable, Equatable {
    struct Artifact: Decodable, Equatable {
        let kind: String
        let id: Int
        let name: String
        let reviewURL: String

        var identity: String { "\(kind):\(id)" }

        enum CodingKeys: String, CodingKey {
            case kind
            case id
            case name
            case reviewURL = "review_url"
        }
    }

    /// `admission`: review did not approve it as it was saved; `firing`:
    /// review stopped it from running.
    let stage: String
    let automationName: String
    let reason: String
    let artifacts: [Artifact]

    var headline: String {
        stage == "admission"
            ? "Script review didn\u{2019}t approve \u{201C}\(automationName)\u{201D} when it was saved"
            : "Script review stopped \u{201C}\(automationName)\u{201D} from running"
    }

    enum CodingKeys: String, CodingKey {
        case stage
        case automationName = "automation_name"
        case reason
        case artifacts
    }
}

/// A thumbs up or down on an assistant turn.
enum ChatTurnRating: String, Codable, Equatable {
    case up
    case down
}

/// How a rating write ended. `superseded` means a newer choice for the same
/// turn replaced it, so its result says nothing about what is shown.
enum TurnFeedbackOutcome: Equatable {
    case saved
    case superseded
    case failed
}

/// The longest comment the server keeps with a rating.
let maxTurnFeedbackCommentLength = 2000

/// What served a persisted reply, as reported on the message's
/// `reasoning_info`: the tier and who chose it, the model and provider, and any
/// experiment arm. The token counts and request id in the same blob have no
/// surface on iOS.
struct ChatMessageReasoningInfo: Decodable, Equatable {
    let model: String?
    let resolvedModel: String?
    let provider: String?
    let modelTier: String?
    let modelTierSource: String?
    let modelTierRequested: String?
    let experimentID: String?
    let experimentArm: String?

    enum CodingKeys: String, CodingKey {
        case model
        case resolvedModel = "resolved_model"
        case provider
        case modelTier = "model_tier"
        case modelTierSource = "model_tier_source"
        case modelTierRequested = "model_tier_requested"
        case experimentID = "experiment_id"
        case experimentArm = "experiment_arm"
    }
}

/// One labelled line of "Which model answered".
struct ServedByRow: Equatable {
    let label: String
    let value: String
}

extension ChatMessage {
    private static let tierSourceLabels: [String: String] = [
        "user": "chosen by you",
        "model": "chosen by the assistant",
        "auto": "chosen by Auto",
        "experiment": "assigned by an experiment",
        "default": "profile default",
    ]

    /// Whether anything about what served this reply was recorded.
    var hasServedByDetails: Bool {
        role == .assistant
            && (servedModel != nil || modelTier != nil || modelTierSource != nil || experimentID != nil)
    }

    /// Whether "Which model answered" may be offered beside this reply's
    /// thumbs. A live experiment's reply stays blind until it is rated, so the
    /// reveal cannot bias the rating, and withdrawing the rating hides it again.
    var canRevealServedBy: Bool {
        hasServedByDetails && (modelTierSource != "experiment" || feedback != nil)
    }

    /// The reveal's lines: profile, tier and who chose it, the tier asked for
    /// when another ran, the model and provider, and the experiment and arm.
    func servedByRows(profileLabel: String?, tierLabels: [String: String]) -> [ServedByRow] {
        func tierName(_ tier: String) -> String {
            tierLabels[tier] ?? tier
        }
        var rows: [ServedByRow] = []
        if let profileLabel {
            rows.append(ServedByRow(label: "Profile", value: profileLabel))
        }
        if let modelTier {
            let source = modelTierSource.flatMap { Self.tierSourceLabels[$0] }
            rows.append(ServedByRow(
                label: "Intelligence",
                value: source.map { "\(tierName(modelTier)) (\($0))" } ?? tierName(modelTier)
            ))
        }
        if let modelTierRequested, modelTierRequested != modelTier {
            rows.append(ServedByRow(label: "Requested", value: tierName(modelTierRequested)))
        }
        if let servedModel {
            rows.append(ServedByRow(
                label: "Model",
                value: servedProvider.map { "\(servedModel) via \($0)" } ?? servedModel
            ))
        }
        if let experimentID {
            rows.append(ServedByRow(label: "Experiment", value: experimentID))
            if let experimentArm {
                rows.append(ServedByRow(label: "Arm", value: tierName(experimentArm)))
            }
        }
        return rows
    }
}

enum ChatMessageRole: String, Codable, Equatable {
    case user
    case assistant
    case system
    case tool
    case error
}

enum ChatMessageStatus: String, Codable, Equatable {
    case running
    case complete
    case failed
}

struct ChatToolCall: Identifiable, Equatable {
    let id: String
    var name: String
    var argumentsText: String
    var resultText: String?
    var attachments: [ChatAttachment]
    var status: ChatToolStatus
    /// How the server describes the call to the person watching.
    var display: ChatToolCallDisplay? = nil
    /// How much of its message's text (in UTF-16 code units) came before the
    /// call, so the bubble can draw it between the text written before and
    /// after it. Nil sorts after all of the text.
    var textOffset: Int? = nil
}

/// The server's phrases for a tool call: what it is doing, what it did, and
/// whether it changed anything (rather than only reading).
struct ChatToolCallDisplay: Codable, Equatable {
    let active: String
    let done: String
    let changes: Bool
}

/// What a tool call shows the user, the same states for a live stream and for
/// history. Only `succeeded` reads as done: a finished call's outcome comes
/// from the backend (`outcome` on a `tool_result` event, `tool_outcome` on a
/// history row), and a call with no result once its turn is over is `unknown`,
/// never `running`.
enum ChatToolStatus: String, Codable, Equatable {
    case running
    case awaitingApproval
    case succeeded
    case failed
    case rejected
    case unknown

    /// A finished call's outcome as the backend names it.
    init?(backendOutcome: String?) {
        switch backendOutcome {
        case "succeeded":
            self = .succeeded
        case "failed":
            self = .failed
        case "rejected":
            self = .rejected
        default:
            return nil
        }
    }

    /// Still in progress: running, or waiting for the user to approve it.
    var isPending: Bool {
        self == .running || self == .awaitingApproval
    }

    /// Finished without succeeding: failed, not run, or no result recorded.
    var didNotSucceed: Bool {
        self == .failed || self == .rejected || self == .unknown
    }
}

extension ChatToolStatus {
    /// Short label for a call's state, or nil for a call that succeeded.
    var displayLabel: String? {
        switch self {
        case .running:
            "Running"
        case .awaitingApproval:
            "Needs approval"
        case .succeeded:
            nil
        case .failed:
            "Failed"
        case .rejected:
            "Not run"
        case .unknown:
            "No result recorded"
        }
    }

    /// Whether a call needs the user, so its group opens by itself: only an
    /// approval they have to give. A running call is named in the group's
    /// collapsed header instead, and one that did not succeed is counted there.
    /// Only the auto state depends on this: a group the user opened or closed
    /// stays that way whatever its calls do next.
    var wantsAttention: Bool {
        self == .awaitingApproval
    }
}

/// Compact, human-readable text for a tool call card. Raw arguments and results
/// stay available, pretty-printed, behind the card's details.
extension ChatToolCall {
    private static let argumentSummaryLimit = 80
    private static let resultPreviewLimit = 240
    private static let primaryArgumentKeys = [
        "query", "sql", "title", "name", "url", "path", "prompt", "message",
        "text", "description", "target_service", "entity_id",
    ]
    private static let listResultKeys = ["rows", "results", "items", "data", "events", "notes", "matches"]

    /// "query_trino" -> "Query trino".
    var displayName: String {
        let words = name
            .replacingOccurrences(of: "_", with: " ")
            .replacingOccurrences(of: "-", with: " ")
            .trimmingCharacters(in: .whitespaces)
            .lowercased()
        guard let first = words.first else {
            return "Tool"
        }
        return first.uppercased() + words.dropFirst()
    }

    /// What the call is doing, for a call still in progress or one that did
    /// not succeed. A call the server did not describe reads as its name and
    /// most telling argument.
    var activePhrase: String {
        display?.active ?? fallbackPhrase
    }

    /// What the call did, for a call that succeeded.
    var donePhrase: String {
        display?.done ?? fallbackPhrase
    }

    /// The phrase that matches the call's state: past tense only once it has
    /// succeeded.
    var phrase: String {
        status == .succeeded ? donePhrase : activePhrase
    }

    private var fallbackPhrase: String {
        argumentsSummary.map { "\(displayName) · \($0)" } ?? displayName
    }

    /// One line describing what the call was asked to do, or nil when the
    /// arguments hold nothing a person would read.
    var argumentsSummary: String? {
        guard case .object(let arguments) = Self.parseJSON(argumentsText) else {
            return nil
        }
        for key in Self.primaryArgumentKeys {
            if let text = arguments[key].flatMap(Self.scalarText) {
                return Self.clip(text, to: Self.argumentSummaryLimit)
            }
        }
        let parts = arguments.keys.sorted().compactMap { key -> String? in
            guard let text = arguments[key].flatMap(Self.scalarText) else {
                return nil
            }
            return "\(key.replacingOccurrences(of: "_", with: " ")): \(text)"
        }
        guard !parts.isEmpty else {
            return nil
        }
        return Self.clip(parts.prefix(2).joined(separator: " · "), to: Self.argumentSummaryLimit)
    }

    /// A short preview of the result: plain text clipped, JSON described by its
    /// shape instead of dumped.
    var resultPreview: String? {
        guard let resultText else {
            return nil
        }
        let trimmed = resultText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            return nil
        }
        if let value = Self.parseJSON(trimmed), Self.looksLikeJSON(trimmed) {
            return Self.describe(value)
        }
        return Self.clip(trimmed, to: Self.resultPreviewLimit)
    }

    var prettyArgumentsText: String {
        Self.prettyPrinted(argumentsText)
    }

    var prettyResultText: String? {
        resultText.map(Self.prettyPrinted)
    }

    private static func looksLikeJSON(_ text: String) -> Bool {
        text.hasPrefix("{") || text.hasPrefix("[")
    }

    private static func parseJSON(_ text: String) -> JSONValue? {
        try? JSONDecoder().decode(JSONValue.self, from: Data(text.utf8))
    }

    private static func prettyPrinted(_ text: String) -> String {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard looksLikeJSON(trimmed),
              let object = try? JSONSerialization.jsonObject(with: Data(trimmed.utf8)),
              let data = try? JSONSerialization.data(
                  withJSONObject: object,
                  options: [.prettyPrinted, .sortedKeys, .withoutEscapingSlashes]
              ),
              let pretty = String(data: data, encoding: .utf8)
        else {
            return text
        }
        return pretty
    }

    private static func scalarText(_ value: JSONValue) -> String? {
        switch value {
        case .string(let text):
            text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? nil : text
        case .number, .bool:
            value.displayString
        case .object, .array, .null:
            nil
        }
    }

    private static func clip(_ text: String, to limit: Int) -> String {
        let singleLine = text.split(whereSeparator: \.isWhitespace).joined(separator: " ")
        guard singleLine.count > limit else {
            return singleLine
        }
        return String(singleLine.prefix(limit - 1)) + "…"
    }

    private static func describeList(_ items: [JSONValue], noun: String) -> String {
        let scalars = items.compactMap(scalarText)
        if !items.isEmpty, scalars.count == items.count {
            return clip(scalars.joined(separator: ", "), to: resultPreviewLimit)
        }
        let singular = noun.hasSuffix("s") ? String(noun.dropLast()) : noun
        return items.count == 1 ? "1 \(singular)" : "\(items.count) \(noun)"
    }

    private static func describe(_ value: JSONValue) -> String {
        switch value {
        case .array(let items):
            return describeList(items, noun: "items")
        case .object(let object):
            if let message = (object["error"] ?? object["message"]).flatMap(scalarText) {
                return clip(message, to: resultPreviewLimit)
            }
            let lists = object.keys.sorted().compactMap { key -> (String, [JSONValue])? in
                guard case .array(let items) = object[key] else {
                    return nil
                }
                return (key, items)
            }
            if let list = lists.first(where: { listResultKeys.contains($0.0) }) ?? (lists.count == 1 ? lists[0] : nil) {
                return describeList(list.1, noun: list.0.replacingOccurrences(of: "_", with: " "))
            }
            return object.count == 1 ? "1 field" : "\(object.count) fields"
        case .string, .number, .bool, .null:
            return clip(value.displayString, to: resultPreviewLimit)
        }
    }
}

struct ChatPendingConfirmation: Codable, Equatable, Identifiable {
    let requestID: String
    let toolName: String
    let toolCallID: String?
    let confirmationPrompt: String
    let args: [String: JSONValue]
    let createdAt: Date?
    let expiresAt: Date?
    let timeoutSeconds: Double
    let timeRemainingSeconds: Double?
    var receivedAt: Date
    var errorMessage: String?

    var id: String { toolCallID ?? requestID }

    enum CodingKeys: String, CodingKey {
        case requestID = "request_id"
        case toolName = "tool_name"
        case toolCallID = "tool_call_id"
        case confirmationPrompt = "confirmation_prompt"
        case args
        case createdAt = "created_at"
        case expiresAt = "expires_at"
        case timeoutSeconds = "timeout_seconds"
        case timeRemainingSeconds = "time_remaining_seconds"
        case receivedAt = "received_at"
        case errorMessage = "error_message"
    }

    init(
        requestID: String,
        toolName: String,
        toolCallID: String?,
        confirmationPrompt: String,
        args: [String: JSONValue],
        createdAt: Date?,
        expiresAt: Date?,
        timeoutSeconds: Double,
        timeRemainingSeconds: Double?,
        receivedAt: Date = Date(),
        errorMessage: String? = nil
    ) {
        self.requestID = requestID
        self.toolName = toolName
        self.toolCallID = toolCallID
        self.confirmationPrompt = confirmationPrompt
        self.args = args
        self.createdAt = createdAt
        self.expiresAt = expiresAt
        self.timeoutSeconds = timeoutSeconds
        self.timeRemainingSeconds = timeRemainingSeconds
        self.receivedAt = receivedAt
        self.errorMessage = errorMessage
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        requestID = try container.decode(String.self, forKey: .requestID)
        toolName = try container.decode(String.self, forKey: .toolName)
        toolCallID = try container.decodeIfPresent(String.self, forKey: .toolCallID)
        confirmationPrompt = try container.decode(String.self, forKey: .confirmationPrompt)
        args = try container.decodeIfPresent([String: JSONValue].self, forKey: .args) ?? [:]
        createdAt = try container.decodeIfPresent(Date.self, forKey: .createdAt)
        expiresAt = try container.decodeIfPresent(Date.self, forKey: .expiresAt)
        timeoutSeconds = try container.decodeIfPresent(Double.self, forKey: .timeoutSeconds) ?? 0
        timeRemainingSeconds = try container.decodeIfPresent(Double.self, forKey: .timeRemainingSeconds)
        receivedAt = try container.decodeIfPresent(Date.self, forKey: .receivedAt) ?? Date()
        errorMessage = try container.decodeIfPresent(String.self, forKey: .errorMessage)
    }
}

struct ChatPendingConfirmationsResponse: Decodable {
    let confirmations: [ChatPendingConfirmation]
}

/// Decides how pending tool confirmations are formatted and when a request
/// needs full-screen presentation instead of staying in the compact top banner.
enum ConfirmationPresentationPolicy {
    static let displayCharacterLimit = 20_000
    static let compactPromptLineLimit = 4
    static let compactPromptCharacterLimit = 220
    static let compactArgumentCountLimit = 2
    static let compactSingleArgumentCharacterLimit = 80
    static let compactTotalArgumentsCharacterLimit = 140
    static let compactArgumentLineLimit = 4

    static func formattedArgumentValue(_ value: JSONValue) -> String {
        switch value {
        case .string(let string):
            string
        case .number, .bool, .null:
            value.displayString
        case .object, .array:
            value.prettyJSONString
        }
    }

    static func displayText(
        _ text: String,
        limit: Int = displayCharacterLimit
    ) -> (text: String, wasTruncated: Bool) {
        guard text.count > limit else {
            return (text, false)
        }
        return (String(text.prefix(limit)) + "\n…", true)
    }

    static func needsFullScreen(_ confirmation: ChatPendingConfirmation) -> Bool {
        let prompt = confirmation.confirmationPrompt.trimmingCharacters(in: .whitespacesAndNewlines)
        if prompt.count > compactPromptCharacterLimit || lineCount(prompt) > compactPromptLineLimit {
            return true
        }

        let args = confirmation.args
        guard !args.isEmpty else {
            return false
        }
        if args.count > compactArgumentCountLimit {
            return true
        }

        var totalCharacters = 0
        var totalLines = 0
        for (key, value) in args {
            let formatted = formattedArgumentValue(value)
            if formatted.count > compactSingleArgumentCharacterLimit {
                return true
            }
            totalCharacters += key.count + formatted.count
            totalLines += lineCount(formatted)
            if totalCharacters > compactTotalArgumentsCharacterLimit || totalLines > compactArgumentLineLimit {
                return true
            }
        }
        return false
    }

    static func nextAutoFullScreenConfirmation(
        from confirmations: [ChatPendingConfirmation],
        alreadyAutoPresented: Set<String>
    ) -> ChatPendingConfirmation? {
        confirmations.first {
            !alreadyAutoPresented.contains($0.requestID) && needsFullScreen($0)
        }
    }

    static func formatTimeRemaining(_ seconds: Double) -> String {
        let whole = max(0, Int(seconds.rounded(.down)))
        if whole < 60 {
            return "\(whole)s"
        }
        let minutes = whole / 60
        let remainder = whole % 60
        if minutes < 60 {
            return remainder == 0 ? "\(minutes)m" : "\(minutes)m \(remainder)s"
        }
        let hours = minutes / 60
        let remainingMinutes = minutes % 60
        return remainingMinutes == 0 ? "\(hours)h" : "\(hours)h \(remainingMinutes)m"
    }

    private static func lineCount(_ text: String) -> Int {
        guard !text.isEmpty else {
            return 0
        }
        return text.components(separatedBy: .newlines).count
    }
}

/// A background delegation the conversation is still waiting to hear back from.
/// Mirrors `PendingDelegation` in `web/routers/chat_api.py`.
struct ChatPendingDelegation: Decodable, Equatable, Hashable, Identifiable {
    let delegationID: String
    let targetProfileID: String
    let status: String
    let requestPreview: String
    let createdAt: Date
    let startedAt: Date?
    let completedAt: Date?
    let cancelRequested: Bool
    let childrenTotal: Int
    let childrenFinished: Int
    let subconversationID: String?

    var id: String { delegationID }

    init(
        delegationID: String,
        targetProfileID: String,
        status: String,
        requestPreview: String,
        createdAt: Date,
        startedAt: Date? = nil,
        completedAt: Date? = nil,
        cancelRequested: Bool = false,
        childrenTotal: Int = 0,
        childrenFinished: Int = 0,
        subconversationID: String? = nil
    ) {
        self.delegationID = delegationID
        self.targetProfileID = targetProfileID
        self.status = status
        self.requestPreview = requestPreview
        self.createdAt = createdAt
        self.startedAt = startedAt
        self.completedAt = completedAt
        self.cancelRequested = cancelRequested
        self.childrenTotal = childrenTotal
        self.childrenFinished = childrenFinished
        self.subconversationID = subconversationID
    }

    enum CodingKeys: String, CodingKey {
        case delegationID = "delegation_id"
        case targetProfileID = "target_profile_id"
        case status
        case requestPreview = "request_preview"
        case createdAt = "created_at"
        case startedAt = "started_at"
        case completedAt = "completed_at"
        case cancelRequested = "cancel_requested"
        case childrenTotal = "children_total"
        case childrenFinished = "children_finished"
        case subconversationID = "subconversation_id"
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        delegationID = try container.decode(String.self, forKey: .delegationID)
        targetProfileID = try container.decode(String.self, forKey: .targetProfileID)
        status = try container.decode(String.self, forKey: .status)
        requestPreview = try container.decode(String.self, forKey: .requestPreview)
        createdAt = try container.decode(Date.self, forKey: .createdAt)
        startedAt = try container.decodeIfPresent(Date.self, forKey: .startedAt)
        completedAt = try container.decodeIfPresent(Date.self, forKey: .completedAt)
        cancelRequested = try container.decodeIfPresent(Bool.self, forKey: .cancelRequested) ?? false
        childrenTotal = try container.decodeIfPresent(Int.self, forKey: .childrenTotal) ?? 0
        childrenFinished = try container.decodeIfPresent(Int.self, forKey: .childrenFinished) ?? 0
        subconversationID = try container.decodeIfPresent(String.self, forKey: .subconversationID)
    }

    var profileDisplayName: String {
        switch targetProfileID {
        case "default_assistant":
            return "Assistant"
        case "browser", "browser_profile":
            return "Browser"
        case "browser_visual_profile":
            return "Visual Browser"
        case "credential_browser_profile":
            return "Credential Browser"
        case "credential_browser_visual_profile":
            return "Credential Visual Browser"
        case "authenticated_browser_profile":
            return "Authenticated Browser"
        case "authenticated_browser_visual_profile":
            return "Authenticated Visual Browser"
        case "research":
            return "Research"
        case "event_handler":
            return "Events"
        default:
            return targetProfileID.prefix(1).uppercased() + targetProfileID.dropFirst()
        }
    }

    var statusLabel: String {
        if cancelRequested {
            return "Cancelling"
        }
        switch status {
        case "queued":
            return "Queued"
        case "completed", "failed":
            // The run is done; the reply about it is still being written.
            return "Finishing up"
        default:
            if childrenTotal > 0 {
                return "\(childrenFinished) of \(childrenTotal) done"
            }
            return "Working on it"
        }
    }

    func startedAgo(now: Date) -> String {
        let minutes = Int(now.timeIntervalSince(startedAt ?? createdAt) / 60)
        if minutes < 1 {
            return "started just now"
        }
        if minutes < 60 {
            return "started \(minutes) min ago"
        }
        return "started \(minutes / 60) h ago"
    }
}

struct ChatPendingDelegationsResponse: Decodable {
    let conversationID: String
    let delegations: [ChatPendingDelegation]

    enum CodingKeys: String, CodingKey {
        case conversationID = "conversation_id"
        case delegations
    }
}

enum ChatConfirmationStatus: String, Decodable, Equatable {
    case pending
    case approved
    case rejected
    case expired
    case unknown

    init(from decoder: Decoder) throws {
        let raw = try decoder.singleValueContainer().decode(String.self)
        self = ChatConfirmationStatus(rawValue: raw) ?? .unknown
    }

    var isPending: Bool { self == .pending }
}

struct ChatConfirmationDetail: Decodable, Equatable {
    let requestID: String
    let toolName: String
    let toolCallID: String?
    let confirmationPrompt: String
    let args: [String: JSONValue]
    let status: ChatConfirmationStatus
    let timeRemainingSeconds: Double

    enum CodingKeys: String, CodingKey {
        case requestID = "request_id"
        case toolName = "tool_name"
        case toolCallID = "tool_call_id"
        case confirmationPrompt = "confirmation_prompt"
        case args
        case status
        case timeRemainingSeconds = "time_remaining_seconds"
    }

    init(
        requestID: String,
        toolName: String,
        toolCallID: String?,
        confirmationPrompt: String,
        args: [String: JSONValue],
        status: ChatConfirmationStatus,
        timeRemainingSeconds: Double
    ) {
        self.requestID = requestID
        self.toolName = toolName
        self.toolCallID = toolCallID
        self.confirmationPrompt = confirmationPrompt
        self.args = args
        self.status = status
        self.timeRemainingSeconds = timeRemainingSeconds
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        requestID = try container.decode(String.self, forKey: .requestID)
        toolName = try container.decode(String.self, forKey: .toolName)
        toolCallID = try container.decodeIfPresent(String.self, forKey: .toolCallID)
        confirmationPrompt = try container.decode(String.self, forKey: .confirmationPrompt)
        args = try container.decodeIfPresent([String: JSONValue].self, forKey: .args) ?? [:]
        status = try container.decode(ChatConfirmationStatus.self, forKey: .status)
        timeRemainingSeconds = try container.decodeIfPresent(Double.self, forKey: .timeRemainingSeconds) ?? 0
    }
}

struct ChatPendingSteerInfo: Decodable, Equatable, Sendable {
    let content: String
    let inputID: String?

    enum CodingKeys: String, CodingKey {
        case content
        case inputID = "input_id"
    }
}

/// A steering message currently queued in the composer tray, awaiting
/// injection into the active turn or dispatch as the next follow-up turn.
struct ChatPendingSteer: Identifiable, Equatable {
    enum Kind: Equatable {
        case queued
        case followUp
    }

    let id: String
    let prompt: String
    let kind: Kind
}

struct ChatActiveTurnInfo: Decodable, Equatable {
    let turnID: String
    let startedAt: Date
    let firstSeq: Int?
    let latestSeq: Int
    let status: String
    let steerable: Bool
    let pendingSteers: [ChatPendingSteerInfo]

    enum CodingKeys: String, CodingKey {
        case turnID = "turn_id"
        case startedAt = "started_at"
        case firstSeq = "first_seq"
        case latestSeq = "latest_seq"
        case status
        case steerable
        case pendingSteers = "pending_steers"
    }

    init(
        turnID: String,
        startedAt: Date,
        firstSeq: Int? = nil,
        latestSeq: Int,
        status: String,
        steerable: Bool = true,
        pendingSteers: [ChatPendingSteerInfo] = []
    ) {
        self.turnID = turnID
        self.startedAt = startedAt
        self.firstSeq = firstSeq
        self.latestSeq = latestSeq
        self.status = status
        self.steerable = steerable
        self.pendingSteers = pendingSteers
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        turnID = try container.decode(String.self, forKey: .turnID)
        startedAt = try container.decode(Date.self, forKey: .startedAt)
        firstSeq = try container.decodeIfPresent(Int.self, forKey: .firstSeq)
        latestSeq = try container.decode(Int.self, forKey: .latestSeq)
        status = try container.decode(String.self, forKey: .status)
        steerable = try container.decodeIfPresent(Bool.self, forKey: .steerable) ?? true
        pendingSteers = try container.decodeIfPresent([ChatPendingSteerInfo].self, forKey: .pendingSteers) ?? []
    }
}

/// Mirrors `BrowserViewFrameInfo` in `web/routers/chat_api.py`.
struct ChatBrowserViewFrame: Codable, Equatable, Sendable {
    let frameID: String
    let url: String
    let capturedAt: Date?
    let toolName: String?
    let backendKind: String?
    let width: Int?
    let height: Int?
    let imageURL: String

    enum CodingKeys: String, CodingKey {
        case frameID = "frame_id"
        case url
        case capturedAt = "captured_at"
        case toolName = "tool_name"
        case backendKind = "backend_kind"
        case width
        case height
        case imageURL = "image_url"
    }

    init(
        frameID: String,
        url: String,
        capturedAt: Date? = nil,
        toolName: String? = nil,
        backendKind: String? = nil,
        width: Int? = nil,
        height: Int? = nil,
        imageURL: String
    ) {
        self.frameID = frameID
        self.url = url
        self.capturedAt = capturedAt
        self.toolName = toolName
        self.backendKind = backendKind
        self.width = width
        self.height = height
        self.imageURL = imageURL
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        frameID = try container.decode(String.self, forKey: .frameID)
        url = try container.decodeIfPresent(String.self, forKey: .url) ?? ""
        capturedAt = try container.decodeIfPresent(Date.self, forKey: .capturedAt)
        toolName = try container.decodeIfPresent(String.self, forKey: .toolName)
        backendKind = try container.decodeIfPresent(String.self, forKey: .backendKind)
        width = try container.decodeIfPresent(Int.self, forKey: .width)
        height = try container.decodeIfPresent(Int.self, forKey: .height)
        imageURL = try container.decode(String.self, forKey: .imageURL)
    }

    var displayURL: String {
        let trimmed = url.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return "about:blank" }
        if trimmed.lowercased().hasPrefix("https://") {
            return String(trimmed.dropFirst("https://".count))
        }
        if trimmed.lowercased().hasPrefix("http://") {
            return String(trimmed.dropFirst("http://".count))
        }
        return trimmed
    }

    var formattedToolName: String? {
        guard let toolName, !toolName.isEmpty else { return nil }
        let stripped = toolName.hasPrefix("browser_")
            ? String(toolName.dropFirst("browser_".count))
            : toolName
        return stripped.replacingOccurrences(of: "_", with: " ").capitalized
    }
}

/// Mirrors `SubconversationMessagesResponse` in `web/routers/chat_api.py`.
struct ChatSubconversationMessagesResponse: Decodable {
    let conversationID: String
    let subconversationID: String
    let delegation: ChatPendingDelegation?
    let delegationError: String?
    let requestText: String?
    let childDelegations: [ChatPendingDelegation]
    let messages: [ChatBackendMessage]
    let count: Int
    let totalMessages: Int
    let hasMoreBefore: Bool
    let hasMoreAfter: Bool
    let activeTurns: [ChatActiveTurnInfo]
    let browserView: ChatBrowserViewFrame?

    enum CodingKeys: String, CodingKey {
        case conversationID = "conversation_id"
        case subconversationID = "subconversation_id"
        case delegation
        case delegationError = "delegation_error"
        case requestText = "request_text"
        case childDelegations = "child_delegations"
        case messages
        case count
        case totalMessages = "total_messages"
        case hasMoreBefore = "has_more_before"
        case hasMoreAfter = "has_more_after"
        case activeTurns = "active_turns"
        case browserView = "browser_view"
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        conversationID = try container.decode(String.self, forKey: .conversationID)
        subconversationID = try container.decode(String.self, forKey: .subconversationID)
        delegation = try container.decodeIfPresent(ChatPendingDelegation.self, forKey: .delegation)
        delegationError = try container.decodeIfPresent(String.self, forKey: .delegationError)
        requestText = try container.decodeIfPresent(String.self, forKey: .requestText)
        childDelegations = try container.decodeIfPresent([ChatPendingDelegation].self, forKey: .childDelegations) ?? []
        messages = try container.decodeIfPresent([ChatBackendMessage].self, forKey: .messages) ?? []
        count = try container.decodeIfPresent(Int.self, forKey: .count) ?? messages.count
        totalMessages = try container.decodeIfPresent(Int.self, forKey: .totalMessages) ?? messages.count
        hasMoreBefore = try container.decodeIfPresent(Bool.self, forKey: .hasMoreBefore) ?? false
        hasMoreAfter = try container.decodeIfPresent(Bool.self, forKey: .hasMoreAfter) ?? false
        activeTurns = try container.decodeIfPresent([ChatActiveTurnInfo].self, forKey: .activeTurns) ?? []
        browserView = try container.decodeIfPresent(ChatBrowserViewFrame.self, forKey: .browserView)
    }
}

/// What a read-only link names. A thread is a conversation to the server; the
/// difference is only in what the owner is told.
enum ConversationShareTarget: Hashable {
    case conversation(String)
    case thread(String)
    case message(conversationID: String, messageID: Int)

    var noun: String {
        switch self {
        case .conversation: "conversation"
        case .thread: "thread"
        case .message: "message"
        }
    }

    /// The share resource, relative to the server.
    func path(encoding encode: (String) -> String) -> String {
        switch self {
        case let .conversation(id), let .thread(id):
            "/api/v1/chat/conversations/\(encode(id))/share"
        case let .message(conversationID, messageID):
            "/api/v1/chat/conversations/\(encode(conversationID))/messages/\(messageID)/share"
        }
    }
}

struct ChatConversationMessagesResponse: Decodable {
    let conversationID: String
    let messages: [ChatBackendMessage]
    let count: Int
    let totalMessages: Int
    let hasMoreBefore: Bool
    let hasMoreAfter: Bool
    let activeTurns: [ChatActiveTurnInfo]
    /// The profile the conversation's history is under, sent only when the
    /// request asks for it (`include_conversation_profile`). For a thread it is
    /// the thread's own profile.
    let latestUserProfileID: String?
    let conversationModelTier: String?
    let conversationKind: ChatConversationKind?
    let thread: ChatThreadSummary?
    /// What a share link shows: `conversation` or `message`. Sent only by the
    /// shared transcript endpoint.
    let shareScope: String?
    /// Latest ephemeral live browser preview frame, when present.
    let browserView: ChatBrowserViewFrame?

    enum CodingKeys: String, CodingKey {
        case conversationID = "conversation_id"
        case messages
        case count
        case totalMessages = "total_messages"
        case shareScope = "share_scope"
        case hasMoreBefore = "has_more_before"
        case hasMoreAfter = "has_more_after"
        case activeTurns = "active_turns"
        case latestUserProfileID = "latest_user_profile_id"
        case conversationModelTier = "conversation_model_tier"
        case conversationKind = "conversation_kind"
        case thread
        case browserView = "browser_view"
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        conversationID = try container.decode(String.self, forKey: .conversationID)
        messages = try container.decode([ChatBackendMessage].self, forKey: .messages)
        count = try container.decode(Int.self, forKey: .count)
        totalMessages = try container.decode(Int.self, forKey: .totalMessages)
        hasMoreBefore = try container.decodeIfPresent(Bool.self, forKey: .hasMoreBefore) ?? false
        hasMoreAfter = try container.decodeIfPresent(Bool.self, forKey: .hasMoreAfter) ?? false
        activeTurns = try container.decodeIfPresent([ChatActiveTurnInfo].self, forKey: .activeTurns) ?? []
        latestUserProfileID = try container.decodeIfPresent(String.self, forKey: .latestUserProfileID)
        conversationModelTier = try container.decodeIfPresent(String.self, forKey: .conversationModelTier)
        conversationKind = ChatConversationKind(
            rawValue: try container.decodeIfPresent(String.self, forKey: .conversationKind)
        )
        thread = try container.decodeIfPresent(ChatThreadSummary.self, forKey: .thread)
        shareScope = try container.decodeIfPresent(String.self, forKey: .shareScope)
        browserView = try container.decodeIfPresent(ChatBrowserViewFrame.self, forKey: .browserView)
    }
}

struct ChatBackendMessage: Decodable, Equatable {
    let internalID: String
    let turnID: String?
    let role: ChatMessageRole
    let text: String
    let timestamp: Date
    let toolCalls: [ChatBackendToolCall]
    let toolCallID: String?
    let errorTraceback: String?
    /// For a tool row: how the call ended, as the backend classified it.
    let toolOutcome: ChatToolStatus?
    let attachments: [ChatBackendAttachment]
    let processingProfileID: String?
    let reasoningInfo: ChatMessageReasoningInfo?
    let metadata: [String: JSONValue]?
    /// On a Home row echoing a finished thread's outcome: that thread.
    let echoedFromThread: String?
    /// On a Home row marking a turn moved into a thread: that thread.
    let movedToThread: String?
    /// On a Home row marking a thread the user started: that thread.
    let startedThread: String?
    /// On a row telling the user script review refused to run an automation.
    let reviewRejection: ChatReviewRejection?
    /// The caller's rating of the row's turn, on every row of a rated turn.
    let feedback: ChatTurnRating?
    let suggestedResponses: [String]?
    let userQuestionID: String?
    let userQuestion: ChatUserQuestion?

    enum CodingKeys: String, CodingKey {
        case internalID = "internal_id"
        case turnID = "turn_id"
        case role
        case content
        case timestamp
        case toolCalls = "tool_calls"
        case toolCallID = "tool_call_id"
        case errorTraceback = "error_traceback"
        case toolOutcome = "tool_outcome"
        case attachments
        case processingProfileID = "processing_profile_id"
        case reasoningInfo = "reasoning_info"
        case metadata
        case echoedFromThread = "echoed_from_thread"
        case movedToThread = "moved_to_thread"
        case startedThread = "started_thread"
        case reviewRejection = "review_rejection"
        case feedback
        case suggestedResponses = "suggested_responses"
        case userQuestionID = "user_question_id"
        case userQuestion = "user_question"
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        if let intID = try? container.decode(Int.self, forKey: .internalID) {
            internalID = String(intID)
        } else {
            internalID = try container.decode(String.self, forKey: .internalID)
        }
        turnID = try container.decodeIfPresent(String.self, forKey: .turnID)
        role = try container.decode(ChatMessageRole.self, forKey: .role)
        timestamp = try container.decode(Date.self, forKey: .timestamp)
        toolCalls = try container.decodeIfPresent([ChatBackendToolCall].self, forKey: .toolCalls) ?? []
        toolCallID = try container.decodeIfPresent(String.self, forKey: .toolCallID)
        errorTraceback = try container.decodeIfPresent(String.self, forKey: .errorTraceback)
        toolOutcome = ChatToolStatus(
            backendOutcome: try container.decodeIfPresent(String.self, forKey: .toolOutcome)
        )
        attachments = try container.decodeIfPresent([ChatBackendAttachment].self, forKey: .attachments) ?? []
        processingProfileID = try container.decodeIfPresent(String.self, forKey: .processingProfileID)
        reasoningInfo = try container.decodeIfPresent(ChatMessageReasoningInfo.self, forKey: .reasoningInfo)
        metadata = try container.decodeIfPresent([String: JSONValue].self, forKey: .metadata)
        echoedFromThread = try container.decodeIfPresent(String.self, forKey: .echoedFromThread)
        movedToThread = try container.decodeIfPresent(String.self, forKey: .movedToThread)
        startedThread = try container.decodeIfPresent(String.self, forKey: .startedThread)
        reviewRejection = try container.decodeIfPresent(ChatReviewRejection.self, forKey: .reviewRejection)
        feedback = try container.decodeIfPresent(ChatTurnRating.self, forKey: .feedback)
        suggestedResponses = try container.decodeIfPresent([String].self, forKey: .suggestedResponses)
        userQuestionID = try container.decodeIfPresent(String.self, forKey: .userQuestionID)
        userQuestion = try container.decodeIfPresent(ChatUserQuestion.self, forKey: .userQuestion)

        if let content = try? container.decode(String.self, forKey: .content) {
            text = content
        } else if let parts = try? container.decode([JSONValue].self, forKey: .content) {
            text = parts.compactMap(\.textContent).joined(separator: "\n\n")
        } else {
            text = ""
        }
    }
}

struct ChatBackendToolCall: Codable, Equatable {
    let id: String
    let type: String?
    let function: ChatBackendToolFunction?
    let name: String?
    let arguments: JSONValue?
    var display: ChatToolCallDisplay? = nil

    var displayName: String {
        function?.name ?? name ?? "unknown"
    }

    var argumentsText: String {
        if let functionArguments = function?.arguments {
            return functionArguments
        }
        return arguments?.jsonString ?? "{}"
    }
}

struct ChatBackendToolFunction: Codable, Equatable {
    let name: String
    let arguments: String?

    enum CodingKeys: String, CodingKey {
        case name
        case arguments
    }

    init(name: String, arguments: String?) {
        self.name = name
        self.arguments = arguments
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        name = try container.decode(String.self, forKey: .name)
        if let value = try? container.decode(String.self, forKey: .arguments) {
            arguments = value
        } else if let value = try? container.decode(JSONValue.self, forKey: .arguments) {
            arguments = value.jsonString
        } else {
            arguments = nil
        }
    }
}

struct ChatBackendAttachment: Codable, Equatable {
    let attachmentID: String?
    let name: String?
    let type: String?
    let url: String?
    let contentURL: String?
    let mimeType: String?
    let description: String?
    let filename: String?
    let size: Int?

    enum CodingKeys: String, CodingKey {
        case attachmentID = "attachment_id"
        case name
        case type
        case url
        case contentURL = "content_url"
        case mimeType = "mime_type"
        case description
        case filename
        case size
    }

    var chatAttachment: ChatAttachment {
        let resolvedURL = contentURL ?? url
        let resolvedName = name ?? filename ?? description ?? attachmentID ?? "Attachment"
        let resolvedType: ChatAttachmentType
        if let mimeType {
            resolvedType = ChatAttachmentType.from(mimeType: mimeType)
        } else if type == "image" {
            resolvedType = .image
        } else if type == "document" {
            resolvedType = .document
        } else {
            resolvedType = .file
        }
        return ChatAttachment(
            id: attachmentID ?? UUID().uuidString,
            attachmentID: attachmentID,
            type: resolvedType,
            name: resolvedName,
            contentURL: resolvedURL,
            mimeType: mimeType,
            size: size,
            localFileURL: nil,
            uploadState: .uploaded,
            errorMessage: nil
        )
    }
}

enum JSONValue: Codable, Equatable, Hashable {
    case string(String)
    case number(Double)
    case bool(Bool)
    case object([String: JSONValue])
    case array([JSONValue])
    case null

    init(from decoder: Decoder) throws {
        let container = try decoder.singleValueContainer()
        if container.decodeNil() {
            self = .null
        } else if let value = try? container.decode(Bool.self) {
            self = .bool(value)
        } else if let value = try? container.decode(Double.self) {
            self = .number(value)
        } else if let value = try? container.decode(String.self) {
            self = .string(value)
        } else if let value = try? container.decode([String: JSONValue].self) {
            self = .object(value)
        } else if let value = try? container.decode([JSONValue].self) {
            self = .array(value)
        } else {
            throw DecodingError.dataCorruptedError(in: container, debugDescription: "Unsupported JSON value")
        }
    }

    func encode(to encoder: Encoder) throws {
        var container = encoder.singleValueContainer()
        switch self {
        case .string(let value):
            try container.encode(value)
        case .number(let value):
            try container.encode(value)
        case .bool(let value):
            try container.encode(value)
        case .object(let value):
            try container.encode(value)
        case .array(let value):
            try container.encode(value)
        case .null:
            try container.encodeNil()
        }
    }

    var jsonString: String {
        guard let data = try? JSONEncoder.chatEncoder.encode(self),
              let string = String(data: data, encoding: .utf8)
        else {
            return String(describing: self)
        }
        return string
    }

    var prettyJSONString: String {
        let encoder = JSONEncoder.chatEncoder
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        guard let data = try? encoder.encode(self),
              let string = String(data: data, encoding: .utf8)
        else {
            return jsonString
        }
        return string
    }

    var displayString: String {
        switch self {
        case .string(let value):
            value
        case .number(let value):
            if let integer = Int(exactly: value) {
                String(integer)
            } else {
                String(value)
            }
        case .bool(let value):
            value ? "true" : "false"
        case .object, .array:
            jsonString
        case .null:
            "null"
        }
    }

    var textContent: String? {
        guard case .object(let object) = self else {
            return nil
        }
        if case .string("text") = object["type"],
           case .string(let text) = object["text"]
        {
            return text
        }
        return nil
    }
}

extension JSONDecoder {
    static var chatDecoder: JSONDecoder {
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .custom { decoder in
            let container = try decoder.singleValueContainer()
            let value = try container.decode(String.self)
            // Value-type format styles avoid sharing mutable `ISO8601DateFormatter`
            // instances across concurrent SSE decoding tasks.
            if let date = try? Date.ISO8601FormatStyle(includingFractionalSeconds: true).parse(value) {
                return date
            }
            if let date = try? Date.ISO8601FormatStyle(includingFractionalSeconds: false).parse(value) {
                return date
            }
            throw DecodingError.dataCorruptedError(in: container, debugDescription: "Invalid ISO-8601 date: \(value)")
        }
        return decoder
    }
}

extension JSONEncoder {
    static var chatEncoder: JSONEncoder {
        let encoder = JSONEncoder()
        encoder.dateEncodingStrategy = .iso8601
        return encoder
    }
}

/// One stretch of a message as it happened: text the assistant wrote, or a run
/// of consecutive tool calls between two stretches of text.
enum ChatMessageSegment: Identifiable, Equatable {
    case text(id: String, String)
    case tools(id: String, [ChatToolCall])

    var id: String {
        switch self {
        case .text(let id, _), .tools(let id, _):
            id
        }
    }
}

extension ChatMessage {
    /// The message's text and tool calls in the order they happened.
    ///
    /// Each call records how much of the text came before it (`textOffset`);
    /// splitting the text there puts every call between the text written
    /// before it and the text written after it. Whitespace between two calls
    /// is dropped so it does not split their group in two.
    var segments: [ChatMessageSegment] {
        let length = text.utf16.count
        var segments: [ChatMessageSegment] = []
        var consumed = 0
        var pendingCalls: [ChatToolCall] = []

        func flushCalls() {
            guard let first = pendingCalls.first else {
                return
            }
            segments.append(.tools(id: "\(id)-tools-\(first.id)", pendingCalls))
            pendingCalls = []
        }

        func takeText(upTo end: Int) {
            guard end > consumed else {
                return
            }
            let start = String.Index(utf16Offset: consumed, in: text)
            let stop = String.Index(utf16Offset: end, in: text)
            // Newlines at either end only separated this stretch from a call
            // or a merged step; the bubble spaces segments itself.
            let stretch = String(text[start..<stop]).trimmingCharacters(in: .newlines)
            consumed = end
            guard !stretch.trimmingCharacters(in: .whitespaces).isEmpty else {
                return
            }
            flushCalls()
            segments.append(.text(id: "\(id)-text-\(segments.count)", stretch))
        }

        for call in toolCalls {
            takeText(upTo: min(max(call.textOffset ?? length, 0), length))
            pendingCalls.append(call)
        }
        flushCalls()
        takeText(upTo: length)
        return segments
    }
}

/// The collapsed header of a group of consecutive tool calls.
///
/// While work is in flight it names the latest call still running, so the
/// line reads as a live ticker. Once everything has finished it names the call
/// that mattered most — the latest that changed something, otherwise the
/// latest that succeeded — and counts the rest.
struct ChatToolGroupSummary: Equatable {
    let headline: String
    /// Progress while running, failures once finished.
    let detail: String?
    let isRunning: Bool
    let needsApproval: Bool
    /// The call the headline names.
    let subject: ChatToolCall?

    init(calls: [ChatToolCall]) {
        let unsuccessful = calls.filter { $0.status.didNotSucceed }.count
        let failureDetail = unsuccessful > 0 ? "\(unsuccessful) didn't finish" : nil

        if let awaiting = calls.last(where: { $0.status == .awaitingApproval }) {
            headline = "Needs your approval: \(awaiting.activePhrase)"
            detail = failureDetail
            isRunning = true
            needsApproval = true
            subject = awaiting
            return
        }
        if let running = calls.last(where: { $0.status == .running }) {
            let finished = calls.filter { !$0.status.isPending }.count
            headline = running.activePhrase
            detail = finished > 0 ? "\(finished) done" : nil
            isRunning = true
            needsApproval = false
            subject = running
            return
        }
        let key = calls.last { $0.status == .succeeded && $0.display?.changes == true }
            ?? calls.last { $0.status == .succeeded }
            ?? calls.last
        isRunning = false
        needsApproval = false
        detail = failureDetail
        subject = key
        guard let key else {
            headline = "No tool calls"
            return
        }
        let others = calls.count - 1
        headline = others > 0 ? "\(key.phrase) and \(others) more" : key.phrase
    }
}
