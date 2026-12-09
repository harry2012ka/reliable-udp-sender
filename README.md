# Reliable UDP Sender (Java)

A sliding-window file sender that delivers a file byte-for-byte over plain UDP, through a network simulator that drops, delays, reorders and throttles packets. UDP gives you no delivery guarantees, so the sender builds its own reliability on top: a Go-Back-N window, cumulative ACKs, one retransmission timer, fast retransmit on three duplicate ACKs, Jacobson/Karels RTT estimation with Karn's rule, and TCP-style slow start / congestion avoidance.

Built for CSC 138 (Computer Networks) at Sacramento State, Fall 2026, Project 2.

**Case study (design, tradeoffs, bugs, traces):** https://harry2012ka.github.io/projects/reliable-udp-sender.html

## What I built vs. what was provided

Being explicit about the boundary, because it matters:

| File | Who wrote it |
|---|---|
| `sender.java`: the transport state machine in `sendStep`, `fillWindow`, `handleAck`, `handleAdvancingAck`, `handleDuplicateAck`, `handleTimeout`, `applyAckCredits`, `updateRtt` | **Me** |
| `sender.java`: everything else (file chunking, Base64 packet building, UDP sockets, ACK parsing, BEGIN/END, logging helpers, the two-thread lifecycle, the `stateLock`) | Provided starter scaffold |
| `receiver.java`, `proxy.java`, `test-transfer.sh` | Provided by the instructor (included so the repo runs out of the box; published with permission) |
| `sample-traces/`, `tools/check_trace.py`, this README | Me |

## Requirements

- Java 21 JDK (the programs are run straight from source, no `javac` step)
- Bash (for the test script)

## Build & run

Quickest way: the test script starts a fresh receiver and proxy, runs the sender, and byte-compares the result.

```bash
git clone https://github.com/harry2012ka/reliable-udp-sender.git
cd reliable-udp-sender

head -c 40500 /dev/urandom > medium.bin     # any test file

# clean network, 15 ms one-way delay
bash test-transfer.sh medium.bin --delay-ms 15

# lose DATA segment 1 once -> timeout + Go-Back-N resend
MAX_WINDOW=8 bash test-transfer.sh medium.bin --delay-ms 15 --drop-data-once 1

# bigger file, lose segment 16 once -> three duplicate ACKs -> fast retransmit
head -c 120000 /dev/urandom > long.bin
MAX_WINDOW=32 bash test-transfer.sh long.bin --delay-ms 15 --drop-data-once 16
```

Each run ends with `PASS: received bytes match <file>` and prints the folder holding the sender, receiver and proxy logs.

Manual run in three terminals:

```bash
mkdir -p output
java --source 21 receiver.java 11001 output                                   # terminal 1
java --source 21 proxy.java --listen-port 12001 \
     --receiver-host localhost --receiver-port 11001 --delay-ms 15            # terminal 2
java --source 21 sender.java localhost 12001 medium.bin \
     --transfer-id demo-1 --max-window 8                                      # terminal 3
cmp medium.bin output/demo-1.received
```

Sender options: `--max-window <1-32>`, `--transfer-id <id>`, `--verbose`, `--help`.

## Verification

Two checks on every run:

1. **Bytes:** `test-transfer.sh` compares the received file to the original.
2. **Protocol:** [`tools/check_trace.py`](tools/check_trace.py) replays the sender's event log with its own model of `base`, `nextSeqNum`, `cwnd`, `ssthresh` and avoidance credits, and reports the first event that breaks a rule from the project spec (contiguous first sends, ACK classification, Karn's rule, one `CWND` event per ACK, the exact third-duplicate and timeout event sequences, STATS counters).

```bash
python3 tools/check_trace.py <logs-folder>/sender.log --max-window 8
```

A matching file alone doesn't prove the algorithm is right. The submitted version delivered correct bytes in every scenario and still failed 7 of 14 instructor tests (see below).

All eight scenarios below pass both checks. Full traces are in [`sample-traces/`](sample-traces/):

| Trace | Proxy setup | What it shows |
|---|---|---|
| `01-no-loss-window1` | window 1, 15 ms | stop-and-wait baseline, one RTT sample per ACK |
| `02-drop-ack-once` | ACK #1 dropped | ACK 2 covers the lost ACK: cwnd 2 → 4 in **one** CWND event, no timeout, 0 resends |
| `03-drop-data-once-timeout` | DATA #1 dropped | timeout, RTO doubles, cwnd → 1, whole flight resent, no RTT sample on resent segments (Karn) |
| `04-fast-retransmit` | DATA #16 dropped, window 32 | 3 dup ACKs → one fast retransmit, cwnd 17 → 8; later timeout still needed (Go-Back-N receiver discarded 17+) |
| `05-long-delay` | 150 ms one-way | avg RTT ≈ 305 ms, RTO adapts, no spurious timeouts |
| `06-empty-file` | empty input | BEGIN/END only |
| `07-reordering` | 30% of packets delayed 40 ms extra | reordered DATA is discarded by the receiver, recovered by fast retransmit/timeout |
| `08-combined-stress` | 5% DATA + 5% ACK loss, jitter, reordering, 800 kbps | 37 timeouts, 86 dup ACKs, file still byte-identical |

## Graded feedback and fixes

The version I submitted scored **7/14** on the instructor's tests. It passed empty, single, window growth, high delay and bandwidth, and failed cumulative ACK, timeout/Go-Back-N, fast retransmit, Karn, congestion avoidance, reordering and combined stress. The grader noted that STATS counters didn't match the events and that `CWND` events came out of order. The transfers worked; the event trace didn't follow the spec. Fixes, each in its own commit:

| Bug | Effect | Fix |
|---|---|---|
| `duplicateAcks` / `timeouts` never incremented | STATS always said `dup_acks=0 timeouts=0` | increment once per qualifying event |
| `applyAckCredits` logged `CWND` on every increment | one ACK covering 2 segments printed `cwnd=3` then `cwnd=4` instead of one `cwnd=4` event | compare cwnd before/after the ACK and log once |
| timeout cleared the fast-retransmit guard | after a timeout, more duplicates could trigger a second fast retransmit for the same base, which the spec forbids | only a new base clears the guard |
| `sendStep` filled the window before checking the timer | if the timer had already expired, new DATA could go out just before the TIMEOUT and get pulled into its resend range | check and handle the timeout first, then fill the window |

`sendStep` also now sleeps until the timer deadline (1–10 ms) instead of always 1 ms.

## Known limitations

- Go-Back-N resends the whole flight on timeout. Selective repeat with a buffering receiver would resend only what was actually lost (see the 16 discarded segments in `04-fast-retransmit`).
- Under heavy two-way loss, Karn's rule can leave the RTO backed off for a long time: if every ACK names a resent segment, there is never a clean sample to reset it. In one 8%/8% loss run the RTO climbed to ~58 s. That's correct per the spec, but slow.
