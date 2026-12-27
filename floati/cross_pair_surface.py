"""One local, qualified terminal route for attended pairing."""
from __future__ import annotations

from ipaddress import ip_address
from math import ceil
import os
import re
import select
import signal
import termios

from .copy import register
from .cross_attended import _endpoint_address
from .cross_dial import selected_target, SshRelay, SshTarget
from .cross_lan_tls import remaining
from .cross_pair_codes import canonical, comparison_bytes, sorted_grant
from .errors import ProtocolRefusal
from .inbound_hold import _say


def _terminal_refusal():
    return ProtocolRefusal("cross_panel_unavailable", "Pairing requires the current qualified controlling terminal.",
                           remedy="Run pairing on a supported terminal outside an agent workspace.")


def _connection(role, selection, accepted=None):
    target = selected_target(selection, role)
    if isinstance(target, SshRelay):
        return "Connection through SSH. The other machine chooses its SSH settings."
    if isinstance(target, SshTarget):
        if target.alias is None:
            return "SSH connection: strict."
        return f'SSH connection: your configuration for the alias "{target.alias}".'
    if role == "S" and accepted is not None:
        host, port, _ = _endpoint_address(accepted, bound=True)
        address = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        return f"This machine accepted the connection at {address}.\nConnection: direct (no SSH)."
    if role == "S":
        return f'Show at {selection["address"]}.\nConnection: direct (no SSH).'
    return f'Connecting to {selection["address"]}.\nConnection: direct (no SSH).'


def _grant_line(nodes):
    return ", ".join(f'"{node}"' for node in nodes) if nodes else "none"


class EntryTimeout(TimeoutError):
    def __init__(self, started):
        self.started = started


class ComparisonSizeRefusal(ProtocolRefusal):
    """Only a measured local comparison failure can supply this cause."""


class GrantSizeRefusal(ComparisonSizeRefusal):
    """A complete local access row would wrap."""


_CORRECTION = ("Enter the {length}-character code from the other screen. Use digits 0–9 or letters A–Z except U. "
               "Uppercase and lowercase both work. Spaces and hyphens are ignored. O counts as 0, and I or L as 1. "
               "That entry did not use your try.")
_WRONG_CODE = register("cross.pair.wrong_code", "If the other machine says that the code was wrong, press Ctrl-C here "
                       "and start again.", "cross pair show, while it waits for the code; OPUS-RULED 2026-12-24")
_FIELD_LIMIT = 48


def _cells(line):
    # The only non-ASCII characters in these blocks are ambiguous-width dashes.
    return len(line) + line.count("–") + line.count("—")


def _flow(prose, columns):
    """Break approved prose only at spaces. Keep negations together."""
    rows = []
    for word in re.findall(r"Do not use|did not use|[^ ]+", prose):
        if not rows or _cells(rows[-1]) + 1 + _cells(word) >= columns:
            rows.append(word)
        else:
            rows[-1] += " " + word
    return rows


def _physical_rows(text, columns):
    """Printable ASCII occupies one cell. Allow two for every uncertain glyph
    and a spare cell at the margin when a wide glyph would straddle a wrap.
    """
    if text.isascii():
        return max(1, ceil(len(text) / columns))
    cells = sum(1 if ch.isascii() else 2 for ch in text)
    return max(1, ceil(cells / max(1, columns - 1)))


