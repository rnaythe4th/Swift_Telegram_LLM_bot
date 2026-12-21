import Foundation

struct DeepSeekWebWorkerRequest: Encodable, Sendable {
    let version = 1
    let operationID: UUID
    let accountEpoch: UUID
    let accountMarker: UUID?
    let remoteChatID: String?
    let remoteTail: String?
    let prompt: String?
    let deepThink: Bool?
    let webSearch: Bool?
    var candidateRemoteChatID: String?
    var attachmentNames: [String]?
    var attachmentBatchID: UUID?
}

enum DeepSeekWebWorkerStatus: String, Decodable, Sendable {
    case ready, warming, maintenance, prepared, completed, cancelled, quota, busy, loginRequired
    case inputTooLong, chatUnavailable, unknownUI, uncertain, unavailable, notAccepted, inProgress, moderated
    case attachmentsUnavailable, attachmentFormat, attachmentFailed
}

struct DeepSeekWebWorkerResponse: Decodable, Sendable {
    let version: Int
    let operationID: UUID
    let status: DeepSeekWebWorkerStatus
    let accepted: Bool
    let remoteChatID: String?
    let remoteTail: String?
    let text: String?
    let retryAfterSeconds: Int?
    var mayHaveSent: Bool?
    var partialText: String?
    var formattedText: String?
    var partialFormattedText: String?
}

struct DeepSeekWebWorkerHealth: Decodable, Sendable {
    let version: Int
    let status: DeepSeekWebWorkerStatus
    let accountMarker: UUID?
    var supportsAttachments: Bool?
    var turnVersion: Int? = nil
}

enum DeepSeekWebWorkerAction: String {
    case prepare, send, status, reconcile, cancel
}

protocol DeepSeekWebGateway: Sendable {
    func health() async throws -> DeepSeekWebWorkerHealth
    func perform(_ action: DeepSeekWebWorkerAction, _ request: DeepSeekWebWorkerRequest) async throws -> DeepSeekWebWorkerResponse
    func acquireTurn(_ id: UUID, maximumWait: Duration) async throws -> DeepSeekWebTurnLease?
    func renewTurn(_ turn: DeepSeekWebTurnLease) async
    func releaseTurn(_ turn: DeepSeekWebTurnLease) async
}

extension DeepSeekWebGateway {
    func acquireTurn(_ id: UUID, maximumWait: Duration) async throws -> DeepSeekWebTurnLease? { nil }
    func renewTurn(_ turn: DeepSeekWebTurnLease) async {}
    func releaseTurn(_ turn: DeepSeekWebTurnLease) async {}
}

struct DeepSeekWebProviderAdapter: DeepSeekWebGateway {
    let network: NetworkClient
    let port: Int
    let token: String

    func health() async throws -> DeepSeekWebWorkerHealth {
        let result = try await network.perform(.init(
            url: "http://127.0.0.1:\(port)/v1/health",
            headers: ["Authorization": "Bearer \(token)"], timeoutSeconds: 4, maxBodyBytes: 4096,
            validStatusCodes: 200..<504
        ))
        let health = try JSONDecoder().decode(DeepSeekWebWorkerHealth.self, from: result.data)
        guard health.version == 1 else { throw DeepSeekWebProtocolError.invalidResponse }
        return health
    }

    func perform(_ action: DeepSeekWebWorkerAction, _ request: DeepSeekWebWorkerRequest) async throws -> DeepSeekWebWorkerResponse {
        let timeout: Int64 = switch action {
        case .prepare, .reconcile: 65
        case .send: 560
        case .status, .cancel: 6
        }
        var headers = ["Authorization": "Bearer \(token)"]
        if let turn = DeepSeekWebTurnContext.current, turn.operationID == request.operationID {
            headers["X-DeepSeek-Turn"] = turn.token
        }
        let result = try await network.perform(.init(
            url: "http://127.0.0.1:\(port)/v1/\(action.rawValue)",
            method: .post,
            headers: headers,
            body: .json(AnyEncodable(request)),
            timeoutSeconds: timeout, maxBodyBytes: 512 * 1024,
            validStatusCodes: 200..<504
        ))
        let response = try JSONDecoder().decode(DeepSeekWebWorkerResponse.self, from: result.data)
        guard response.version == 1, response.operationID == request.operationID else {
            throw DeepSeekWebProtocolError.invalidResponse
        }
        return response
    }

    private func turnCall(_ action: String, _ payload: DeepSeekWebTurnRequest) async throws -> DeepSeekWebTurnReply {
        let response = try await network.perform(.init(
            url: "http://127.0.0.1:\(port)/internal/turn/\(action)", method: .post,
            headers: ["Authorization": "Bearer \(token)"],
            body: .json(AnyEncodable(payload)), timeoutSeconds: 5, maxBodyBytes: 4096,
            validStatusCodes: 200..<504
        ))
        let reply = try JSONDecoder().decode(DeepSeekWebTurnReply.self, from: response.data)
        guard reply.version == 1 else { throw DeepSeekWebProtocolError.invalidResponse }
        return reply
    }

    func acquireTurn(_ id: UUID, maximumWait: Duration) async throws -> DeepSeekWebTurnLease? {
        guard let health = try? await health(), health.turnVersion == 1 else { return nil }
        guard try await turnCall("hello", .init()).status == "ready" else {
            throw DeepSeekWebProtocolError.invalidResponse
        }
        let deadline = ContinuousClock.now.advanced(by: maximumWait)
        repeat {
            try Task.checkCancellation()
            let reply = try await turnCall("acquire", .init(operationID: id))
            if reply.status == "granted", let token = reply.token {
                return .init(operationID: id, token: token)
            }
            guard reply.status == "waiting" else { throw DeepSeekWebProtocolError.invalidResponse }
            try await Task.sleep(for: .milliseconds(500))
        } while ContinuousClock.now < deadline
        throw DeepSeekWebProtocolError.turnTimeout
    }

    func renewTurn(_ turn: DeepSeekWebTurnLease) async {
        _ = try? await turnCall("renew", .init(operationID: turn.operationID, token: turn.token))
    }

    func releaseTurn(_ turn: DeepSeekWebTurnLease) async {
        _ = try? await turnCall("release", .init(operationID: turn.operationID, token: turn.token))
    }
}

enum DeepSeekWebProtocolError: Error {
    case invalidResponse, turnTimeout
}
