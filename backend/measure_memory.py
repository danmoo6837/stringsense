"""Measure the real API including transcription and MuseScore in a fresh container.

Start a separate backend with its outputs bind-mounted, then run this script.
The in-container sampler (~a small Python process) is included in measurements.
"""
import argparse
import json
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen

SAMPLER = r'''
import json, sys, time
from pathlib import Path
out = Path(sys.argv[1])
cg = Path('/sys/fs/cgroup')
assert (cg/'memory.current').exists(), 'cgroup v2 memory accounting required'
while not (out/'stop').exists():
    stat = dict(line.split() for line in (cg/'memory.stat').read_text().splitlines())
    current = int((cg/'memory.current').read_text())
    peak = int((cg/'memory.peak').read_text()) if (cg/'memory.peak').exists() else None
    try:
        phase = (out/'phase.txt').read_text().strip()
    except OSError:
        phase = 'transition'
    print(json.dumps(dict(time=time.time(), phase=phase, current=current,
        working_set=max(0,current-int(stat.get('inactive_file',0))),
        anon=int(stat.get('anon',0)), file=int(stat.get('file',0)),
        kernel_peak=peak, swap=int((cg/'memory.swap.current').read_text()))), flush=True)
    time.sleep(.1)
'''


def analyze(base, path):
    boundary = uuid.uuid4().hex
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
            'Content-Type: audio/wav\r\n\r\n').encode() + path.read_bytes() + f'\r\n--{boundary}--\r\n'.encode()
    start = time.monotonic()
    request = Request(base + '/analyze', data=body,
                      headers={'Content-Type': 'multipart/form-data; boundary=' + boundary})
    with urlopen(request, timeout=600) as response:
        result = json.load(response)
    elapsed = time.monotonic() - start
    with urlopen(base + result['pdf_url'], timeout=30) as response:
        assert response.read(5) == b'%PDF-', 'Missing generated PDF'
    return dict(seconds=elapsed, job_id=result['job_id'], notes=result['note_count'])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--container', default='stringsense-memory-backend')
    parser.add_argument('--base-url', default='http://127.0.0.1:8002')
    parser.add_argument('--repeat-long', type=int, default=1)
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    source = root/'data/inputs/audio_mono-mic/solo/00_BN2-166-Ab_solo_mic.wav'
    out = root/'data/outputs'/('memory_' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ'))
    out.mkdir(parents=True)
    remote = '/app/backend/data/outputs/' + out.name
    print('OUTPUT', out, flush=True)
    with urlopen(args.base_url + '/openapi.json', timeout=30) as response:
        assert response.status == 200
    # Repeat source audio to exactly 60 seconds; this is a length stress input.
    import numpy as np
    import soundfile as sf
    audio, sr = sf.read(source, always_2d=True)
    longer = out/'repeated_60s.wav'
    sf.write(longer, np.tile(audio, (int(np.ceil(60*sr/len(audio))),1))[:60*sr], sr, subtype='PCM_16')
    (out/'phase.txt').write_text('idle_cold')
    metadata = json.loads(subprocess.check_output(['docker','inspect',args.container]))[0]
    results = dict(container=args.container, image=metadata['Image'],
                   memory_limit=metadata['HostConfig']['Memory'], source=str(source),
                   source_seconds=len(audio)/sr, sample_interval_seconds=.1, runs=[])
    with (out/'samples.ndjson').open('w', encoding='utf-8') as samples:
        monitor = subprocess.Popen(['docker','exec',args.container,'python','-u','-c',SAMPLER,remote],
                                   stdout=samples, stderr=subprocess.PIPE, text=True)
        try:
            time.sleep(5)
            if monitor.poll() is not None:
                raise RuntimeError(monitor.stderr.read())
            phases = [('first_sample',source),('warm_sample',source)] + [
                (f'stress_60s_{i+1}', longer) for i in range(args.repeat_long)]
            for phase, path in phases:
                (out/'phase.txt').write_text(phase)
                print('RUN', phase, flush=True)
                try:
                    result = analyze(args.base_url,path)
                    results['runs'].append(dict(phase=phase, **result))
                    print(json.dumps(results['runs'][-1]), flush=True)
                except Exception as error:
                    results['runs'].append(dict(phase=phase, error=str(error)))
                    print('ERROR', str(error), flush=True)
                    break
                (out/'phase.txt').write_text('idle_after_' + phase)
                time.sleep(5)
        finally:
            (out/'stop').touch()
            try:
                monitor.wait(timeout=10)
            except subprocess.TimeoutExpired:
                monitor.terminate()
                monitor.wait(timeout=10)
    records = [json.loads(line) for line in (out/'samples.ndjson').read_text().splitlines() if line]
    results['phases'] = {}
    for phase in dict.fromkeys(r['phase'] for r in records):
        rows = [r for r in records if r['phase'] == phase]
        results['phases'][phase] = dict(samples=len(rows), **{
            f'{key}_max_mib': round(max(r[key] or 0 for r in rows)/2**20,2)
            for key in ('current','working_set','anon','file','kernel_peak','swap')})
    (out/'summary.json').write_text(json.dumps(results,indent=2), encoding='utf-8')
    logs = subprocess.run(['docker','logs',args.container],capture_output=True,text=True,encoding='utf-8',errors='replace')
    (out/'backend.log').write_text(logs.stdout+logs.stderr,encoding='utf-8')
    print(json.dumps(results,indent=2), flush=True)


if __name__ == '__main__':
    main()
