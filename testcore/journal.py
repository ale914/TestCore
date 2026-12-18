# Copyright (c) 2026 Alessandro Ricco
# Licensed under the GNU Affero General Public License v3.0 (AGPL-3.0)
# See LICENSE file for details.

"""The journal: what was done on the bench, one line per entry.

Every command with who sent it and how it ended, and what the server did on
its own (bench lost, guard trip, instrument in FAULT, start and stop), with
author "server".

The last entries are kept in memory (JOURNAL). With --journal-file the same
lines are also appended to a file, each one as soon as it is recorded: after
a night gone wrong the file is the witness, also if the server was killed.
"""

from __future__ import annotations

import logging
import os
import time
from collections import deque
from dataclasses import dataclass

logger = logging.getLogger(__name__)

SERVER = "server"            # author of the entries that are not commands


def _clock(ts: float) -> str:
    """Local date and time with milliseconds: 2026-12-09 03:11:58.402"""
    seconds, millis = divmod(int(round(ts * 1000)), 1000)
    return (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(seconds))
            + f".{millis:03d}")


@dataclass
class JournalEntry:
    """One line of the journal."""
    timestamp: float
    session_id: int
    client_name: str
    command: str     # the command line, or the text of a fact of the server
    status: str      # "ok", the text of the error, or "" for a fact

    def _text(self) -> str:
        name = self.client_name or f"session:{self.session_id}"
        if not self.status:
            return f"[{name}] {self.command}"
        return f"[{name}] {self.command} -> {self.status}"

    def to_str(self) -> str:
        """The line as JOURNAL returns it and as the file holds it."""
        return f"{_clock(self.timestamp)} {self._text()}"

    def to_str_rel(self, prev_ts: float) -> str:
        """The line with the time elapsed since the previous entry."""
        return f"+{self.timestamp - prev_ts:.6f} {self._text()}"


