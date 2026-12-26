import AVFoundation
import AVKit
import CryptoKit
import PDFKit
import QuickLook
import SwiftUI
import UIKit

/// Session-scoped bounded disk cache for authenticated attachment files
/// (videos, audio, PDFs, documents) played or previewed on device.
///
/// Mirrors ``AttachmentImageCache``: every entry is scoped to the authenticated
/// session (`server#authEpoch`) and the entire cache directory is wiped on
/// ``AuthManager.bumpAuthEpoch()`` so a re-authenticated account can never read
/// a previous session's cached bytes. Uses an in-memory LRU order (no disk
/// file-timestamp reads) to keep cached storage bounded.
enum AttachmentFileCache {
    private struct Entry {
        let key: String
        let url: URL
        let bytes: Int
    }

    private static let lock = NSLock()
    private static var entries: [Entry] = []
    private static var totalBytes = 0
    private static let maxEntries = 24
    private static let maxTotalBytes = 150 * 1024 * 1024

    private static var rootDirectory: URL {
        FileManager.default.temporaryDirectory
            .appendingPathComponent("fa-attachment-cache", isDirectory: true)
    }

    private static func sha256Hex(_ input: String) -> String {
        let digest = SHA256.hash(data: Data(input.utf8))
        return digest.map { String(format: "%02x", $0) }.joined()
    }

    private static func cacheKey(contentURL: String, scope: String) -> String? {
        guard !scope.isEmpty, !contentURL.isEmpty else { return nil }
        return "\(scope)|\(contentURL)"
    }

    static func cachedURL(for contentURL: String, scope: String) -> URL? {
        guard let key = cacheKey(contentURL: contentURL, scope: scope) else { return nil }
        lock.lock()
        defer { lock.unlock() }
        guard let index = entries.firstIndex(where: { $0.key == key }) else {
            return nil
        }
        let entry = entries[index]
        guard FileManager.default.fileExists(atPath: entry.url.path) else {
            entries.remove(at: index)
            totalBytes = max(0, totalBytes - entry.bytes)
            return nil
        }
        // Promote to most-recently-used.
        if index != entries.count - 1 {
            entries.remove(at: index)
            entries.append(entry)
        }
        return entry.url
    }

    static func store(
        data: Data,
        filename: String,
        for contentURL: String,
        scope: String
    ) throws -> URL {
        let fileManager = FileManager.default
        if let key = cacheKey(contentURL: contentURL, scope: scope) {
            let scopeDir = rootDirectory.appendingPathComponent(String(sha256Hex(scope).prefix(16)), isDirectory: true)
            let itemDir = scopeDir.appendingPathComponent(String(sha256Hex(contentURL).prefix(24)), isDirectory: true)
            try fileManager.createDirectory(at: itemDir, withIntermediateDirectories: true)
            let destination = itemDir.appendingPathComponent(filename)
            try data.write(to: destination, options: .atomic)

            lock.lock()
            defer { lock.unlock() }
            if let existing = entries.firstIndex(where: { $0.key == key }) {
                totalBytes = max(0, totalBytes - entries[existing].bytes)
                entries.remove(at: existing)
            }
            entries.append(Entry(key: key, url: destination, bytes: data.count))
            totalBytes += data.count
            evictIfNeededLocked(fileManager: fileManager)
            return destination
        }

        // Unscoped fallback (e.g. unit tests without a configured server URL):
        // write to an ephemeral directory so sharing/playback still works without
        // populating the cross-request cache.
        let ephemeralDir = fileManager.temporaryDirectory
            .appendingPathComponent("fa-attachment-ephemeral-\(UUID().uuidString)", isDirectory: true)
        try fileManager.createDirectory(at: ephemeralDir, withIntermediateDirectories: true)
        let destination = ephemeralDir.appendingPathComponent(filename)
        try data.write(to: destination, options: .atomic)
        return destination
    }

    static func clear() {
        lock.lock()
        entries.removeAll()
        totalBytes = 0
        lock.unlock()
        try? FileManager.default.removeItem(at: rootDirectory)
    }

