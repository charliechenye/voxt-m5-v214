#!/usr/bin/env python3
"""Scores one e1-driver run (one cell).

Error rate: corpus-level sum(S+D+I) / sum(N_ref) per manifest language, over the
text in the field at the deadline (`final_text`). Tokens are CJK characters one by
one and Latin words, after Traditional characters become
simplified (`hanzi.py`, ICU's Hant-Hans on macOS; the script alone is no error) and the normalization of
Voxt's eval (`internal/eval/score.go` at voxt-v2.0.1), ported here:
full-width to half-width, lower case, Chinese numerals and English number words to
digits, punctuation dropped by tokenization, and fillers dropped from both sides
(`--keep-fillers` keeps them, a strict variant). `[UNK]` is removed from
references. Manifest rows with an empty reference are silence/noise controls:
they count towards the false-output rate, not the error rate.

Latency: medians of t_last - t_stop and t_first - t_stop (ms) over rows whose
outcome is "complete". A row with text whose last edit came before the stop key
is "early": its text cannot be the answer to the whole segment (a dropped
shortcut shifts every later segment by one), so it has no latency; the report
counts early rows next to each median.

A row is "contaminated" when its text or timing may belong to another segment:
the next segment logged a late write (late_changes_prev or
n_changes_before_keydown), the row itself saw changes between its clear and
key-down or lost focus, or the row before it was still being written at the end
of its observation (a timeout, whose writer can go on after this row's key-down). Contaminated rows count in neither the error rate nor the
latency, and the report prints how many there are and why.

Rows with driver_fault=true are ignored; when an id has several fault-free rows,
the last one counts.
"""

import argparse
import json
import math
import statistics
import sys
import unicodedata
from bisect import bisect_right

from hanzi import simplified

FILLERS = frozenset(
    ["嗯", "呃", "额", "啊", "唔", "um", "uh", "er", "erm", "ah", "hmm"]
)

# Go 1.24's unicode.Han, Hiragana, Katakana and Hangul tables (Unicode 15.0.0), merged
# into sorted inclusive ranges; 2.0's eval counts these characters one token each.
_CJK_RANGES = [
    (0x1100, 0x11FF),
    (0x2E80, 0x2E99),
    (0x2E9B, 0x2EF3),
    (0x2F00, 0x2FD5),
    (0x3005, 0x3005),
    (0x3007, 0x3007),
    (0x3021, 0x3029),
    (0x302E, 0x302F),
    (0x3038, 0x303B),
    (0x3041, 0x3096),
    (0x309D, 0x309F),
    (0x30A1, 0x30FA),
    (0x30FD, 0x30FF),
    (0x3131, 0x318E),
    (0x31F0, 0x321E),
    (0x3260, 0x327E),
    (0x32D0, 0x32FE),
    (0x3300, 0x3357),
    (0x3400, 0x4DBF),
    (0x4E00, 0x9FFF),
    (0xA960, 0xA97C),
    (0xAC00, 0xD7A3),
    (0xD7B0, 0xD7C6),
    (0xD7CB, 0xD7FB),
    (0xF900, 0xFA6D),
    (0xFA70, 0xFAD9),
    (0xFF66, 0xFF6F),
    (0xFF71, 0xFF9D),
    (0xFFA0, 0xFFBE),
    (0xFFC2, 0xFFC7),
    (0xFFCA, 0xFFCF),
    (0xFFD2, 0xFFD7),
    (0xFFDA, 0xFFDC),
    (0x16FE2, 0x16FE3),
    (0x16FF0, 0x16FF1),
    (0x1AFF0, 0x1AFF3),
    (0x1AFF5, 0x1AFFB),
    (0x1AFFD, 0x1AFFE),
    (0x1B000, 0x1B122),
    (0x1B132, 0x1B132),
    (0x1B150, 0x1B152),
    (0x1B155, 0x1B155),
    (0x1B164, 0x1B167),
    (0x1F200, 0x1F200),
    (0x20000, 0x2A6DF),
    (0x2A700, 0x2B739),
    (0x2B740, 0x2B81D),
    (0x2B820, 0x2CEA1),
    (0x2CEB0, 0x2EBE0),
    (0x2F800, 0x2FA1D),
    (0x30000, 0x3134A),
    (0x31350, 0x323AF),
]
_CJK_STARTS = [lo for lo, _ in _CJK_RANGES]

