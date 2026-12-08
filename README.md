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
| `sample-traces/`, this README | Me |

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

All six scenarios pass with byte-identical output. Full sender traces are in [`sample-traces/`](sample-traces/):

| Trace | Proxy setup | What it shows |
|---|---|---|
| `01-no-loss-window1` | window 1, 15 ms | stop-and-wait baseline, one RTT sample per ACK |
| `02-drop-ack-once` | ACK #1 dropped | a later cumulative ACK covers the lost one, **no** timeout, 0 retransmissions |
| `03-drop-data-once-timeout` | DATA #1 dropped | timeout, RTO doubles (127.6 → 255.2 ms), cwnd → 1, whole flight resent, no RTT sample for resent segments (Karn) |
| `04-fast-retransmit` | DATA #16 dropped, window 32 | 3 dup ACKs → one fast retransmit, cwnd 17 → 8; later timeout still needed because Go-Back-N receiver discarded 17+ |
| `05-long-delay` | 150 ms one-way | avg RTT ≈ 304 ms, RTO adapts upward, no spurious timeouts |
| `06-empty-file` | empty input | BEGIN/END only, zero DATA |

Example (`03-drop-data-once-timeout`):

```
SEND seq=1 size=1000
SEND seq=2 size=1000
DUP_ACK ack=0 count=1
TIMEOUT base=1 resending=2 rto_before=127.594 rto_after=255.188
CWND cwnd=1 ssthresh=2 phase=slow_start
RESEND seq=1 reason=timeout
RESEND seq=2 reason=timeout
ACK ack=1
CWND cwnd=2 ssthresh=2 phase=congestion_avoidance
...
STATS segments_sent=41 retransmissions=2 dup_acks=1 timeouts=1 final_cwnd=8 avg_rtt=35.011 total_time=547.147
```

## Known limitations

- One ACK that credits several segments in slow start logs one `CWND` line per increment instead of a single line per ACK.
- `sendStep` always polls every 1 ms; it could sleep until the timer deadline (capped at 10 ms) to burn less CPU.
- Go-Back-N resends the whole flight on timeout. Selective repeat with a buffering receiver would resend only what was actually lost.

## Fix after submission

The submitted version never incremented the `duplicateAcks` and `timeouts` counters, so `STATS` always reported `dup_acks=0 timeouts=0` even when the trace showed them happening. Fixed in a separate commit. The before/after is in the git history.