    private static func evictIfNeededLocked(fileManager: FileManager) {
        while entries.count > maxEntries || (totalBytes > maxTotalBytes && entries.count > 1) {
            let oldest = entries.removeFirst()
            totalBytes = max(0, totalBytes - oldest.bytes)
            try? fileManager.removeItem(at: oldest.url.deletingLastPathComponent())
        }
    }

    static func loadOrDownload(
        attachment: ChatAttachment,
        scope: String,
        download: (String) async throws -> (Data, String?)
    ) async throws -> URL {
        let resolved = attachment.withResolvedContentURL
        guard let contentURL = resolved.contentURL else {
            throw ChatAPIError.validation("Attachment does not have a download URL.")
        }
        if let cached = cachedURL(for: contentURL, scope: scope) {
            return cached
        }
        let (data, contentType) = try await download(contentURL)
        let filename = resolved.resolvedDownloadFilename(contentTypeHeader: contentType)
        return try store(data: data, filename: filename, for: contentURL, scope: scope)
    }
}

extension ChatAPIClient {
    func authenticatedImageData(for attachment: ChatAttachment) async throws -> Data {
        guard let contentURL = attachment.contentURL else {
            throw ChatAPIError.validation("Attachment does not have an image URL.")
        }
        return try await downloadAttachment(path: contentURL).0
    }

    func authenticatedAttachmentFileURL(for attachment: ChatAttachment) async throws -> URL {
        try await AttachmentFileCache.loadOrDownload(
            attachment: attachment,
            scope: authManager.attachmentCacheScope,
            download: { path in
                try await downloadAttachment(path: path)
            }
        )
    }
}

// MARK: - Inline Video Gallery

/// Full-width playable poster cards for assistant video attachments.
struct ResponseVideoGallery: View {
    let videos: [ChatAttachment]
    let attachmentLoader: any ChatAttachmentLoading
    @State private var sheet: Sheet?

    private enum Sheet: Identifiable {
        case play(ChatAttachment)
        case share(URL)

        var id: String {
            switch self {
            case let .play(attachment): "play-\(attachment.id)"
            case let .share(url): "share-\(url.absoluteString)"
            }
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            ForEach(videos) { video in
                VStack(alignment: .leading, spacing: 6) {
                    Button {
                        sheet = .play(video)
                    } label: {
                        VideoPosterView(video: video, attachmentLoader: attachmentLoader)
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("Play video \(video.name)")
                    .accessibilityHint("Opens video player")

                    HStack(alignment: .top, spacing: 8) {
                        VStack(alignment: .leading, spacing: 2) {
                            Text(video.name)
                                .font(.caption)
                                .foregroundStyle(.secondary)
                                .lineLimit(2)
                                .multilineTextAlignment(.leading)
                            if let size = video.formattedFileSize {
                                Text("Video · \(size)")
                                    .font(.caption2)
                                    .foregroundStyle(.tertiary)
                            }
                        }
                        Spacer(minLength: 4)
                        Button {
                            Task {
                                if let url = await attachmentLoader.downloadAttachmentForSharing(video) {
                                    sheet = .share(url)
                                }
                            }
                        } label: {
                            Image(systemName: "square.and.arrow.up")
                                .font(.subheadline)
                        }
                        .accessibilityLabel("Share \(video.name)")
                    }
                }
                .accessibilityIdentifier("response-video-\(video.id)")
            }
        }
        .sheet(item: $sheet) { sheet in
            switch sheet {
            case let .play(video):
                AttachmentVideoPlayerSheet(attachment: video, attachmentLoader: attachmentLoader)
            case let .share(url):
                ShareSheet(activityItems: [url])
            }
        }
    }
}

private struct VideoPosterView: View {
    let video: ChatAttachment
    let attachmentLoader: any ChatAttachmentLoading
    private static let posterHeight: CGFloat = 210

