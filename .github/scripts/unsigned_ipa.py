"""Package and independently verify an unsigned iOS device IPA."""
import argparse
import json
import plistlib
import struct
import subprocess
import tempfile
import zipfile
from pathlib import Path

MAGICS = {b'\xce\xfa\xed\xfe': ('<', 28), b'\xcf\xfa\xed\xfe': ('<', 32),
          b'\xfe\xed\xfa\xce': ('>', 28), b'\xfe\xed\xfa\xcf': ('>', 32)}
FAT = {b'\xca\xfe\xba\xbe': ('>', False), b'\xbe\xba\xfe\xca': ('<', False),
       b'\xca\xfe\xba\xbf': ('>', True), b'\xbf\xba\xfe\xca': ('<', True)}


def slices(data):
    if data[:4] in MAGICS:
        return [data]
    if data[:4] not in FAT:
        return []
    endian, wide = FAT[data[:4]]
    count = struct.unpack_from(endian + 'I', data, 4)[0]
    result = []
    for i in range(count):
        pos = 8 + i * (32 if wide else 20)
        offset, size = struct.unpack_from(endian + ('QQ' if wide else 'II'), data, pos + 8)
        result.append(data[offset:offset + size])
    return result


def commands(data):
    endian, header_size = MAGICS[data[:4]]
    count = struct.unpack_from(endian + 'I', data, 16)[0]
    pos = header_size
    result = []
    for _ in range(count):
        cmd, size = struct.unpack_from(endian + 'II', data, pos)
        if size < 8 or pos + size > len(data):
            raise ValueError('Invalid Mach-O load command')
        result.append((cmd, data[pos:pos + size], endian))
        pos += size
    return result


def signed(data):
    return any(cmd == 0x1D for part in slices(data) for cmd, _, _ in commands(part))


def verify(ipa, bundle):
    with zipfile.ZipFile(ipa) as archive:
        assert archive.testzip() is None, 'Corrupt ZIP member'
        names = archive.namelist()
        roots = {n.split('/')[1] for n in names if n.startswith('Payload/') and len(n.split('/')) > 2}
        assert len(roots) == 1 and next(iter(roots)).endswith('.app'), 'Expected one app under Payload'
        app = 'Payload/' + next(iter(roots)) + '/'
        forbidden = [n for n in names if '_CodeSignature' in n.split('/') or n.endswith(('.mobileprovision', '.xcent', '.p12'))]
        assert not forbidden, 'Signing material remains: ' + repr(forbidden)
        info = plistlib.loads(archive.read(app + 'Info.plist'))
        assert info['CFBundleIdentifier'] == bundle, 'Bundle identifier mismatch'
        assert info.get('CFBundleSupportedPlatforms') == ['iPhoneOS'], 'Not an iPhone device build'
        js = archive.read(app + 'main.jsbundle')
        assert len(js) > 1024, 'Missing bundled release JavaScript'
        macho_count = 0
        for name in names:
            if name.endswith('/'):
                continue
            with archive.open(name) as stream:
                magic = stream.read(4)
            if magic not in MAGICS and magic not in FAT:
                continue
            data = archive.read(name)
            assert not signed(data), 'Embedded code signature remains: ' + name
            macho_count += 1
        executable = archive.read(app + info['CFBundleExecutable'])
        parts = slices(executable)
        assert parts, 'Missing Mach-O executable'
        assert any(struct.unpack_from(MAGICS[p[:4]][0] + 'I', p, 4)[0] == 0x100000C for p in parts), 'Missing arm64 device code'
        platforms = [struct.unpack_from(endian + 'I', payload, 8)[0]
                     for p in parts for cmd, payload, endian in commands(p) if cmd == 0x32]
        assert platforms and all(p == 2 for p in platforms), 'Not built for the iOS device platform'
        report = {'ipa': str(ipa), 'bundleId': bundle, 'version': info.get('CFBundleShortVersionString'),
                  'build': info.get('CFBundleVersion'), 'platform': 'iPhoneOS', 'unsigned': True,
                  'machOBinariesChecked': macho_count, 'releaseJavaScriptBytes': len(js)}
        print(json.dumps(report, indent=2))
        return report


def package(app, output, bundle):
    for path in sorted(app.rglob('*'), key=lambda p: len(p.parts), reverse=True):
        if path.is_symlink():
            continue
        if path.is_file() and path.name.endswith(('.mobileprovision', '.xcent', '.p12')):
            path.unlink()
        elif path.is_file():
            with path.open('rb') as stream:
                magic = stream.read(4)
            if magic in MAGICS or magic in FAT:
                if signed(path.read_bytes()):
                    subprocess.run(['codesign', '--remove-signature', str(path)], check=True)
                assert not signed(path.read_bytes()), 'Could not remove embedded signature'
    import shutil
    for path in sorted(app.rglob('_CodeSignature'), key=lambda p: len(p.parts), reverse=True):
        if path.is_dir():
            shutil.rmtree(path)
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as stage:
        payload = Path(stage) / 'Payload'
        payload.mkdir()
        subprocess.run(['ditto', str(app), str(payload / app.name)], check=True)
        subprocess.run(['ditto', '-c', '-k', '--keepParent', str(payload), str(output)], check=True)
    return verify(output, bundle)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--app', type=Path)
    parser.add_argument('--ipa', type=Path, required=True)
    parser.add_argument('--bundle', required=True)
    args = parser.parse_args()
    if args.app:
        package(args.app, args.ipa, args.bundle)
    else:
        verify(args.ipa, args.bundle)
