# Inbox time against unread mail, 2026-12-27

On one shared Linux server, reading 500 messages took 1.55 seconds after
the change, down from 15.52. A wake job with a long history used slightly
more CPU when it checked for mail and found none.

## Setup

- Python 3.12.3, one core per run. Other jobs ran on the same machine.
- We compared the same 0.3.1 source before and after the inbox change.
  Each run used a fresh fleet with synthetic mail for one recipient.
  We checked the order of the messages and both the delivery and
  acknowledgment receipts.
- Times below are medians of three runs unless stated otherwise. Each
  command started a new Python process. Setup and sending took place
  outside the timed reads.

## Command

```sh
python3 -B -m floati inbox --root ROOT --as RECIPIENT --session one
```

We repeated the [22 December setup](inbox-unread-cost-2026-12-22.md).
The command had to build indexes and move older records into an archive.

| Unread | Before, seconds | After, seconds |
| ---: | ---: | ---: |
| 50 | 2.23 | 1.18 |
| 100 | 3.14 | 1.24 |
| 200 | 5.67 | 1.30 |
| 500 | 15.52 | 1.55 |
| 1,000 | 38.55 | 1.86 |

With indexes ready and nothing to archive, 500 messages took 12.78 seconds
before and 1.15 after. We then sent 30 more messages one at a time. Across
90 reads, the median time for the Stop hook to check each message fell
from 781 to 80 milliseconds. The command that then read and acknowledged
it took 1.14 seconds, down from 1.81. The hook reused a running interpreter.

## A second command during the read

With 500 unread messages, a second command for the same recipient and
session started 0.3 seconds after the first. Before the change it got
`ledger_lock_timeout`. After the change it waited and found no mail left
in all three runs, taking 2.39 to 2.50 seconds including startup. There was
one delivery and one acknowledgment for all 500 messages. The one-second
limit on waiting for a ledger lock still applies. A busy machine can still
time out.

## One new message after a long history

We started with the indexes ready and all earlier mail acknowledged.
We read one new message at a time, ten times.

| Already read at setup | First read before / after, seconds | Tenth read before / after, seconds |
| ---: | ---: | ---: |
| 2,000 | 4.31 / 1.29 | 4.34 / 1.27 |
| 10,000 | 23.00 / 2.01 | 21.45 / 1.95 |

## Checking an empty inbox

After the tenth read we timed the CPU used by the wake job’s mail checks.
The first two checks cost more. For the next nine we averaged the CPU
time per check in each run, then took the median across runs.

| Already read | First check before / after, seconds | Second check before / after, seconds | Later checks before / after, milliseconds |
| ---: | ---: | ---: | ---: |
| 2,010 | 4.90 / 4.85 | 1.12 / 1.11 | 36.72 / 36.79 |
| 10,010 | 26.39 / 27.88 | 7.03 / 7.01 | 182.94 / 194.95 |

The recurring cost rose 0.2% and 6.6% respectively. Individual checks
varied more. The largest increase in a single paired check was 36.7%.

## Not measured

We did not time macOS, a dedicated machine, live agents, or a complete
running wake job. The hook timing excludes starting the host and waiting
for mail. The CPU measurements exclude scheduling and sleep.