    var body: some View {
        ZStack {
            RoundedRectangle(cornerRadius: 12, style: .continuous)
                .fill(Color.black.opacity(0.88))

            if let thumbAttachment = video.videoThumbnailAttachment {
                AuthenticatedAttachmentImage(
                    attachment: thumbAttachment,
                    attachmentLoader: attachmentLoader,
                    contentMode: .fill,
                    fallbackSystemImage: "film"
                )
            } else {
                Image(systemName: "film")
                    .font(.largeTitle)
                    .foregroundStyle(.white.opacity(0.55))
            }

            // Subtle dark scrim so the play badge stays readable on bright video frames.
            LinearGradient(
                colors: [.black.opacity(0.15), .black.opacity(0.42)],
                startPoint: .top,
                endPoint: .bottom
            )

            Circle()
                .fill(.ultraThinMaterial)
                .frame(width: 58, height: 58)
                .overlay {
                    Image(systemName: "play.fill")
                        .font(.title2)
                        .foregroundStyle(.white)
                        .offset(x: 2)
                }
                .shadow(color: .black.opacity(0.35), radius: 8, y: 2)

            VStack {
                HStack {
                    Label("Video", systemImage: "video.fill")
                        .font(.caption2.weight(.semibold))
                        .foregroundStyle(.white)
                        .padding(.horizontal, 8)
                        .padding(.vertical, 4)
                        .background(.black.opacity(0.55), in: Capsule())
                    Spacer()
                }
                Spacer()
            }
            .padding(10)
        }
        .frame(maxWidth: .infinity)
        .frame(height: Self.posterHeight)
        .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 12, style: .continuous)
                .strokeBorder(.white.opacity(0.12), lineWidth: 0.5)
        )
    }
}

// MARK: - Native Video Player Sheet

struct AttachmentVideoPlayerSheet: View {
    let attachment: ChatAttachment
    let attachmentLoader: any ChatAttachmentLoading
    @Environment(\.dismiss) private var dismiss
    @State private var localURL: URL?
    @State private var player: AVPlayer?
    @State private var errorMessage: String?
    @State private var shareURL: URL?

    var body: some View {
        NavigationStack {
            ZStack {
                Color.black.ignoresSafeArea()
                if let player {
                    AVPlayerControllerRepresentable(player: player)
                        .ignoresSafeArea(edges: .bottom)
                } else if let errorMessage {
                    ContentUnavailableView {
                        Label("Unable to Play Video", systemImage: "exclamationmark.triangle")
                    } description: {
                        Text(errorMessage)
                    } actions: {
                        Button("Share / Save") {
                            Task {
                                shareURL = await attachmentLoader.downloadAttachmentForSharing(attachment)
                            }
                        }
                        .buttonStyle(.borderedProminent)
                    }
                    .preferredColorScheme(.dark)
                } else {
                    VStack(spacing: 12) {
                        ProgressView()
                            .tint(.white)
                        Text("Loading video…")
                            .font(.subheadline)
                            .foregroundStyle(.white.opacity(0.8))
                    }
                }
            }
            .navigationTitle(attachment.name)
            .navigationBarTitleDisplayMode(.inline)
            .toolbarColorScheme(.dark, for: .navigationBar)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button("Done") { dismiss() }
                }
                ToolbarItem(placement: .topBarTrailing) {
                    Button {
                        if let localURL {
                            shareURL = localURL
                        } else {
                            Task {
                                shareURL = await attachmentLoader.downloadAttachmentForSharing(attachment)
                            }
                        }
                    } label: {
                        Image(systemName: "square.and.arrow.up")
                    }
                    .accessibilityLabel("Share \(attachment.name)")
                }
            }
        }
        .task(id: "\(attachmentLoader.attachmentCacheScope)|\(attachment.contentURL ?? attachment.id)") {
            do {
                let url = try await attachmentLoader.authenticatedAttachmentFileURL(for: attachment)
                localURL = url
                try? AVAudioSession.sharedInstance().setCategory(.playback, mode: .moviePlayback)
                try? AVAudioSession.sharedInstance().setActive(true)
                let avPlayer = AVPlayer(url: url)
                player = avPlayer
                avPlayer.play()
            } catch {
                errorMessage = error.localizedDescription
            }
        }
        .onDisappear {
            player?.pause()
            player?.replaceCurrentItem(with: nil)
            player = nil
        }
        .sheet(item: Binding(
            get: { shareURL.map(ShareURL.init(url:)) },
            set: { if $0 == nil { shareURL = nil } }
        )) { item in
            ShareSheet(activityItems: [item.url])
        }
        .accessibilityIdentifier("attachment-video-player")
    }
}

