"""Summarize decoded samples without storing media or subtitle text."""
from itertools import pairwise


def merge(ranges):
    out = []
    for start, end in sorted(ranges):
        if end <= start:
            continue
        if out and start <= out[-1][1] + 1e-9:
            out[-1][1] = max(out[-1][1], end)
        else:
            out.append([start, end])
    return out


def gaps(ranges, duration):
    cursor = 0
    for left, right in ranges:
        if left > cursor + 1e-9:
            yield [cursor, left]
        cursor = right
    if duration > cursor + 1e-9:
        yield [cursor, duration]


def accumulate(state, report, source):
    duration = report["duration"]
    if state.get("source") != source or state.get("duration") != duration:
        state = {"source": source, "duration": duration, "frames": [], "windows": [], "audio": [], "cues": []}
    start, end = report["start"], report["sample_end"]
    stamps = {frame["pts_s"] for frame in report["frame_times"]}
    state["frames"] = sorted(set(state["frames"]) | stamps)
    if stamps:
        state["windows"] = merge([*state["windows"], [start, end]])
    sound = report["audio"]
    if sound["status"] in {"available", "silent"}:
        stop = min(end, start + sound["duration_s"])
        state["audio"] = merge([*state["audio"], [start, stop]])
    spans = [[max(start, cue["start_ms"] / 1000), min(end, cue["end_ms"] / 1000)]
             for cue in report.get("cues", [])]
    state["cues"] = merge(state["cues"] + spans)
    return state


def summary(state):
    if not state:
        return {"status": "unknown"}
    duration = state["duration"]
    frames = state["frames"]
    result = {"status": "recorded", "duration_s": duration, "frame_count": len(frames)}
    if frames:
        points = [0, *(max(0, min(t, duration)) for t in frames), duration]
        result["largest_frame_gap_s"] = list(max(pairwise(points), key=lambda p: p[1] - p[0]))
    for name, key in (("frame_windows", "windows"), ("audio", "audio"), ("subtitle_cues", "cues")):
        spans = state[key]
        missing = list(gaps(spans, duration))
        result[name] = {"seconds": round(sum(b-a for a, b in spans), 6),
                        "ranges_s": spans[:8], "range_count": len(spans),
                        "gaps_s": missing[:8], "gap_count": len(missing)}
    return result


def annotate(report, samples, language, seconds, frames, audio):
    """Connect requested frame positions to returned cues. Frame PTS may precede the window."""
    cues = report.get("cues", [])
    levels = samples.audio.get("levels", [])
    report["timeline"] = [
        {"at_s": t, "frame_index": i,
         "audio_index": next((j for j, level in enumerate(levels) if level["start_s"] <= t < level["end_s"]), None),
         "cue_indices": [j for j, cue in enumerate(cues) if cue["start_ms"] <= t*1000 < cue["end_ms"]]}
        for i, frame in enumerate(samples.frame_times) for t in frame["requested_s"]
    ]
    if samples.can_advance and not report["done"]:
        report["next_args"] = {"video": report["video"], "start": report["end"], "seconds": seconds,
                               "frames": frames, "audio": audio, "language": language, "save": report["saved"]}
        if report.get("smart"):
            report["next_args"]["smart"] = True
