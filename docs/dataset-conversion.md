# Converting recordings to LeWM's format

Written on 2026-11-29 for NIC-120. The converter is [`model/convert_recordings.py`](../model/convert_recordings.py). It turns the session folders described in [`recording-format.md`](recording-format.md) into one HDF5 file that LeWM's data loader reads.

It was run on all eight sessions recorded up to 2026-11-29. No model has been trained on its output.

## Decisions

| Decision | Choice | Made by |
| --- | --- | --- |
| Action format | Mouse movement and eight keys, including the strafe keys | Nick, 2026-11-29 |
| Crop | The centre square of the screen | WSL session, 2026-11-29 |
| Large mouse movements | Limited to 1,000 counts a frame on each axis | WSL session, 2026-11-29 |
| Frames to leave out | Display hidden, docked, and aimed flight off. The Stage 2 readings are used only to find hidden-display frames | WSL session, 2026-11-29 |
| Episodes | Unbroken stretches of kept frames. Not cut into single approaches | WSL session, 2026-11-29 |

Nick handed the last four to the WSL session on 2026-11-29. Each is a setting of the converter, so a change is a re-run.

## Running it

In the LeWM environment from [`lewm-setup.md`](lewm-setup.md):

```bash
python model/convert_recordings.py --out $STABLEWM_HOME/datasets/eve_v1.h5 \
  20261122-182446 20261122-190951 20261129-112921 20261129-114217 \
  20261129-130344 20261129-131811 20261129-152218 20261129-141154
```

The eight sessions took about five minutes and gave a 2.7 GB file.

## What it reads

- `video.mkv`, `frames.csv`, `inputs.csv`, and `meta.json` for the frames and actions.
- `readings.csv` for one thing: finding stretches where the flight display is hidden. No reading is written to the output, and none reaches the model. `--keep-hidden` turns this off.

If `readings.csv` is being rewritten, the converter waits up to 15 minutes for it to match `frames.csv`.

## Frames

The centre square of the screen (2160 by 2160 of the 3840 by 2160 frame), shrunk to 224 by 224. `--crop` takes `centre-square`, `full`, or `x,y,w,h`.

At this size:

- The throttle gauge and the speed marker that slides along it are visible as bars.
- The heading tape, the two circles, and the target's label are visible as shapes.
- No text is readable. That includes the speed number and the range line.
- The panels at the far left and right are cut off.

The centre square was chosen because it keeps the whole flight display and the surroundings. A tighter crop would make the gauge larger and lose the surroundings. Whether the model needs that is a question for the first training run.

## Actions

One row for each frame, with ten numbers:

| Slot | Value |
| --- | --- |
| `mouse_dx`, `mouse_dy` | The mouse's movement counts, summed, limited to 1,000 either way |
| `held_e`, `held_q`, `held_ctrl`, `held_space`, `held_w`, `held_a`, `held_s`, `held_d` | The fraction of the interval the key was held, from 0 to 1 |

- **Timing.** Row `n` holds the input between frame `n` and frame `n+1`. This matches LeWM's datasets, where an action leads to the next frame. The recording format groups inputs with the frame they come before, so the converter shifts them by one frame.
- **Keys with a slot** are set by `--keys`. E and Q are the throttle, Ctrl is the brake, Space is Leap, and W, A, S, and D strafe.
- **The mouse limit.** Across the eight sessions, 99.5% of frames have under 1,061 counts sideways, and the largest has 3,894. LeWM rescales each slot by its spread, so a few very large values would shrink all the ordinary ones. 153 of the 21,056 kept frames are limited. The unlimited counts are kept in `mouse_raw`.
- **The throttle level is not an action.** The model has to learn it from the gauge in the frame.

## Frames left out

| Left out | How it is found |
| --- | --- |
| Display hidden: white-outs, the map, some menus | `readings.csv` has no throttle gauge for 5 frames or more. 5 frames on each side go too |
| Docked | An F press followed by an Esc press within 30 seconds. Everything between them goes. Frames that `readings.csv` marks as docked go too |
| A window opened by F that closed by itself | Any other F press. The next 5 seconds go |
| Aimed flight off | Counted from C presses, from the mode the session started in |

