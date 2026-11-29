"""Convert recorded sessions to the HDF5 layout LeWM trains on.

Reads the session folders described in docs/recording-format.md and writes one
.h5 file in the layout stable-worldmodel's HDF5Dataset reads: flat per-frame
datasets plus ep_len and ep_offset.

It uses only the video and the input log. It never reads readings.csv.

Run it in the LeWM environment (see docs/lewm-setup.md):

    python model/convert_recordings.py --out $STABLEWM_HOME/datasets/eve_v0.h5 \
        20261122-190951
"""

from __future__ import annotations

import argparse
import csv
import datetime
import json
import subprocess
import sys
from pathlib import Path

import h5py
import hdf5plugin
import numpy as np

CONVERTER_VERSION = 1
DEFAULT_ROOT = "/mnt/f/eve-flight-recordings"
DEFAULT_KEYS = "e,q,ctrl,space,w,a,s,d"
FRAME_NS = 100_000_000  # the recorder's 100 ms grid


def read_frames(session: Path) -> np.ndarray:
    with open(session / "frames.csv", newline="") as f:
        rows = list(csv.DictReader(f))
    frames = np.array([int(r["frame"]) for r in rows])
    if not np.array_equal(frames, np.arange(len(rows))):
        raise ValueError(f"{session.name}: frames.csv is not numbered 0..n-1")
    return np.array([int(r["t_ns"]) for r in rows], dtype=np.int64)


def read_inputs(session: Path) -> list[dict]:
    with open(session / "inputs.csv", newline="") as f:
        return list(csv.DictReader(f))


def split_episodes(t: np.ndarray, max_gap_ns: int, min_len: int) -> list[tuple[int, int]]:
    """Cut the session wherever two frames are further apart than max_gap_ns."""
    cuts = np.flatnonzero(np.diff(t) > max_gap_ns) + 1
    bounds = [0, *cuts.tolist(), len(t)]
    return [(a, b) for a, b in zip(bounds[:-1], bounds[1:]) if b - a >= min_len]


def held_time(events: list[dict], name: str, t_end: int):
    """Return a function giving the total time `name` was held up to time t."""
    times, total = [0], [0]
    down_at = None
    for e in events:
        if e["kind"] != "key" or e["name"] != name:
            continue
        ts = int(e["t_ns"])
        if e["state"] == "down" and down_at is None:
            down_at = ts
            times.append(ts)
            total.append(total[-1])
        elif e["state"] == "up" and down_at is not None:
            times.append(ts)
            total.append(total[-1] + ts - down_at)
            down_at = None
    if down_at is not None:  # still held when the log ends
        times.append(max(t_end, down_at))
        total.append(total[-1] + max(t_end, down_at) - down_at)
    xs, ys = np.array(times, dtype=np.float64), np.array(total, dtype=np.float64)
    return lambda q: np.interp(q.astype(np.float64), xs, ys)


def build_actions(t: np.ndarray, episodes, events: list[dict], keys: list[str]):
    """One action row per frame: the input between that frame and the next one.

    Columns: mouse dx, mouse dy (summed counts), then for each key the fraction
    of the interval it was held.
    """
    n = len(t)
    start = t.copy()
    end = np.empty_like(t)
    end[:-1] = t[1:]
    end[-1] = t[-1] + FRAME_NS
    for _, b in episodes:  # the last frame of an episode has no next frame
        end[b - 1] = t[b - 1] + FRAME_NS
    end = np.minimum(end, start + 2 * FRAME_NS)

    action = np.zeros((n, 2 + len(keys)), dtype=np.float32)

    moves = [(int(e["t_ns"]), int(e["dx"]), int(e["dy"])) for e in events if e["kind"] == "move"]
    if moves:
        mt, mdx, mdy = (np.array(c) for c in zip(*moves))
        # a move at time m belongs to frame i when start[i] < m <= end[i]
        idx = np.searchsorted(start, mt, side="left") - 1
        ok = (idx >= 0) & (mt <= end[np.clip(idx, 0, n - 1)])
        action[:, 0] = np.bincount(idx[ok], weights=mdx[ok], minlength=n)
        action[:, 1] = np.bincount(idx[ok], weights=mdy[ok], minlength=n)

    span = (end - start).astype(np.float64)
    for k, name in enumerate(keys):
        held = held_time(events, name, int(end[-1]))
        action[:, 2 + k] = np.clip((held(end) - held(start)) / span, 0.0, 1.0)

    # Inputs the action does not carry: other key presses and mouse buttons.
    other = np.zeros(n, dtype=np.uint8)
    aimed = np.ones(n, dtype=np.uint8)  # every session starts with aimed flight on
    c_presses = []
    for e in events:
        is_other_key = e["kind"] == "key" and e["state"] == "down" and e["name"] not in keys
        is_button = e["kind"] in ("button", "wheel")
        if not (is_other_key or is_button):
            continue
        ts = int(e["t_ns"])
        i = int(np.searchsorted(start, ts, side="left")) - 1
        if 0 <= i < n and ts <= end[i]:
            other[i] = 1
        if e["kind"] == "key" and e["name"] == "c":
            c_presses.append(ts)
    for ts in c_presses:  # C toggles aimed flight; frames after the press flip
        aimed[start >= ts] ^= 1
    return action, other, aimed