CN_DIGIT = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
CN_UNIT = {"十": 10, "百": 100, "千": 1000, "万": 10000}

ENGLISH_NUMBERS = {
    "zero": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
    "sixty": 60,
    "seventy": 70,
    "eighty": 80,
    "ninety": 90,
    "hundred": 100,
}


def is_cjk(c):
    o = ord(c)
    i = bisect_right(_CJK_STARTS, o) - 1
    return i >= 0 and o <= _CJK_RANGES[i][1]


def chinese_number(chars):
    """A run of Chinese numerals' value: with units ("三百五十", "十二") or digit by digit ("二〇二六")."""
    if not any(c in CN_UNIT for c in chars):
        n = 0
        for c in chars:
            n = n * 10 + CN_DIGIT[c]
        return n
    total = section = digit = 0
    for c in chars:
        unit = CN_UNIT.get(c, 0)
        if unit == 10000:
            total += (section + digit) * unit
            section = digit = 0
        elif unit > 0:
            if digit == 0:
                digit = 1  # "十二": one ten
            section += digit * unit
            digit = 0
        else:
            digit = CN_DIGIT[c]
    return total + section + digit


def normalize(text):
    """Folds Chinese script, full-width forms, case and Chinese numerals (written as digits)."""
    text = simplified(text)
    out = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        o = ord(c)
        if 0xFF01 <= o <= 0xFF5E:
            c = chr(o - 0xFEE0)
        elif o == 0x3000:
            c = " "
        if c in CN_DIGIT or c in CN_UNIT:
            j = i
            while j < n and (text[j] in CN_DIGIT or text[j] in CN_UNIT):
                j += 1
            out.append(str(chinese_number(text[i:j])))
            i = j
            continue
        out.append(c.lower())
        i += 1
    return "".join(out)


def tokens(text, keep_fillers=False):
    """CJK characters and Latin words of the normalized text; fillers dropped unless keep_fillers."""
    raw, word = [], []

    def flush():
        if word:
            raw.append("".join(word))
            word.clear()

    for c in normalize(text):
        if is_cjk(c):
            flush()
            raw.append(c)
        elif c.isalpha() or unicodedata.category(c) == "Nd" or (c == "'" and word):
            word.append(c)
        else:
            flush()
    flush()

    kept = []
    i = 0
    while i < len(raw):
        t = raw[i].strip("'")
        n = ENGLISH_NUMBERS.get(t)
        if n is not None:
            # "twenty five" is 25.
            if n >= 20 and n % 10 == 0 and i + 1 < len(raw):
                u = ENGLISH_NUMBERS.get(raw[i + 1])
                if u is not None and u < 10:
                    n += u
                    i += 1
            t = str(n)
        i += 1
        if t == "" or t == "percent" or (not keep_fillers and t in FILLERS):
            continue
        kept.append(t)
    return kept


class Score:
    def __init__(self, n=0, sub=0, dele=0, ins=0):
        self.n, self.sub, self.dele, self.ins = n, sub, dele, ins

    @property
    def edits(self):
        return self.sub + self.dele + self.ins

    def rate(self):
        if self.n == 0:
            return 0.0 if self.edits == 0 else 1.0
        return self.edits / self.n

    def __add__(self, other):
        return Score(
            self.n + other.n,
            self.sub + other.sub,
            self.dele + other.dele,
            self.ins + other.ins,
        )

    def __repr__(self):
        return f"Score(n={self.n}, sub={self.sub}, del={self.dele}, ins={self.ins})"


def compare(ref, hyp, keep_fillers=False):
    """Levenshtein alignment of hyp against ref over tokens, with 2.0's backtrace order."""
    r, h = tokens(ref, keep_fillers), tokens(hyp, keep_fillers)
    d = [[0] * (len(h) + 1) for _ in range(len(r) + 1)]
    for i in range(len(r) + 1):
        d[i][0] = i
    for j in range(len(h) + 1):
        d[0][j] = j
    for i in range(1, len(r) + 1):
        for j in range(1, len(h) + 1):
            cost = 0 if r[i - 1] == h[j - 1] else 1
            d[i][j] = min(d[i - 1][j - 1] + cost, d[i - 1][j] + 1, d[i][j - 1] + 1)
    s = Score(n=len(r))
    i, j = len(r), len(h)
    while i > 0 or j > 0:
        if i > 0 and j > 0 and d[i][j] == d[i - 1][j - 1] and r[i - 1] == h[j - 1]:
            i, j = i - 1, j - 1
        elif i > 0 and j > 0 and d[i][j] == d[i - 1][j - 1] + 1:
            s.sub += 1
            i, j = i - 1, j - 1
        elif i > 0 and d[i][j] == d[i - 1][j] + 1:
            s.dele += 1
            i -= 1
        else:
            s.ins += 1
            j -= 1
    return s