private struct AVPlayerControllerRepresentable: UIViewControllerRepresentable {
    let player: AVPlayer

    func makeUIViewController(context: Context) -> AVPlayerViewController {
        let controller = AVPlayerViewController()
        controller.player = player
        controller.allowsPictureInPicturePlayback = true
        controller.entersFullScreenWhenPlaybackBegins = false
        controller.exitsFullScreenWhenPlaybackEnds = false
        return controller
    }

    func updateUIViewController(_ uiViewController: AVPlayerViewController, context: Context) {
        if uiViewController.player !== player {
            uiViewController.player = player
        }
    }
}

// MARK: - Inline Audio Gallery

struct ResponseAudioGallery: View {
    let audios: [ChatAttachment]
    let attachmentLoader: any ChatAttachmentLoading

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            ForEach(audios) { audio in
                InlineAudioAttachmentCard(attachment: audio, attachmentLoader: attachmentLoader)
            }
        }
    }
}

private struct InlineAudioAttachmentCard: View {
    let attachment: ChatAttachment
    let attachmentLoader: any ChatAttachmentLoading

    @State private var player: AVPlayer?
    @State private var isPlaying = false
    @State private var isLoading = false
    @State private var currentTime: Double = 0
    @State private var duration: Double = 0
    @State private var errorMessage: String?
    @State private var shareURL: URL?
    @State private var timeObserver: Any?
    @State private var endObserver: NSObjectProtocol?

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 10) {
                Button(action: togglePlayback) {
                    ZStack {
                        Circle()
                            .fill(Color.accentColor)
                            .frame(width: 38, height: 38)
                        if isLoading {
                            ProgressView()
                                .tint(.white)
                        } else {
                            Image(systemName: isPlaying ? "pause.fill" : "play.fill")
                                .font(.subheadline.weight(.semibold))
                                .foregroundStyle(.white)
                                .offset(x: isPlaying ? 0 : 1)
                        }
                    }
                }
                .buttonStyle(.plain)
                .disabled(isLoading)
                .accessibilityLabel(isPlaying ? "Pause \(attachment.name)" : "Play \(attachment.name)")

                VStack(alignment: .leading, spacing: 2) {
                    Text(attachment.name)
                        .font(.subheadline.weight(.medium))
                        .lineLimit(1)
                    HStack(spacing: 6) {
                        Text(Self.formatTime(currentTime) + (duration > 0 ? " / \(Self.formatTime(duration))" : ""))
                            .font(.caption.monospacedDigit())
                            .foregroundStyle(.secondary)
                        if let size = attachment.formattedFileSize {
                            Text("· \(size)")
                                .font(.caption)
                                .foregroundStyle(.tertiary)
                        }
                    }
                }

                Spacer(minLength: 4)

                Button {
                    Task {
                        shareURL = await attachmentLoader.downloadAttachmentForSharing(attachment)
                    }
                } label: {
                    Image(systemName: "square.and.arrow.up")
                        .font(.subheadline)
                }
                .accessibilityLabel("Share \(attachment.name)")
            }

            if duration > 0 {
                Slider(
                    value: Binding(
                        get: { currentTime },
                        set: { newValue in
                            currentTime = newValue
                            let target = CMTime(seconds: newValue, preferredTimescale: 600)
                            player?.seek(to: target)
                        }
                    ),
                    in: 0 ... max(duration, 0.1)
                )
            }

            if let errorMessage {
                Text(errorMessage)
                    .font(.caption)
                    .foregroundStyle(.red)
            }
        }
        .padding(10)
        .background(Color(.secondarySystemBackground), in: RoundedRectangle(cornerRadius: 12, style: .continuous))
        .onDisappear(perform: tearDownPlayer)
        .sheet(item: Binding(
            get: { shareURL.map(ShareURL.init(url:)) },
            set: { if $0 == nil { shareURL = nil } }
        )) { item in
            ShareSheet(activityItems: [item.url])
        }
        .accessibilityIdentifier("response-audio-\(attachment.id)")
    }

    private func togglePlayback() {
        if let player {
            if isPlaying {
                player.pause()
                isPlaying = false
            } else {
                if duration > 0, currentTime >= duration - 0.1 {
                    player.seek(to: .zero)
                    currentTime = 0
                }
                try? AVAudioSession.sharedInstance().setCategory(.playback, mode: .default)
                try? AVAudioSession.sharedInstance().setActive(true)
                player.play()
                isPlaying = true
            }
            return
        }

        Task {
            isLoading = true
            errorMessage = nil
            defer { isLoading = false }
            do {
                let url = try await attachmentLoader.authenticatedAttachmentFileURL(for: attachment)
                try? AVAudioSession.sharedInstance().setCategory(.playback, mode: .default)
                try? AVAudioSession.sharedInstance().setActive(true)

                let asset = AVURLAsset(url: url)
                let loadedDuration = (try? await asset.load(.duration).seconds) ?? 0
                if loadedDuration.isFinite, loadedDuration > 0 {
                    duration = loadedDuration
                }

                let item = AVPlayerItem(asset: asset)
                let avPlayer = AVPlayer(playerItem: item)
                let interval = CMTime(seconds: 0.25, preferredTimescale: 600)
                timeObserver = avPlayer.addPeriodicTimeObserver(forInterval: interval, queue: .main) { time in
                    let secs = time.seconds
                    if secs.isFinite {
                        currentTime = secs
                    }
                }
                endObserver = NotificationCenter.default.addObserver(
                    forName: .AVPlayerItemDidPlayToEndTime,
                    object: item,
                    queue: .main
                ) { _ in
                    isPlaying = false
                    currentTime = duration
                }
                player = avPlayer
                avPlayer.play()
                isPlaying = true
            } catch {
                errorMessage = error.localizedDescription
            }
        }
    }

    private func tearDownPlayer() {
        if let timeObserver, let player {
            player.removeTimeObserver(timeObserver)
        }
        timeObserver = nil
        if let endObserver {
            NotificationCenter.default.removeObserver(endObserver)
        }
        endObserver = nil
        player?.pause()
        player?.replaceCurrentItem(with: nil)
        player = nil
        isPlaying = false
    }

    private static func formatTime(_ seconds: Double) -> String {
        guard seconds.isFinite, seconds >= 0 else { return "0:00" }
        let total = Int(seconds.rounded(.down))
        let mins = total / 60
        let secs = total % 60
        return String(format: "%d:%02d", mins, secs)
    }
}