- **Why aimed flight off is left out.** The task is flown with aimed flight on. With it off, the mouse no longer steers and W, A, S, and D pitch and yaw, so the same action has a different effect. `--keep-aimed-off` keeps these frames.
- **The dock's window leaves the throttle gauge readable**, so the readings do not find docked frames. That is why F and Esc presses are used.

## Episodes

An episode is an unbroken stretch of kept frames. A new one starts after any left-out stretch and wherever two frames are more than 150 ms apart. Pieces shorter than 50 frames are dropped.

Episodes are not cut into single approaches. LeWM trains on clips of 20 frames taken from anywhere in an episode, so it only needs each episode to be unbroken.

## Other columns

These are for filtering later. LeWM does not load them.

| Column | Meaning |
| --- | --- |
| `session_idx`, `frame`, `t_ns` | Where the row came from. The session names are in the file's `sessions` attribute |
| `mouse_raw` | The mouse counts before the limit |
| `other_input` | 1 if a key without a slot was pressed, or a mouse button or the wheel was used, in the row's interval |
| `aimed_flight` | 1 while aimed flight is on |

## The eight sessions on 2026-11-29

| Session | Notes in its metadata | Frames | Kept | Episodes |
| --- | --- | --- | --- | --- |
| `20261122-182446` | | 571 | 571 | 1 |
| `20261122-190951` | | 5,981 | 5,630 | 6 |
| `20261129-112921` | Free flight to an Access Dock | 2,981 | 2,366 | 5 |
| `20261129-114217` | Free flight, no single target | 2,981 | 2,819 | 4 |
| `20261129-130344` | Throttle step test | 2,981 | 2,669 | 3 |
| `20261129-131811` | Steering sweeps | 2,981 | 1,583 | 5 |
| `20261129-152218` | Strafe test | 1,181 | 1,052 | 1 |
| `20261129-141154` | Angle calibration, throttle hold, dock approaches | 5,720 | 4,366 | 2 |
| Total | | 25,377 | 21,056 | 27 |

That is 35 minutes of flight. LeWM's loader gives 20,543 clips from it.

Seconds each key is held in the kept frames: E 49, Q 31, Ctrl 33, Space 118, W 39, A 24, S 19, D 17. The mouse moves in 37% of frames.

For scale, LeWM's PushT dataset has 2.3 million frames, about 110 times as many.

## Checks

On `20261122-190951`, converted alone with nothing left out:

| Check | Result |
| --- | --- |
| Frames decoded against rows in `frames.csv` | Equal |
| Total mouse movement against the input log | Equal on both axes |
| Total time each key is held against the input log | Equal for all eight keys |
| The first E press | Falls in the interval of the row that carries it |

On the eight-session file:

| Check | Result |
| --- | --- |
| LeWM's loader with its own settings (4 steps of 5 frames) | A batch has frames of 4 by 3 by 224 by 224 and actions of 4 by 50 |
| Aimed flight, counted from C presses, against the hint bar | Agrees at 4 frames of `20261129-131811`, across four toggles |
| 48 random kept frames, by eye | All show the flight display. None shows a menu |

## Found on the way

- **Not every session starts with aimed flight on.** `20261129-131811` and `20261129-152218` start with it off. The other six start with it on. This was read by eye from the hint bar in each session's first frames. Since 2026-11-29 the readers write `aimed_flight_at_start` to `meta.json`, and the converter uses it. `--aimed-off-at-start` is only for a session without that field.
- **The readers' new columns agree with the converter.** On 2026-11-29 the Windows session added `aimed_flight` and `docked` to `readings.csv`. Aimed flight counted from C presses differs from the reading in 6 of 24,764 frames, all at the frame of a toggle. Every frame read as docked was already left out by the F and Esc rule. A fresh conversion would keep 21,055 frames, one fewer than the file made earlier that day, because one session was re-read. The file was not remade.

## Limits

- **The docked rule is partly a guess from key presses.** An F press that did nothing still costs 5 seconds of frames. The readers mark the dock's window but not the map or the inventory.
- **C pressed while a menu has focus** would be counted as a toggle when it was not.
- **Leap is in the data** as the Space slot. Whether the planner may use it is a Stage 7 question.
