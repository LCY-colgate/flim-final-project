# Temporal Slice Editing

This project automatically edits footage using a mathematical time-slicing model.

## How to Use

Requirements: Python 3.9+, FFmpeg, and ffprobe. Allow about 10 GB of temporary disk space for the current footage.

1. Place the source videos in the paths specified in `manifest.json`.
2. Edit `manifest.json` to change the location order, clip duration, location spacing, rotation angle step, or starting time.
3. Run the following commands from the project folder:

```bash
# Validate the inputs and generate the edit decisions
python3 temporal_slice.py manifest.json --dry-run

# Render the film
python3 temporal_slice.py manifest.json --output new_version.mp4

# Optional: render a lossless master
python3 temporal_slice.py manifest.json --output master.mp4 --master
```

If the footage already plays at its correct speed, keep `already_time_corrected` set to `true`. The script will not overwrite an existing output file.

## Files

| File | Purpose |
| --- | --- |
| `manifest.json` | Source video paths, location order, and editing parameters. |
| `temporal_slice.py` | Calculates the time slices, validates the model, and renders the film. |
| `edit_decisions.csv` | Human-readable list of all selected clips and their source and output frame ranges. |
| `edit_decisions.json` | Machine-readable version of the edit decision list. |
| `verification.json` | Records input checks, model settings, and output validation. |
| `verify_render.py` | Checks that the rendered clips match the intended source frames. |
| `content_verification.json` | Results of the frame-matching checks. |
| `时间切片_火-走-墨水-看电影-脚.mp4` | Rendered film preview (1080p, 24 fps, no audio). |
