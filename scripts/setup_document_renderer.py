"""Install a private Windows document renderer, without changing Office or PATH."""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import httpx

VERSION = '26.2.6'
URL = f'https://download.documentfoundation.org/libreoffice/stable/{VERSION}/win/x86_64/LibreOffice_{VERSION}_Win_x86-64.msi'
SHA256 = 'f9877032fd908beb9c0ddf06df4af5c2e85f419c42e14876c4cce5aae5fb2660'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--msi', type=Path, help='Use an already downloaded, matching official MSI')
    args = parser.parse_args()
    if os.name != 'nt':
        parser.error('On Linux/macOS install LibreOffice and set CODEPULSE_SOFFICE to its absolute executable path')
    root = Path.home() / '.codepulse' / 'runtimes'
    root.mkdir(parents=True, exist_ok=True)
    manifest = root / 'document-renderer.json'
    if manifest.is_file() and Path(json.loads(manifest.read_text(encoding='utf-8'))['executable']).is_file():
        print('Document renderer already available', flush=True)
        return
    # Administrative extraction only: no application registration, services or PATH changes.
    with tempfile.TemporaryDirectory(prefix='document-setup-', dir=root) as temporary:
        temporary = Path(temporary)
        msi = args.msi.resolve() if args.msi else temporary / 'renderer.msi'
        if args.msi is None:
            with httpx.stream('GET', URL, follow_redirects=True, timeout=120) as response:
                response.raise_for_status()
                done, announced = 0, 0
                with msi.open('wb') as output:
                    for chunk in response.iter_bytes(1024 * 1024):
                        done += output.write(chunk)
                        if done - announced >= 32 * 1024 * 1024:
                            announced = done
                            print(f'Downloaded {done // (1024 * 1024)} MiB', flush=True)
        with msi.open('rb') as source:
            digest = sha256()
            while chunk := source.read(1024 * 1024):
                digest.update(chunk)
        if digest.hexdigest() != SHA256:
            raise ValueError('Official MSI SHA-256 mismatch; installation aborted')
        destination = root / f'libreoffice-{VERSION}'
        if destination.exists():
            raise ValueError(f'Incomplete destination exists; inspect it before retrying: {destination}')
        extracted = temporary / 'extracted'
        log = root / 'document-renderer-setup.log'
        print('Extracting private renderer...', flush=True)
        result = subprocess.run(['msiexec.exe', '/a', str(msi), '/qn', '/norestart',
                                 f'TARGETDIR={extracted}', '/l*v', str(log)],
                                timeout=300, creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode != 0:
            raise RuntimeError(f'MSI extraction failed ({result.returncode}); see {log}')
        matches = list(extracted.rglob('program/soffice.com'))
        if len(matches) != 1:
            raise ValueError('Extracted package has no unique soffice.com executable')
        relative = matches[0].relative_to(extracted)
        shutil.move(str(extracted), str(destination))
        data = {'version': VERSION, 'executable': str(destination / relative), 'sha256': SHA256}
        pending = manifest.with_suffix('.tmp')
        pending.write_text(json.dumps(data, indent=2), encoding='utf-8')
        pending.replace(manifest)
        print(f'Document renderer ready: {destination / relative}', flush=True)


if __name__ == '__main__':
    main()