// MARK: - Full-Width Document / File Cards for Assistant Replies

/// Full-width interactive cards for non-media attachments (PDF, Markdown, CSV,
/// JSON, text, Office docs, and generic files) on assistant replies.
struct ResponseDocumentList: View {
    let files: [ChatAttachment]
    let attachmentLoader: any ChatAttachmentLoading
    @State private var sheet: Sheet?

    private enum Sheet: Identifiable {
        case preview(ChatAttachment)
        case share(URL)

        var id: String {
            switch self {
            case let .preview(attachment): "preview-\(attachment.id)"
            case let .share(url): "share-\(url.absoluteString)"
            }
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            ForEach(files) { file in
                HStack(spacing: 10) {
                    Button {
                        sheet = .preview(file)
                    } label: {
                        HStack(spacing: 10) {
                            AttachmentKindBadge(kind: file.previewKind, systemImage: file.previewSystemImageName)
                            VStack(alignment: .leading, spacing: 2) {
                                Text(file.name)
                                    .font(.subheadline.weight(.medium))
                                    .foregroundStyle(.primary)
                                    .lineLimit(2)
                                    .multilineTextAlignment(.leading)
                                HStack(spacing: 4) {
                                    Text(file.previewKindLabel)
                                    if let size = file.formattedFileSize {
                                        Text("· \(size)")
                                    }
                                }
                                .font(.caption)
                                .foregroundStyle(.secondary)
                            }
                            Spacer(minLength: 4)
                            Image(systemName: "chevron.right")
                                .font(.caption.weight(.semibold))
                                .foregroundStyle(.tertiary)
                        }
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("Preview \(file.name)")

                    Divider()
                        .frame(height: 24)

                    Button {
                        Task {
                            if let url = await attachmentLoader.downloadAttachmentForSharing(file) {
                                sheet = .share(url)
                            }
                        }
                    } label: {
                        Image(systemName: "square.and.arrow.down")
                            .font(.subheadline)
                            .padding(.horizontal, 4)
                    }
                    .accessibilityLabel("Download \(file.name)")
                }
                .padding(.horizontal, 12)
                .padding(.vertical, 10)
                .background(Color(.secondarySystemBackground), in: RoundedRectangle(cornerRadius: 12, style: .continuous))
                .accessibilityIdentifier("attachment-preview-\(file.id)")
            }
        }
        .sheet(item: $sheet) { sheet in
            switch sheet {
            case let .preview(file):
                AttachmentDocumentPreviewSheet(attachment: file, attachmentLoader: attachmentLoader)
            case let .share(url):
                ShareSheet(activityItems: [url])
            }
        }
    }
}

struct AttachmentKindBadge: View {
    let kind: ChatAttachmentPreviewKind
    let systemImage: String

