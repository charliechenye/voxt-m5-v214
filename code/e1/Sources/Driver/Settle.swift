import Foundation

struct TextChange: Equatable {
    let t: UInt64
    let text: String
}

enum SettleState: Equatable {
    case pending
    case settled
    case deadlineEmpty
    case deadlineTimeout
}

struct SettleResult: Equatable {
    let state: SettleState
    let observeEnd: UInt64
    let text: String
    let lastMutation: UInt64?
}

/// Decide the stable text window from ordered snapshots and the time already observed.
func settleDecision(events: [TextChange], tStop: UInt64, deadline: UInt64,
                   settleNs: UInt64, observedThrough: UInt64) -> SettleResult {
    let observed = min(observedThrough, deadline)
    var text = ""
    var lastMutation: UInt64?
    var candidate: UInt64?

    for event in events where event.t <= observed {
        if let candidate, candidate <= deadline, event.t > candidate {
            return SettleResult(state: .settled, observeEnd: candidate,
                                text: text, lastMutation: lastMutation)
        }
        text = event.text
        lastMutation = event.t
        if !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            candidate = max(event.t, tStop) + settleNs
        } else {
            candidate = nil
        }
    }

    if let candidate, candidate <= deadline, observed >= candidate {
        return SettleResult(state: .settled, observeEnd: candidate,
                            text: text, lastMutation: lastMutation)
    }
    if observed >= deadline {
        return SettleResult(state: text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                            ? .deadlineEmpty : .deadlineTimeout,
                            observeEnd: deadline, text: text, lastMutation: lastMutation)
    }
    return SettleResult(state: .pending, observeEnd: observed,
                        text: text, lastMutation: lastMutation)
}
