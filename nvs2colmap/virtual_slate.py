"""Virtual Slate finds and exports synchronized stationary footage from multiple cameras."""

import argparse
import json
import math
import shutil
import struct
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

import numpy as np


AUDIO_RATE = 4000
# Third-order Butterworth band-pass at 150–1750 Hz for the 4 kHz audio grid.
# Each section contains b0, b1, b2, a1, a2, with a0 normalized to one.
AUDIO_BANDPASS = (
    (0.5276243825019433, 0.0, -0.5276243825019433, -0.1245309818252126, -0.5095254494944288),
    (1.0, 2.0, 1.0, 1.5547273186518251, 0.685813239832055),
    (1.0, -2.0, 1.0, -1.7450204228140378, 0.795731671268255),
)


@dataclass
class Recording:
    path: Path
    fps: Fraction
    frames: int
    width: int
    height: int
    audio: np.ndarray
    motion: np.ndarray

    @property
    def duration(self):
        return self.frames / float(self.fps)


@dataclass
class Alignment:
    # A frame at reference time t was recorded at offset + rate * t.
    offset: float = 0.0
    rate: float = 1.0
    matches: int = 0
    median_correlation: float = 1.0
    audio_residual_p90_s: float = 0.0
    refinement_s: float = 0.0
    refinement_matches: int = 0
    refinement_residual_p90_s: float | None = None

    def local_time(self, reference_time):
        return self.offset + self.rate * reference_time

    def reference_time(self, local_time):
        return (local_time - self.offset) / self.rate


def gpmf_records(payload):
    offset = 0
    while offset + 8 <= len(payload):
        key, kind, size, count = struct.unpack_from('>4scBH', payload, offset)
        start = offset + 8
        length = size * count
        if start + length > len(payload):
            break
        yield key, kind, payload[start:start + length]
        offset = start + (length + 3) // 4 * 4


def imu_samples(payload):
    numeric = {b's': '>i2', b'S': '>u2', b'l': '>i4', b'L': '>u4'}
    samples = {}
    for key, _, device in gpmf_records(payload):
        if key != b'DEVC':
            continue
        for key, _, stream in gpmf_records(device):
            if key != b'STRM':
                continue
            scale = None
            for key, kind, raw in gpmf_records(stream):
                if kind not in numeric:
                    continue
                if key == b'SCAL':
                    scale = np.frombuffer(raw, dtype=numeric[kind]).astype(float)
                if key in (b'GYRO', b'ACCL') and scale is not None and scale.size in (1, 3):
                    values = np.frombuffer(raw, dtype=numeric[kind]).reshape(-1, 3)
                    if len(values) and np.all(scale > 0):
                        samples[key] = values / scale
    return samples


def probe_media(ffprobe, path, *options):
    command = [ffprobe, '-v', 'error', *options, '-of', 'json', str(path)]
    return json.loads(subprocess.check_output(command))


def read_motion(path, ffprobe, streams, video_start):
    motion = []
    with path.open('rb') as source:
        for stream in streams:
            time_base = Fraction(stream['time_base'])
            packets = probe_media(ffprobe, path, '-select_streams', str(stream['index']), '-show_packets',
                                  '-show_entries', 'packet=pts,duration,pos,size').get('packets', [])
            for packet in packets:
                if 'pts' not in packet or not packet.get('duration'):
                    continue
                position = packet.get('pos')
                if position is None or int(position) < 0:
                    raise ValueError(f'Could not locate GoPro telemetry packet in {path}')
                source.seek(int(position))
                size = int(packet['size'])
                payload = source.read(size)
                if len(payload) != size:
                    raise ValueError(f'Truncated GoPro telemetry packet in {path}')
                samples = imu_samples(payload)
                if b'GYRO' not in samples or b'ACCL' not in samples:
                    continue
                gyro = np.linalg.norm(samples[b'GYRO'], axis=1)
                accel = samples[b'ACCL']
                accel_delta = np.linalg.norm(accel - np.median(accel, axis=0), axis=1)
                start = float(packet['pts'] * time_base) - float(video_start)
                end = start + float(packet['duration'] * time_base)
                # Maxima preserve brief bumps, and the mean detects sustained turns.
                motion.append((start, end, gyro.max(), accel_delta.max(), gyro.mean()))
    motion.sort(key=lambda row: row[0])
    return np.asarray(motion).reshape(-1, 5)


