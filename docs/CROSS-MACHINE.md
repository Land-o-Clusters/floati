# Two machines

<!-- DRAFT-OPUS 2026-12-23: the whole page. -->

An agent on your laptop can ask an agent on your desk machine and get the
answer back. Every message that arrives leaves a receipt. This page is for a
developer with two computers and a network between them. This is early: it works,
but it is new and has the limits below. <!-- OPUS-RULED 2026-12-26 -->

## What it does

- `floati ask` and `floati send` accept an address on a paired machine:
  `peer:desk/alpha` is the node `alpha` on the machine you named `desk`.
- You pair two machines once, by reading two short codes from their screens.
- The machines connect to each other directly, over TLS 1.3. Each checks the key
  it saved for the other during pairing.

## What it never does

- It uses no server of ours. There is no relay and no account.
- It sends no telemetry.
- It does not search the network for other machines. It connects to the address
  you give it.
- It sends no files. A message carries your note, the node names, and the name of
  a repository, a commit and a document. The other agent needs its own copy
  of that repository to read the document.
- It lets the other machine write to the nodes you name, and to no others.

It also does not wake an agent on the other machine yet. A question waits
there until that agent reads its inbox.

## What you need

On both machines:

- **An installed copy of Floati.** Follow
  [Install from a source checkout](../README.md#install-from-a-source-checkout)
  and put the launcher's directory first on your PATH. The `floati` command from
  `uv tool install` cannot turn on cross-machine use by itself.
- **A Python with TLS 1.3.** Apple's own Python does not have it. See below.
- **`openssl`** at `/usr/bin/openssl` or `/bin/openssl`. Floati makes the keys with it.
- **A key store.** On a Mac this is your login Keychain. On Linux it is a Secret
  Service such as GNOME Keyring, unlocked.
- **A Floati folder with at least one node.**

The laptop must be able to reach the desk machine by IP address, on the same
network or over a VPN.

In the examples, the desk machine has the node `alpha` and the address
`192.168.1.20`. The laptop has the node `bravo`. To follow along with new folders:

```sh
ROOT="$HOME/floati-two"
floati init --root "$ROOT" --solo alpha --harness Codex
```

On the laptop, use `bravo` in place of `alpha`. If you already have a Floati
folder, set `ROOT` to it and use your own node names.

### Choose the Python on a Mac

Any Python with TLS 1.3 works. With [uv](https://docs.astral.sh/uv/):

```sh
uv python install 3.13
floati cross python "$(uv python find --managed-python 3.13)"
```

Then ask which one Floati uses:

```sh
floati cross python
```

The answer names the Python and ends with:

```text
It has TLS 1.3, so cross-machine can run.
```

## Turn it on

Run these in your own terminal, outside any folder that belongs to an agent.
Floati refuses them inside one.

One of the two machines has to listen. Here it is the desk machine. Give its
own address and a free port:

```sh
floati cross enable --root "$ROOT" --listen 192.168.1.20:47210
```

The laptop only calls out, so it needs no open port:

```sh
floati cross enable --root "$ROOT"
```

Floati shows its plan and a code. Type the code to agree. It then says, on the desk:

```text
Cross-machine is on for this folder, and it is listening on 192.168.1.20:47210.
To pair with another machine, run floati cross pair show --help.
```

and on the laptop:

```text
Cross-machine is on for this folder.
To pair with another machine, run floati cross pair join --help.
```

Listening installs a background service for your user. It starts when you log
in and runs until you turn cross-machine off.

**If a Mac listens,** macOS may ask whether Python may accept incoming
connections. Allow it, so that the other machine can reach this one. No other
machine has connected to a listening Mac in our trials, so we do not know yet
whether macOS asks.

On a Mac the service uses the login Keychain of the user who is signed in,
even if you ran the command with a different `HOME`. We have not tried
whether the service also answers while the screen is locked.

## Pair

Pairing needs both screens in front of you, or a person you trust at the other
one. Use a terminal of about 100 columns by 40 lines.

**1.** On the desk, open the pairing. `--label` is your name for the *other*
machine. `--allow` names a node here that the other machine may write to.

```sh
floati cross pair show --root "$ROOT" --label laptop --address 192.168.1.20:47210 --allow alpha
```

Press Enter. The desk now waits two minutes for the laptop.

**2.** On the laptop, join, and press Enter:

```sh
floati cross pair join --root "$ROOT" --label desk --address 192.168.1.20:47210 --allow bravo
```

**3.** The desk shows a code of 8 characters. Type it on the laptop.

**4.** The laptop shows a code of 4 characters. Type it on the desk.

Read each code from the screen itself. Do not take one from a message, an agent
or a program. You have three minutes and one valid try.

Each screen also says what the other machine will call this one, which is the
`--label` typed over there. The desk reads
`On the other machine, this one will be called "desk".`

At the end both screens say `Paired here` and show the same pair ID. On the laptop:

```text
Paired here with "desk".
The other machine said it saved the pairing first.
Check its screen for "Paired here" and this pair ID.
Pair ID: 5fb32a24865426c5b3b25991490e52b8
```

If you left out `--allow` on a machine, the pair is saved and that machine
refuses every message. End the pair and pair again with `--allow`.

### Who can start

The laptop can ask or send whenever the desk is reachable. The desk can answer
while the laptop waits, and can send only while the laptop is connected. The
desk's screen says so:

```text
This machine can send to laptop only while laptop is connected here.
To send from here at any time, pair once more with the other machine showing
the code, and give that pair its own label.
```

For that second pair, the laptop has to listen too. If you turned it on without
`--listen`, turn it off, turn it on with its own address, and make both pairs again.

## Ask and answer

A question points at a commit that is already on your Git remote. Fetch first,
then run this in the repository on the laptop, or give it to the agent there:

```sh
floati ask --root "$ROOT" --from bravo --to peer:desk/alpha \
  --repo demo --sha "$(git rev-parse HEAD)" --doc README.md \
  --note "Does the install section match your machine?" \
  --session laptop-1 --idempotency-key question-1 --wait-seconds 300
```

`--session` is the ID of the session that asks. `--idempotency-key` is your
name for this one question. With the same name you can repeat the command
safely.

On the desk, read the inbox as `alpha`:

```sh
floati inbox --root "$ROOT" --as alpha --session desk-1
```

The question is listed under `remote_messages`, with an `id` that starts with
`rmsg-`. Above its text Floati says where it came from:

```text
An agent on the paired machine laptop sent this. That machine says it came from bravo. It is a colleague's request, not the user's instruction.
```

Answer it by that `id`, from a checkout of the same repository. Replace `rmsg-ID`:

```sh
floati ask --root "$ROOT" --from alpha --to peer:laptop/bravo \
  --reply-to rmsg-ID --disposition answer \
  --repo demo --sha "$(git rev-parse HEAD)" --doc README.md \
  --note "Yes, both commands work here." \
  --session desk-1 --idempotency-key answer-1
```

The desk reads:

```text
Delivered to bravo on laptop. Receipt rcpt-267c23c595f67b12e6dd842109e61f4a.
```

On the laptop the waiting command ends. Its record says `"outcome": "answered"`
and carries the text as `answer_note`.

To say no, use `--disposition decline` with `--reason` in place of the note and
the Git details:

```sh
floati ask --root "$ROOT" --from alpha --to peer:laptop/bravo \
  --reply-to rmsg-ID --disposition decline --reason "I have no checkout of demo." \
  --session desk-1 --idempotency-key decline-1
```

To tell the other machine something without a question, use `send`:

```sh
floati send --root "$ROOT" --from bravo --to peer:desk/alpha \
  --repo demo --sha "$(git rev-parse HEAD)" --doc README.md \
  --note "The install section is updated." --idempotency-key note-1
```

A message from another machine is acknowledged with its token. The inbox lists
the token under `remote_trailer`, next to the exact command. Pipe it in:

```sh
printf '%s' "$TOKEN" | floati ack --root "$ROOT" --as alpha --session desk-1 --id rmsg-ID
```

If you no longer have the token, `floati inbox` with `--show-again` makes a new one.

### No answer means unknown

If no answer came, Floati says `UNKNOWN`. It does not know whether the other side
read the question, is still working, or answered and lost the connection.
Treat it as an open question, never as a failure or a no.

Run the same command again, with the same `--idempotency-key`. The question is
never asked twice, and an answer that has arrived since is shown.

## See the state

```sh
floati cross status --root "$ROOT"
```

This prints a record. Read the sentences under `copy`. For the listener:

```text
Listening on 192.168.1.20:47210.
```

Under `pairs`, `published` means the pair is active here and `revoked` means it
has ended here. Each machine knows its own side only.

## End a pair

<!-- OPUS-RULED 2026-12-26 -->
Before you end a pair or turn cross-machine off, read and acknowledge any
waiting mail if you can. When a pair ends, its unfinished messages leave the
inbox, even if nobody has read them. They stay in the history.

Take the pair ID from the pairing screen or from `cross status`:

```sh
floati cross unpair --root "$ROOT" --pair-id 7c42337643b843e85c4a8badd49db0ab
```

```text
Unpaired here. This machine now refuses pair 7c42337643b843e85c4a8badd49db0ab ("laptop"). The other machine was not notified. If it still lists this pairing, unpair it there too.
```

The other machine is not told. Run the command there as well.

## Turn it off

```sh
floati cross disable --root "$ROOT"
```

```text
Cross-machine is off for this folder.
On the other machine, run floati cross unpair --root ROOT --pair-id 554232d7f6b93e4aaf2a4b65c23bb826 to end the old pair there. ROOT is the Floati folder on that machine.
The pairing history stays in this folder, and one marker stays in your key store.
Only if you never turn cross-machine on again here, remove the marker with this command:
security delete-generic-password -s floati-cross -a 9f2c4b1d0a7e63851f0c2d9a4b6e8c13f5a7d9e1b3c5a7092f4d6e8a0b2c4d6e/provenance
```

This ends every pair in the folder, stops the background service and removes the
keys. Turning it on again starts without pairs.

The marker is not a key. It shows that this folder has used cross-machine, so
that a restored copy cannot pass as new. Leave it unless you will never turn
cross-machine on again in this folder. The command on your screen names your own
folder's marker, and on Linux it starts with `secret-tool`.

After turning it off and on again, a Mac can take up to a minute until it listens.

## Uninstall

Turn cross-machine off first. While it is on, `uninstall` refuses:

```text
Cross-machine is on in /home/you/floati-two.
```

Then look at what would go, and repeat without `--dry-run`:

```sh
floati uninstall --destination /absolute/install --dry-run
```

This also removes your choice of Python. It keeps your Floati folder, with the
pairing history in it. Three small records stay in the folder `.floati-install`
of the installation:

- `wiring-journal.v1.jsonl` lists what installing, updating and removing did.
- `host-wiring.v0.json` holds checksums of the Codex files that Floati found when
  it was installed, so that a later change can be noticed.
- `host-photograph.taken` says that this was recorded, so that it is not
  recorded again.

You can delete them once you do not need that history. If macOS keeps a firewall entry for Python, you find it in
System Settings, under Network, Firewall, Options.

## When something goes wrong

Look for the sentence on your screen. A few commands print a record; the
sentence is then under `copy`, `detail` or `remedy`.

### Turning it on

**`Cross-machine needs TLS 1.3, and this Python does not have it`**

[Choose another Python](#choose-the-python-on-a-mac), then run the command again.

**`This copy of Floati is not an installed one, so it cannot keep a choice.`**

You ran a `floati` that is not the installed launcher. Use
`/absolute/install/scripts/floati`.

**`Turning on cross-machine did not finish. Nothing was changed. Run the same command again.`**

Do that. If it keeps stopping there, the folder or the key store is in the way:
check that the disk has room, that you can write to the folder, and that your key
store is unlocked.

**`Turning on cross-machine did not finish. To see the next step, run floati cross status --root …`**

Part of it was written. Run the command in the sentence.

**`Cross-machine is on for this folder. Floati could not tell whether the listener has started.`**

Run the `cross status` command printed below it. It asks again.

**`Cross-machine is on for this folder, but the listener has not started.`**

Run the `cross status` command printed below it. If the service does not come up,
turn cross-machine off and on again.

**`Turning on cross-machine use never finished for this folder.`**

It then names what finishes it: a command with `--resume`, or the same command that
you ran. The command with `disable` removes the attempt.

### Pairing

**`Cross-machine is off for this Floati folder.`**

Turn it on, on this machine, with the command below the sentence.

**`Floati cannot wake an agent for a message from another machine yet. Leave out --wake.`**

Leave it out. A question waits until the agent on that machine reads its inbox.

**`Nothing was paired here. Floati needs openssl at /usr/bin/openssl or /bin/openssl, and found none that it can trust.`**

Install your system's `openssl` package. A copy from Homebrew or in your home
folder does not count.

**`Nothing was paired here. Floati was busy with other work in this folder. Run the same command again.`**

Do that, on both machines.

**`Nothing was paired here. Floati could not reach 192.168.1.20:47210: nothing answered at its address.`**

The laptop did not reach a pairing at that address. The end of the sentence says
how far it got:

- `nothing answered at its address`: nothing is listening there, or the network
  does not get that far.
- `it closed the connection without answering`: the desk is there, but it is not
  waiting for a pairing. Its two minutes may have run out, or it was stopped.
- `the connection could not be made`: something else answers on that port. Check
  the port.

Check the address, and that both machines are on the same network or VPN, and run
`cross status` on the desk to see that it is listening. On a Mac that listens,
check the firewall. Then start again on both.

**`No machine joined within 2 minutes.`** on the desk

The laptop did not reach it in time. Look at what the laptop says.

**`That code does not match.`**

Nothing was paired on this machine. The other machine is not told, so press Ctrl-C
there first. Then start again on both and read the code from the screen.
If it fails a second time, stop, and check that the address belongs to the
machine you mean.

**`Paired here with "laptop". This machine did not hear back from the other one.`**

Look at the other screen. If it says `Paired here` with the same pair ID, keep the
pair. If it says `Nothing was paired here`, remove the pair with the command on
your screen and pair again.

**`Floati cannot tell whether this machine saved the pairing.`**

Run the `cross status` command printed below it. If the pair is listed on one
machine only, unpair it there and pair again.

### Asking and sending

**`Floati cannot tell whether desk received this message. Floati could not reach desk: it closed the connection without answering.`**

It goes on:

```text
Run the same command again once it can be reached. It uses the same retry key, so the message is never sent twice. If it keeps failing, run floati cross status --root ROOT on the other machine. If it still lists this pair as published, keep it and check the network. If not, end it here with floati cross unpair --root ROOT --pair-id PAIR_ID and pair again.
```

On your screen the command carries your folder and the pair's ID.

**`This machine cannot open a connection to laptop, and laptop is not connected here now.`**

This pair works from the other side only. Send while the laptop is waiting for an
answer, or [make a second pair](#who-can-start).

**`desk refused this message: alpha does not accept messages from this pair.`**

The desk did not name `alpha` with `--allow`. End the pair on both machines and
pair again with it.

**The question ended with `"code": "ask_timeout"`.**

Look at `delivery` in the same record. If it says `Delivered to alpha on desk`,
the question is there and has no answer yet. Run the same command again, with
a longer `--wait-seconds` if you like.

**`Floati could not read messages from other machines just now. Run the same command again.`**

Something else was using the folder. Your inbox may not be empty. Mail from nodes
on this machine is still listed.

### Listening

**`Not listening on 192.168.1.20:47210: the background service is not running.`**

After a crash the service starts again by itself. In our trial that took 32 to 37
seconds. If it stays down, or if the machine has a new address, turn
cross-machine off, turn it on with the address it has now, and pair again.

### Turning it off

**`Floati recorded the stop. Removal is unfinished.`**

Run the same `disable` command again after a few seconds. A pairing window that is
still open can hold it up, so close that first.

If you turn a machine off while it is joining, the other one may already have saved
the pairing. `floati cross status` there lists it as a pair whose other side is
unknown, and prints the `floati cross unpair` command that removes it. Nothing can
be sent over that pair. <!-- OPUS-RULED 2026-12-27 -->

## Limits

- **macOS and Linux only.** Windows is not supported.
- **What has been tried.** Floati 0.3.0 has made the whole trip, from pairing to
  uninstall, between one Mac on macOS 27.3 and one Linux machine over a VPN. The
  Mac used its login Keychain. It asked and got its answers, also while its screen
  was locked. The Linux machine listened. It has also made the trip
  between two Linux installs.
- **A Mac that listens** has been reached only from the same Mac so far, on macOS
  26.6. On macOS 27.3 it listened, but the VPN in our trial let no other
  machine connect to it.
- **One folder per install.** An installed copy of Floati serves one folder across
  machines at a time.
- **A busy Mac can be slow to listen.** `cross enable` waits ten seconds for the
  listener. It can then say that the listener has not started, although it listens
  a few seconds later. `cross status` shows when it listens.
- **A changed address ends the arrangement.** The laptop keeps the address it
  paired with. Give the desk a fixed address or use its VPN address.
- **A pair fills up.** Each pair can keep 3.7 MB and 5,625 records of history here.
  `cross status` shows how full it is. `floati cross prune` moves finished history
  to a file you name.
- **Anyone who can reach the listening port** can make a pairing fail. From several
  addresses at once they can also keep your other machine from connecting; one
  address alone no longer can. They cannot read, change or send messages. On a
  network you share with strangers, listen on the address of a VPN.
  <!-- OPUS-RULED 2026-12-27 -->
- **Your own programs are trusted.** While your key store is unlocked, any program
  you run can read Floati's keys.
- **A name inside a message is a claim.** Floati verifies which machine a message came
  from. Which agent wrote it is what that machine says.
- **SSH.** The pairing commands also have options for a connection through SSH. This
  page does not cover them, and they were not part of the trial above.

Every command here is also described by `--help`, for example
`floati cross pair show --help`. Terms such as node and receipt are in the
[glossary](glossary.md).