# DRAFT-OPUS 2026-12-22. Each candidate is complete, including its commands.
def _short_results(result, label, lines, size_failure):
    state = result.state
    pid = result.pair_id or result.verified_pair_id
    identity = [f"Pair ID: {pid}"] if pid else []
    direction = (["You can send only while the other machine is connected here."]
                 if result.only_receives_from is not None else [])
    local = [f'Paired here with "{label}".']
    status = next((line.strip() for line in lines if line.startswith("  floati cross status --root ")), None)
    check = ["To check this folder", status] if status else []
    if state == "unconfirmed":
        reply = ("No reply was saved here." if result.verified_final == "T" else "No reply came back.")
        opening = local + identity + [reply + " The other machine may have saved this pair."] + direction
        brief = ["Paired here. The other side is unknown."] + identity + direction
        decisions = ["Check the other screen for this attempt.",
                     '"Paired here" with this ID means you can keep the pair.',
                     '"Nothing was paired here" means remove this pair here before trying again.']
        pwd = 'floati cross status --root "$PWD"'
        other = ["If unsure, run this on the other machine in its enabled Floati folder.", pwd,
                 "Without a match, its result is unknown. You can remove this pair here."]
        short = ["Check both screens for this ID. If unsure, you can remove this pair here."]
        if result.remedy and result.remedy.isprintable():
            remove = ["To remove this pair here", result.remedy]
            extra = (["To send from here at any time, pair once more with the other machine showing "
                      "the code, and give that pair its own label."] if direction else [])
            yield opening + extra + decisions + other + remove + check
            yield opening + decisions + other + remove + check
            yield opening + decisions + other + remove
            for advice in (decisions + other, decisions, short):
                for head in (opening, brief):
                    yield head + advice + [result.remedy] + check
            for advice in (decisions, short):
                for head in (opening, brief):
                    yield head + advice + [result.remedy]
        step = ["Check this ID on both machines before trying again."]
        folder = ["In this same Floati folder, check what was saved here.", pwd]
        for recovery in (check, folder, ["In a larger terminal, check status in this same Floati folder."]):
            if recovery:
                for head in (opening, brief):
                    yield head + step + recovery + ["On the other machine, check its own Floati folder too."]
                    yield head + step + recovery
        yield brief + step
        yield opening
        yield brief
        yield brief[:1] + identity
        yield brief[:1]
        yield ["Paired here. Peer unknown."]
    elif state in ("seen", "reported"):
        for head in (local, ["Paired here."]):
            yield head + lines[1:3] + identity + direction
            yield head + identity + direction
        yield ["Paired here."] + identity
        yield ["Paired here."]
    elif state == "absent":
        if result.advisory:
            yield ["Nothing was paired here. The other machine may have paired alone."]
            yield ["Not paired here. Peer may be paired."]
        elif result.verified_final == "S":
            saved = ["Nothing was paired here. The other machine said it saved its side."]
            yield saved + identity
            yield saved
            yield ["Not paired here. Peer may be paired."]
        else:
            yield ["Nothing was paired here."]
    else:
        unknown = ["Floati cannot tell whether this machine saved the pairing."]
        detail = [size_failure[0]] if size_failure else []
        testimony = {"S": ["The other machine said it saved its side."],
                     "T": ["Floati cannot tell whether the answer was saved here."]}.get(result.verified_final, [])
        yield detail + unknown + testimony + identity + check
        yield detail + unknown + testimony + identity
        yield detail + unknown + identity
        yield unknown + identity
        yield unknown
        yield ["Pairing here is uncertain."]