    private var tint: Color {
        switch kind {
        case .pdf: .red
        case .csv: .green
        case .markdown: .purple
        case .json, .text: .blue
        case .video: .indigo
        case .audio: .orange
        default: .secondary
        }
    }

    var body: some View {
        ZStack {
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .fill(tint.opacity(0.14))
                .frame(width: 38, height: 38)
            Image(systemName: systemImage)
                .font(.body.weight(.semibold))
                .foregroundStyle(tint)
        }
    }
}

// MARK: - Unified Native Document Preview Sheet

struct AttachmentDocumentPreviewSheet: View {
    let attachment: ChatAttachment
    let attachmentLoader: any ChatAttachmentLoading
    @Environment(\.dismiss) private var dismiss

    @State private var localURL: URL?
    @State private var loadedText: String?
    @State private var wasTruncated = false
    @State private var errorMessage: String?
    @State private var shareURL: URL?
    @State private var copied = false

    private static let maxTextPreviewBytes = 512 * 1024

    var body: some View {
        if attachment.previewKind == .video {
            AttachmentVideoPlayerSheet(attachment: attachment, attachmentLoader: attachmentLoader)
        } else {
            NavigationStack {
                Group {
                    if let errorMessage {
                        ContentUnavailableView {
                            Label("Preview Unavailable", systemImage: "exclamationmark.triangle")
                        } description: {
                            Text(errorMessage)
                        } actions: {
                            Button("Share / Download") {
                                Task {
                                    shareURL = await attachmentLoader.downloadAttachmentForSharing(attachment)
                                }
                            }
                            .buttonStyle(.borderedProminent)
                        }
                    } else if let localURL {
                        previewContent(localURL: localURL)
                    } else {
                        VStack(spacing: 12) {
                            ProgressView()
                            Text("Loading preview…")
                                .font(.subheadline)
                                .foregroundStyle(.secondary)
                        }
                    }
                }
                .navigationTitle(attachment.name)
                .navigationBarTitleDisplayMode(.inline)
                .toolbar {
                    ToolbarItem(placement: .topBarLeading) {
                        Button("Done") { dismiss() }
                    }
                    ToolbarItemGroup(placement: .topBarTrailing) {
                        if let loadedText {
                            Button {
                                UIPasteboard.general.string = loadedText
                                copied = true
                                Task {
                                    try? await Task.sleep(for: .seconds(1.5))
                                    copied = false
                                }
                            } label: {
                                Image(systemName: copied ? "checkmark" : "doc.on.doc")
                            }
                            .accessibilityLabel("Copy text")
                        }
                        Button {
                            if let localURL {
                                shareURL = localURL
                            } else {
                                Task {
                                    shareURL = await attachmentLoader.downloadAttachmentForSharing(attachment)
                                }
                            }
                        } label: {
                            Image(systemName: "square.and.arrow.up")
                        }
                        .accessibilityLabel("Share \(attachment.name)")
                    }
                }
            }
            .task(id: "\(attachmentLoader.attachmentCacheScope)|\(attachment.contentURL ?? attachment.id)") {
                do {
                    let url = try await attachmentLoader.authenticatedAttachmentFileURL(for: attachment)
                    localURL = url
                    switch attachment.previewKind {
                    case .markdown, .csv, .json, .text:
                        let data = try Data(contentsOf: url, options: .mappedIfSafe)
                        let truncated = data.count > Self.maxTextPreviewBytes
                        let slice = truncated ? data.prefix(Self.maxTextPreviewBytes) : data
                        var decoded = String(decoding: slice, as: UTF8.self)
                        if attachment.previewKind == .json, !truncated,
                           let obj = try? JSONSerialization.jsonObject(with: slice),
                           let pretty = try? JSONSerialization.data(
                               withJSONObject: obj,
                               options: [.prettyPrinted, .sortedKeys]
                           ),
                           let prettyString = String(data: pretty, encoding: .utf8)
                        {
                            decoded = prettyString
                        }
                        wasTruncated = truncated
                        loadedText = decoded
                    default:
                        break
                    }
                } catch {
                    errorMessage = error.localizedDescription
                }
            }
            .sheet(item: Binding(
                get: { shareURL.map(ShareURL.init(url:)) },
                set: { if $0 == nil { shareURL = nil } }
            )) { item in
                ShareSheet(activityItems: [item.url])
            }
            .accessibilityIdentifier("attachment-document-preview")
        }
    }

