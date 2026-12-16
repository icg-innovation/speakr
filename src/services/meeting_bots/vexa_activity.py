"""Read one disposable Vexa slot locally. Return only relative speaker intervals."""
from datetime import datetime
import json
import re

from .activity import safe_name

START = re.compile(rb'^(\S+) LOG \[page\] \[record-chunker\] MediaRecorder started \(')


def intervals(folder, bot_name):
    """Fail closed if the session, recording clock or signal format is ambiguous."""
    try:
        tape, = folder.glob('*.captured-signal.jsonl')
        log = tape.with_name(tape.name.removesuffix('.captured-signal.jsonl') + '.botlog.txt')
        if tape.is_symlink() or log.is_symlink() or tape.stat().st_size > 260 * 1024**2:
            return []
        with log.open('rb') as stream:
            stamp, = (m[1] for line in stream if (m := START.match(line)))
        origin = round(datetime.fromisoformat(stamp.decode()).timestamp() * 1000)
        with tape.open('rb') as stream:
            header = json.loads(stream.readline(8192))
            if header['type'] != 'captured_signal_header' or header['v'] != 1:
                return []
            return _read(stream, header['platform'], origin, bot_name)
    except (OSError, KeyError, TypeError, ValueError, OverflowError):
        return []


def _read(stream, platform, origin, bot_name):
    if platform not in ('teams', 'zoom'):
        return []
    active = set()
    spans = []
    previous = 0
    for line in stream:
        # Skip PCM entirely. The mixed active-speaker channel consists of
        # start and end edges, even when the transcription engine is off.
        if not line.startswith(b'{"type":"hint",'):
            continue
        event = json.loads(line)
        name, now, end = event['name'], (event['t'] - origin) / 1000, event['isEnd']
        if (not safe_name(name) or name == bot_name or type(end) is not bool
                or not -10 <= now <= 86400 or len(spans) >= 10000):
            return []
        if now < 0:
            continue
        if now < previous:
            return []
        # Teams and Zoom refresh a lit tile about every two seconds.
        # Never attribute a long gap after a lost end event.
        if len(active) == 1 and 0 < now - previous <= 5:
            spans.append([previous, now, next(iter(active))])
        if end:
            active.discard(name)
        else:
            # Zoom reports a dominant-speaker change without necessarily
            # sending a separate end for the previous participant.
            if platform == 'zoom':
                active.clear()
            active.add(name)
        previous = now
    # The call may have ended during a turn. Retain only intervals already
    # bounded by two events. Never extrapolate from the last heartbeat.
    return spans
