# Inbox time against unread mail, 2026-12-22

`floati inbox` takes longer as more mail waits for the node. This receipt
records how long, on one machine. It sets no target.

## Setup

- A shared Linux server, one core per run, other jobs running beside it.
  The 1-minute load was 9 to 11 for the full-command runs.
- Python 3.12.3. Source at `d18e9aa38`, whose product files match `048360261`.
- One node with all the mail unread, in a fresh fleet each time. The messages
  were written as raw records and the event index was built before timing.

## Command

```sh
python3 -B -m floati inbox --root ROOT --as bob --session one
```

| Unread | Runs | Seconds | Messages returned |
| ---: | ---: | --- | ---: |
| 50 | 1 | 2.4 | 50 |
| 500 | 1 | 18.1 | 500 |
| 2,000 | 2 | 42.7, 43.4 | 1,000 |

One call returns at most 1,000 messages.

## A second command during the read

A second `floati inbox` for the same node started 0.3 seconds after the first.

- At 50 unread it waited, then found nothing left to read, after 3.6 seconds.
- At 500 unread it was refused with `ledger_lock_timeout` after 3.2 seconds.
  A ledger lock is given up after 1 second.

Both times the first command returned every message and the second returned none.

## v0.2.3

The delay is not new. Reading 500 unread messages, without the
acknowledgment, took 12.5 and 14.6 seconds with the v0.2.3 source and 17.1
and 14.1 seconds with the source above. The load was not recorded for those
four runs.

A control with 490 and 510 messages written by real sends took 10.6 to 16.7
seconds, so the raw records do not explain the time.

## Not measured

macOS, a machine with nothing else running, and long histories where most
mail is already acknowledged.