def decode(session: Path, crop: tuple[int, int, int, int], size: int):
    """Yield cropped, resized RGB frames from the session's video."""
    x, y, w, h = crop
    cmd = [
        "ffmpeg", "-loglevel", "error", "-i", str(session / "video.mkv"),
        "-vf", f"crop={w}:{h}:{x}:{y},scale={size}:{size}:flags=area",
        "-fps_mode", "passthrough", "-pix_fmt", "rgb24", "-f", "rawvideo", "-",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    nbytes = size * size * 3
    while True:
        buf = proc.stdout.read(nbytes)
        if len(buf) < nbytes:
            break
        yield np.frombuffer(buf, dtype=np.uint8).reshape(size, size, 3)
    if proc.wait() != 0:
        raise RuntimeError(f"ffmpeg failed on {session.name}")


def parse_crop(spec: str, width: int, height: int) -> tuple[int, int, int, int]:
    if spec == "centre-square":
        side = min(width, height)
        return ((width - side) // 2, (height - side) // 2, side, side)
    if spec == "full":
        return (0, 0, width, height)
    x, y, w, h = (int(v) for v in spec.split(","))
    return (x, y, w, h)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("sessions", nargs="+", help="session folder names under --root")
    p.add_argument("--root", default=DEFAULT_ROOT)
    p.add_argument("--out", required=True, help="the .h5 file to write")
    p.add_argument("--crop", default="centre-square",
                   help="centre-square, full, or x,y,w,h in the video's pixels")
    p.add_argument("--size", type=int, default=224)
    p.add_argument("--keys", default=DEFAULT_KEYS,
                   help="keys that each get an action slot, in order")
    p.add_argument("--max-gap-ms", type=float, default=150.0,
                   help="a longer gap between frames starts a new episode")
    p.add_argument("--min-episode", type=int, default=50, help="frames")
    args = p.parse_args()

    keys = [k for k in args.keys.split(",") if k]
    action_names = ["mouse_dx", "mouse_dy", *[f"held_{k}" for k in keys]]
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        sys.exit(f"{out} exists. Remove it or pick another name.")

    size = args.size
    with h5py.File(out, "w") as f:
        def make(name, shape, dtype, chunk, **kw):
            return f.create_dataset(name, shape=(0, *shape), maxshape=(None, *shape),
                                    dtype=dtype, chunks=(chunk, *shape), **kw)

        pixels = make("pixels", (size, size, 3), np.uint8, 100,
                      **hdf5plugin.Blosc(cname="lz4", clevel=5, shuffle=hdf5plugin.Blosc.SHUFFLE))
        cols = {
            "action": make("action", (len(action_names),), np.float32, 1000),
            "episode_idx": make("episode_idx", (), np.int64, 1000),
            "step_idx": make("step_idx", (), np.int64, 1000),
            "session_idx": make("session_idx", (), np.int32, 1000),
            "frame": make("frame", (), np.int64, 1000),
            "t_ns": make("t_ns", (), np.int64, 1000),
            "other_input": make("other_input", (), np.uint8, 1000),
            "aimed_flight": make("aimed_flight", (), np.uint8, 1000),
        }

        def append(ds, data):
            data = np.asarray(data)
            ds.resize(ds.shape[0] + len(data), axis=0)
            ds[-len(data):] = data

        ep_len, ep_offset, crops = [], [], []
        total = 0
        for s_idx, name in enumerate(args.sessions):
            session = Path(args.root) / name
            meta = json.loads((session / "meta.json").read_text())
            crop = parse_crop(args.crop, meta["video"]["width"], meta["video"]["height"])
            crops.append(crop)
            t = read_frames(session)
            events = read_inputs(session)
            episodes = split_episodes(t, int(args.max_gap_ms * 1e6), args.min_episode)
            action, other, aimed = build_actions(t, episodes, events, keys)

            keep = np.zeros(len(t), dtype=bool)
            for a, b in episodes:
                keep[a:b] = True

            batch, n_decoded = [], 0
            for i, frame in enumerate(decode(session, crop, size)):
                n_decoded += 1
                if i < len(t) and keep[i]:
                    batch.append(frame)
                if len(batch) == 100:
                    append(pixels, np.stack(batch))
                    batch = []
            if batch:
                append(pixels, np.stack(batch))
            if n_decoded != len(t):
                sys.exit(f"{name}: the video has {n_decoded} frames but frames.csv has {len(t)} rows")

            for a, b in episodes:
                ep = len(ep_len)
                append(cols["action"], action[a:b])
                append(cols["episode_idx"], np.full(b - a, ep))
                append(cols["step_idx"], np.arange(b - a))
                append(cols["session_idx"], np.full(b - a, s_idx))
                append(cols["frame"], np.arange(a, b))
                append(cols["t_ns"], t[a:b])
                append(cols["other_input"], other[a:b])
                append(cols["aimed_flight"], aimed[a:b])
                ep_len.append(b - a)
                ep_offset.append(total)
                total += b - a
            print(f"{name}: {len(t)} frames, {len(episodes)} episode(s), "
                  f"{int(keep.sum())} frames kept, crop {crop}", flush=True)

        if pixels.shape[0] != total:
            sys.exit(f"wrote {pixels.shape[0]} frames but {total} action rows")
        f.create_dataset("ep_len", data=np.array(ep_len, dtype=np.int32))
        f.create_dataset("ep_offset", data=np.array(ep_offset, dtype=np.int64))
        f.attrs["converter_version"] = CONVERTER_VERSION
        f.attrs["converted_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
        f.attrs["sessions"] = json.dumps(args.sessions)
        f.attrs["action_names"] = json.dumps(action_names)
        f.attrs["crops_xywh"] = json.dumps(crops)
        f.attrs["size"] = size
        f.attrs["action_timing"] = "row n holds the input between frame n and frame n+1"

    print(f"wrote {out}: {total} frames, {len(ep_len)} episode(s), action = {action_names}")


if __name__ == "__main__":
    main()