def clean_reference(ref):
    return ref.replace("[UNK]", " ")


def load_jsonl(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def pick_results(rows):
    """id -> the last fault-free row."""
    picked = {}
    for row in rows:
        if not row.get("driver_fault"):
            picked[row["id"]] = row
    return picked


def mark_contamination(results):
    """Copies of the rows, in the order they ran, each with the reasons its text or
    timing may belong to another segment under "contamination"."""
    marked = [dict(row, contamination=[]) for row in results]
    for prev, row in zip([None] + marked[:-1], marked):
        late_here = row.get("n_changes_before_keydown", 0) > 0
        if late_here:
            row["contamination"].append("changes_before_keydown")
        if row.get("focus_lost"):
            row["contamination"].append("focus_lost")
        if prev is not None and prev.get("status") == "timeout":
            row["contamination"].append("after_timeout")
        # A write that comes after a segment's observation ended is logged in the
        # next segment, before its clear (late_changes_prev) or between its clear and key-down. The
        # earlier row then misses that write, and the later one may keep it as its final text.
        if prev is not None and (late_here or row.get("late_changes_prev", 0) > 0):
            prev["contamination"].append("late_write_into_next")
    return marked


def outcome(row):
    """complete, contaminated, early, empty or timeout: the driver's status, with
    text that was last edited before the stop key told apart from text written
    after it, and rows marked by mark_contamination set aside."""
    if row.get("contamination"):
        return "contaminated"
    if row["status"] != "complete":
        return row["status"]
    if row.get("t_last") is None or row["t_last"] < row["t_stop"]:
        return "early"
    return "complete"


def median_ms(values):
    return statistics.median(values) / 1e6 if values else None


def score_run(manifest, results, keep_fillers=False):
    picked = pick_results(mark_contamination(results))
    langs = {}
    controls = {"n": 0, "with_text": 0}
    statuses = {}
    contaminated = {}
    missing = []
    for item in manifest:
        row = picked.get(item["id"])
        if row is None:
            missing.append(item["id"])
            continue
        result = outcome(row)
        statuses[result] = statuses.get(result, 0) + 1
        if result == "contaminated":
            for reason in row["contamination"]:
                contaminated[reason] = contaminated.get(reason, 0) + 1
            continue
        hyp = row.get("final_text") or ""
        ref = item.get("reference") or ""
        if not ref.strip():
            controls["n"] += 1
            controls["with_text"] += 1 if hyp.strip() else 0
            continue
        g = langs.setdefault(
            item["lang"],
            {"score": Score(), "segments": 0, "early": 0, "last": [], "first": []},
        )
        g["score"] += compare(clean_reference(ref), hyp, keep_fillers)
        g["segments"] += 1
        g["early"] += result == "early"
        if result == "complete":
            g["last"].append(row["t_last"] - row["t_stop"])
            if row.get("t_first") is not None:
                g["first"].append(row["t_first"] - row["t_stop"])

    def summary(score, segments, early, last, first):
        return {
            "segments": segments,
            "n_ref": score.n,
            "sub": score.sub,
            "del": score.dele,
            "ins": score.ins,
            "error_rate": score.rate() if score.n else None,
            "complete_with_latency": len(last),
            "early": early,
            "median_last_minus_stop_ms": median_ms(last),
            "median_first_minus_stop_ms": median_ms(first),
        }

    per_lang = {
        lang: summary(g["score"], g["segments"], g["early"], g["last"], g["first"])
        for lang, g in sorted(langs.items())
    }


def v2_attempt_class(row, protocol=None):
    """Shared v2 classification used by summaries, pilot validation, and packing.

    `complete`, `empty`, and `timeout` are product outcomes only when the row
    belongs to a scored phase and carries no measurement contamination.
    """
    if not isinstance(row, dict):
        return {"class": "invalid", "reasons": ["malformed_result_row"]}
    reasons = []
    if row.get("driver_fault"):
        reasons.append("driver_fault")
    if row.get("operator_abort"):
        reasons.append("operator_abort")
    if row.get("dry_run"):
        reasons.append("dry_run")
    phase = row.get("phase")
    if phase not in ("scored", "warmup"):
        reasons.append("not_scored")
    for flag in ("focus_lost", "late_write", "changes_before_keydown", "route_lost", "late_mutation"):
        if row.get(flag):
            reasons.append(flag)
    for field in ("n_changes_before_stop", "n_changes_before_keydown", "late_changes_prev",
                  "late_changes_after_observe"):
        value = row.get(field, 0)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            reasons.append("invalid_" + field)
        elif field != "n_changes_before_stop" and value > 0:
            reasons.append(field)
    for field in ("driver_fault", "operator_abort", "dry_run", "focus_lost", "route_lost",
                  "late_write", "late_mutation", "changes_before_keydown", "early_output",
                  "pre_content_end_output"):
        if field in row and not isinstance(row[field], bool):
            reasons.append("invalid_" + field)
    required_times = ("t_clear", "t_keydown", "t_audio_start", "t_content_end_est", "t_audio_end",
                      "t_stop", "observe_end", "deadline")
    times = {}
    for field in required_times:
        value = row.get(field)
        if isinstance(value, int) and not isinstance(value, bool):
            times[field] = value
        else:
            reasons.append("missing_" + field)
    end_keydown = row.get("t_end_keydown")
    if end_keydown is not None and (not isinstance(end_keydown, int) or isinstance(end_keydown, bool)):
        reasons.append("invalid_t_end_keydown")
    changes = row.get("n_changes")
    if not isinstance(changes, int) or isinstance(changes, bool) or changes < 0:
        reasons.append("invalid_n_changes")
    events = row.get("event_timing")
    valid_events = []
    event_types = {"start", "text", "clear", "mark", "focus"}
    if not isinstance(events, list):
        reasons.append("missing_event_timing")
    else:
        previous_event_time = None
        for index, event in enumerate(events):
            if (not isinstance(event, dict) or set(event) - {"event", "t", "seq", "text_length", "focus"}
                    or not isinstance(event.get("event"), str) or event.get("event") not in event_types
                    or event.get("seq") != index
                    or not isinstance(event.get("t"), int) or isinstance(event.get("t"), bool)):
                reasons.append("invalid_event_timing")
                continue
            timestamp = event["t"]
            if previous_event_time is not None and timestamp < previous_event_time:
                reasons.append("invalid_event_order")
            previous_event_time = timestamp
            if event["event"] == "text":
                length = event.get("text_length")
                if not isinstance(length, int) or isinstance(length, bool) or length < 0:
                    reasons.append("invalid_event_text_length")
                    continue
            if event["event"] == "focus" and not isinstance(event.get("focus"), bool):
                reasons.append("invalid_event_focus")
                continue
            if event.get("focus") is not None and not isinstance(event.get("focus"), bool):
                reasons.append("invalid_event_focus")
                continue
            valid_events.append(event)
    if not isinstance(row.get("settled"), bool):
        reasons.append("missing_settled_flag")
    first, last = row.get("t_first"), row.get("t_last")
    for name, value in (("t_first", first), ("t_last", last)):
        if value is not None and (not isinstance(value, int) or isinstance(value, bool)):
            reasons.append("invalid_" + name)
    if len(times) == len(required_times):
        ordered = [times[name] for name in required_times]
        if ordered != sorted(ordered):
            reasons.append("invalid_timing_order")
        if first is not None and (first < times["t_keydown"] or first > times["observe_end"]):
            reasons.append("invalid_t_first_order")
        if last is not None and (last < times["t_keydown"] or last > times["observe_end"]):
            reasons.append("invalid_t_last_order")
        if first is not None and last is not None and first > last:
            reasons.append("invalid_text_timing_order")
        if last is not None and times["observe_end"] < max(last, times["t_stop"]):
            reasons.append("observation_ended_before_final_change")
        text_events = [event for event in valid_events if event["event"] == "text"]
        in_window = [event for event in text_events
                     if times["t_keydown"] <= event["t"] <= times["observe_end"]]
        pre_keydown = [event for event in text_events if event["t"] < times["t_keydown"]]
        after_observe = [event for event in text_events if event["t"] > times["observe_end"]]
        if len(in_window) != row.get("n_changes"):
            reasons.append("event_count_mismatch")
        if len(pre_keydown) != row.get("n_changes_before_keydown", 0):
            reasons.append("pre_keydown_event_count_mismatch")
        if len(after_observe) != row.get("late_changes_after_observe", 0):
            reasons.append("late_event_count_mismatch")
        expected_last = in_window[-1]["t"] if in_window else None
        if last != expected_last:
            reasons.append("last_text_event_mismatch")
        if first is not None and not any(event["t"] == first for event in in_window):
            reasons.append("first_text_event_mismatch")
        expected_before_stop = sum(event["t"] < times["t_stop"] for event in in_window)
        if expected_before_stop != row.get("n_changes_before_stop", 0):
            reasons.append("pre_stop_event_count_mismatch")

    if protocol is not None:
        pre = protocol.get("pre_silence_s") if isinstance(protocol, dict) else None
        post = protocol.get("post_silence_s") if isinstance(protocol, dict) else None
        settle = protocol.get("settle_s") if isinstance(protocol, dict) else None
        deadline_base = protocol.get("deadline_base_s") if isinstance(protocol, dict) else None
        duration = row.get("audio_duration_s")
        padded = row.get("padded_duration_s")
        if (not isinstance(protocol, dict) or any(not isinstance(x, (int, float)) or isinstance(x, bool)
                                                  or not math.isfinite(x)
                                                  for x in (pre, post, settle, deadline_base, duration, padded))
                or duration <= 0 or padded <= 0):
            reasons.append("missing_protocol_timing")
        elif len(times) == len(required_times):
            expected_content = times["t_audio_start"] + round((pre + duration) * 1e9)
            expected_deadline = times["t_stop"] + round((deadline_base + duration) * 1e9)
            if abs(times["t_content_end_est"] - expected_content) > 1_000_000:
                reasons.append("content_end_estimate_mismatch")
            if abs(times["deadline"] - expected_deadline) > 1_000_000:
                reasons.append("deadline_mismatch")
            if abs(padded - (duration + pre + post)) > 0.001:
                reasons.append("padded_duration_mismatch")
            if row.get("status") == "complete" and last is not None:
                expected_observe = max(last, times["t_stop"]) + round(settle * 1e9)
                if abs(times["observe_end"] - expected_observe) > 1_000_000:
                    reasons.append("settle_boundary_mismatch")
            if row.get("status") in ("empty", "timeout") and times["observe_end"] != times["deadline"]:
                reasons.append("failure_deadline_mismatch")
    reasons = sorted(set(reasons))
    if reasons:
        return {"class": "warmup_failure" if phase == "warmup" else "invalid", "reasons": reasons}
    status = row.get("status")
    if phase == "warmup":
        if status == "complete" and str(row.get("final_text") or "").strip():
            if not row.get("settled") or first is None or last is None:
                return {"class": "warmup_failure", "reasons": ["incomplete_timing"]}
            return {"class": "warmup_success", "reasons": []}
        return {"class": "warmup_failure", "reasons": ["warmup_noncompletion"]}
    if status in ("empty", "timeout"):
        if row.get("settled") or row.get("observe_end") != row.get("deadline"):
            return {"class": "invalid", "reasons": ["invalid_failure_observation"]}
        if status == "empty" and str(row.get("final_text") or "").strip():
            return {"class": "invalid", "reasons": ["empty_with_text"]}
        if status == "timeout" and (not str(row.get("final_text") or "").strip()
                                     or first is None or last is None):
            return {"class": "invalid", "reasons": ["timeout_without_partial_text"]}
        return {"class": status, "reasons": []}
    if status == "complete" and str(row.get("final_text") or "").strip():
        if not row.get("settled") or first is None or last is None:
            return {"class": "invalid", "reasons": ["complete_without_settle"]}
        return {"class": "success", "reasons": []}
    return {"class": "invalid", "reasons": ["invalid_status"]}


def _nearest_rank(values, p):
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, min(len(ordered) - 1, math.ceil(p * len(ordered)) - 1))]


