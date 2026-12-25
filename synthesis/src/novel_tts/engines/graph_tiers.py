"""Host-side CUDA Graph capacity selection; no CUDA synchronization required.

Positions are zero-based physical KV write positions (left padding is masked).
The full cache is shared. Only already-captured graphs are eligible.
"""

KV_TIERS = (256, 512, 768, 1024)


def select_capacity(max_position, available, full_capacity):
    """Return the smallest safe captured graph, including the full graph fallback."""
    position = max(0, int(max_position))
    full = int(full_capacity)
    if position >= full:
        raise ValueError(f"KV write position {position} exceeds full capacity {full}")
    return min((int(size) for size in available if position < int(size) <= full),
               default=full)


def planned_prefixes(full_capacity, prefill_width, max_new):
    """Capture only strict sub-capacity tiers a request can actually use."""
    need = int(prefill_width)
    ceiling = need + max(1, int(max_new)) - 1
    tiers = []
    for capacity in KV_TIERS:
        if capacity >= full_capacity or capacity <= need:
            continue
        tiers.append(capacity)
        if capacity > ceiling:
            break
    return tuple(tiers)


class LanePositions:
    """Conservative CPU mirror of slot ownership, updated at existing refill checks."""
    def __init__(self, width, prefill_width, limit):
        self.prefill_width = int(prefill_width)
        self.limit = int(limit)
        self.starts = [0] * int(width)
        self.live = [True] * int(width)

    def checkpoint(self, expired, replacements, frame):
        if len(expired) != len(self.live):
            raise ValueError("slot count changed")
        self.live = [not bool(done) for done in expired]
        for row in replacements:
            self.starts[row] = int(frame)
            self.live[row] = True

    def max_position(self, frame):
        frame = int(frame)
        return max((self.prefill_width + frame - start
                    for start, live in zip(self.starts, self.live)
                    if live and frame - start < self.limit), default=0)