def read_audio(path, ffmpeg, video_start, sample_count):
    # Preserve input timestamps so delayed audio and gaps remain aligned to the video clock.
    filters = (f'asetpts=PTS-({video_start})/TB,'
               f'aresample={AUDIO_RATE}:out_chlayout=mono:async=1:first_pts=0:min_hard_comp=0,'
               f'atrim=end_sample={sample_count}')
    command = [ffmpeg, '-v', 'error', '-nostdin', '-copyts', '-i', str(path), '-map', '0:a:0',
               '-af', filters, '-f', 'f32le', 'pipe:1']
    samples = np.frombuffer(subprocess.check_output(command), dtype='<f4')
    audio = np.zeros(sample_count, dtype=np.float32)
    count = min(sample_count, samples.size)
    audio[:count] = samples[:count]
    return audio


def read_recording(path, ffmpeg, ffprobe):
    info = probe_media(ffprobe, path, '-show_streams', '-show_entries',
                       'stream=index,codec_type,avg_frame_rate,nb_frames,width,height,start_pts,time_base:'
                       'stream_tags=handler_name')
    streams = info.get('streams', [])
    video = next((s for s in streams if s['codec_type'] == 'video'), None)
    if not video or video.get('avg_frame_rate', '0/0') == '0/0' or not int(video.get('nb_frames', 0)):
        raise ValueError(f'Could not read video frame count and rate: {path}')
    if not any(s['codec_type'] == 'audio' for s in streams):
        raise ValueError(f'No audio track for synchronization: {path}')
    telemetry = [s for s in streams if s['codec_type'] == 'data'
                 and 'GoPro MET' in s.get('tags', {}).get('handler_name', '')]
    fps = Fraction(video['avg_frame_rate'])
    frames = int(video['nb_frames'])
    video_start = video.get('start_pts', 0) * Fraction(video['time_base'])
    sample_count = math.ceil(frames / fps * AUDIO_RATE)
    motion = read_motion(path, ffprobe, telemetry, video_start)
    audio = read_audio(path, ffmpeg, video_start, sample_count)
    return Recording(path, fps, frames, video['width'], video['height'], prepare_audio(audio), motion)


def fft_length(minimum):
    return 1 << (minimum - 1).bit_length()


