"""One local, qualified terminal route for attended pairing."""
from __future__ import annotations

from ipaddress import ip_address
from math import ceil
import os
import select
import signal
import termios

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


class TerminalSurface:
    def __init__(self, descriptor, qualify):
        self.descriptor = descriptor
        self.qualify = qualify
        self.route = os.fstat(descriptor)
        self._selection = None
        self._prompt = None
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
        self._selection = self._prompt = self._comparison = None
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
        self.require_selection(role, selection)
        allowlist, wake_list = sorted_grant(allowlist, wake_list)
        connection = _connection(role, selection, accepted_address)
        if role == "T" and selection["name"] == "direct":
            connection = connection.replace("Connecting to ", "Connected to ", 1)
        if role == "S" and selection["name"] == "direct" and accepted_address is None:
            raise _terminal_refusal()
        lines = [
            f"Screen tag (for finding this screen only — never type it): {tag}",
            connection,
            f'The other end calls itself "{peer_label}". Anyone can use that name.',
            "If you finish, the other machine can:",
            f"  Send messages here to: {_grant_line(allowlist)}",
            f"  Wake these nodes here: {_grant_line(wake_list)}",
            "",
        ]
        if role == "S":
            lines.extend((
                f"Step 1. On the other machine, type this 8-character code:   {code}",
                "Step 2. When that screen shows a 4-character code, bring it back here.",
            ))
            prompt = "4-character return code from Step 2:"
        else:
            lines.append("On the other machine you chose, find its 8-character code.")
            prompt = "8-character code from the other screen:"
        lines.extend((
            "",
            "These codes are public. What matters is which screen you read.",
            "Read the code there or ask someone looking at that screen.",
            "Do not use a code from a message, an agent or a program.",
            "",
            "One valid try. Your typing stays in this field and clears when you submit or stop.",
            "Ctrl-C stops here. This machine has not saved this pair.",
        ))
        try:
            columns, rows = os.get_terminal_size(self.descriptor)
        except OSError:
            raise _terminal_refusal() from None
        visible = "\n".join(lines).splitlines() + [prompt]
        visible[-3] = visible[-3].replace("One valid try.", "One valid try. 180 seconds left.")
        if len(visible) + 3 > rows or any(len(line) >= columns for line in visible):
            raise _terminal_refusal()
        self._prompt = prompt
        self._comparison = role, lines

    def read_code(self, deadline):
        prompt, self._prompt = self._prompt, None
        if prompt is None or self._comparison is None:
            raise _terminal_refusal()
        role, lines = self._comparison
        self._comparison = None
        self.require_current()
        fd = self.descriptor
        prior = termios.tcgetattr(fd)
        mode = list(prior)
        mode[3] = (prior[3] | termios.ISIG) & ~(termios.ICANON | termios.ECHO | termios.ECHONL)
        mode[6] = list(prior[6])
        mode[6][termios.VMIN], mode[6][termios.VTIME] = 1, 0
        termios.tcsetattr(fd, termios.TCSAFLUSH, mode)
        try:
            return self._comparison_entry(role, lines, prompt, deadline)
        finally:
            self._restore(prior)
            self.draw("\x1b[2J\x1b[H")

    def _comparison_entry(self, role, lines, prompt, deadline):
        candidate = bytearray()
        overflow = False
        remedy = ""
        while True:
            seconds = ceil(remaining(deadline))
            lines[-2] = (f"One valid try. {seconds} seconds left. "
                         "Your typing stays in this field and clears when you submit or stop.")
            visible = "".join(chr(byte) if 32 <= byte < 127 else "?" for byte in candidate)
            self.draw("\x1b[2J\x1b[H" + "\n".join([*lines, remedy, prompt, visible]))
            if not select.select([self.descriptor], [], [], min(1, remaining(deadline)))[0]:
                continue
            self.require_current()
            pressed = os.read(self.descriptor, 1)
            remaining(deadline)
            if pressed in (b"", b"\x04"):
                raise EOFError
            if pressed in (b"\n", b"\r"):
                if not overflow:
                    entry = candidate.decode("ascii", errors="replace")
                    if comparison_bytes(entry, role) is not None:
                        return entry
                candidate.clear()
                overflow = False
                remedy = "Enter the complete code using the characters shown on the other screen."
            elif pressed in (b"\x7f", b"\b") and candidate:
                candidate.pop()
            elif pressed == b"\x15":
                candidate.clear()
                overflow = False
            elif len(candidate) < 48:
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