def _p50(values):
    return statistics.median(values) if values else None


def v2_timing(row):
    """Per-attempt v2 timing fields; no normalization or legacy outcome changes."""
    cls = v2_attempt_class(row)["class"]
    if cls != "success" or row.get("t_last") is None or row.get("t_stop") is None:
        return {"signed_final_ms": None, "wait_final_ms": None,
                "signed_first_ms": None, "wait_first_ms": None,
                "content_end_to_final_est_ms": None}
    signed_final = (int(row["t_last"]) - int(row["t_stop"])) / 1e6
    signed_first = ((int(row["t_first"]) - int(row["t_stop"])) / 1e6
                    if row.get("t_first") is not None else None)
    content = ((int(row["t_last"]) - int(row["t_content_end_est"])) / 1e6
               if row.get("t_content_end_est") is not None else None)
    return {"signed_final_ms": signed_final, "wait_final_ms": max(0.0, signed_final),
            "signed_first_ms": signed_first,
            "wait_first_ms": max(0.0, signed_first) if signed_first is not None else None,
            "content_end_to_final_est_ms": content}


def _sum_score(rows, manifest_by_id, *, keep_fillers=False, include_empty=False, include_timeout=False,
               protocol=None):
    total = Score()
    scored = 0
    for row in rows:
        result = v2_attempt_class(row, protocol)["class"]
        if (result == "success" or (include_empty and result == "empty")
                or (include_timeout and result == "timeout")):
            item = manifest_by_id[row["id"]]
            total += compare(clean_reference(item.get("reference") or ""),
                             row.get("final_text") or "", keep_fillers)
            scored += 1
    return total, scored


