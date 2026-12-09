"""Record classmethod writes confirmed by CPython instruction events."""

from __future__ import annotations

import dis
import os
import sys
from collections.abc import Iterable
from itertools import pairwise
from types import CodeType, FrameType

from ._static import ClassInfo, ClassWrite

_EVENTS = sys.monitoring.events
_EXCEPTION_EVENTS = (_EVENTS.RAISE, _EVENTS.RERAISE, _EVENTS.EXCEPTION_HANDLED, _EVENTS.PY_UNWIND)
InstructionSite = tuple[int, str, bool]


class ClassWriteMonitor:
    """Own the instruction callbacks and evidence for classmethod assignments."""

    def __init__(self, definitions: Iterable[ClassInfo]) -> None:
        """Index potential write sites from the static analysis."""
        self._writers = {
            (info.file, method): (info, writes)
            for info in definitions
            for method, writes in info.class_writes.items()
        }
        self._writer_names = {method for _, method in self._writers}
        self._writer_code: dict[int, tuple[CodeType, ClassInfo, dict[int, InstructionSite], set[int]]] = {}
        self._pending_writes: dict[FrameType, tuple[int, type, ClassInfo, str]] = {}
        self.completed_writes: dict[tuple[type, str, str, str], tuple[ClassInfo, str]] = {}
        self._tool_id: int | None = None

    @property
    def has_candidates(self) -> bool:
        """Return whether any classmethod writes need monitoring."""
        return bool(self._writers)

    def start(self, tool_id: int) -> int:
        """Register the callbacks and return the global event mask they need."""
        if not self.has_candidates:
            return 0
        self._tool_id = tool_id
        sys.monitoring.register_callback(tool_id, _EVENTS.INSTRUCTION, self._on_instruction)
        sys.monitoring.register_callback(tool_id, _EVENTS.PY_START, self._on_writer_start)
        events = _EVENTS.PY_START
        for event in _EXCEPTION_EVENTS:
            sys.monitoring.register_callback(tool_id, event, self._on_writer_exception)
            events |= event
        return events

    def stop(self, tool_id: int) -> None:
        """Remove writer callbacks and release frames with unconfirmed writes."""
        if self._tool_id is None:
            return
        for code, _, _, _ in self._writer_code.values():
            sys.monitoring.set_local_events(tool_id, code, 0)
        for event in (_EVENTS.INSTRUCTION, _EVENTS.PY_START, *_EXCEPTION_EVENTS):
            sys.monitoring.register_callback(tool_id, event, None)
        self._pending_writes.clear()
        self._tool_id = None

    def observe_setattr(self, code: CodeType, offset: int, receiver: object) -> None:
        """Arm a write when the tracker sees a call to the actual setattr builtin."""
        if id(code) in self._writer_code:
            _, info, offsets, _ = self._writer_code[id(code)]
            site = offsets.get(offset)
            if site is not None and site[2]:
                self._arm_write(sys._getframe(2), info, site, receiver)

    def _watch_writer(self, code: CodeType) -> None:
        """Enable instruction events for a code object with known write sites."""
        if code.co_qualname not in self._writer_names or id(code) in self._writer_code:
            return
        writer = self._writers.get((os.path.abspath(code.co_filename), code.co_qualname))
        if writer is None or self._tool_id is None:
            return
        info, writes = writer
        offsets = self._write_offsets(code, writes)
        self._writer_code[id(code)] = (code, info, offsets, {site[0] for site in offsets.values()})
        if offsets:
            sys.monitoring.set_local_events(self._tool_id, code, _EVENTS.INSTRUCTION)

    @staticmethod
    def _write_offsets(code: CodeType, writes: list[ClassWrite]) -> dict[int, InstructionSite]:
        """Map source assignment positions to bytecode offsets and their successors."""
        sites = {(line, col): (name, call) for line, col, name, call in writes}
        offsets = {}
        for instruction, following in pairwise(dis.get_instructions(code)):
            position = instruction.positions
            site = sites.get((position.lineno, position.col_offset)) if position else None
            if site is None:
                continue
            name, call = site
            if ((call and instruction.opname.startswith("CALL"))
                    or (not call and instruction.opname == "STORE_ATTR"
                        and instruction.argval == name)):
                offsets[instruction.offset] = (following.offset, name, call)
        return offsets

    def _arm_write(self, frame: FrameType, info: ClassInfo, site: InstructionSite, target: object) -> None:
        """Remember a pending write until the same frame reaches its successor instruction."""
        following, name, _ = site
        if isinstance(target, type):
            self._pending_writes[frame] = (following, target, info, name)

    def _on_instruction(self, code: CodeType, offset: int) -> object:
        """Confirm a completed write and arm any new store at this offset."""
        _, info, offsets, successors = self._writer_code[id(code)]
        if offset not in offsets and offset not in successors:
            return sys.monitoring.DISABLE
        frame = sys._getframe(1)
        pending = self._pending_writes.pop(frame, None)
        if pending is not None and pending[0] == offset:
            _, target, owner, name = pending
            self.completed_writes[target, owner.file, owner.qualname, name] = (owner, name)
        site = offsets.get(offset)
        if site is not None and not site[2]:
            self._arm_write(frame, info, site, frame.f_locals.get(code.co_varnames[0]))

    def _on_writer_start(self, code: CodeType, offset: int) -> object:
        """Enable local monitoring when a candidate writer starts executing."""
        self._watch_writer(code)
        return sys.monitoring.DISABLE

    def _on_writer_exception(self, code: CodeType, offset: int, exception: BaseException) -> None:
        """Drop unconfirmed evidence from a frame that raised or handled an exception."""
        if id(code) in self._writer_code:
            self._pending_writes.pop(sys._getframe(1), None)

