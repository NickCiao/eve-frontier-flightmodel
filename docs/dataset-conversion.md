# Converting recordings to LeWM's format

Written on 2026-11-29 for NIC-120. The converter is [`model/convert_recordings.py`](../model/convert_recordings.py). It turns the session folders described in [`recording-format.md`](recording-format.md) into one HDF5 file that LeWM's data loader reads.

It was tried on one session, `20261122-190951`. No model has been trained on its output. Nick chose the action format on 2026-11-29. The crop is a first choice, and Nick has not yet decided it.

## Running it

In the LeWM environment from [`lewm-setup.md`](lewm-setup.md):

```bash
python model/convert_recordings.py --out $STABLEWM_HOME/datasets/eve_v0.h5 20261122-190951
```

Several session names can be given. Each becomes one or more episodes in the same file. The ten-minute session took 97 seconds and gave a 786 MB file.

## What it reads

Only `video.mkv`, `frames.csv`, `inputs.csv`, and `meta.json`. It never reads `readings.csv`, so nothing from the Stage 2 readers reaches the dataset.

## Frames

The centre square of the screen (2160 by 2160 of the 3840 by 2160 frame), shrunk to 224 by 224. `--crop` takes `centre-square`, `full`, or `x,y,w,h`.

At this size:

- The throttle gauge and the speed marker that slides along it are visible as bars.
- The heading tape, the two circles, and the target's label are visible as shapes.
- No text is readable. That includes the speed number and the range line.
- The panels at the far left and right are cut off.

## Actions

One row for each frame, with ten numbers:

| Slot | Value |
| --- | --- |
| `mouse_dx`, `mouse_dy` | The mouse's movement counts, summed |
| `held_e`, `held_q`, `held_ctrl`, `held_space`, `held_w`, `held_a`, `held_s`, `held_d` | The fraction of the interval the key was held, from 0 to 1 |

- **Timing.** Row `n` holds the input between frame `n` and frame `n+1`. This matches LeWM's datasets, where an action leads to the next frame. The recording format groups inputs with the frame they come before, so the converter shifts them by one frame.
- **Keys with a slot** are set by `--keys`. E and Q are the throttle, Ctrl is the brake, and Space is Leap. W, A, S, and D strafe while aimed flight is on, and pitch and yaw while it is off. Nick asked for the strafe keys on 2026-11-29.
- **Mouse counts are stored as logged.** LeWM rescales each slot by the dataset's mean and spread when training.
- **The throttle level is not an action.** The model has to learn it from the gauge in the frame.

## Episodes

A session is cut wherever two frames are more than 150 ms apart. That happens where frames were trimmed out because the game was not in front. Pieces shorter than 50 frames are dropped.

## Other columns

These are for filtering later. LeWM does not load them.

| Column | Meaning |
| --- | --- |
| `session_idx`, `frame`, `t_ns` | Where the row came from. The session names are in the file's `sessions` attribute |
| `other_input` | 1 if a key without a slot was pressed, or a mouse button or the wheel was used, in the row's interval |
| `aimed_flight` | 1 while aimed flight is on, counted from C presses. It is wrong if C was pressed while a menu had focus |

## Checks on 2026-11-29

On `20261122-190951`, 5,981 frames in one episode:

| Check | Result |
| --- | --- |
| Frames decoded against rows in `frames.csv` | Equal |
| Total mouse movement against the input log | Equal on both axes |
| Total time each key is held against the input log | Equal for all eight keys. A and D were never pressed in this session |
| The first E press | Falls in the interval of the row that carries it |
| LeWM's loader with its own settings (4 steps of 5 frames) | 5,962 clips. A batch has frames of 4 by 3 by 224 by 224 and actions of 4 by 50 |
| Other inputs | 10 frames. Aimed flight was on throughout |

## Not decided

- **The crop.** The centre square keeps the whole flight display. A tighter crop would make the gauge larger and lose the surroundings.
- **Large mouse movements.** Most frames have under 30 counts and the largest has 1,799. A few large values stretch the scale, so the counts may need clipping.
- **Frames to leave out.** Docked views, menus, white-outs, and stretches with aimed flight off are still in the file. The input log alone cannot find most of them. The Stage 2 readings could, which needs Nick's decision.
- **What counts as one approach.** Episodes are whole sessions for now.
