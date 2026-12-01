"""Test-only model: admission after verified media attribution, not a parser or recorder."""
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Fragment:
    run: str
    sequence: int
    generation: int
    # None is authoritative Unconfirmed, not a missing or unverified snapshot.
    airing: str | None  # Otherwise an independently validated SID+airing identity.
    aligned: bool = True  # Verified snapshot applies to this exact fragment.
    complete: bool = True
    decodable_video_start: bool = True
    airing_start: bool = False  # Exact airing boundary proved independently of sequence zero.


@dataclass
class Part:
    run: str
    airing: str
    partial_start: bool
    fragments: list[int] = field(default_factory=list)
    partial_end: bool = False


class RecordingModel:
    """One receiver process, with explicit accepted stream identity and full snapshots.

    Sequence zero starts a run, not an airing. The model assumes a dense
    generation counter that advances for each loss, recovery, and airing change.
    Caller reconciliation, not media bytes or HTTP now-playing, selects the run.
    Nothing here proves decoder or PTS
    alignment, durable checkpoints, or a wire/sidecar/CM integration.
    """

    def __init__(self):
        self.run = None
        self.retired = set()
        self.last = -1
        self.generation = -1
        self.airing = None
        self.waiting = False
        self.part = None
        self.finished = []
        self.missing_ranges = []
        self.skipped = []

    def begin(self, run, *, negotiated):
        if not negotiated or not run or run in self.retired:
            return False
        if self.run == run:  # A reconnect, not a new recorder.
            return True
        if self.run is not None:
            self.retired.add(self.run)
            self._lose()
        self.run, self.last, self.generation, self.airing = run, -1, -1, None
        return True

    def _close(self, *, partial):
        if self.part is not None:
            self.part.partial_end = partial
            self.finished.append(self.part)
            self.part = None

    def _lose(self):
        self._close(partial=True)
        self.waiting = True

    def _skip(self, fragment):
        self._lose()
        self.skipped.append((fragment.run, fragment.sequence))

    def consume(self, fragment):
        if self.run is None or fragment.run != self.run or fragment.sequence <= self.last:
            return  # Wrong session or already disposed; not evidence of a new loss.
        if not fragment.complete:
            # No durable disposition. A reconnect can retry the same sequence.
            self._lose()
            return
        if fragment.sequence != self.last + 1:
            self.missing_ranges.append((fragment.run, self.last + 1, fragment.sequence - 1))
            self._lose()
        self.last = fragment.sequence

        # An unaligned snapshot cannot advance or contradict the accepted generation.
        if not fragment.aligned or fragment.generation < 0 or fragment.generation < self.generation:
            self._skip(fragment)
            return
        if fragment.generation > self.generation:
            missed_transition = self.generation >= 0 and fragment.generation != self.generation + 1
            unexplained_change = self.airing is not None and self.airing == fragment.airing
            if missed_transition or unexplained_change:
                self._lose()
            self.generation, self.airing = fragment.generation, fragment.airing
        elif self.airing != fragment.airing:
            self.airing = None  # Conflicting snapshots poison this generation.
            self._skip(fragment)
            return

        if self.airing is None:
            self._skip(fragment)
            return
        if self.part is not None and self.part.airing != self.airing:
            self._close(partial=not fragment.airing_start)
        if self.part is None:
            if not fragment.decodable_video_start:
                self._skip(fragment)
                return
            self.part = Part(self.run, self.airing, partial_start=self.waiting or not fragment.airing_start)
        self.waiting = False
        self.part.fragments.append(fragment.sequence)

    def finish(self):
        # Test fixtures call this only for a normal, known terminal boundary.
        self._close(partial=False)

    def cm_inputs(self):
        # Conservative fixture eligibility; no inference about production CM.
        return [(p.run, tuple(p.fragments)) for p in self.finished if not (p.partial_start or p.partial_end)]
