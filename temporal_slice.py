#!/usr/bin/env python3
"""Frame-accurate rotating temporal slice editor. Python 3 + FFmpeg/ffprobe."""
import argparse
import csv
import hashlib
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

DEFAULTS = dict(duration=25.0, shot_duration=2.0, absolute_start=3.0,
                absolute_step=2.0, angle_step=15, spacing=1.4, output_fps=24)
EPS = 1e-8

def require(condition, message):
    if not condition:
        raise ValueError(message)

def nearest(value):
    return math.floor(value + 0.5 + 1e-9)

def frame_count(seconds, fps, label):
    exact = seconds * fps
    require(abs(exact - nearest(exact)) < 1e-6,
            f'{label} * output_fps must be an integer; received {exact}')
    return nearest(exact)

def make_plan(parameters, clips):
    p = {**DEFAULTS, **parameters}
    n = len(clips)
    require(n > 0 and n % 2 == 1, 'An odd input count is required; even counts need an explicit pivot policy.')
    T, j, R = p['duration'], p['shot_duration'], p['output_fps']
    a, step, d, angle_step = p['absolute_start'], p['absolute_step'], p['spacing'], p['angle_step']
    require(all(math.isfinite(float(v)) for v in p.values()), 'Parameters must be finite numbers.')
    require(T > 0 and j > 0 and R > 0 and step > 0 and d >= 0 and a >= 0, 'Invalid nonpositive parameter.')
    require(isinstance(R, int), 'output_fps must be an integer.')
    require(angle_step > 0 and abs(180 / angle_step - round(180 / angle_step)) < EPS
            and abs(90 / angle_step - round(90 / angle_step)) < EPS,
            'angle_step must divide 180 and include 90 degrees.')
    tf, jf = frame_count(T, R, 'duration'), frame_count(j, R, 'shot_duration')
    angles = [i * angle_step for i in range(round(180 / angle_step) + 1)]
    nonvertical = [v for v in angles if abs(v - 90) > EPS]
    M = max(abs(math.tan(math.radians(v))) for v in nonvertical)
    bad = [v for v in nonvertical if (n - 1) * d / 2 * abs(math.tan(math.radians(v))) + j / 2 > T / 2 + EPS]
    max_spacing = (T - j) / ((n - 1) * M) if n > 1 and M > EPS else None
    require(not bad, f'Out-of-range angles {bad}; spacing must be <= {max_spacing}. Parameters were not changed.')
    plan = []
    output_frame = 0

    def append(phase, round_id, angle, k, lo, count):
        nonlocal output_frame
        hi = lo + count / R
        require(lo >= -EPS and hi <= T + EPS, f'Invalid interval at {phase}/{angle}/{k}: [{lo},{hi})')
        start = nearest(max(0.0, lo) * R)
        require(start >= 0 and start + count <= tf, f'Quantized interval out of range: {angle}/{k}')
        clip = clips[k]
        plan.append(dict(segment=len(plan) + 1, phase=phase, round=round_id, angle=angle,
                         location=clip['location'], location_index=k, source_path=clip['path'],
                         usable_start_seconds=clip.get('usable_start_seconds', 0),
                         normalized_source_in=lo, normalized_source_out=hi,
                         source_start_frame=start, source_end_frame=start + count,
                         quantized_source_in=start / R, quantized_source_out=(start + count) / R,
                         quantization_error_seconds=start / R - lo,
                         output_start_frame=output_frame, output_end_frame=output_frame + count,
                         output_in=output_frame / R, output_out=(output_frame + count) / R,
                         frame_count=count, duration=count / R))
        output_frame += count

    absolute_rounds = 0
    u = a
    while u + j <= T / 2 - j / 2 + EPS:
        for k in range(n):
            append('absolute', absolute_rounds, None, k, u, jf)
        absolute_rounds += 1
        u = a + absolute_rounds * step
    for round_id, theta in enumerate(angles):
        if abs(theta - 90) < EPS:
            append('relative', round_id, theta, n // 2, 0, tf)
        else:
            tangent = math.tan(math.radians(theta))
            for k in range(n):
                x = (k - (n - 1) / 2) * d
                append('relative', round_id, theta, k, T / 2 + x * tangent - j / 2, jf)
    summary = dict(parameters=p, order=[c['location'] for c in clips], center=clips[n // 2]['location'],
                   segments=len(plan), frames=output_frame, duration_seconds=output_frame / R,
                   absolute_rounds=absolute_rounds, rotational_rounds=len(angles), spacing_max=max_spacing,
                   maximum_quantization_error_seconds=max(abs(s['quantization_error_seconds']) for s in plan))
    verify_plan(plan, summary)
    return plan, summary

def verify_plan(plan, summary):
    p, n = summary['parameters'], len(summary['order'])
    grouped = {}
    previous_end = 0
    for s in plan:
        require(s['output_start_frame'] == previous_end, 'Output gap or overlap.')
        previous_end = s['output_end_frame']
        grouped.setdefault((s['phase'], s['round']), []).append(s)
        expected = p['duration'] if s['angle'] == 90 else p['shot_duration']
        require(s['frame_count'] == frame_count(expected, p['output_fps'], 'segment'), 'Segment length mismatch.')
    for group in grouped.values():
        indices = [s['location_index'] for s in group]
        require(indices == ([n // 2] if group[0]['angle'] == 90 else list(range(n))), 'Location order mismatch.')
    vertical = [s for s in plan if s['angle'] == 90]
    require(len(vertical) == 1 and vertical[0]['source_start_frame'] == 0, '90-degree special case mismatch.')
    ends = [[(s['location_index'], s['source_start_frame'], s['source_end_frame']) for s in plan
             if s['phase'] == 'relative' and s['angle'] == theta] for theta in [0, 180]]
    require(ends[0] == ends[1], '0/180-degree intervals differ.')
    for s in plan:
        if s['phase'] != 'relative' or s['angle'] in [0, 90, 180]:
            continue
        opposite = next(t for t in plan if t['phase'] == 'relative'
                        and abs(t['angle'] - (180 - s['angle'])) < EPS
                        and t['location_index'] == s['location_index'])
        require(abs(s['normalized_source_in'] + opposite['normalized_source_out'] - p['duration']) < EPS,
                'Positive/negative slope symmetry mismatch.')

def capture(args):
    return subprocess.check_output(args, stderr=subprocess.PIPE)

def probe(path, frames=False):
    args = ['ffprobe', '-v', 'error']
    if frames:
        args += ['-count_frames']
    return json.loads(capture(args + ['-show_streams', '-show_format', '-of', 'json', str(path)]))

def input_info(manifest, summary, include_audio):
    infos, errors = [], []
    p = summary['parameters']
    for clip in manifest['clips']:
        path = Path(clip['path'])
        if not path.is_file():
            errors.append(f'Missing input: {path}')
            continue
        data = probe(path)
        video = next(s for s in data['streams'] if s['codec_type'] == 'video')
        already = clip.get('already_time_corrected')
        capture_fps, scan_fps = clip.get('capture_fps'), clip.get('scan_fps')
        factor = 1.0
        if already is True:
            pass
        elif already is False and capture_fps and scan_fps and capture_fps > 0 and scan_fps > 0:
            factor = scan_fps / capture_fps
        else:
            errors.append(f'{clip["location"]}: confirm corrected playback or supply capture_fps and scan_fps.')
        offset = clip.get('usable_start_seconds')
        if offset is None or offset < 0:
            errors.append(f'{clip["location"]}: usable_start_seconds must be explicitly supplied and nonnegative.')
            offset = 0
        duration = float(video['duration'])
        available = duration * factor - offset
        shortfall = max(0.0, p['duration'] - available)
        allowed = clip.get('end_padding', 'reject')
        if shortfall > 1e-6 and allowed != 'hold_last':
            errors.append(f'{clip["location"]}: only {available:.9f}s available; need {p["duration"]:.9f}s. No padding was applied.')
        if allowed == 'hold_last' and shortfall > clip.get('max_end_padding_seconds', 0) + 1e-6:
            errors.append(f'{clip["location"]}: padding exceeds explicitly permitted maximum.')
        audio = [s for s in data['streams'] if s['codec_type'] == 'audio']
        if include_audio and not audio:
            errors.append(f'{clip["location"]}: audio requested, but no audio stream exists.')
        infos.append(dict(location=clip['location'], path=str(path), video=video,
                          audio_streams=len(audio), input_duration=duration, timing_factor=factor,
                          normalized_usable_duration=available, required_end_padding_seconds=shortfall,
                          usable_start_seconds=offset,
                          usable_start_frame=nearest(offset * p['output_fps']),
                          offset_quantization_error_seconds=nearest(offset * p['output_fps']) / p['output_fps'] - offset))
    if infos:
        formats = {(i['video']['width'], i['video']['height'], i['video'].get('sample_aspect_ratio', '1:1'),
                    i['video']['pix_fmt'], i['video'].get('color_range'), i['video'].get('color_space'),
                    i['video'].get('color_transfer'), i['video'].get('color_primaries')) for i in infos}
        if len(formats) != 1:
            errors.append('Input formats differ. An explicit normalization policy is required; framing was not changed.')
        if infos[0]['video']['pix_fmt'] != 'yuv420p':
            errors.append('This MP4 preview renderer accepts yuv420p sources. Explicit pixel-format normalization is required for other formats.')
    return infos, errors

def ffmpeg(arguments, logfile):
    with open(logfile, 'wb') as log:
        subprocess.run(['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'warning', '-n'] + arguments,
                       stdout=subprocess.DEVNULL, stderr=log, check=True)

def tempo_filters(speed):
    values = []
    while speed < 0.5:
        values.append(0.5)
        speed /= 0.5
    while speed > 2:
        values.append(2.0)
        speed /= 2.0
    return ','.join(f'atempo={v:.12g}' for v in values + [speed])

def copy_interval(source, destination, offset, count):
    source.seek(offset)
    remaining = count
    while remaining:
        data = source.read(min(4 * 1024 * 1024, remaining))
        require(bool(data), 'Unexpected end of normalized media; no padding or skipped frames permitted.')
        destination.write(data)
        remaining -= len(data)

def render(manifest, infos, plan, summary, output, work, include_audio, crf, master):
    p = summary['parameters']
    R, tf = p['output_fps'], frame_count(p['duration'], p['output_fps'], 'duration')
    v = infos[0]['video']
    width, height = v['width'], v['height']
    require(width % 2 == 0 and height % 2 == 0, 'yuv420p dimensions must be even.')
    bytes_per_frame = width * height * 3 // 2
    needed = bytes_per_frame * tf * len(infos)
    require(shutil.disk_usage(work).free > needed + 2 * 1024**3, 'Insufficient scratch storage for lossless decoded frames.')
    normalized = []
    audio_files = []
    for k, info in enumerate(infos):
        clip = manifest['clips'][k]
        raw = work / f'normalized_{k}.yuv'
        factor, offset = info['timing_factor'], info['usable_start_frame']
        filters = [f'setpts=(PTS-STARTPTS)*{factor:.14g}']
        if info['required_end_padding_seconds'] > 1e-6:
            filters.append(f'tpad=stop_mode=clone:stop_duration={info["required_end_padding_seconds"] + 1/R:.14g}')
        filters += [f'fps=fps={R}:start_time=0:round=near:eof_action=pass',
                    f'trim=start_frame={offset}:end_frame={offset+tf}', 'setpts=PTS-STARTPTS']
        print(f'Normalizing {k+1}/{len(infos)}: {info["location"]}', flush=True)
        ffmpeg(['-i', info['path'], '-map', '0:v:0', '-an', '-vf', ','.join(filters),
                '-fps_mode', 'passthrough', '-pix_fmt', 'yuv420p', '-c:v', 'rawvideo', '-threads', '2',
                '-f', 'rawvideo', str(raw)], work / f'normalize_{k}.log')
        require(raw.stat().st_size == tf * bytes_per_frame,
                f'{info["location"]}: normalized frame count differs from {tf}; rendering stopped.')
        normalized.append(raw)
        if include_audio:
            audio = work / f'normalized_{k}.s16le'
            af = f'asetpts=PTS-STARTPTS,{tempo_filters(1/factor)},aresample=48000'
            if info['required_end_padding_seconds'] > 1e-6:
                af += f',apad=pad_dur={info["required_end_padding_seconds"] + 1/R}'
            af += f',atrim=start={offset/R:.14g}:duration={tf/R:.14g},asetpts=PTS-STARTPTS'
            ffmpeg(['-i', info['path'], '-map', '0:a:0', '-vn', '-af', af, '-ac', '2', '-ar', '48000',
                    '-c:a', 'pcm_s16le', '-f', 's16le', str(audio)], work / f'audio_{k}.log')
            require(audio.stat().st_size == round(tf/R*48000)*4, 'Normalized audio length mismatch.')
            audio_files.append(audio)
    audio_timeline = work / 'audio_timeline.s16le'
    if include_audio:
        with audio_timeline.open('wb') as dest:
            for s in plan:
                start = round(s['source_start_frame'] / R * 48000)
                end = round(s['source_end_frame'] / R * 48000)
                with audio_files[s['location_index']].open('rb') as source:
                    copy_interval(source, dest, start*4, (end-start)*4)
    output.parent.mkdir(parents=True, exist_ok=True)
    require(not output.exists(), f'Output already exists: {output}; originals and prior renders are never overwritten.')
    command = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'warning', '-n',
               '-f', 'rawvideo', '-pixel_format', 'yuv420p', '-video_size', f'{width}x{height}',
               '-framerate', str(R), '-i', 'pipe:0']
    if include_audio:
        command += ['-f', 's16le', '-ar', '48000', '-ac', '2', '-i', str(audio_timeline),
                    '-map', '0:v:0', '-map', '1:a:0', '-c:a', 'aac', '-b:a', '256k']
    else:
        command += ['-an']
    command += ['-c:v', 'libx264', '-preset', 'fast', '-threads', '8', '-pix_fmt', 'yuv420p',
                '-vf', 'setsar=' + v.get('sample_aspect_ratio', '1:1').replace(':', '/'),
                '-qp' if master else '-crf', '0' if master else str(crf),
                '-fps_mode', 'passthrough', '-video_track_timescale', str(R*1000)]
    for key, arg in [('color_range', '-color_range'), ('color_space', '-colorspace'),
                     ('color_transfer', '-color_trc'), ('color_primaries', '-color_primaries')]:
        if v.get(key) not in [None, 'unknown', 'reserved']:
            command += [arg, v[key]]
    command += ['-movflags', '+faststart', str(output)]
    frame_hashes = work / 'expected_frames.sha256'
    with (work / 'render.log').open('wb') as log, frame_hashes.open('w') as hashes:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stderr=log)
        try:
            for s in plan:
                with normalized[s['location_index']].open('rb') as source:
                    source.seek(s['source_start_frame'] * bytes_per_frame)
                    for _ in range(s['frame_count']):
                        frame = source.read(bytes_per_frame)
                        require(len(frame) == bytes_per_frame, 'Unexpected missing frame.')
                        hashes.write(hashlib.sha256(frame).hexdigest() + '\n')
                        process.stdin.write(frame)
                if s['segment'] % 10 == 0 or s['segment'] == len(plan):
                    print(f'Rendered segments: {s["segment"]}/{len(plan)}', flush=True)
            process.stdin.close()
            require(process.wait() == 0, 'FFmpeg render failed; see render.log.')
        except BaseException:
            process.kill()
            process.wait()
            raise
    result = probe(output, frames=True)
    video = next(s for s in result['streams'] if s['codec_type'] == 'video')
    require(int(video['nb_read_frames']) == summary['frames'], 'Output decoded frame count mismatch.')
    require(abs(float(video['duration']) - summary['duration_seconds']) < 1e-5, 'Output duration mismatch.')
    require(video['width'] == width and video['height'] == height, 'Output framing mismatch.')
    require(video['avg_frame_rate'] == f'{R}/1', 'Output frame rate mismatch.')
    require(include_audio or not any(s['codec_type'] == 'audio' for s in result['streams']), 'Unexpected audio.')
    summary['verification'] = dict(decoded_output_frames=int(video['nb_read_frames']),
                                   duration_seconds=float(video['duration']),
                                   geometry_and_segment_checks='passed',
                                   source_frame_sequence_sha256=hashlib.sha256(frame_hashes.read_bytes()).hexdigest(),
                                   output_sha256=hashlib.file_digest(output.open('rb'), 'sha256').hexdigest()
                                   if hasattr(hashlib, 'file_digest') else None)
    summary['output'] = str(output)
    summary['encoding'] = dict(codec='H.264', crf=None if master else crf, lossless=master, audio=include_audio)
    print(f'Verified: {summary["frames"]} frames, {summary["duration_seconds"]:.6f}s', flush=True)

def self_test():
    clips = [dict(location=x, path=x, usable_start_seconds=0) for x in 'ABCDE']
    plan, summary = make_plan({}, clips)
    assert (summary['segments'], summary['frames'], summary['duration_seconds']) == (81, 4440, 185)
    assert summary['absolute_rounds'] == 4
    for angle, expected in [(45, 8.7), (75, 1.050257738807141), (105, 21.94974226119286)]:
        actual = next(s['normalized_source_in'] for s in plan if s['angle'] == angle and s['location_index'] == 0)
        assert abs(actual - expected) < 1e-8
    for changes in [dict(spacing=2), dict(angle_step=20), dict(shot_duration=2.01)]:
        try:
            make_plan(changes, clips)
        except ValueError:
            pass
        else:
            raise AssertionError(f'Invalid parameter accepted: {changes}')
    _, three = make_plan({}, clips[:3])
    assert three['duration_seconds'] == 121
    _, short = make_plan(dict(duration=598/24), clips)
    assert short['frames'] == 4438
    print('Self-tests passed: geometry, symmetry, boundaries, counts, invalid spacing/angles/frame lengths.')

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', nargs='?', type=Path)
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--self-test', action='store_true')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--edl-dir', type=Path)
    parser.add_argument('--work-dir', type=Path)
    parser.add_argument('--keep-work', action='store_true')
    parser.add_argument('--include-audio', action='store_true', help='Use the first audio stream of each input; all inputs must have audio.')
    parser.add_argument('--crf', type=int, default=16)
    parser.add_argument('--master', action='store_true', help='Encode lossless H.264 instead of the preview CRF.')
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return
    require(args.manifest is not None, 'A manifest is required.')
    for tool in ['ffmpeg', 'ffprobe']:
        require(shutil.which(tool), f'{tool} is required on PATH.')
    manifest = json.loads(args.manifest.read_text())
    plan, summary = make_plan(manifest.get('parameters', {}), manifest['clips'])
    infos, errors = input_info(manifest, summary, args.include_audio)
    summary['inputs'] = infos
    summary['validation_errors'] = errors
    print(f'Plan: {summary["segments"]} segments, {summary["frames"]} frames, {summary["duration_seconds"]:.6f}s', flush=True)
    for error in errors:
        print('ERROR: ' + error, file=sys.stderr)
    require(not errors, 'Input validation failed; nothing was rendered.')
    edl_dir = args.edl_dir or args.manifest.parent
    edl_dir.mkdir(parents=True, exist_ok=True)
    (edl_dir / 'edit_decisions.json').write_text(json.dumps(dict(summary=summary, segments=plan), ensure_ascii=False, indent=2))
    with (edl_dir / 'edit_decisions.csv').open('w', encoding='utf-8-sig', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=list(plan[0]))
        writer.writeheader()
        writer.writerows(plan)
    if args.dry_run:
        print('Dry run complete; no media rendered.')
        return
    require(args.output is not None, '--output is required for rendering.')
    parent = args.work_dir or Path(tempfile.gettempdir())
    parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix='temporal_slice_', dir=parent))
    summary['work_directory'] = str(work)
    render(manifest, infos, plan, summary, args.output, work, args.include_audio, args.crf, args.master)
    (edl_dir / 'verification.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    if not args.keep_work:
        shutil.rmtree(work)

if __name__ == '__main__':
    try:
        main()
    except (ValueError, subprocess.CalledProcessError) as error:
        print(f'ERROR: {error}', file=sys.stderr)
        sys.exit(1)