    @ViewBuilder
    private func previewContent(localURL: URL) -> some View {
        switch attachment.previewKind {
        case .pdf:
            PDFKitDocumentView(url: localURL)
                .ignoresSafeArea(edges: .bottom)
        case .markdown:
            ScrollView {
                VStack(alignment: .leading, spacing: 12) {
                    if wasTruncated {
                        truncationBanner("Showing the first 512 KB. Share or save to open the full file.")
                    }
                    NativeMarkdownView(markdown: loadedText ?? "")
                }
                .padding()
                .frame(maxWidth: .infinity, alignment: .leading)
            }
        case .csv:
            DelimitedTablePreviewView(
                text: loadedText ?? "",
                delimiter: attachment.isTSV ? "\t" : ",",
                wasBytesTruncated: wasTruncated
            )
        case .json, .text:
            ScrollView([.vertical, .horizontal]) {
                VStack(alignment: .leading, spacing: 12) {
                    if wasTruncated {
                        truncationBanner("Showing the first 512 KB. Share or save to open the full file.")
                    }
                    Text(loadedText ?? "")
                        .font(.system(.caption, design: .monospaced))
                        .textSelection(.enabled)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                .padding()
            }
        case .quickLook, .file, .audio, .image, .video:
            QuickLookDocumentView(url: localURL)
                .ignoresSafeArea(edges: .bottom)
        }
    }

    private func truncationBanner(_ message: String) -> some View {
        Label(message, systemImage: "info.circle")
            .font(.caption)
            .foregroundStyle(.secondary)
            .padding(10)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(Color(.secondarySystemBackground), in: RoundedRectangle(cornerRadius: 8))
    }
}

private struct PDFKitDocumentView: UIViewRepresentable {
    let url: URL