class TerminalSurface:
    def __init__(self, descriptor, qualify):
        self.descriptor = descriptor
        self.qualify = qualify
        self.route = os.fstat(descriptor)
        self._selection = None
        self._comparison = None

    def require_current(self):
        fd = self.descriptor
        try:
            now = os.fstat(fd)
            if ((now.st_dev, now.st_ino, now.st_rdev) == (self.route.st_dev, self.route.st_ino, self.route.st_rdev)
                and os.isatty(fd) and os.tcgetpgrp(fd) == os.getpgrp() and self.qualify() is True):
                return
        except OSError:
            pass
        raise _terminal_refusal()

    @property
    def isolated(self):
        self.require_current()
        return True

    def clear(self):
        self.require_current()
        self._selection = self._comparison = None
        termios.tcflush(self.descriptor, termios.TCIFLUSH)
        self.draw("\x1b[2J\x1b[H")

    def draw(self, display):
        self.require_current()
        _say(self.descriptor, display + "\n")

    def _entry(self, prompt, deadline):
        self.require_current()
        remaining(deadline)
        fd = self.descriptor
        prior = termios.tcgetattr(fd)
        no_echo = list(prior)
        no_echo[3] = (prior[3] | termios.ICANON | termios.ISIG) & ~(termios.ECHO | termios.ECHONL)
        termios.tcsetattr(fd, termios.TCSAFLUSH, no_echo)
        try:
            self.draw(prompt)
            if not select.select([fd], [], [], remaining(deadline))[0]:
                raise TimeoutError
            self.require_current()
            value = os.read(fd, 128)
            remaining(deadline)
            if not value:
                raise EOFError
            if not value.endswith(b"\n"):
                raise _terminal_refusal()
            return value[:-1].decode("ascii", errors="replace")
        finally:
            self._restore(prior)

    def confirm_transport(self, role, selection, deadline):
        self._selection = None
        description = _connection(role, selection)
        if role == "T" and selection["name"] == "ssh":
            description += f'\nRemote Floati launcher: {selection["launcher"]}'
            if selection["mode"] == "strict":
                description += f'\nSSH target: {selection["user"]}@{selection["host"]}:{selection["port"]}'
            else:
                description += "\nThis alias can run the helpers and options in your SSH configuration."
            description += "\nThe pairing exchange before Floati checks both keys is public."
        if self._entry(f"{description}\nPress Enter to use this route. Ctrl-C stops this attempt.", deadline) != "":
            return False
        self._selection = role, canonical(selection)
        return True

    def require_selection(self, role, selection):
        self.require_current()
        if self._selection != (role, canonical(selection)):
            raise _terminal_refusal()

    def show_wait(self, bound, deadline):
        seconds = ceil(remaining(deadline))
        countdown = f"Waiting for the other machine. {seconds} seconds left to connect."
        instruction = "Floati has no address here to put in the other machine’s join command."
        if bound is None:
            instruction = (
                "On the other machine, use your own terminal outside any folder assigned to an agent. "
                "Choose your SSH settings there and give --root the full path to that machine’s enabled "
                "Floati folder. For help:\n  floati cross pair join --help"
            )
        else:
            host, port = bound[:2]
            address = ip_address(host)
            if address.is_loopback:
                instruction = (
                    "This address leads back to the machine using it. To pair across machines, stop here "
                    "and start again with this machine’s LAN or VPN address, or choose SSH."
                )
            elif not address.is_unspecified and not address.is_link_local and not getattr(address, "scope_id", None):
                destination = f"[{host}]:{port}" if address.version == 6 else f"{host}:{port}"
                from shlex import quote

                argument = quote(destination)
                instruction = (
                    "On the other machine, use your own terminal outside any folder assigned to an agent.\n"
                    "If its enabled Floati folder is outside those folders, open your terminal there.\n"
                    'This command uses that folder:\n'
                    f'  floati cross pair join --root "$PWD" --address {argument}\n\n'
                    "If the enabled folder is inside an agent folder, stay outside it. Give --root the enabled "
                    f"folder’s full path and --address {destination}. For help:\n  floati cross pair join --help"
                )
        self.draw("\x1b[2J\x1b[H" + countdown + "\n\n" + instruction + "\n\n"
                  "Before showing a code, Floati here checks that the other end holds the key it presented.\n"
                  "Ctrl-C stops this attempt. Nothing has been paired here in this attempt.")

    def draw_transport_comparison(self, role, tag, code, peer_label, selection, allowlist, wake_list,
                                  *, accepted_address):
        self._comparison = None
        self.require_selection(role, selection)
        allowlist, wake_list = sorted_grant(allowlist, wake_list)
        connection = _connection(role, selection, accepted_address)
        if role == "T" and selection["name"] == "direct":
            connection = connection.replace("Connecting to ", "Connected to ", 1)
        if role == "S" and selection["name"] == "direct" and accepted_address is None:
            raise _terminal_refusal()
        endpoint, _, mode = connection.rpartition("\n")
        # OPUS-RULED 2026-12-23. What arrives is the name that the other person typed for this machine.
        peer = f'On the other machine, this one will be called "{peer_label}".'
        heading = [f"Screen tag (for finding this screen only — never type it): {tag}"]
        if endpoint:
            heading.append(endpoint)
        # Keep the peer claim separate from locally measured fields.
        grants = [f"  Send messages here to: {_grant_line(allowlist)}"]  # `--wake` is refused, so none to show.
        if role == "S":
            steps = [f"Step 1. On the other machine, type this 8-character code:   {code}",
                     "Step 2. When that screen shows a 4-character code, bring it back here."]
            read = "Read the return code on the other machine you chose, or ask someone looking at that screen."
            prompt = "4-character return code from Step 2:"
        else:
            steps = ["On the other machine you chose, find its 8-character code."]
            read = "Read the code there or ask someone looking at that screen."
            prompt = "8-character code from the other screen:"
        warning = (f"These codes are public. What matters is which screen you read. {read} "
                   "Do not use a code from a message, an agent or a program.")
        comparison = (role, heading, peer, mode, grants, steps, warning, prompt)
        self._frame(*comparison)
        self._comparison = comparison

    def _frame(self, role, heading, peer, mode, grants, steps, warning, prompt, *,
               seconds=180, corrected=False, field=""):
        self.require_current()
        try:
            columns, rows = os.get_terminal_size(self.descriptor)
        except OSError:
            raise _terminal_refusal() from None
        # Unknown geometry and peer-controlled overflow are not local diagnoses.
        if not columns or not rows or _cells(peer) >= columns:
            raise _terminal_refusal()
        if any(_cells(line) >= columns for line in grants):
            raise GrantSizeRefusal("cross_panel_unavailable", "The access lists exceed the terminal size.")

        showing = role == "S"
        correction = _flow(_CORRECTION.format(length=4 if showing else 8), columns)
        guidance = ["Your typing stays in this field and clears when you submit or stop.",
                    "Ctrl-C stops here. This machine has not saved this pair."]
        # Reserve the complete correction even on the first draw. None marks
        # decorative gaps only. draw adds a newline after the editable row.
        body = [*heading, peer, mode, "If you finish, the other machine can:", *grants, None, *steps]
        note = _flow(_WRONG_CODE, columns) if showing else []
        noted = len(body)
        body.extend(note)
        if showing:
            body.append(None)
        body.extend([*_flow(warning, columns), None])
        countdown = "One valid try. {} seconds left."
        reserve = [countdown.format(180), *guidance, *correction, prompt, " " * _FIELD_LIMIT]
        if len([line for line in body if line is not None]) + len(reserve) + 1 > rows:
            del body[noted:noted + len(note)]  # A small terminal keeps the code and its field.
        while len(body) + len(reserve) + 1 > rows and None in body:
            body.remove(None)
        lines = [line or "" for line in body]
        if (len(lines) + len(reserve) + 1 > rows
                or any(_cells(line) >= columns for line in lines + reserve)):
            raise ComparisonSizeRefusal("cross_panel_unavailable", "The comparison exceeds the terminal size.")
        lines.extend([countdown.format(seconds), *guidance])
        if corrected:
            lines.extend(correction)
        return "\n".join([*lines, prompt, field])

    def draw_opening_refusal(self, refusal):
        self.require_current()
        try:
            columns, rows = os.get_terminal_size(self.descriptor)
        except OSError:
            columns = rows = 0
        if not columns or not rows:
            return self._show([refusal.detail])

        available = rows - 1
        lines = [refusal.detail, *refusal.remedy.split("\n")]
        if sum(_physical_rows(line, columns) for line in lines) <= available:
            return self._show(lines)
        # Never leave the command introduction without its command.
        if _physical_rows(refusal.detail, columns) <= available:
            return self._show([refusal.detail])
        if refusal.code == "cross_pair_label_in_use":
            short = "This label already belongs to an active pair."
            if _physical_rows(short, columns) <= available:
                return self._show([short])

    def draw_result(self, lines, result, size_failure, label):
        self.require_current()
        state = result.state
        try:
            columns, rows = os.get_terminal_size(self.descriptor)
        except OSError:
            columns = rows = 0
        if not columns or not rows:
            # Without geometry never attempt a command, even a relative one.
            for minimal in _short_results(result, label, lines, size_failure):
                if len(minimal) == 1:
                    return self._show(minimal)
            return

        # The initial blank can scroll away. The trailing cursor cannot.
        available = rows - 1
        if available <= 0:
            return

        def fits(block):
            return sum(_physical_rows(line, columns) for line in block) <= available

        if state == "unconfirmed":
            # Keep command spans intact. Flow the comparison advice as one
            # paragraph instead of wrapping each indented alternative twice.
            compact = []
            for line in lines:
                if line.startswith("  ") and not line.lstrip().startswith("floati "):
                    compact[-1] += " " + line.strip()
                elif line:
                    compact.append(line)
            lines = [row for line in compact for row in (
                _flow(line, columns + 1) if len(line) > columns and not line.startswith("  ") else [line])]
        if size_failure and state in {"absent", "unknown"}:
            detail, retry = size_failure
            explained = [detail, *lines, retry] if state == "absent" else [detail, *lines]
            # An oversized unknown explanation still needs the measured compact variants.
            if state == "unknown" or fits(explained):
                lines = explained
        if (result.cause == "cross_transport_ssh_failed" and result.advisory == "absent_after_return_shown"
                and not fits(lines)):
            from .cross_pair import _CHECK_ATTEMPT
            lines = [f"{result.message} The other machine may have paired alone. {_CHECK_ATTEMPT}"]
        if not fits(lines):
            lines = next((block for block in _short_results(result, label, lines, size_failure)
                          if fits(block)), [])
        if lines:
            self._show(lines)

    def _show(self, lines):
        """The result or the refusal of this attempt. The command then prints nothing more on a terminal."""
        from .cross_pair_adapter import result_shown

        self.draw("\n".join(lines))
        result_shown()

    def read_code(self, deadline):
        comparison, self._comparison = self._comparison, None
        if comparison is None:
            raise _terminal_refusal()
        self.require_current()
        fd = self.descriptor
        prior = termios.tcgetattr(fd)
        mode = list(prior)
        mode[3] = (prior[3] | termios.ISIG) & ~(termios.ICANON | termios.ECHO | termios.ECHONL)
        mode[6] = list(prior[6])
        mode[6][termios.VMIN], mode[6][termios.VTIME] = 1, 0
        termios.tcsetattr(fd, termios.TCSAFLUSH, mode)
        try:
            return self._comparison_entry(comparison, deadline)
        finally:
            self._restore(prior)
            self.draw("\x1b[2J\x1b[H")

    def _comparison_entry(self, comparison, deadline):
        role = comparison[0]
        candidate = bytearray()
        overflow = False
        corrected = False
        started = False

        def time_left():
            try:
                return remaining(deadline)
            except TimeoutError:
                raise EntryTimeout(started) from None

        while True:
            seconds = ceil(time_left())
            visible = "".join(chr(byte) if 32 <= byte < 127 else "?" for byte in candidate)
            frame = self._frame(*comparison, seconds=seconds, corrected=corrected, field=visible)
            self.draw("\x1b[2J\x1b[H" + frame)
            if not select.select([self.descriptor], [], [], min(1, time_left()))[0]:
                continue
            self._frame(*comparison)
            pressed = os.read(self.descriptor, 1)
            started = started or bool(pressed)
            time_left()
            if pressed in (b"", b"\x04"):
                raise EOFError
            if pressed in (b"\n", b"\r"):
                if not overflow:
                    entry = candidate.decode("ascii", errors="replace")
                    if comparison_bytes(entry, role) is not None:
                        return entry
                candidate.clear()
                overflow = False
                corrected = True
            elif pressed in (b"\x7f", b"\b") and candidate:
                candidate.pop()
            elif pressed == b"\x15":
                candidate.clear()
                overflow = False
            elif len(candidate) < _FIELD_LIMIT:
                candidate.extend(pressed)
            else:
                overflow = True

    def _restore(self, prior):
        fd = self.descriptor
        now = os.fstat(fd)
        if (now.st_dev, now.st_ino, now.st_rdev) == (self.route.st_dev, self.route.st_ino, self.route.st_rdev):
            blocked = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTTOU})
            try:
                termios.tcsetattr(fd, termios.TCSAFLUSH, prior)
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, blocked)

    def return_panel(self, tag, code, deadline):
        seconds = ceil(remaining(deadline))
        return (
            f"Screen tag (for finding this screen only — never type it): {tag}\n"
            "The 8-character code matched.\n"
            f"Type this 4-character code on the other machine:   {code}\n\n"
            f"Keep this window open. This machine will wait up to {seconds} more seconds for the reply.\n"
            "If Floati verifies the reply, it will try to save this pair here.\n"
            "Ctrl-C stops here. The other machine may still pair alone.\n"
            "If only the other machine saves this pair, use the unpair command on its result screen."
        )

    def saving(self, role):
        first = ("That code matches." if role == "S" else "The other machine replied.")
        self.draw("\x1b[2J\x1b[H" + first + " Saving the pairing on this machine.\n"
                  "Keep this window open.\nCtrl-C stops waiting. A save already started may still finish.")

    def saved_wait(self):
        self.draw("Saved here. Waiting up to 10 seconds for the other machine.\n"
                  "Ctrl-C stops waiting. A save already started may still finish.")