def score_v2(manifest, attempts, *, protocol=None, expected_ids=None, keep_fillers=False):
    """Summarize v2 attempts without changing the legacy v1 scorer.

    A product outcome is never replaced by a later retry. Multiple valid
    product outcomes for one fixed ID are a hard error.
    """
    manifest_by_id = {item["id"]: item for item in manifest}
    if len(manifest_by_id) != len(manifest):
        raise ValueError("v2 manifest contains duplicate IDs")
    expected_ids = set(expected_ids if expected_ids is not None else manifest_by_id)
    if expected_ids != set(manifest_by_id):
        raise ValueError("v2 expected IDs do not match the supplied manifest")
    unknown = [row.get("id") for row in attempts if row.get("id") not in expected_ids]
    if unknown:
        raise ValueError(f"v2 attempts contain unexpected IDs: {unknown[:3]}")

    by_id = {}
    for row in attempts:
        by_id.setdefault(row["id"], []).append(row)
    valid = {}
    invalid_counts = {}
    for ident, rows in by_id.items():
        products = []
        for row in rows:
            classification = v2_attempt_class(row, protocol)
            row["v2_class"] = classification["class"]
            row["v2_reasons"] = classification["reasons"]
            if classification["class"] in ("success", "empty", "timeout"):
                products.append(row)
            elif classification["class"] == "invalid":
                for reason in classification["reasons"]:
                    invalid_counts[reason] = invalid_counts.get(reason, 0) + 1
        if len(products) > 1:
            raise ValueError(f"duplicate valid product outcomes for ID {ident}")
        if products:
            valid[ident] = products[0]

    def group_summary(ids):
        effective = [valid[i] for i in ids if i in valid]
        successes = [r for r in effective if v2_attempt_class(r, protocol)["class"] == "success"]
        empties = [r for r in effective if v2_attempt_class(r, protocol)["class"] == "empty"]
        timeouts = [r for r in effective if v2_attempt_class(r, protocol)["class"] == "timeout"]
        signed_last = [(int(r["t_last"]) - int(r["t_stop"])) / 1e6 for r in successes]
        signed_first = [(int(r["t_first"]) - int(r["t_stop"])) / 1e6
                        for r in successes if r.get("t_first") is not None]
        wait_last = [max(0.0, v) for v in signed_last]
        wait_first = [max(0.0, v) for v in signed_first]
        content_latency = [(int(r["t_last"]) - int(r["t_content_end_est"])) / 1e6
                           for r in successes if r.get("t_content_end_est") is not None]
        successes_manifest = {i: manifest_by_id[i] for i in ids}
        q, qn = _sum_score(successes, successes_manifest, keep_fillers=keep_fillers,
                           protocol=protocol)
        coverage_q, coverage_n = _sum_score(successes + empties, successes_manifest,
                                            keep_fillers=keep_fillers, include_empty=True, protocol=protocol)
        timeout_q, timeout_n = _sum_score(timeouts, successes_manifest, keep_fillers=keep_fillers,
                                          include_timeout=True, protocol=protocol)
        reasons = {}
        for ident in ids:
            for row in by_id.get(ident, []):
                classification = v2_attempt_class(row, protocol)
                for reason in classification["reasons"]:
                    reasons[reason] = reasons.get(reason, 0) + 1
        early = sum(int(r.get("early_output", int(r.get("t_last", 0)) < int(r.get("t_stop", 0))))
                    for r in successes)
        return {
            "expected_count": len(ids), "valid_measured": len(effective),
            "success_count": len(successes), "empty_count": len(empties), "timeout_count": len(timeouts),
            "product_failure_count": len(empties) + len(timeouts),
            "invalid_measurements": sum(1 for i in ids for r in by_id.get(i, [])
                                         if v2_attempt_class(r, protocol)["class"] == "invalid"),
            # Missing means there was no attempt. IDs with only invalid attempts
            # are unresolved too, but must not be conflated with missing data.
            "missing_count": sum(1 for i in ids if not by_id.get(i)),
            "unresolved_count": len(ids - set(valid)), "invalid_reasons": reasons,
            "success_rate_measured": len(successes) / len(effective) if effective else None,
            "product_failure_rate_measured": ((len(empties) + len(timeouts)) / len(effective)
                                              if effective else None),
            "success_rate_expected": len(successes) / len(ids) if ids else None,
            "first_latency_ms": {"p50": _p50(wait_first),
                                 "p95": _nearest_rank(wait_first, .95),
                                 "signed_p50": _p50(signed_first)},
            "final_latency_ms": {"p50": _p50(wait_last),
                                 "p95": _nearest_rank(wait_last, .95),
                                 "signed_p50": _p50(signed_last)},
            "content_end_to_final_est_ms_p50": _p50(content_latency),
            "early_count": early,
            "delivered_quality": {"sample_count": qn, "edits": q.edits, "reference_tokens": q.n,
                                  "wer_or_cer": q.rate() if q.n else None},
            "coverage_aware_quality_empty_as_blank": {
                "sample_count": coverage_n, "edits": coverage_q.edits,
                "reference_tokens": coverage_q.n,
                "wer_or_cer": coverage_q.rate() if coverage_q.n else None,
                "timeout_partial_scored": False,
            },
            "timeout_partial_quality_only": {"sample_count": timeout_n, "edits": timeout_q.edits,
                                              "reference_tokens": timeout_q.n,
                                              "wer_or_cer": timeout_q.rate() if timeout_q.n else None},
            "successful_attempt_timing": [{"id": r["id"], **v2_timing(r)} for r in successes],
            "retest_count": sum(1 for i in ids if len(by_id.get(i, [])) > 1),
        }

    langs = {}
    for lang in sorted({manifest_by_id[i].get("lang") for i in expected_ids}):
        lang_ids = {i for i in expected_ids if manifest_by_id[i].get("lang") == lang}
        langs[lang] = group_summary(lang_ids)
    overall = group_summary(expected_ids)
    overall["invalid_reasons"] = invalid_counts
    overall["complete_run_success_rate_150"] = (overall["success_count"] / 150
                                                  if expected_ids == set(manifest_by_id) and len(expected_ids) == 150
                                                  else None)
    overall["quality_name_by_language"] = {lang: ("CER" if lang == "zh" else "WER") for lang in langs}
    missing_ids = sorted(i for i in expected_ids if not by_id.get(i))
    unresolved_ids = sorted(expected_ids - set(valid))
    return {"protocol": protocol, "per_lang": langs, "all": overall,
            "expected_ids": sorted(expected_ids), "missing_ids": missing_ids,
            "unresolved_ids": unresolved_ids}