    func makeUIView(context: Context) -> PDFView {
        let view = PDFView()
        view.autoScales = true
        view.displayMode = .singlePageContinuous
        view.displayDirection = .vertical
        view.backgroundColor = .secondarySystemBackground
        view.document = PDFDocument(url: url)
        return view
    }

    func updateUIView(_ uiView: PDFView, context: Context) {
        if uiView.document?.documentURL != url {
            uiView.document = PDFDocument(url: url)
        }
    }
}

private struct QuickLookDocumentView: UIViewControllerRepresentable {
    let url: URL

    func makeCoordinator() -> Coordinator {
        Coordinator(url: url)
    }

    func makeUIViewController(context: Context) -> QLPreviewController {
        let controller = QLPreviewController()
        controller.dataSource = context.coordinator
        return controller
    }

    func updateUIViewController(_ uiViewController: QLPreviewController, context: Context) {
        if context.coordinator.url != url {
            context.coordinator.url = url
            uiViewController.reloadData()
        }
    }

    final class Coordinator: NSObject, QLPreviewControllerDataSource {
        var url: URL
        init(url: URL) { self.url = url }

        func numberOfPreviewItems(in controller: QLPreviewController) -> Int { 1 }

        func previewController(_ controller: QLPreviewController, previewItemAt index: Int) -> any QLPreviewItem {
            url as NSURL
        }
    }
}

private struct DelimitedTablePreviewView: View {
    let text: String
    let delimiter: Character
    let wasBytesTruncated: Bool

    var body: some View {
        let parsed = ChatDelimitedTableParser.parse(text, delimiter: delimiter)
        let colCount = parsed.rows.map(\.count).max() ?? 0
        ScrollView([.vertical, .horizontal]) {
            VStack(alignment: .leading, spacing: 10) {
                if wasBytesTruncated || parsed.truncated || parsed.truncatedColumns {
                    let message: String = if parsed.truncatedColumns, !(wasBytesTruncated || parsed.truncated) {
                        "Showing the first \(colCount) columns. Share or save to open the full file."
                    } else if parsed.truncatedColumns {
                        "Showing a preview of the first \(parsed.rows.count) rows and \(colCount) columns. Share or save to open the full file."
                    } else {
                        "Showing a preview of the first \(parsed.rows.count) rows. Share or save to open the full file."
                    }
                    Label(message, systemImage: "info.circle")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .padding(10)
                        .background(Color(.secondarySystemBackground), in: RoundedRectangle(cornerRadius: 8))
                }
                if parsed.rows.isEmpty {
                    Text("Empty file.")
                        .foregroundStyle(.secondary)
                } else {
                    Grid(alignment: .leading, horizontalSpacing: 0, verticalSpacing: 0) {
                        ForEach(Array(parsed.rows.enumerated()), id: \.offset) { rowIndex, row in
                            GridRow {
                                ForEach(0 ..< colCount, id: \.self) { colIndex in
                                    let cell = colIndex < row.count ? row[colIndex] : ""
                                    Text(cell)
                                        .font(rowIndex == 0
                                            ? .caption.weight(.semibold)
                                            : .system(.caption, design: .monospaced))
                                        .lineLimit(3)
                                        .padding(.horizontal, 10)
                                        .padding(.vertical, 6)
                                        .frame(maxWidth: 220, alignment: .leading)
                                        .background(
                                            rowIndex == 0
                                                ? Color(.secondarySystemBackground)
                                                : (rowIndex % 2 == 1 ? Color.clear : Color(.secondarySystemBackground).opacity(0.45))
                                        )
                                }
                            }
                            if rowIndex < parsed.rows.count - 1 {
                                Divider()
                            }
                        }
                    }
                    .clipShape(RoundedRectangle(cornerRadius: 8))
                    .overlay(
                        RoundedRectangle(cornerRadius: 8)
                            .strokeBorder(Color(.separator), lineWidth: 0.5)
                    )
                }
            }
            .padding()
        }
    }
}
