import Foundation

struct DeepSeekWebTurnLease: Sendable {
    let operationID: UUID
    let token: String
}

enum DeepSeekWebTurnContext {
    @TaskLocal static var current: DeepSeekWebTurnLease?
}

struct DeepSeekWebTurnRequest: Encodable, Sendable {
    let version = 1
    var operationID: UUID?
    var token: String?
}

struct DeepSeekWebTurnReply: Decodable, Sendable {
    let version: Int
    let status: String
    let token: String?
}