def prepare_audio(audio):
    # Odd reflection and steady-state initialization preserve the forward/backward filter at both edges.
    edge = 3 * (2 * len(AUDIO_BANDPASS) + 1)
    padded = np.pad(audio.astype(np.float64), edge, mode='reflect', reflect_type='odd')
    # The largest pole magnitude is below 0.9, so 512 zeros keep the circular tail below rounding error.
    length = fft_length(padded.size + 512)
    delay = np.exp(-2j * np.pi * np.fft.rfftfreq(length))
    delay_squared = delay**2
    response = np.ones_like(delay)
    for b0, b1, b2, a1, a2 in AUDIO_BANDPASS:
        response *= (b0 + b1 * delay + b2 * delay_squared) / (1 + a1 * delay + a2 * delay_squared)
    for _ in range(2):
        # DC gain is zero, so subtracting the first sample gives the steady-state initial condition.
        spectrum = np.fft.rfft(padded - padded[0], length)
        padded = np.fft.irfft(spectrum * response, length)[:padded.size][::-1]
    filtered = padded[edge:-edge].astype(np.float32)
    window = AUDIO_RATE // 2
    power = np.pad(filtered**2, (window // 2, (window - 1) // 2), mode='symmetric')
    total = np.r_[0, np.cumsum(power, dtype=np.float64)]
    energy = ((total[window:] - total[:-window]) / window).astype(np.float32)
    floor = max(1e-12, float(np.quantile(energy, 0.60)) * 0.1)
    return filtered / np.sqrt(np.maximum(energy, floor))


def audio_matches(reference, target):
    """Return audio matches with local delays in target time."""
    window = min(8 * AUDIO_RATE, len(reference) // 4, len(target) // 4)
    if window < AUDIO_RATE:
        return np.empty((0, 4))
    starts = np.unique(np.linspace(0, len(reference) - window, 21).astype(int))
    length = fft_length(len(target) + window - 1)
    spectrum = np.fft.rfft(target, length)
    total = np.r_[0, np.cumsum(target**2, dtype=np.float64)]
    energy = total[window:] - total[:-window]
    energy = np.maximum(energy, max(1e-12, float(np.median(energy)) * 0.1))
    matches = []
    for start in starts:
        clip = reference[start:start + window]
        normalizer = np.sqrt(np.sum(clip**2) * energy)
        if not np.any(normalizer):
            continue
        correlation = np.fft.irfft(spectrum * np.fft.rfft(clip[::-1], length), length)
        scores = np.abs(correlation[window - 1:len(target)]) / np.maximum(normalizer, 1e-12)
        peak = int(scores.argmax())
        alternatives = np.r_[scores[:max(0, peak - AUDIO_RATE // 8)], scores[peak + AUDIO_RATE // 8:]]
        ratio = scores[peak] / max(1e-12, float(alternatives.max(initial=0)))
        matches.append(((start + window / 2) / AUDIO_RATE, (peak - start) / AUDIO_RATE, scores[peak], ratio))
    return np.asarray(matches).reshape(-1, 4)


def fit_alignment(reference, target):
    matches = audio_matches(reference.audio, target.audio)
    matches = matches[(matches[:, 2] >= 0.065) & (matches[:, 3] >= 1.15)]
    if not len(matches):
        raise ValueError(f'No usable common audio for {target.path} against {reference.path}')
    times, lags, scores, _ = matches.T
    # Room reflections and moving sound sources can shift the best peak by several ms.
    consensus = np.abs(lags[:, None] - lags[None, :]) <= 0.06
    best = int(np.argmax(consensus @ scores))
    keep = consensus[best]
    if keep.sum() < 5 or np.ptp(times[keep]) < min(20, reference.duration * 0.35):
        raise ValueError(f'Insufficient consistent audio matches for {target.path} against {reference.path}')
    times, lags, scores = times[keep], lags[keep], scores[keep]
    offset = float(np.median(lags))
    drift = 0.0
    # Fit drift only inside a tight peak cluster that spans the take.
    # Multiple broader modes are usually acoustic paths, not clock drift.
    tight = np.abs(lags - offset) <= 0.009
    if tight.sum() >= 5 and np.ptp(times[tight]) >= np.ptp(times) * 0.65:
        drift, offset = signal_fit_drift(times[tight], lags[tight], scores[tight])
    residual = np.abs(lags - (offset + drift * times))
    return Alignment(offset, 1 + drift, int(keep.sum()), float(np.median(scores)),
                     float(np.quantile(residual, 0.90)))


def signal_fit_drift(times, lags, scores):
    drift, offset = np.polyfit(times, lags, 1, w=np.sqrt(scores))
    if abs(drift) > 0.0005:
        return 0.0, float(np.median(lags))
    return float(drift), float(offset)


def stationary_intervals(recording, gyro_limit, accel_limit, padding):
    start = end = 0.0
    intervals = []
    for left, right, gyro, accel, mean_gyro in recording.motion:
        if gyro > gyro_limit or accel > accel_limit or mean_gyro > gyro_limit * 0.8:
            if end > start:
                intervals.append((start + padding, end - padding))
            start = end = right
            continue
        if left > end + 0.01 or end <= start:
            if end > start:
                intervals.append((start + padding, end - padding))
            start = left
        end = min(right, recording.duration)
    if end > start:
        intervals.append((start + padding, end - padding))
    if not len(recording.motion):
        raise ValueError(f'No GoPro gyroscope and accelerometer samples in {recording.path}')
    return [(left, right) for left, right in intervals if right > left]


def common_intervals(all_intervals, alignments, reference_duration):
    overlap = [(0.0, reference_duration)]
    for intervals, alignment in zip(all_intervals, alignments):
        clock_intervals = [(alignment.reference_time(left), alignment.reference_time(right))
                           for left, right in intervals]
        overlap = [(max(start, left), min(end, right))
                   for start, end in overlap for left, right in clock_intervals
                   if min(end, right) > max(start, left)]
    return overlap


def refine_alignment(reference, target, alignment, intervals):
    """Resolve ambiguous long-window peaks using short, high-correlation events."""
    window = round(1.5 * AUDIO_RATE)
    radius = round(0.075 * AUDIO_RATE)
    step = max(1.5, sum(end - start for start, end in intervals) / 100)
    matches = []
    for start, end in intervals:
        for time in np.arange(start + 0.1, end - 1.6, step):
            source = round(time * AUDIO_RATE)
            guess = round(alignment.local_time(time) * AUDIO_RATE)
            if guess < radius or guess + window + radius > len(target.audio):
                continue
            clip = reference.audio[source:source + window]
            search = target.audio[guess - radius:guess + window + radius]
            energy = np.r_[0, np.cumsum(search**2, dtype=np.float64)]
            norm = np.linalg.norm(clip) * np.sqrt(energy[window:] - energy[:-window])
            scores = np.abs(np.correlate(search, clip, mode='valid')) / np.maximum(norm, 1e-12)
            peak = int(np.argmax(scores))
            matches.append(((peak - radius) / AUDIO_RATE, scores[peak]))
    if not matches:
        return
    lags, scores = np.asarray(matches).T
    strong = lags[scores >= max(0.10, np.quantile(scores, 0.75))]
    if len(strong) >= 5:
        correction = float(np.median(strong))
        alignment.offset += correction
        alignment.refinement_s = correction
        alignment.refinement_matches = len(strong)
        alignment.refinement_residual_p90_s = float(np.quantile(np.abs(strong - correction), 0.90))


def verify_clip(path, ffprobe, recording, fps, frame_count):
    info = probe_media(ffprobe, path, '-show_streams', '-show_packets', '-show_entries',
                       'stream=index,codec_type,width,height,time_base,start_pts,duration_ts,nb_frames:'
                       'packet=stream_index,pts')
    streams = info.get('streams', [])
    video = next((s for s in streams if s['codec_type'] == 'video'), None)
    if not video or (video['width'], video['height']) != (recording.width, recording.height):
        raise ValueError(f'Unexpected resolution in {path}')
    if not any(s['codec_type'] == 'audio' for s in streams):
        raise ValueError(f'Missing audio in {path}')
    ticks_per_frame = Fraction(1, fps) / Fraction(video['time_base'])
    duration = frame_count * ticks_per_frame
    if video.get('start_pts') != 0 or video.get('duration_ts') != duration:
        raise ValueError(f'Unexpected video start or duration in {path}')
    visible = sorted(p['pts'] for p in info.get('packets', [])
                     if p['stream_index'] == video['index'] and p.get('pts', -1) >= 0)
    if len(visible) != frame_count or any(pts != i * ticks_per_frame for i, pts in enumerate(visible)):
        raise ValueError(f'Unexpected presentation frame count or timestamps in {path}')
    return int(video['nb_frames']) - frame_count


def export_clip(ffmpeg, ffprobe, destination, recording, alignment, fps, start_frame, frame_count, encoder):
    start = start_frame / float(fps)
    duration = frame_count / float(fps)
    source_fps = float(recording.fps)
    local_start = alignment.local_time(start)
    drift = (alignment.rate - 1) * (frame_count - 1) / float(fps)
    first_frame = round((local_start + drift / 2) * source_fps)
    source_time = first_frame / source_fps
    max_grid_error = max(abs(source_time - local_start), abs(source_time - local_start - drift))
    copy = encoder == 'copy' and recording.fps == fps
    if copy and max_grid_error > 0.65 / source_fps:
        raise ValueError(f'Drift would exceed the stream-copy tolerance in {recording.path}; use --encoder libx265')
    if encoder == 'copy' and not copy:
        raise ValueError('Mixed frame rates require --encoder libx265 or --encoder hevc_nvenc')

    command = [ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin', '-y']
    if copy:
        command.extend(['-ss', f'{source_time:.9f}', '-i', str(recording.path), '-c', 'copy'])
    else:
        decode_start = max(0, math.floor((local_start - 1 / source_fps) * source_fps))
        seek = decode_start / source_fps
        phase = local_start - seek + 0.5 / source_fps
        if encoder == 'hevc_nvenc':
            command.extend(['-hwaccel', 'cuda', '-hwaccel_output_format', 'cuda'])
        command.extend(['-ss', f'{max(0, seek - 0.0001):.9f}', '-i', str(recording.path)])
        command.extend(['-vf', f'setpts=(PTS-STARTPTS-{phase:.12f}/TB)/{alignment.rate:.12f},'
                        f'fps={fps}:start_time=0:round=up', '-frames:v', str(frame_count)])
        command.extend(['-af', f'atrim=start={local_start - seek:.9f},asetpts=PTS-STARTPTS,'
                        f'atempo={alignment.rate:.12f},apad', '-c:a', 'aac', '-b:a', '192k'])
        command.extend(['-c:v', encoder, '-tag:v', 'hvc1'])
        if encoder == 'hevc_nvenc':
            command.extend(['-preset', 'p4', '-rc', 'constqp', '-qp', '19'])
        else:
            command.extend(['-preset', 'fast', '-crf', '18'])
        first_frame = round(local_start * source_fps)
        source_time = first_frame / source_fps
        max_grid_error = 0.5 / source_fps

    # MP4 edit lists hide the preceding keyframe and any dependent pre-roll packets.
    temporary = destination.with_suffix('.partial.mp4')
    command.extend(['-t', f'{duration:.9f}', '-map', '0:v:0', '-map', '0:a:0', '-map_metadata', '-1',
                    '-map_chapters', '-1', '-write_tmcd', '0', '-avoid_negative_ts', 'disabled',
                    '-use_editlist', '1', '-movie_timescale', str(fps.numerator),
                    '-video_track_timescale', str(fps.numerator), str(temporary)])
    if destination.exists() or temporary.exists():
        raise ValueError(f'Output already exists: {destination}')
    try:
        subprocess.run(command, check=True)
        preroll = verify_clip(temporary, ffprobe, recording, fps, frame_count)
        temporary.rename(destination)
    finally:
        temporary.unlink(missing_ok=True)
    return {'video': destination.name, 'source_start_s': source_time, 'source_first_frame': first_frame,
            'max_frame_grid_error_s': max_grid_error, 'hidden_preroll_frames': preroll}


def process_take(index, recordings, args, ffmpeg, ffprobe, pool):
    reference = recordings[0]
    alignments = [Alignment(), *pool.map(lambda target: fit_alignment(reference, target), recordings[1:])]
    stationary = [stationary_intervals(rec, args.gyro_limit, args.accel_limit, args.padding)
                  for rec in recordings]
    common = common_intervals(stationary, alignments, reference.duration)
    list(pool.map(lambda pair: refine_alignment(reference, *pair, common), zip(recordings[1:], alignments[1:])))
    common = common_intervals(stationary, alignments, reference.duration)
    fps = reference.fps
    margin = 0.5 / min(float(rec.fps) for rec in recordings)
    clips = []
    for start, end in common:
        first = math.ceil((start + margin) * fps)
        last = math.floor((end - margin) * fps)
        count = last - first
        if count / fps < args.min_duration:
            continue
        name = f'take_{index:02d}_clip_{len(clips) + 1:02d}'
        clip = {'directory': name, 'reference_start_s': float(first / fps), 'reference_end_s': float(last / fps),
                'frame_count': count, 'duration_s': float(count / fps), 'views': []}
        clips.append(clip)
        print(f'{name}: {first / float(fps):.3f}–{last / float(fps):.3f} s, {count} frames', flush=True)
        if args.analyze_only:
            continue
        directory = args.output / name
        directory.mkdir(exist_ok=False)
        jobs = [pool.submit(export_clip, ffmpeg, ffprobe, directory / f'{rec.path.parent.name}.mp4', rec, alignment,
                            fps, first, count, args.encoder) for rec, alignment in zip(recordings, alignments)]
        clip['views'] = [job.result() for job in jobs]
    if not clips:
        print(f'Take {index}: no common stationary interval reaches {args.min_duration:g} s', flush=True)
    return {'take': index, 'reference_view': reference.path.parent.name, 'fps': str(fps),
            'sources': [{'view': rec.path.parent.name, 'path': rec.path.relative_to(args.input).as_posix(),
                         'duration_s': rec.duration, 'stationary_intervals_s': intervals,
                         'alignment': vars(alignment)}
                        for rec, intervals, alignment in zip(recordings, stationary, alignments)],
            'clips': clips}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path, help='Directory with one subdirectory per camera and MP4 files per take')
    parser.add_argument('output', type=Path, help='New output directory for clips and alignment.json')
    parser.add_argument('--ffmpeg', default='ffmpeg', help='Path to the FFmpeg executable')
    parser.add_argument('--ffprobe', help='Path to ffprobe (defaults to beside FFmpeg, then PATH)')
    parser.add_argument('--gyro-limit', type=float, default=0.025, help='Peak angular velocity in rad/s')
    parser.add_argument('--accel-limit', type=float, default=0.18, help='Peak acceleration change in m/s²')
    parser.add_argument('--padding', type=float, default=0.75, help='Seconds to trim from each stationary boundary')
    parser.add_argument('--min-duration', type=float, default=2.0, help='Minimum usable common clip length in seconds')
    parser.add_argument('--jobs', type=int, default=3, help='Number of concurrent readers or exporters')
    parser.add_argument('--encoder', choices=['copy', 'libx265', 'hevc_nvenc'], default='copy',
                        help='Copy HEVC packets by default, or resample and encode a common frame grid')
    parser.add_argument('--analyze-only', action='store_true', help='Write the alignment and intervals without MP4s')
    args = parser.parse_args()
    if min(args.gyro_limit, args.accel_limit, args.min_duration, args.jobs) <= 0 or args.padding < 0:
        parser.error('Motion limits, minimum duration, and jobs must be positive, and padding must be nonnegative')
    if not args.input.is_dir():
        parser.error(f'Input directory does not exist: {args.input}')
    views = sorted(p for p in args.input.iterdir() if p.is_dir())
    groups = [sorted(p for p in view.iterdir() if p.is_file() and p.suffix.lower() == '.mp4') for view in views]
    if len(groups) < 2 or not groups[0] or len({len(group) for group in groups}) != 1:
        parser.error('Use at least two camera directories with the same nonzero number of MP4 files')
    ffmpeg = shutil.which(args.ffmpeg)
    if not ffmpeg:
        parser.error(f'FFmpeg executable was not found: {args.ffmpeg}')
    ffmpeg_path = Path(ffmpeg)
    adjacent_probe = ffmpeg_path.with_name(f'ffprobe{ffmpeg_path.suffix}')
    ffprobe = shutil.which(args.ffprobe) if args.ffprobe else shutil.which(str(adjacent_probe)) or shutil.which('ffprobe')
    if not ffprobe:
        parser.error(f'ffprobe executable was not found: {args.ffprobe or adjacent_probe}; use --ffprobe to set its path')
    args.output.mkdir(parents=True, exist_ok=False)
    report = {'source_root': str(args.input.absolute()), 'analysis_only': args.analyze_only,
              'motion_thresholds': {'gyro_rad_s': args.gyro_limit, 'acceleration_delta_m_s2': args.accel_limit,
                                    'boundary_padding_s': args.padding, 'min_duration_s': args.min_duration},
              'take_order': 'Filename order within each view, checked by matching audio',
              'time_mapping': 'source_time_s = offset + rate * reference_time_s',
              'audio_residuals': 'Long-window residuals describe the initial fit. Short-window residuals describe the refinement.',
              'frame_count': 'Use the presentation count per clip. MP4 stream copy can include hidden pre-roll.',
              'encoder': args.encoder, 'takes': []}
    with ThreadPoolExecutor(args.jobs) as pool:
        for index, paths in enumerate(zip(*groups), 1):
            print(f'Analyzing take {index}: {", ".join(p.name for p in paths)}', flush=True)
            recordings = list(pool.map(lambda path: read_recording(path, ffmpeg, ffprobe), paths))
            report['takes'].append(process_take(index, recordings, args, ffmpeg, ffprobe, pool))
    (args.output / 'alignment.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n',
                                              encoding='utf-8')


if __name__ == '__main__':
    main()
