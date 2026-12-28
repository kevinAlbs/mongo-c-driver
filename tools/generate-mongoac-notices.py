# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""
Generate src/libmongoac/THIRD_PARTY_NOTICES from the Cargo dependency graph.

    uv run tools/generate-mongoac-notices.py          # write
    uv run tools/generate-mongoac-notices.py --check  # fail if stale

Each license text is included once (downloaded from the SPDX license list and
verified by checksum). Crates that bundle C code with their own
notices are copied verbatim.
"""

import argparse
import difflib
import hashlib
import json
import re
import subprocess
import sys
import textwrap
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / 'src/libmongoac/Cargo.toml'
OUTPUT = ROOT / 'src/libmongoac/THIRD_PARTY_NOTICES'

# License texts are downloaded from a fixed release of the SPDX license list.
SPDX_URL = 'https://raw.githubusercontent.com/spdx/license-list-data/v3.29.0/text'

# Allowed licenses, with the SHA-256 of each text at `SPDX_URL`.
# A crate offering a choice (`OR`) needs at least one of these.
ALLOWED = {
    'MIT': 'b05785f9f18e6716bab63424b11454513b9943a222595b70411009202fc592b5',
    'Apache-2.0': '074e6e32c86a4c0ef8b3ed25b721ca23aca83df277cd88106ef7177c354615ff',
    'BSD-3-Clause': '5a93d5831e1297ab10fe643e1a631e83be392896da14ee2951285a79012df69d',
    'BSD-2-Clause': 'f32fb3b417a194167cfad068223fc975ba96c5960513a10f66a3c28720aec1df',
    'ISC': '521c6f0ed8e64736684f89843d16a4df6b4b7449acbcfc6ca6630a3037ca8c53',
    'Zlib': 'bfb1112d49db5b1daecdfef24bd7e2f3ea0bafb33aa67aa0ab51e2bf8407c03d',
    'Unicode-3.0': 'f7db81051789b729fea528a63ec4c938fdcb93d9d61d97dc8cc2e9df6d47f2a1',
    'MPL-2.0': '66a3107d5ad6a058aab753eaac2047ccb2ed0e39465dd0fe5844da3e300d5172',
    'CDLA-Permissive-2.0': '4531a67d443284d93ffed0803df5b10634aff21c3d77e381f2d48af01d875868',
    'CC0-1.0': 'a2010f343487d3f7618affe54f789f5487602331c0a8d03f49e9a7c547cf0499',
}

# Crates bundling third-party code whose notices the SPDX texts do not cover.
# Paths are relative to the crate and are included in full.
VERBATIM = {
    'aws-lc-sys': ['LICENSE', 'aws-lc/LICENSE', 'aws-lc/third_party/fiat/LICENSE'],
    'ring': [
        'LICENSE',
        'LICENSE-BoringSSL',
        'LICENSE-other-bits',
        'third_party/fiat/LICENSE',
        'src/polyfill/once_cell/LICENSE-MIT',
    ],
    # zstd is dual-licensed; `zstd/COPYING` (GPL-2.0) is deliberately omitted.
    'zstd-sys': ['LICENSE', 'LICENSE.BSD-3-Clause', 'zstd/LICENSE'],
}

LICENSE_FILE = re.compile(r'(license|licence|copying|copyright|unlicense)', re.I)
COPYRIGHT_LINE = re.compile(r'^[\s#*/]*((portions )?copyright\s*(\(c\)|©|\d{4}|by\b).*)$', re.I)
RULE = '=' * 80


def parse_expression(expression):
    """Return the allowed license IDs named by an SPDX expression, or None if it cannot be satisfied."""
    # Older crates write `A/B` for `A OR B`.
    tokens = re.findall(r'\(|\)|[^\s()]+', expression.replace('/', ' OR '))

    def parse_or():
        options = [parse_and()]
        while tokens and tokens[0] == 'OR':
            tokens.pop(0)
            options.append(parse_and())
        allowed = [o for o in options if o is not None]
        return set().union(*allowed) if allowed else None

    def parse_and():
        parts = [parse_atom()]
        while tokens and tokens[0] == 'AND':
            tokens.pop(0)
            parts.append(parse_atom())
        return None if None in parts else set().union(*parts)

    def parse_atom():
        token = tokens.pop(0)
        if token == '(':
            result = parse_or()
            tokens.pop(0)  # ')'
            return result
        if tokens and tokens[0] == 'WITH':
            # Exceptions are not in the allowlist. Rely on another `OR` branch.
            del tokens[:2]
            return None
        return {token} if token in ALLOWED else None

    return parse_or()


def dependencies():
    """Return the packages linked into (or used to build) mongoac."""
    metadata = json.loads(
        subprocess.check_output(
            ['cargo', 'metadata', '--locked', '--format-version', '1', '--manifest-path', str(MANIFEST)]
        )
    )
    packages = {p['id']: p for p in metadata['packages']}
    nodes = {n['id']: n for n in metadata['resolve']['nodes']}
    root = next(i for i, p in packages.items() if p['name'] == 'mongoac' and p['source'] is None)

    seen = {root}
    pending = [root]
    while pending:
        for dep in nodes[pending.pop()]['deps']:
            # `kind` is None for normal dependencies. Dev dependencies are not distributed.
            if dep['pkg'] not in seen and any(k['kind'] in (None, 'build') for k in dep['dep_kinds']):
                seen.add(dep['pkg'])
                pending.append(dep['pkg'])

    seen.remove(root)
    return sorted((packages[i] for i in seen), key=lambda p: (p['name'], p['version']))


def normalize(text):
    return '\n'.join(line.rstrip() for line in text.replace('\r\n', '\n').split('\n')).strip('\n')


def read(path):
    return normalize(path.read_text(encoding='utf-8', errors='replace'))


def copied_file(title, text):
    # Indented so headings within the file are not mistaken for headings of this one.
    return f'{RULE}\n{title}\n{RULE}\n\n{textwrap.indent(text, "    ")}'


def top_level_files(crate_dir, pattern):
    return sorted(f for f in crate_dir.iterdir() if f.is_file() and pattern.match(f.name))


def copyright_lines(crate_dir):
    lines = []
    for path in top_level_files(crate_dir, LICENSE_FILE):
        for line in read(path).split('\n'):
            match = COPYRIGHT_LINE.match(line)
            # Skip unfilled templates such as `Copyright [yyyy] [name of copyright owner]`.
            if match and not re.search(r'[\[{<](yyyy|year)', match[1], re.I):
                if match[1] not in lines:
                    lines.append(match[1])
    return lines


def download_license(license_id):
    url = f'{SPDX_URL}/{license_id}.txt'
    with urllib.request.urlopen(url, timeout=30) as response:
        data = response.read()
    digest = hashlib.sha256(data).hexdigest()
    if digest != ALLOWED[license_id]:
        sys.exit(f'Checksum mismatch for {url}: expected {ALLOWED[license_id]}, got {digest}')
    return data.decode('utf-8')


def license_text(license_id):
    text = normalize(download_license(license_id))
    # Drop placeholder or example copyright lines. Actual ones are listed per crate.
    text = '\n'.join(l for l in text.split('\n') if not re.match(r'copyright (\(c\)|©|<|\d)', l, re.I))
    return re.sub(r'\n{3,}', '\n\n', text).strip('\n')


def generate():
    errors = []
    index = []
    verbatim = []
    notices = []
    used = {}

    for package in dependencies():
        name = f'{package["name"]} {package["version"]}'
        crate_dir = Path(package['manifest_path']).parent
        expression = package['license']
        licenses = parse_expression(expression) if expression else None
        if licenses is None:
            errors.append(f'{name}: license not allowed: {expression}')
            continue

        entry = [name, f'  License: {expression}']
        entry += [f'  {line}' for line in copyright_lines(crate_dir)]
        index.append('\n'.join(entry))

        if package['name'] in VERBATIM:
            # Keyed by content to print identical files once.
            files = {}
            for relative in VERBATIM[package['name']]:
                path = crate_dir / relative
                if path.is_file():
                    files.setdefault(read(path), []).append(relative)
                else:
                    errors.append(f'{name}: missing file listed in VERBATIM: {relative}')
            for text, paths in files.items():
                verbatim.append(copied_file(f'{name}: {", ".join(paths)}', text))
        else:
            for license_id in licenses:
                used.setdefault(license_id, []).append(name)

        for path in top_level_files(crate_dir, re.compile(r'notice', re.I)):
            notices.append(copied_file(f'{name}: {path.name}', read(path)))

    if errors:
        sys.exit('\n'.join(errors))

    texts = [f'{RULE}\n{i}\n{RULE}\n\n{license_text(i)}' for i in ALLOWED if i in used]
    sections = [
        'libmongoac includes third-party Rust crates distributed under the licenses below.\n'
        'This file is generated by tools/generate-mongoac-notices.py. Do not edit it.',
        f'{RULE}\nCrates\n{RULE}',
        *index,
        f'{RULE}\nLicense texts\n{RULE}',
        *texts,
        f'{RULE}\nNotices for bundled third-party code\n{RULE}',
        *verbatim,
        f'{RULE}\nNOTICE files\n{RULE}',
        *notices,
    ]
    return '\n\n'.join(sections) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--check', action='store_true', help='fail if the file is out of date')
    args = parser.parse_args()

    content = generate()
    if not args.check:
        OUTPUT.write_text(content, encoding='utf-8', newline='\n')
        print(f'Wrote {OUTPUT.relative_to(ROOT)} ({len(content.encode()) / 1024:.0f} KB)')
        return

    current = OUTPUT.read_text(encoding='utf-8') if OUTPUT.exists() else ''
    if current != content:
        diff = difflib.unified_diff(current.split('\n'), content.split('\n'), 'committed', 'generated', lineterm='')
        print('\n'.join(list(diff)[:80]))
        sys.exit(f'{OUTPUT.relative_to(ROOT)} is out of date. Run: uv run tools/generate-mongoac-notices.py')


if __name__ == '__main__':
    main()
