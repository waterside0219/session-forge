// SessionMemoryCard.swift — self-contained SwiftUI example for the session-forge toolkit.
//
// One card, three endpoints (see ../server.py):
//   GET  /session/context   -> context bar (current / max tokens) + cache stats
//   POST /session/new       -> "New session" button (fresh brain, hooks re-inject memory)
//   POST /chat/forge        -> "forge" button (compress current thread, keep chatting)
// Plus an "auto continue" slider that writes the watcher's auto_threshold.
//
// Drop this file into any SwiftUI app, set `baseURL` and `token`, done.
// No external dependencies.

import SwiftUI

// MARK: - API models

struct SessionContext: Decodable {
    var available: Bool?
    var currentTokens: Int?
    var maxTokens: Int?
    var model: String?
    var currentUsage: CurrentUsage?

    enum CodingKeys: String, CodingKey {
        case available
        case currentTokens = "current_tokens"
        case maxTokens = "max_tokens"
        case model
        case currentUsage = "current_usage"
    }

    struct CurrentUsage: Decodable {
        var inputTokens: Int?
        var outputTokens: Int?
        var cacheCreationInputTokens: Int?
        var cacheReadInputTokens: Int?

        enum CodingKeys: String, CodingKey {
            case inputTokens = "input_tokens"
            case outputTokens = "output_tokens"
            case cacheCreationInputTokens = "cache_creation_input_tokens"
            case cacheReadInputTokens = "cache_read_input_tokens"
        }
    }
}

// MARK: - Tiny client

@MainActor
final class SessionForgeClient: ObservableObject {
    // EDIT ME: where server.py is running, and the contents of ~/.forge/token.
    var baseURL = URL(string: "http://127.0.0.1:8799")!
    var token = "change-me"
    var session = "claude"

    @Published var context: SessionContext?
    @Published var forging = false
    @Published var renewing = false
    @Published var lastError: String?

    private func request(_ path: String, query: [URLQueryItem] = [], method: String = "GET", body: [String: Any]? = nil) async throws -> Data {
        var components = URLComponents(url: baseURL, resolvingAgainstBaseURL: false)!
        components.path = path
        if !query.isEmpty { components.queryItems = query }
        var req = URLRequest(url: components.url!)
        req.httpMethod = method
        req.setValue(token, forHTTPHeaderField: "X-Auth-Token")
        if let body {
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
            req.httpBody = try JSONSerialization.data(withJSONObject: body)
        }
        let (data, _) = try await URLSession.shared.data(for: req)
        return data
    }

    func refresh() async {
        do {
            let data = try await request("/session/context", query: [URLQueryItem(name: "session", value: session)])
            context = try JSONDecoder().decode(SessionContext.self, from: data)
            lastError = nil
        } catch {
            lastError = error.localizedDescription
        }
    }

    func forge(retainTokens: Int = 100_000) async {
        forging = true
        defer { forging = false }
        _ = try? await request("/chat/forge", method: "POST",
                               body: ["session": session, "retain_tokens": retainTokens])
        try? await Task.sleep(for: .seconds(2))
        await refresh()
    }

    func newSession() async {
        renewing = true
        defer { renewing = false }
        _ = try? await request("/session/new", method: "POST", body: ["session": session])
        try? await Task.sleep(for: .seconds(2))
        await refresh()
    }
}

// MARK: - The card

struct SessionMemoryCard: View {
    @StateObject private var client = SessionForgeClient()
    @AppStorage("autoForgeThresholdK") private var autoThresholdK = 500.0

    private var tokens: Int { client.context?.currentTokens ?? 0 }
    private var maxTokens: Int { client.context?.maxTokens ?? 200_000 }
    private var progress: Double { maxTokens > 0 ? min(1, Double(tokens) / Double(maxTokens)) : 0 }

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            // ── context bar ──
            VStack(alignment: .leading, spacing: 8) {
                HStack {
                    Text("Current context").font(.headline)
                    Spacer()
                    Text("\(format(tokens)) / \(format(maxTokens))")
                        .font(.headline).monospacedDigit()
                }
                ProgressView(value: progress)
                Text("window \(format(maxTokens)) · auto-forge at \(Int(autoThresholdK))k")
                    .font(.caption).foregroundStyle(.secondary)
            }

            Divider()

            // ── cache stats ──
            if let usage = client.context?.currentUsage {
                let total = (usage.inputTokens ?? 0)
                    + (usage.cacheCreationInputTokens ?? 0)
                    + (usage.cacheReadInputTokens ?? 0)
                let hit = total > 0 ? Int(round(Double(usage.cacheReadInputTokens ?? 0) / Double(total) * 100)) : 0
                HStack {
                    Text("Cache").font(.headline)
                    Spacer()
                    Text("\(hit)%").font(.headline)
                }
                Grid(alignment: .leading, horizontalSpacing: 24, verticalSpacing: 8) {
                    GridRow {
                        metric("cache read", usage.cacheReadInputTokens)
                        metric("cache write", usage.cacheCreationInputTokens)
                    }
                    GridRow {
                        metric("fresh input", usage.inputTokens)
                        metric("output", usage.outputTokens)
                    }
                }
            }

            // ── actions ──
            HStack(spacing: 10) {
                actionButton("New session", system: "plus.rectangle.on.rectangle",
                             busy: client.renewing) {
                    Task { await client.newSession() }
                }
                actionButton("forge", system: "hammer", busy: client.forging) {
                    Task { await client.forge() }
                }
            }
            VStack(alignment: .leading, spacing: 4) {
                Text("New session: same companion, fresh brain — memory and the recent thread are re-injected by your SessionStart hooks.")
                Text("forge: compress the current chat in place and keep talking.")
            }
            .font(.caption).foregroundStyle(.secondary)

            Divider()

            // ── auto-forge slider (watcher auto_threshold) ──
            VStack(alignment: .leading, spacing: 6) {
                HStack {
                    Label("Auto continue", systemImage: "arrow.down.to.line.compact")
                        .font(.subheadline)
                    Spacer()
                    Text("\(Int(autoThresholdK))k").monospacedDigit()
                }
                Slider(value: $autoThresholdK, in: 200...700, step: 25)
                    .onChange(of: autoThresholdK) { _, value in
                        // Persist to the watcher config however you like; simplest:
                        // POST it to your own config endpoint, or write
                        // ~/.forge/watcher.json from your backend.
                        _ = value
                    }
                Text("when the context crosses this line, the watcher forges automatically")
                    .font(.caption2).foregroundStyle(.secondary)
            }
        }
        .padding(16)
        .background(.quaternary.opacity(0.4), in: RoundedRectangle(cornerRadius: 14, style: .continuous))
        .task { await client.refresh() }
        .refreshable { await client.refresh() }
    }

    private func metric(_ title: String, _ value: Int?) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(title).font(.caption).foregroundStyle(.secondary)
            Text(value.map(format) ?? "--").font(.body.weight(.medium)).monospacedDigit()
        }
    }

    private func actionButton(_ title: String, system: String, busy: Bool, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            HStack(spacing: 7) {
                if busy { ProgressView().controlSize(.mini) } else { Image(systemName: system) }
                Text(title).font(.subheadline.weight(.semibold))
            }
            .frame(maxWidth: .infinity).frame(height: 36)
        }
        .buttonStyle(.bordered)
        .disabled(busy)
    }

    private func format(_ n: Int) -> String {
        n >= 1000 ? "\(n / 1000)k" : "\(n)"
    }
}

#Preview {
    ScrollView { SessionMemoryCard().padding() }
}
