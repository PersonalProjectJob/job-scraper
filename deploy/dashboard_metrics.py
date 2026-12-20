"""Run on the Docker host. Publish only whitelisted counters to Web's storage volume."""
import argparse
import json
import re
import socket
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path


PROXY_EVENT = re.compile(
    r'proxy config domain=([\w.-]{1,100}) status=(enabled|disabled_by_env|empty|load_failed)\b'
    r'(?: proxy_count=(\d+))?'
)
TIMEOUT = re.compile(
    r'\b(?:timed out|TimeoutError|ERR_TIMED_OUT|curl: \(28\)|timeout waiting for|'
    r'timeout \d+ms exceeded|extractor batch for [\w.-]+ exceeded \d+s\b)', re.I,
)
PUBLISH = """
import os, sys, tempfile
directory = '/app/storage'
with tempfile.NamedTemporaryFile(dir=directory, delete=False) as f:
    f.write(sys.stdin.buffer.read())
    f.flush()
    os.fchmod(f.fileno(), 0o644)
os.replace(f.name, directory + '/dashboard-metrics.json')
"""


def docker(*args, **options):
    return subprocess.run(
        ['docker', *args], text=True, errors='replace', check=True, timeout=6,
        stdout=subprocess.PIPE, **options,
    ).stdout


def cpu_counters():
    with Path('/proc/stat').open() as fp:
        values = [int(x) for x in fp.readline().split()[1:9]]
    return sum(values), values[3] + values[4]  # idle + iowait


def host_usage():
    total0, idle0 = cpu_counters()
    time.sleep(1)
    total1, idle1 = cpu_counters()
    total = total1 - total0
    mem = {row.split(':')[0]: int(row.split()[1])
           for row in Path('/proc/meminfo').read_text().splitlines()}
    return {
        'cpu_pct': round(100 * (total - (idle1 - idle0)) / total, 1) if total > 0 else None,
        'memory_used_mb': round((mem['MemTotal'] - mem['MemAvailable']) / 1024),
        'memory_total_mb': round(mem['MemTotal'] / 1024),
    }


def observations(container):
    # No raw worker output, proxy addresses or credentials are published.
    try:
        lines = docker('logs', '--timestamps', '--since', '20m', '--tail', '1000',
                       container, stderr=subprocess.STDOUT).splitlines()
    except subprocess.SubprocessError:
        return None
    proxies = {}
    for line in lines:
        match = PROXY_EVENT.search(line)
        if match:
            domain, status, count = match.groups()
            timestamp = line.split(' ', 1)[0]
            if re.fullmatch(r'[\dT:.-]+Z', timestamp):
                proxies[domain] = dict(status=status, count=int(count) if count else None, at=timestamp)
    return {'lines': len(lines), 'timeouts': sum(bool(TIMEOUT.search(line)) for line in lines),
            'proxies': proxies}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', required=True)
    parser.add_argument('--publish', action='store_true')
    args = parser.parse_args()
    containers = docker('ps', '-a', '--filter', f'label=com.docker.compose.project={args.project}',
                        '--filter', 'label=com.docker.compose.oneoff=False',
                        '--format', '{{.ID}} {{.Label "com.docker.compose.service"}} {{.State}}')
    snapshot = dict(host=socket.gethostname(), services=[], **host_usage())
    web = []
    for line in containers.splitlines():
        container, service, state = line.split()
        if service not in ('web', 'harvester', 'extractor'):
            continue
        row = dict(service=service, state=state)
        if service == 'web' and state == 'running':
            web.append(container)
        elif service != 'web' and state == 'running':
            row['logs'] = observations(container)
        snapshot['services'].append(row)
    snapshot['measured_at'] = datetime.now(timezone.utc).isoformat()
    if args.publish:
        if not web:
            raise SystemExit('No running Web service')
        for container in web:
            docker('exec', '-i', container, 'python', '-B', '-c', PUBLISH, input=json.dumps(snapshot))
    else:
        print(json.dumps(snapshot))


if __name__ == '__main__':
    main()
