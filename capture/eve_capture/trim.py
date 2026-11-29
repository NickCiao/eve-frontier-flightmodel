"""Cut out the stretches of a session where the game was not in front.

    uv run eve-trim F:\\eve-flight-recordings\\20261129-141154

The recorder captures the whole monitor, so a session started from another
window, or one where the pilot switched away, holds frames of the desktop.
This removes them. The video is cut on keyframes and copied, not encoded
again, so the frames that stay are unchanged.

The trimmed files replace the originals. The originals are moved into
`original/` inside the session folder, for deleting by hand once the result
has been checked.
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

import numpy as np

BEFORE_S = 1.0   # the task switcher is drawn over the game before the game loses focus
AFTER_S = 0.5    # the game takes a moment to be drawn again


def away_spans(session: Path, frame_t: list[int]) -> list[tuple[int, int]]:
    """Frame spans [first, last] during which the game was not in front, with margins."""
    with open(session / "inputs.csv", newline="") as f:
        events = [r for r in csv.DictReader(f) if r["kind"] in ("focus", "key")]
    t = np.array(frame_t)
    spans = []
    left = None  # time the game lost focus; frames before the first focus event count as away
    last_alt = None
    seen_focus = False
    start = t[0]
    for r in events:
        when = int(r["t_ns"])
        if r["kind"] == "key":
            if r["name"] in ("alt", "win") and r["state"] == "down":
                last_alt = when
            continue
        if r["state"] == "other" and (left is None or not seen_focus):
            left = when - int(BEFORE_S * 1e9)
            if last_alt is not None and when - last_alt < 5e9:
                left = min(left, last_alt - int(0.2e9))
            if not seen_focus:
                left = start
        elif r["state"] == "game":
            begin = start if not seen_focus else left
            if begin is not None:
                spans.append((begin, when + int(AFTER_S * 1e9)))
            left = None
        seen_focus = True
    if left is not None:
        spans.append((left, t[-1] + 1))
    out = []
    for a, b in spans:
        first = int(np.searchsorted(t, a, "left"))
        last = int(np.searchsorted(t, b, "right")) - 1
        if last >= first:
            out.append((first, last))
    return out


def kept_ranges(spans: list[tuple[int, int]], n: int, gop: int) -> list[tuple[int, int]]:
    """Frame ranges [a, b) to keep. Each starts and ends on a keyframe, or at the end of the video."""
    away = np.zeros(n, bool)
    for first, last in spans:
        away[max(0, first):last + 1] = True
    keep = []
    for g in range(0, n, gop):
        if not away[g:g + gop].any():
            if keep and keep[-1][1] == g:
                keep[-1] = (keep[-1][0], min(n, g + gop))
            else:
                keep.append((g, min(n, g + gop)))
    return keep


def count_frames(video: Path) -> int:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
         "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(video)],
        capture_output=True, text=True, check=True)
    return int(out.stdout.strip().strip(","))


def grab(video: Path, n: int, w: int, h: int) -> np.ndarray:
    out = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-i", str(video), "-vf", f"select=eq(n\\,{n})",
         "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"], capture_output=True, check=True)
    return np.frombuffer(out.stdout, np.uint8).reshape(h, w, 3)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("session", type=Path)
    p.add_argument("--dry-run", action="store_true", help="only print what would be removed")
    args = p.parse_args(argv)
    session = args.session

    meta = json.loads((session / "meta.json").read_text(encoding="utf-8"))
    if "trim" in meta:
        print(f"{session.name}: already trimmed.")
        return 0
    video = session / meta["video"]["file"]
    gop = int(meta["video"]["keyframe_every"])
    w, h = meta["video"]["width"], meta["video"]["height"]
    with open(session / "frames.csv", newline="") as f:
        rows = list(csv.DictReader(f))
    n = len(rows)
    spans = away_spans(session, [int(r["t_ns"]) for r in rows])
    keep = kept_ranges(spans, n, gop)
    kept = sum(b - a for a, b in keep)
    print(f"{session.name}: {n} frames. Game not in front: {spans}. Keeping {keep}: {kept} frames, removing {n - kept}.")
    if args.dry_run or kept == n:
        return 0
    if kept == 0:
        print("Nothing would be left. Not trimming.")
        return 1

    with tempfile.TemporaryDirectory(dir=session) as tmp:
        tmp = Path(tmp)
        # Split at every boundary, then join the pieces to keep.
        cuts = sorted({x for a, b in keep for x in (a, b) if 0 < x < n})
        subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-i", str(video), "-c", "copy", "-f", "segment",
             "-segment_frames", ",".join(map(str, cuts)), "-reset_timestamps", "1",
             str(tmp / "seg%04d.mkv")], check=True)
        bounds = [0] + cuts + [n]
        starts = {a for a, _ in keep}
        ends = {b for _, b in keep}
        wanted, inside = [], False
        for i, a in enumerate(bounds[:-1]):
            if a in starts:
                inside = True
            if inside:
                wanted.append(tmp / f"seg{i:04d}.mkv")
            if bounds[i + 1] in ends:
                inside = False
        (tmp / "list.txt").write_text("".join(f"file '{s.as_posix()}'\n" for s in wanted))
        new_video = tmp / "video.mkv"
        subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(tmp / "list.txt"),
             "-c", "copy", str(new_video)], check=True)

        got = count_frames(new_video)
        if got != kept:
            print(f"The trimmed video has {got} frames, not {kept}. Leaving the session as it was.")
            return 1
        index = [i for a, b in keep for i in range(a, b)]
        for new_i in sorted({0, kept // 2, kept - 1} | {sum(b - a for a, b in keep[:k]) for k in range(len(keep))}):
            if not np.array_equal(grab(new_video, new_i, w, h), grab(video, index[new_i], w, h)):
                print(f"Frame {new_i} of the trimmed video differs from frame {index[new_i]} of the original. "
                      "Leaving the session as it was.")
                return 1

        original = session / "original"
        original.mkdir(exist_ok=True)
        shutil.move(video, original / video.name)
        shutil.move(new_video, video)

    shutil.copy2(session / "frames.csv", original / "frames.csv")
    with open(session / "frames.csv", "w", newline="") as f:
        out = csv.writer(f)
        out.writerow(list(rows[0].keys()) + ["orig_frame"])
        for new_i, i in enumerate(index):
            r = dict(rows[i], frame=new_i)
            out.writerow(list(r.values()) + [i])
    readings = session / "readings.csv"
    if readings.exists():
        shutil.move(readings, original / "readings.csv")
        with open(original / "readings.csv", newline="") as f:
            old = {int(r["frame"]): r for r in csv.DictReader(f)}
        if old:
            with open(readings, "w", newline="") as f:
                out = csv.writer(f)
                out.writerow(list(next(iter(old.values())).keys()))
                for new_i, i in enumerate(index):
                    if i in old:
                        out.writerow(list(dict(old[i], frame=new_i).values()))
    shutil.copy2(session / "meta.json", original / "meta.json")
    meta["trim"] = {
        "date": date.today().isoformat(),
        "why": "frames where the game was not in front were removed",
        "frames_before": n,
        "frames_after": kept,
        "kept_original_frames": [[a, b - 1] for a, b in keep],
        "note": "frames.csv has the new frame numbers, with orig_frame for the old ones. "
                "Times are unchanged, so there is a jump in t_ns wherever frames were removed. "
                "inputs.csv is unchanged.",
    }
    meta["result"]["frames"] = kept
    (session / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(f"Trimmed. The originals are in {original}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
