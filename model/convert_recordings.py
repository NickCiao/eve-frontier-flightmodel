"""Convert recorded sessions to the HDF5 layout LeWM trains on.

Reads the session folders described in docs/recording-format.md and writes one
.h5 file in the layout stable-worldmodel's HDF5Dataset reads: flat per-frame
datasets plus ep_len and ep_offset.

The frames and actions come only from the video and the input log. The Stage 2
readings (readings.csv) are used for one thing: finding stretches where the
flight display is hidden, so those frames can be left out. No reading is
written to the output.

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
import time
from pathlib import Path

import h5py
import hdf5plugin
import numpy as np

CONVERTER_VERSION = 2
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


def runs(mask: np.ndarray) -> list[tuple[int, int]]:
    """Return (start, end) for each run of True in mask."""
    d = np.diff(np.concatenate(([0], mask.astype(np.int8), [0])))
    return list(zip(np.flatnonzero(d == 1).tolist(), np.flatnonzero(d == -1).tolist()))


def split_episodes(t: np.ndarray, keep: np.ndarray, max_gap_ns: int, min_len: int):
    """Episodes are runs of kept frames with no gap longer than max_gap_ns."""
    episodes = []
    for a, b in runs(keep):
        cuts = (np.flatnonzero(np.diff(t[a:b]) > max_gap_ns) + 1 + a).tolist()
        bounds = [a, *cuts, b]
        episodes += [(x, y) for x, y in zip(bounds[:-1], bounds[1:]) if y - x >= min_len]
    return episodes


def hidden_display(session: Path, t: np.ndarray, min_run: int, pad: int,
                   wait_s: int = 900) -> np.ndarray:
    """Frames where the flight display is hidden: docked, menus, white-outs.

    Found from readings.csv as stretches of at least min_run frames with no
    throttle gauge, and frames read as docked, widened by pad frames on each side.
    """
    waited = 0
    while True:  # the readers may be rewriting the file right now
        with open(session / "readings.csv", newline="") as f:
            rows = list(csv.DictReader(f))
        rt = np.array([int(r["t_ns"] or 0) for r in rows], dtype=np.int64)
        if (len(rt) == len(t) and np.array_equal(rt, t)) or waited >= wait_s:
            break
        if waited == 0:
            print(f"{session.name}: readings.csv is incomplete, waiting", flush=True)
        time.sleep(10)
        waited += 10
    if len(rt) != len(t) or not np.array_equal(rt, t):
        raise ValueError(f"{session.name}: readings.csv does not match frames.csv "
                         f"({len(rt)} rows against {len(t)}). Run eve-read again.")
    missing = np.array([float(r["throttle_conf"] or 0) < 0.5 for r in rows])
    hidden = np.zeros(len(t), dtype=bool)
    for a, b in runs(missing):
        if b - a >= min_run:
            hidden[max(0, a - pad):b + pad] = True
    # the dock's window, where the readers found its title
    docked = np.array([(r.get("docked") or "").lower() == "true" for r in rows])
    for a, b in runs(docked):
        hidden[max(0, a - pad):b + pad] = True
    return hidden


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


def docked_from_inputs(t: np.ndarray, events: list[dict], pad: int,
                       max_len: int = 300, unpaired_len: int = 50) -> np.ndarray:
    """Frames where F opened a dock's or a container's window.

    The window leaves the throttle gauge readable, so the readings do not find
    these. An F press followed by an Esc press within max_len frames is a
    docking: everything between them is left out. Any other F press leaves out
    the next unpaired_len frames, which covers a window that closed by itself.
    """
    presses = [(e["name"], int(np.searchsorted(t, int(e["t_ns"]), side="left")))
               for e in events
               if e["kind"] == "key" and e["state"] == "down" and e["name"] in ("f", "esc")]
    docked = np.zeros(len(t), dtype=bool)
    for (name, i), nxt in zip(presses, [*presses[1:], (None, None)]):
        if name != "f":
            continue
        if nxt[0] == "esc" and nxt[1] - i <= max_len:
            docked[max(0, i - 1):nxt[1] + pad] = True
        else:
            docked[max(0, i - 1):i + unpaired_len] = True
    return docked


def build_actions(t: np.ndarray, events: list[dict], keys: list[str],
                  max_gap_ns: int, aimed_at_start: bool):
    """One action row per frame: the input between that frame and the next one.

    Columns: mouse dx, mouse dy (summed counts), then for each key the fraction
    of the interval it was held.
    """
    n = len(t)
    start = t.copy()
    end = np.empty_like(t)
    end[:-1] = t[1:]
    end[-1] = t[-1] + FRAME_NS
    # a frame followed by a gap has no next frame, so it gets one frame's worth
    end = np.where(end - start > max_gap_ns, start + FRAME_NS, end)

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
    aimed = np.full(n, 1 if aimed_at_start else 0, dtype=np.uint8)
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
    p.add_argument("--mouse-clip", type=float, default=1000.0,
                   help="limit on mouse counts in one frame, each axis. 0 for no limit")
    p.add_argument("--aimed-off-at-start", default="",
                   help="sessions that start with aimed flight off, comma-separated. "
                        "meta.json's aimed_flight_at_start is used when it is there")
    p.add_argument("--keep-aimed-off", action="store_true",
                   help="keep frames where aimed flight is off")
    p.add_argument("--keep-hidden", action="store_true",
                   help="keep frames where the flight display is hidden. readings.csv is then not read")
    p.add_argument("--hidden-min-run", type=int, default=5, help="frames")
    p.add_argument("--hidden-pad", type=int, default=5, help="frames")
    args = p.parse_args()

    keys = [k for k in args.keys.split(",") if k]
    off_at_start = {s for s in args.aimed_off_at_start.split(",") if s}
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
            "mouse_raw": make("mouse_raw", (2,), np.float32, 1000),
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
            max_gap_ns = int(args.max_gap_ms * 1e6)
            aimed_at_start = meta.get("aimed_flight_at_start")
            if aimed_at_start is None:
                aimed_at_start = name not in off_at_start
            action, other, aimed = build_actions(t, events, keys, max_gap_ns, bool(aimed_at_start))
            mouse_raw = action[:, :2].copy()
            if args.mouse_clip > 0:
                action[:, :2] = np.clip(action[:, :2], -args.mouse_clip, args.mouse_clip)

            wanted = np.ones(len(t), dtype=bool)
            n_hidden = n_aimed_off = 0
            if not args.keep_hidden:
                hidden = hidden_display(session, t, args.hidden_min_run, args.hidden_pad)
                n_hidden = int(hidden.sum())
                wanted &= ~hidden
                docked = docked_from_inputs(t, events, args.hidden_pad) & wanted
                n_hidden += int(docked.sum())
                wanted &= ~docked
            if not args.keep_aimed_off:
                n_aimed_off = int((wanted & (aimed == 0)).sum())
                wanted &= aimed == 1
            episodes = split_episodes(t, wanted, max_gap_ns, args.min_episode)

            keep = np.zeros(len(t), dtype=bool)
            for a, b in episodes:
                keep[a:b] = True
            n_clipped = int((np.abs(mouse_raw[keep]) > args.mouse_clip).any(axis=1).sum()) if args.mouse_clip > 0 else 0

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
                append(cols["mouse_raw"], mouse_raw[a:b])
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
            print(f"{name}: {len(t)} frames, {int(keep.sum())} kept in {len(episodes)} episode(s). "
                  f"Left out: {n_hidden} display hidden, {n_aimed_off} aimed flight off, "
                  f"{len(t) - int(keep.sum()) - n_hidden - n_aimed_off} in short pieces. "
                  f"{n_clipped} kept frames had the mouse clipped", flush=True)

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
        f.attrs["mouse_clip"] = args.mouse_clip
        f.attrs["kept_hidden"] = bool(args.keep_hidden)
        f.attrs["kept_aimed_off"] = bool(args.keep_aimed_off)
        f.attrs["action_timing"] = "row n holds the input between frame n and frame n+1"

    print(f"wrote {out}: {total} frames, {len(ep_len)} episode(s), action = {action_names}")


if __name__ == "__main__":
    main()
