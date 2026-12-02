import Foundation

private let second: UInt64 = 1_000_000_000

private func check(_ condition: @autoclosure () -> Bool, _ message: String) {
    guard condition() else {
        FileHandle.standardError.write(Data("FAIL: \(message)\n".utf8))
        exit(1)
    }
}

private func decide(_ changes: [(Int, String)], stop: Int = 0,
                    deadline: Int = 30, settle: Int = 3) -> SettleResult {
    settleDecision(events: changes.map { TextChange(t: UInt64($0.0) * second, text: $0.1) },
                   tStop: UInt64(stop) * second, deadline: UInt64(deadline) * second,
                   settleNs: UInt64(settle) * second, observedThrough: UInt64(deadline) * second)
}

@main
private enum SettleTests {
    static func main() {
        let cases: [(String, SettleResult, SettleState, Int, String)] = [
            ("first output after stop", decide([(6, "first final")]), .settled, 9, "first final"),
            ("rewrite before candidate", decide([(1, "draft"), (2, "rewrite")]), .settled, 5, "rewrite"),
            ("rewrite after candidate", decide([(1, "final"), (6, "late")]), .settled, 4, "final"),
            ("clear then new text", decide([(1, "draft"), (2, ""), (8, "new final")]), .settled, 11, "new final"),
            ("clear to deadline", decide([(1, "draft"), (2, "")], deadline: 10), .deadlineEmpty, 10, ""),
            ("event on candidate boundary", decide([(1, "first"), (4, "edge rewrite")]), .settled, 7, "edge rewrite"),
            ("pre-stop output remains early", decide([(5, "early")], stop: 10), .settled, 13, "early"),
            ("candidate beyond deadline", decide([(4, "too late")], deadline: 5), .deadlineTimeout, 5, "too late"),
            ("no output", decide([], deadline: 5), .deadlineEmpty, 5, ""),
        ]

        for (name, result, state, end, text) in cases {
            check(result.state == state, "\(name): state")
            check(result.observeEnd == UInt64(end) * second, "\(name): boundary")
            check(result.text == text, "\(name): snapshot")
        }

        let rewrite = cases[2].1
        check(rewrite.lastMutation == second, "late rewrite must not replace the settled snapshot mutation")
        let early = cases[6].1
        check(early.lastMutation == 5 * second
              && Double(early.lastMutation!) - Double(10 * second) == -5 * Double(second),
              "pre-stop mutation keeps a negative signed wait")
        let pending = settleDecision(events: [TextChange(t: second, text: "pending")],
                                     tStop: 0, deadline: 10 * second,
                                     settleNs: 3 * second, observedThrough: 2 * second)
        check(pending.state == .pending && pending.observeEnd == 2 * second,
              "candidate remains pending until observed")
        print("PASS: 9 settle boundary cases plus pending observation")
    }
}
