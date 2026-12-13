"""Estimate per-frame COLMAP models from one uncalibrated video per camera."""

from __future__ import annotations

import argparse
from pathlib import Path

from nvs2colmap.colmap import run_video_colmap
from nvs2colmap.n3dv.extract_videos import drop_frames_missing_views
from nvs2colmap.utils import extract_video_frames_parallel


def list_videos(folder: Path, video_extension: str) -> list[Path]:
    if not video_extension.startswith("."):
        video_extension = f".{video_extension}"
    video_extension = video_extension.lower()
    videos = sorted(
        path
        for path in folder.iterdir()
        if path.is_file() and path.suffix.lower() == video_extension
    )
    if len(videos) < 2:
        raise FileNotFoundError(
            f"Need at least two {video_extension} videos in {folder}, found {len(videos)}."
        )
    return videos


def count_extracted_frames(output_pattern: Path) -> int:
    """Return how many complete frame folders already exist, trimming a short tail."""
    first = Path(str(output_pattern) % 1)
    if not first.is_dir():
        raise FileNotFoundError(f"No extracted frames at {first}")
    return drop_frames_missing_views(output_pattern, start_number=1)


def extract_videos(
    videos: list[Path],
    output_pattern: Path,
    start_number: int = 1,
    n_frames: int | None = None,
    ffmpeg_executable: str = "ffmpeg",
    ffprobe_executable: str = "ffprobe",
    ffmpeg_processes: int = 1,
    image_extension: str = ".png",
    frame_skip: int = 1,
) -> int:
    if not image_extension.startswith("."):
        image_extension = f".{image_extension}"
    jobs = [
        (video, str(output_pattern / f"{video.stem}{image_extension}"))
        for video in videos
    ]
    extract_video_frames_parallel(
        jobs,
        start_number=start_number,
        n_frames=n_frames,
        ffmpeg_executable=ffmpeg_executable,
        ffprobe_executable=ffprobe_executable,
        process_count=ffmpeg_processes,
        output_start_number=1,
        frame_skip=frame_skip,
    )
    return drop_frames_missing_views(output_pattern, start_number=1)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Extract one video per camera and estimate per-frame COLMAP models. "
            "The scene directory has no camera calibration."
        )
    )
    parser.add_argument(
        "--path",
        type=Path,
        required=True,
        help="Scene directory containing one video per camera.",
    )
    parser.add_argument(
        "--n-frames",
        type=int,
        help="Number of frames to extract and write. Defaults to the frames common to every video.",
    )
    parser.add_argument(
        "--start-number",
        type=int,
        default=1,
        help="1-based source frame to start extracting from. Output folders are renumbered from frame1.",
    )
    parser.add_argument(
        "--frame-skip",
        type=int,
        default=1,
        help="Keep every Nth source frame after --start-number. 1 keeps every frame.",
    )
    parser.add_argument(
        "--ffmpeg",
        dest="ffmpeg_executable",
        default="ffmpeg",
        help="ffmpeg executable.",
    )
    parser.add_argument(
        "--ffprobe",
        dest="ffprobe_executable",
        default="ffprobe",
        help="ffprobe executable.",
    )
    parser.add_argument(
        "--ffmpeg-processes",
        type=int,
        default=1,
        help="Number of ffmpeg processes to run in parallel while extracting videos.",
    )
    parser.add_argument(
        "--skip-extract",
        action="store_true",
        help="Use existing frame images. Video files are not read.",
    )
    parser.add_argument(
        "--use-colmap",
        action="store_true",
        help="Estimate cameras with COLMAP. Frames are written to input with this flag and to images without it.",
    )
    parser.add_argument(
        "--image-extension",
        default=".png",
        help="Image extension written by ffmpeg and read by COLMAP.",
    )
    parser.add_argument(
        "--video-extension",
        default=".mp4",
        help="Video extension used to discover camera videos.",
    )
    parser.add_argument(
        "--colmap-executable",
        default="colmap",
        help="COLMAP executable.",
    )
    parser.add_argument(
        "--colmap-use-gpu",
        dest="colmap_use_gpu",
        default="1",
        help="Whether COLMAP SIFT extraction and matching should use GPU.",
    )
    args = parser.parse_args()
    if args.n_frames is not None and args.n_frames < 1:
        parser.error("--n-frames must be at least 1.")
    if args.start_number < 1:
        parser.error("--start-number must be at least 1.")
    if args.frame_skip < 1:
        parser.error("--frame-skip must be at least 1.")
    if args.ffmpeg_processes < 1:
        parser.error("--ffmpeg-processes must be at least 1.")
    return args


def main() -> None:
    args = parse_args()
    folder = args.path.resolve()
    frame_output_pattern = folder / "frame%d"
    image_dir_name = "input" if args.use_colmap else "images"
    image_output_pattern = frame_output_pattern / image_dir_name
    if args.skip_extract:
        n_complete = count_extracted_frames(image_output_pattern)
    else:
        videos = list_videos(folder, args.video_extension)
        n_complete = extract_videos(
            videos=videos,
            output_pattern=image_output_pattern,
            start_number=args.start_number,
            n_frames=args.n_frames,
            ffmpeg_executable=args.ffmpeg_executable,
            ffprobe_executable=args.ffprobe_executable,
            ffmpeg_processes=args.ffmpeg_processes,
            image_extension=args.image_extension,
            frame_skip=args.frame_skip,
        )
    n_frames = n_complete if args.n_frames is None else min(args.n_frames, n_complete)
    if args.use_colmap:
        run_video_colmap(
            output_pattern=frame_output_pattern,
            n_frames=n_frames,
            start_number=1,
            colmap_executable=args.colmap_executable,
            use_gpu=args.colmap_use_gpu,
        )
    print(f"Done: {folder}")


if __name__ == "__main__":
    main()