class Journal:
    """The last entries in memory and, if asked, every entry on file.

    Used from the asyncio loop only, like the KV store.
    """

    # Commands left out: they say nothing about the bench
    _EXCLUDED: frozenset[str] = frozenset({"PING", "JOURNAL", "COMMAND"})

    # A command longer than this is cut (a KSET can carry a megabyte)
    TEXT_MAX = 1000

    # The file never grows past this: it must open in any text editor.
    # At the limit it is renamed to "<file>.1", replacing the one before
    FILE_MAX_BYTES = 5 * 1024 * 1024

    def __init__(self, maxlen: int = 1000):
        self._entries: deque[JournalEntry] = deque(maxlen=maxlen)
        self._maxlen = maxlen

        self.file_path: str | None = None    # None: no file was asked for
        self.file_error: str | None = None   # why the file is not as it should be
        self.file_lost = 0                   # lines not written since the start
        self._file = None
        self._file_size = 0
        self._missing = 0                    # lines not written since the last good one

    @property
    def maxlen(self) -> int:
        return self._maxlen

    # -- recording -------------------------------------------------------

    def record(self, session_id: int, client_name: str,
               command: list[str], status: str) -> None:
        """Record a command: status is "ok" or the text of the error."""
        cmd_name = command[0].upper() if command else ""
        if cmd_name in self._EXCLUDED:
            return
        self._append(JournalEntry(
            timestamp=time.time(),
            session_id=session_id,
            client_name=client_name or "",
            command=self._one_line(" ".join(command), self.TEXT_MAX),
            status=self._one_line(status, self.TEXT_MAX),
        ))

    def fact(self, text: str) -> None:
        """Record something the server did on its own."""
        self._append(self._fact(text))

    def _fact(self, text: str) -> JournalEntry:
        return JournalEntry(time.time(), 0, SERVER,
                            self._one_line(text, self.TEXT_MAX), "")

    @staticmethod
    def _one_line(text: str, limit: int) -> str:
        text = text.replace("\r", "\\r").replace("\n", "\\n")
        if len(text) > limit:
            text = f"{text[:limit]} …({len(text) - limit} more characters)"
        return text

    def _append(self, entry: JournalEntry) -> None:
        self._entries.append(entry)
        if self.file_path is None:
            return
        if self._write(entry):
            if self._missing:
                # Back after a failure: say how much is not in the file
                note = self._fact(
                    f"JOURNAL FILE written again: {self._missing} lines missing")
                self._missing = 0
                self._entries.append(note)
                self._write(note)
        elif self._missing == 1:
            # In memory only: the file is what is not working
            self._entries.append(self._fact(
                f"JOURNAL FILE not written: {self.file_error}"))

    # -- the file --------------------------------------------------------

    def open_file(self, path: str) -> None:
        """Append every entry to this file from now on.

        Raises OSError if the file cannot be opened: the caller asked for a
        witness and must know at once that there is none.
        """
        self.close_file()
        self._open(path)
        self.file_path = path
        self.file_error = None
        self.file_lost = 0
        self._missing = 0

    def close_file(self) -> None:
        self._close()
        self.file_path = None

    def _open(self, path: str) -> None:
        # Unbuffered: a line is handed to the operating system as soon as it
        # is recorded, so a server that dies loses at most the line in progress
        self._file = open(path, "ab", buffering=0)
        self._file_size = os.path.getsize(path)

    def _close(self) -> None:
        if self._file is not None:
            try:
                self._file.close()
            except OSError:
                pass
            self._file = None

    def _write(self, entry: JournalEntry) -> bool:
        """Append one line to the file. Never raises: a disk that fails must
        not stop a command. Returns False if the line was not written."""
        data = (entry.to_str() + os.linesep).encode("utf-8")
        problem = None
        try:
            if self._file is None:
                self._open(self.file_path)
            if self._file_size and self._file_size + len(data) > self.FILE_MAX_BYTES:
                problem = self._new_file()
            self._file.write(data)
            self._file_size += len(data)
        except OSError as e:
            self._close()
            self.file_lost += 1
            self._missing += 1
            problem = f"{e} (since {time.strftime('%H:%M:%S')})" \
                if self._missing == 1 else self.file_error
            written = False
        else:
            written = True
        if problem and problem != self.file_error:
            logger.error(f"Journal file {self.file_path}: {problem}")
        self.file_error = problem
        return written

    def _new_file(self) -> str | None:
        """The file is full: keep it as "<file>.1" and start a new one.

        If it cannot be renamed (open in another program) the lines go on in
        the same file and this is tried again at the next line. Returns the
        problem, or None.
        """
        self._close()
        problem = None
        try:
            os.replace(self.file_path, self.file_path + ".1")
        except OSError as e:
            problem = f"cannot start a new file: {e}"
        self._open(self.file_path)
        return problem

    # -- reading ---------------------------------------------------------

    def tail(self, count: int = 10) -> list[JournalEntry]:
        """Return last N entries (tail -n N)."""
        if count >= len(self._entries):
            return list(self._entries)
        return list(self._entries)[-count:]

    def head(self, offset: int, count: int | None = None) -> list[JournalEntry]:
        """Return entries from offset (tail -n +N style, 0-based).

        offset: 0-based start position
        count: max entries to return (None = all from offset)
        """
        entries = list(self._entries)
        if offset >= len(entries):
            return []
        result = entries[offset:]
        if count is not None:
            result = result[:count]
        return result

    def all(self) -> list[JournalEntry]:
        """Return all entries."""
        return list(self._entries)

    def clear(self) -> int:
        """Clear the entries in memory (the file is not touched)."""
        count = len(self._entries)
        self._entries.clear()
        return count

    def __len__(self) -> int:
        return len(self._entries)


# Global journal instance
_journal: Journal | None = None


def get_journal(maxlen: int = 1000) -> Journal:
    """Get global journal instance."""
    global _journal
    if _journal is None:
        _journal = Journal(maxlen=maxlen)
    return _journal
