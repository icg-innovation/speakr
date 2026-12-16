"""Optional, per-meeting display names from timed active-speaker indicators."""
from bisect import bisect_right
from collections import Counter, defaultdict, OrderedDict
import json
import math
import re
from threading import Lock, Timer

from src.utils.speaker_labels import is_real_speaker_name

# In-process handoff between fetch and transcription. Never retain a roster in the DB.
_pending = OrderedDict()
_lock = Lock()


def _key(recording):
    return recording.id, recording.user_id, recording.created_at


def remember(recording, adapter, handle):
    fetch = getattr(adapter, 'speaker_activity', None)
    if not fetch:
        return
    spans = fetch(handle)
    if not spans or len(spans) > 10000:
        return
    key = _key(recording)

    def expire():
        with _lock:
            if key in _pending and _pending[key][0] is timer:
                del _pending[key]

    timer = Timer(6 * 3600, expire)
    timer.daemon = True
    with _lock:
        if key in _pending:
            _pending.pop(key)[0].cancel()
        if len(_pending) >= 32:
            _pending.popitem(last=False)[1][0].cancel()
        _pending[key] = timer, spans
        timer.start()


def safe_name(name):
    return (isinstance(name, str) and 1 < len(name) <= 80 and name.isprintable()
            and is_real_speaker_name(name) and re.fullmatch(r"[\w .’'()\-]+", name)
            and any(c.isalpha() for c in name))


def match(segments, spans):
    """Count only exclusive activity, requiring sustained, dominant agreement per label."""
    if not isinstance(segments, list) or not spans:
        return {}
    ends = []
    for start, end, name in spans:
        if not (math.isfinite(end) and 0 <= start < end and safe_name(name)
                and (not ends or start >= ends[-1])):
            return {}
        ends.append(end)
    totals = Counter()
    evidence = defaultdict(Counter)
    bounds = {}
    for segment in segments:
        label = segment['speaker']
        if not re.fullmatch(r'SPEAKER_\d+', label):
            continue
        start, end = segment['start_time'], segment['end_time']
        if not (0 <= start < end and math.isfinite(end)):
            return {}
        first, last = bounds.get(label, (start, start))
        if start < last:
            return {}
        bounds[label] = first, end
        totals[label] += end - start
        for i in range(bisect_right(ends, start), len(spans)):
            left, right, name = spans[i]
            if left >= end:
                break
            evidence[label][name] += min(end, right) - max(start, left)
    result = {}
    for label, counts in evidence.items():
        (name, seconds), *rest = counts.most_common()
        if (seconds >= 3 and seconds >= .75 * totals[label]
                and (not rest or rest[0][1] < .15 * totals[label])):
            result[label] = name
    # A diarizer may allocate fresh labels in later chunks. Reject competing
    # labels for the same person in overlapping time ranges.
    conflicts = set()
    for label, name in result.items():
        for other in result:
            if (other != label and result[other] == name
                    and bounds[label][0] < bounds[other][1] and bounds[other][0] < bounds[label][1]):
                conflicts.update((label, other))
    return {k: v for k, v in result.items() if k not in conflicts}


def apply(recording):
    with _lock:
        item = _pending.pop(_key(recording), None)
    if not item:
        return False
    timer, spans = item
    timer.cancel()
    segments = json.loads(recording.transcription)
    mapping = match(segments, spans)
    if not mapping:
        return False
    from src.services.speaker import participants_from_segments
    for segment in segments:
        if segment['speaker'] in mapping:
            segment['speaker'] = mapping[segment['speaker']]
    participants = participants_from_segments(segments)
    recording.transcription = json.dumps(segments, ensure_ascii=False)
    recording.speaker_label_map = mapping
    recording.participants = participants
    return True