def paired_v2(left_manifest, left_rows, right_manifest, right_rows, left_protocol=None, right_protocol=None):
    """Paired comparison on common valid successes, keyed by source_record_id."""
    protocol_fields = ("protocol_version", "stop_definition", "pre_silence_s", "post_silence_s",
                       "settle_s", "deadline_base_s")
    mismatches = [k for k in protocol_fields
                  if (left_protocol or {}).get(k) is None or (right_protocol or {}).get(k) is None
                  or (left_protocol or {}).get(k) != (right_protocol or {}).get(k)]
    comparable = not mismatches
    def successes(manifest, rows, protocol):
        item_by_id = {r["id"]: r for r in manifest}
        out = {}
        for row in rows:
            if row.get("id") in item_by_id and v2_attempt_class(row, protocol)["class"] == "success":
                source = item_by_id[row["id"]].get("source_record_id")
                if source in out:
                    raise ValueError(f"duplicate valid paired outcome for source_record_id {source}")
                out[source] = row
        return out
    a, b = successes(left_manifest, left_rows, left_protocol), successes(right_manifest, right_rows, right_protocol)
    common = sorted(a.keys() & b.keys())
    diffs = ([(v2_timing(b[k])["wait_final_ms"] - v2_timing(a[k])["wait_final_ms"]) for k in common]
             if comparable else [])
    return {"comparable": comparable, "protocol_mismatches": mismatches,
            "common_success_ids": common, "paired_n": len(common),
            "left_success_ids": sorted(a), "right_success_ids": sorted(b),
            "left_success_rate": len(a) / len(left_manifest) if left_manifest else None,
            "right_success_rate": len(b) / len(right_manifest) if right_manifest else None,
            "right_minus_left_final_wait_ms_p50": _p50(diffs) if comparable else None}
    total = Score()
    last, first = [], []
    for g in langs.values():
        total += g["score"]
        last += g["last"]
        first += g["first"]
    return {
        "keep_fillers": keep_fillers,
        "per_lang": per_lang,
        "all": summary(
            total,
            sum(g["segments"] for g in langs.values()),
            sum(g["early"] for g in langs.values()),
            last,
            first,
        ),
        "controls": {
            **controls,
            "false_output_rate": (
                controls["with_text"] / controls["n"] if controls["n"] else None
            ),
        },
        "statuses": statuses,
        "contaminated": contaminated,
        "missing": missing,
    }


