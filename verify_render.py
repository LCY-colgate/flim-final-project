#!/usr/bin/env python3
"""Compare the first/middle/last frame of every rendered shot to normalized inputs."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess

def verify(edl_path, video_path, work, report_path):
    edl = json.loads(Path(edl_path).read_text())
    R = edl['summary']['parameters']['output_fps']
    video = edl['summary']['inputs'][0]['video']
    width, height = video['width'], video['height']
    frame_size = width * height * 3 // 2
    samples, expected = [], work / 'qa_expected_samples.yuv'
    with expected.open('wb') as destination:
        for shot in edl['segments']:
            for local in sorted({0, shot['frame_count']//2, shot['frame_count']-1}):
                output_frame = shot['output_start_frame'] + local
                source_frame = shot['source_start_frame'] + local
                samples.append({'segment': shot['segment'], 'location': shot['location'],
                                'output_frame': output_frame, 'source_frame': source_frame})
                with (work / f'normalized_{shot["location_index"]}.yuv').open('rb') as source:
                    source.seek(source_frame * frame_size)
                    data = source.read(frame_size)
                    if len(data) != frame_size:
                        raise ValueError('Missing expected source frame')
                    destination.write(data)
    def balanced_sum(expressions):
        if len(expressions) == 1:
            return expressions[0]
        middle = len(expressions) // 2
        return '(' + balanced_sum(expressions[:middle]) + '+' + balanced_sum(expressions[middle:]) + ')'
    select = balanced_sum([f'eq(n\\,{s["output_frame"]})' for s in samples])
    stats = (work / 'sample_psnr.log').resolve()
    graph = f'[0:v]select={select},setpts=N/({R}*TB)[actual];[actual][1:v]psnr=stats_file={stats}:stats_version=2[out]'
    command = ['ffmpeg', '-nostdin', '-hide_banner', '-v', 'info', '-i', str(video_path),
               '-f', 'rawvideo', '-pixel_format', 'yuv420p', '-video_size', f'{width}x{height}',
               '-framerate', str(R), '-i', str(expected), '-filter_complex', graph,
               '-map', '[out]', '-an', '-f', 'null', '-']
    with (work / 'content_verification.log').open('wb') as log:
        subprocess.run(command, stdout=subprocess.DEVNULL, stderr=log, check=True)
    rows = [line for line in stats.read_text().splitlines() if line.startswith('n:')]
    if len(rows) != len(samples):
        raise ValueError(f'Sample count mismatch: {len(rows)} vs {len(samples)}')
    for sample, row in zip(samples, rows):
        sample['psnr_y_db'] = float(re.search(r'psnr_y:([\d.inf]+)', row)[1])
        sample['psnr_average_db'] = float(re.search(r'psnr_avg:([\d.inf]+)', row)[1])
    minimum = min(s['psnr_y_db'] for s in samples)
    if minimum < 30:
        raise ValueError(f'Frame correspondence requires review: minimum luma PSNR {minimum:.2f} dB')
    digest = hashlib.sha256()
    with Path(video_path).open('rb') as source:
        for block in iter(lambda: source.read(4*1024*1024), b''):
            digest.update(block)
    report = dict(status='passed', sample_count=len(samples), minimum_luma_psnr_db=minimum,
                  mean_luma_psnr_db=sum(s['psnr_y_db'] for s in samples)/len(samples),
                  method='First, middle, and last decoded frame of every segment compared with the exact normalized source frame. H.264 preview is lossy.',
                  output_sha256=digest.hexdigest(), samples=samples)
    Path(report_path).write_text(json.dumps(report, ensure_ascii=False, indent=2))
    expected.unlink()
    print(f'Content verification passed: {len(samples)} samples; minimum luma PSNR {minimum:.2f} dB', flush=True)

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('edl', type=Path)
    parser.add_argument('video', type=Path)
    parser.add_argument('work', type=Path)
    parser.add_argument('report', type=Path)
    args = parser.parse_args()
    verify(args.edl, args.video, args.work, args.report)
