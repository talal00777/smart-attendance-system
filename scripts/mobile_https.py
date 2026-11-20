"""Run an isolated mobile demo through a temporary Cloudflare Quick Tunnel.

Use --check for a local preflight, --download to fetch and verify cloudflared,
and --start to expose the demo over HTTPS.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import queue
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
from urllib.request import Request, urlopen
from urllib.error import URLError
from urllib.parse import urlsplit, urlencode
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

RELEASE_API = 'https://api.github.com/repos/cloudflare/cloudflared/releases/latest'
ASSET_NAME = 'cloudflared-windows-amd64.exe'
URL_PATTERN = re.compile(r'https://[a-z0-9]+(?:-[a-z0-9]+)*\.trycloudflare\.com(?=$|[\s/|])')


def inside(root: Path, relative: str) -> Path:
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError('Path must remain inside the project directory.')
    return path


def release_asset(metadata):
    if not isinstance(metadata, dict):
        raise ValueError('Invalid official release metadata.')
    version = metadata.get('tag_name', '')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,80}', version):
        raise ValueError('Invalid official release version.')
    assets = [asset for asset in metadata.get('assets', []) if asset.get('name') == ASSET_NAME]
    if len(assets) != 1:
        raise ValueError('Official Windows AMD64 download was not found uniquely.')
    asset = assets[0]
    url = asset.get('browser_download_url', '')
    expected_url = f'https://github.com/cloudflare/cloudflared/releases/download/{version}/{ASSET_NAME}'
    if url != expected_url:
        raise ValueError('Unexpected download origin or release path.')
    digest = asset.get('digest', '')
    if not isinstance(digest, str) or not re.fullmatch(r'sha256:[0-9a-fA-F]{64}', digest):
        raise ValueError('Official release has no usable SHA-256 digest; refusing an unverified download.')
    return version, url, digest[7:].lower()


def request_url(url):
    return Request(url, headers={'User-Agent': 'smart-attendance-mobile-test', 'Accept': 'application/json'})


def file_digest(path):
    result = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            result.update(block)
    return result.hexdigest()


def download_cloudflared(root=ROOT, opener=urlopen):
    """Download the Windows binary and verify it against the release digest."""
    if os.name != 'nt':
        raise ValueError('Automatic download currently supports Windows AMD64 only; use --cloudflared with a trusted binary elsewhere.')
    with opener(request_url(RELEASE_API), timeout=30) as response:
        metadata = json.load(response)
    version, url, expected_digest = release_asset(metadata)
    destination = inside(root, f'.tools/cloudflared/{version}/cloudflared.exe')
    manifest_path = inside(root, '.tools/cloudflared/installed.json')
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        if file_digest(destination) != expected_digest:
            raise ValueError('Existing versioned binary does not match the release; it was not overwritten.')
    else:
        temporary = destination.with_name(f'download-{uuid4().hex}.part')
        try:
            with opener(request_url(url), timeout=60) as source, temporary.open('xb') as output:
                total = 0
                while block := source.read(1024 * 1024):
                    total += len(block)
                    if total > 200 * 1024 * 1024:
                        raise ValueError('Unexpectedly large cloudflared download.')
                    output.write(block)
            if file_digest(temporary) != expected_digest:
                raise ValueError('Download checksum mismatch; the binary will not be executed.')
            temporary.rename(destination)
        finally:
            if temporary.exists():
                temporary.unlink()  # Only this invocation's file under the validated project directory.
    manifest = {'version': version, 'path': destination.relative_to(root.resolve()).as_posix(),
                'sha256': expected_digest, 'source': url}
    manifest_path.write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
    return destination


def installed_binary(root=ROOT):
    manifest_path = inside(root, '.tools/cloudflared/installed.json')
    if not manifest_path.is_file():
        return None
    metadata = json.loads(manifest_path.read_text(encoding='utf-8'))
    path = inside(root, metadata['path'])
    if not path.is_file() or file_digest(path) != metadata['sha256']:
        raise ValueError('Installed cloudflared checksum no longer matches its verified download.')
    return path


def extract_public_origin(line):
    # Accept only a provider-issued domain, never arbitrary URLs printed in logs.
    match = URL_PATTERN.search(line)
    if not match:
        return None
    origin = match.group(0)
    if origin in {'https://api.trycloudflare.com', 'https://www.trycloudflare.com'}:
        return None
    return origin


def wait_for_origin(process, lines, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            line = lines.get(timeout=0.25)
        except queue.Empty:
            if process.poll() is not None:
                raise RuntimeError('cloudflared exited before issuing a tunnel URL.')
            continue
        origin = extract_public_origin(line)
        if origin:
            return origin
    raise RuntimeError('Timed out waiting for a Cloudflare HTTPS URL.')


def stop_owned_process(process):
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=8)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def create_mobile_app(root, origin):
    from app_v3 import create_app
    from attendance.v3.auth import create_user
    from attendance.v3.db import initialize, transaction

    if extract_public_origin(origin) != origin:
        raise ValueError('Expected an exact generated trycloudflare HTTPS origin.')
    run_id = time.strftime('%Y%m%d-%H%M%S') + '-' + uuid4().hex[:10]
    database = inside(root, f'instance/mobile-https/{run_id}/attendance.db')
    app = create_app({'ORIGIN': origin, 'V3_DATABASE': str(database), 'DATABASE_URL': None, 'ENVIRONMENT': 'development'})
    with app.app_context():
        initialize()
        with transaction() as db:
            accounts = [(role, *create_user(db, f'demo-{role}', f'Mobile Demo {role.title()}', role))
                        for role in ('admin', 'professor', 'student')]
    return app, database, accounts


def public_dns_addresses(hostname, opener=urlopen):
    """Resolve the tunnel hostname without changing system DNS settings."""
    if extract_public_origin('https://' + hostname) != 'https://' + hostname:
        raise ValueError('DNS fallback is restricted to the generated tunnel domain.')
    query = 'https://cloudflare-dns.com/dns-query?' + urlencode({'name': hostname, 'type': 'A'})
    request = Request(query, headers={'Accept': 'application/dns-json', 'User-Agent': 'smart-attendance-mobile-test'})
    with opener(request, timeout=5) as response:
        result = json.load(response)
    if result.get('Status') != 0:
        raise ValueError('Public DNS has not published the tunnel name yet.')
    addresses = []
    for answer in result.get('Answer', []):
        if answer.get('type') == 1 and answer.get('name', '').rstrip('.') == hostname:
            address = ipaddress.ip_address(answer['data'])
            if address.version == 4 and address.is_global:
                addresses.append(str(address))
    if not addresses:
        raise ValueError('No public IPv4 answer for the tunnel domain.')
    return addresses


class ResolvedHTTPSConnection(http.client.HTTPSConnection):
    """Use a scoped DNS answer while verifying TLS for the original hostname."""
    def __init__(self, hostname, address, timeout=5):
        super().__init__(hostname, timeout=timeout, context=ssl.create_default_context())
        self.resolved_address = address

    def connect(self):
        raw = socket.create_connection((self.resolved_address, 443), self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
        except Exception:
            raw.close()
            raise


def health_via_public_dns(origin, resolver=public_dns_addresses, connection_factory=ResolvedHTTPSConnection):
    hostname = urlsplit(origin).hostname
    if extract_public_origin(origin) != origin:
        raise ValueError('Expected an exact generated HTTPS tunnel origin.')
    last_error = None
    for address in resolver(hostname):
        connection = connection_factory(hostname, address)
        try:
            connection.request('GET', '/health', headers={'Accept': 'application/json', 'User-Agent': 'smart-attendance-mobile-test'})
            response = connection.getresponse()
            if response.status != 200:
                raise ValueError(f'Public HTTPS returned HTTP {response.status}.')
            return json.loads(response.read(4096))
        except (OSError, ValueError, http.client.HTTPException) as exc:
            last_error = exc
        finally:
            connection.close()
    raise RuntimeError(f'Public DNS/TLS health check failed: {last_error}')


def verify_public_health(origin, opener=urlopen, timeout=60, dns_fallback=health_via_public_dns):
    deadline = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < deadline:
        try:
            # Verify the certificate against the tunnel hostname, not its resolved IP.
            used_fallback = False
            try:
                with opener(request_url(origin + '/health'), timeout=5) as response:
                    if response.geturl() != origin + '/health':
                        raise ValueError('Unexpected health redirect; cannot verify this app origin.')
                    payload = json.load(response)
            except URLError as exc:
                if not isinstance(exc.reason, socket.gaierror):
                    raise  # Never bypass a TLS/certificate failure.
                payload = dns_fallback(origin)
                used_fallback = True
            if payload.get('status') != 'ok' or payload.get('mode') != 'v3-local-prototype':
                raise ValueError('Public URL did not return the expected v3 health response.')
            if used_fallback:
                print('HTTPS verified with Cloudflare DNS; this network resolver could not resolve the new hostname.', flush=True)
                print('If the phone cannot open the link on Wi-Fi, use mobile data or its browser secure-DNS setting.', flush=True)
            return
        except (OSError, ValueError, RuntimeError) as exc:
            detail = f'{type(exc).__name__}: {exc}'.replace('\n', ' ')[:240]
            if detail != last_error:
                print(f'Waiting for public HTTPS: {detail}', flush=True)
            last_error = detail
            time.sleep(1)
    raise RuntimeError(f'Public HTTPS health check failed ({last_error}). Host/origin checks were not relaxed.')


def run_tunnel(binary, root=ROOT):
    from werkzeug.serving import make_server, WSGIRequestHandler

    class QuietHandler(WSGIRequestHandler):
        def log(self, _type, _message, *args):
            pass  # Do not retain traffic/access logs for this synthetic mobile test.

    def not_ready(_environ, start_response):
        start_response('503 Service Unavailable', [('Content-Type', 'text/plain'), ('Cache-Control', 'no-store')])
        return [b'Mobile test is starting.']

    # Let the OS choose an unused loopback port.
    server = make_server('127.0.0.1', 0, not_ready, threaded=True, request_handler=QuietHandler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    tunnel = None
    try:
        print('Starting a temporary public HTTPS tunnel for synthetic testing...', flush=True)
        tunnel = subprocess.Popen(
            [str(binary), 'tunnel', '--no-autoupdate', '--url', f'http://127.0.0.1:{server.server_port}'],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace',
            cwd=root, creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
        )
        lines = queue.Queue()

        def collect():
            for line in tunnel.stdout:
                if 'Registered tunnel connection' in line:
                    print('Cloudflare connection established.', flush=True)
                # Keep a bounded diagnostic buffer in memory.
                if lines.qsize() < 500:
                    lines.put(line)

        threading.Thread(target=collect, daemon=True).start()
        origin = wait_for_origin(tunnel, lines)
        print(f'Tunnel assigned: {origin} (checking connectivity)', flush=True)
        app, database, accounts = create_mobile_app(root, origin)
        server.app = app
        verify_public_health(origin)
        print(f'\nMobile test URL: {origin}\nDatabase: {database}', flush=True)
        print('Open the same HTTPS URL on your Android phone and professor display.', flush=True)
        print('Fresh single-use invitations (15 minutes; copy privately):', flush=True)
        for role, _identifier, invitation in accounts:
            print(f'  {role}: {invitation}', flush=True)
        print('\nKeep this terminal open. Press Ctrl+C to stop this tunnel and its backend.', flush=True)
        print('This is a public test URL; app traffic passes through Cloudflare. Use synthetic accounts only.', flush=True)
        while tunnel.poll() is None:
            time.sleep(0.5)
        raise RuntimeError('Tunnel process stopped. Start a new test session if needed.')
    finally:
        stop_owned_process(tunnel)
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='Read-only dependency/binary check; no external calls')
    parser.add_argument('--download', action='store_true', help='Download and verify the official Windows cloudflared executable')
    parser.add_argument('--start', action='store_true', help='Start a temporary HTTPS tunnel for an isolated demo')
    parser.add_argument('--cloudflared', type=Path, help='Use an explicitly supplied trusted cloudflared executable')
    args = parser.parse_args(argv)
    if args.check and (args.download or args.start):
        parser.error('--check cannot be combined with network/launch actions')
    try:
        if not any((args.check, args.download, args.start)):
            parser.print_help()
            return 0
        missing = [name for name in ('flask', 'webauthn', 'qrcode') if importlib.util.find_spec(name) is None]
        if missing:
            raise RuntimeError('Use the project .venv interpreter; missing dependencies: ' + ', '.join(missing))
        binary = args.cloudflared.resolve() if args.cloudflared else installed_binary()
        if args.download:
            binary = download_cloudflared()
            print(f'Verified cloudflared: {binary}', flush=True)
        if args.check:
            print('Python application dependencies: available')
            print(f'cloudflared: {binary if binary and binary.is_file() else "not installed"}')
            print('No download, tunnel, database mutation or public exposure performed.')
            return 0 if binary and binary.is_file() else 1
        if args.start:
            if binary is None or not binary.is_file():
                raise RuntimeError('cloudflared is missing. Use --download to download and verify it.')
            run_tunnel(binary)
        return 0
    except KeyboardInterrupt:
        print('\nMobile HTTPS test stopped. Existing localhost service/data were left untouched.')
        return 0
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        print(f'Mobile HTTPS setup failed: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
