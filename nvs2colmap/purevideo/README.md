# Pure Video

This package estimates per-frame COLMAP models for a scene that has one video
per camera and no calibration file.

The videos are already synchronized. Each camera keeps the same pose for the
whole sequence. Trailing frames that do not contain every camera are removed.
Output folders are numbered from `frame1`.

Frames are written to `frame*/images`. With `--use-colmap`, frames are written
to `frame*/input` and COLMAP maps the first frame from scratch. Each camera is
a `PINHOLE` model: the focal length is refined and the principal point stays
at the image center. Later frames reuse that frame's intrinsics and poses,
then `image_undistorter` writes `images/` and `sparse/0`.

```bash
python -m nvs2colmap.purevideo \
  --path data/Spider \
  --ffmpeg data/ffmpeg \
  --ffprobe data/ffprobe \
  --ffmpeg-processes 16 \
  --use-colmap \
  --colmap-executable "${CONDA_EXE%/bin/conda}/bin/colmap"
```

`--skip-extract` does not read the video files. It uses the frame images
already on disk:

```bash
python -m nvs2colmap.purevideo \
  --path data/Spider \
  --skip-extract
```

## Important Options

- `--path`: scene directory containing one video per camera.
- `--n-frames`: number of frames to extract and reconstruct. If omitted, the
  command keeps every frame shared by all videos.
- `--start-number`: 1-based source frame index to start decoding from, default
  `1`. Output `frame%d` folders are renumbered from `frame1`.
- `--frame-skip`: keep every Nth source frame after `--start-number`, default
  `1`. Output folders stay contiguous from `frame1`.
- `--ffmpeg`: path to the `ffmpeg` executable.
- `--ffprobe`: path to the `ffprobe` executable.
- `--ffmpeg-processes`: number of ffmpeg processes, default `1`.
- `--skip-extract`: use existing frame images. Video files are not read. A
  short tail whose view count differs from `frame1` is still removed.
- `--use-colmap`: estimate cameras with COLMAP. Frames are written to `input`
  with this flag and to `images` without it.
- `--image-extension`: image extension written by ffmpeg, default `.png`.
- `--video-extension`: video file extension to read, default `.mp4`. The dot is
  optional and matching is case-insensitive.
- `--colmap-executable`: path to the COLMAP executable.
- `--colmap-use-gpu`: whether COLMAP SIFT extraction and matching should use
  GPU, default `1`.