def format_report(report):
    def num(v, fmt):
        return "-" if v is None else format(v, fmt)

    lines = [
        "lang      segs   N_ref     S     D     I   error  med(t_last-t_stop)  med(t_first-t_stop)  early"
    ]
    rows = list(report["per_lang"].items()) + [("all", report["all"])]
    for lang, s in rows:
        err = None if s["error_rate"] is None else 100 * s["error_rate"]
        lines.append(
            f"{lang:<8} {s['segments']:>5} {s['n_ref']:>7} {s['sub']:>5} {s['del']:>5} {s['ins']:>5} "
            f"{num(err, '6.2f'):>6}%  {num(s['median_last_minus_stop_ms'], '10.0f'):>14} ms"
            f"  {num(s['median_first_minus_stop_ms'], '10.0f'):>15} ms  {s['early']:>5}"
        )
    c = report["controls"]
    lines.append(
        f"controls: {c['with_text']}/{c['n']} wrote text (false-output rate "
        f"{num(None if c['false_output_rate'] is None else 100 * c['false_output_rate'], '.1f')}%)"
    )
    lines.append(
        "statuses: "
        + ", ".join(f"{k}={v}" for k, v in sorted(report["statuses"].items()))
    )
    reasons = ", ".join(f"{k}={v}" for k, v in sorted(report["contaminated"].items()))
    lines.append(
        f"contaminated, left out of error rates and waits: "
        f"{report['statuses'].get('contaminated', 0)} ({reasons or 'none'})"
    )
    if report["missing"]:
        lines.append(
            f"missing results: {len(report['missing'])} ids (first: {report['missing'][0]})"
        )
    lines.append(
        "fillers kept (strict)" if report["keep_fillers"] else "fillers dropped"
    )
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--manifest", required=True, help="JSONL with id, lang, reference"
    )
    parser.add_argument("--results", required=True, help="e1-driver results JSONL")
    parser.add_argument(
        "--keep-fillers",
        action="store_true",
        help="strict variant: fillers count as tokens",
    )
    parser.add_argument("--json", help="also write the report as JSON to this path")
    args = parser.parse_args(argv)
    report = score_run(
        load_jsonl(args.manifest), load_jsonl(args.results), args.keep_fillers
    )
    print(format_report(report))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
