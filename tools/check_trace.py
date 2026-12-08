#!/usr/bin/env python3
"""Check a sender trace (sender.log) against the Project 2 protocol rules.

Usage: python3 tools/check_trace.py sender.log --max-window 8

It replays the trace with its own model of base / nextSeqNum / cwnd / ssthresh /
avoidance credits and reports the first event that breaks a rule:
  * first sends are contiguous and each segment is SENT exactly once
  * ACKs only advance within [base, nextSeqNum); duplicates are exactly base-1
  * an RTT sample appears only for a never-resent named segment (Karn), right after its ACK
  * at most one CWND event per advancing ACK, with the cwnd the rules predict
  * third duplicate -> DUP_ACK, FAST_RETRANSMIT, CWND, RESEND(base); at most once per base
  * TIMEOUT -> RTO doubles (cap 60 s), CWND cwnd=1, RESEND of every outstanding seq in order
  * cwnd never exceeds --max-window; STATS counters match the events
"""
import argparse
import re
import sys

MAX_RTO = 60000.0


def parse(line):
    parts = line.split()
    if not parts:
        return None, {}
    kv = {}
    for p in parts[1:]:
        if "=" in p:
            k, v = p.split("=", 1)
            kv[k] = v
    return parts[0], kv


def check(lines, max_window):
    errors = []
    base = nxt = 0
    cwnd, ssthresh, credits = 1, 64, 0
    resent = set()
    sent = set()
    dup_count = 0
    fr_base = -1
    counts = {"DUP_ACK": 0, "TIMEOUT": 0, "RESEND": 0}
    i = 0
    n = len(lines)

    def err(msg):
        errors.append(f"line {i + 1}: {msg} :: {lines[i].strip()}")

    def expect_cwnd(j, want_cwnd, want_ss):
        ev, kv = parse(lines[j])
        if ev != "CWND":
            errors.append(f"line {j + 1}: expected CWND, got {lines[j].strip()}")
            return
        if int(kv["cwnd"]) != want_cwnd or int(kv["ssthresh"]) != want_ss:
            errors.append(f"line {j + 1}: CWND should be cwnd={want_cwnd} ssthresh={want_ss} :: {lines[j].strip()}")
        phase = "slow_start" if want_cwnd < want_ss else "congestion_avoidance"
        if kv.get("phase") != phase:
            errors.append(f"line {j + 1}: phase should be {phase}")
        if want_cwnd > max_window:
            errors.append(f"line {j + 1}: cwnd exceeds max window {max_window}")

    # first line must be the initial CWND
    while i < n:
        ev, kv = parse(lines[i])
        if ev is None:
            i += 1
            continue
        if ev == "CWND" and i == 0:
            expect_cwnd(i, 1, 64)
        elif ev == "SEND":
            seq = int(kv["seq"])
            if seq != nxt:
                err(f"first send out of order (expected seq={nxt})")
            if seq in sent:
                err("segment SENT twice")
            if seq >= base + min(cwnd, max_window):
                err(f"send beyond window (base={base} cwnd={cwnd})")
            sent.add(seq)
            nxt = seq + 1
        elif ev == "ACK":
            ack = int(kv["ack"])
            if not (base <= ack < nxt):
                err(f"ACK logged as advancing but outside [base={base}, next={nxt})")
            newly = ack - base + 1
            base = ack + 1
            has_rtt = "rtt" in kv
            if has_rtt and ack in resent:
                err("RTT sample on a resent segment (Karn violation)")
            if not has_rtt and ack not in resent:
                err("missing RTT sample on a never-resent segment")
            j = i + 1
            if has_rtt:
                if j >= n or parse(lines[j])[0] != "RTT":
                    err("ACK with rtt= not followed by RTT event")
                else:
                    j += 1
            # model the credits
            old = (cwnd, ssthresh)
            for _ in range(newly):
                if cwnd >= max_window:
                    credits = 0
                    break
                if cwnd < ssthresh:
                    cwnd += 1
                else:
                    credits += 1
                    if credits >= cwnd:
                        credits -= cwnd
                        cwnd += 1
            if cwnd >= max_window:
                credits = 0
            changed = (cwnd, ssthresh) != old
            if changed:
                if j < n and parse(lines[j])[0] == "CWND":
                    expect_cwnd(j, cwnd, ssthresh)
                    j += 1
                else:
                    err("cwnd changed but no CWND event followed")
            if j < n and parse(lines[j])[0] == "CWND":
                errors.append(f"line {j + 1}: extra CWND event after one ACK")
            dup_count = 0
            fr_base = -1
            i = j - 1
        elif ev == "DUP_ACK":
            counts["DUP_ACK"] += 1
            ack = int(kv["ack"])
            if ack != base - 1 or base >= nxt:
                err(f"DUP_ACK not equal to base-1 with data outstanding (base={base})")
            dup_count += 1
            if int(kv["count"]) != dup_count:
                err(f"duplicate count should be {dup_count}")
            if dup_count == 3 and fr_base != base:
                ok = (i + 3 < n
                      and parse(lines[i + 1])[0] == "FAST_RETRANSMIT"
                      and parse(lines[i + 3])[0] == "RESEND")
                if not ok:
                    err("third duplicate must be followed by FAST_RETRANSMIT, CWND, RESEND")
                else:
                    if int(parse(lines[i + 1])[1]["seq"]) != base:
                        err("FAST_RETRANSMIT seq must equal base")
                    ssthresh = max(cwnd // 2, 2)
                    cwnd = min(ssthresh, max_window)
                    credits = 0
                    expect_cwnd(i + 2, cwnd, ssthresh)
                    kv3 = parse(lines[i + 3])[1]
                    if int(kv3["seq"]) != base or kv3.get("reason") != "fast_retransmit":
                        errors.append(f"line {i + 4}: RESEND must be seq={base} reason=fast_retransmit")
                    resent.add(base)
                    counts["RESEND"] += 1
                    fr_base = base
                    i += 3
        elif ev == "FAST_RETRANSMIT":
            err("FAST_RETRANSMIT without exactly three duplicates (or twice for one base)")
        elif ev == "TIMEOUT":
            counts["TIMEOUT"] += 1
            if int(kv["base"]) != base:
                err(f"TIMEOUT base should be {base}")
            outstanding = nxt - base
            if int(kv["resending"]) != outstanding:
                err(f"TIMEOUT resending should be {outstanding}")
            before, after = float(kv["rto_before"]), float(kv["rto_after"])
            if abs(after - min(before * 2, MAX_RTO)) > 0.01:
                err("RTO did not double (capped at 60 s)")
            ssthresh = max(cwnd // 2, 2)
            cwnd = 1
            credits = 0
            dup_count = 0
            if i + 1 < n:
                expect_cwnd(i + 1, cwnd, ssthresh)
            for k in range(outstanding):
                j = i + 2 + k
                ev2, kv2 = parse(lines[j]) if j < n else (None, {})
                if ev2 != "RESEND" or int(kv2["seq"]) != base + k or kv2.get("reason") != "timeout":
                    errors.append(f"line {j + 1}: expected RESEND seq={base + k} reason=timeout")
                    break
                resent.add(base + k)
                counts["RESEND"] += 1
            i += 1 + outstanding
        elif ev == "RESEND":
            err("RESEND outside a timeout or fast retransmit")
        elif ev == "RTT":
            err("RTT event not directly after its ACK")
        elif ev == "CWND":
            err("unexpected CWND event")
        elif ev == "STATS":
            if int(kv["segments_sent"]) != len(sent):
                err("STATS segments_sent mismatch")
            if int(kv["retransmissions"]) != counts["RESEND"]:
                err("STATS retransmissions mismatch")
            if int(kv["dup_acks"]) != counts["DUP_ACK"]:
                err(f"STATS dup_acks should be {counts['DUP_ACK']}")
            if int(kv["timeouts"]) != counts["TIMEOUT"]:
                err(f"STATS timeouts should be {counts['TIMEOUT']}")
            if int(kv["final_cwnd"]) != cwnd:
                err(f"STATS final_cwnd should be {cwnd}")
        i += 1
    if base != nxt:
        errors.append(f"end of trace: base={base} but next={nxt} (data still outstanding)")
    return errors


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("trace")
    ap.add_argument("--max-window", type=int, default=32)
    a = ap.parse_args()
    lines = [l for l in open(a.trace) if l.strip()]
    errs = check(lines, a.max_window)
    if errs:
        print(f"FAIL ({len(errs)} problem(s))")
        for e in errs[:15]:
            print("  " + e)
        sys.exit(1)
    print("OK: every event follows the protocol rules")


if __name__ == "__main__":
    main()
