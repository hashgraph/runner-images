#!/usr/bin/env python3
##
# Copyright (C) 2026 Hedera Hashgraph, LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
##
"""Check that every package in a hash-locked requirements file comes from its recorded PyPI publisher.

Usage: pypi-provenance-check.py <requirements.txt> <expected.provenance>

For each locked package it checks, against PyPI:
  * every locked hash belongs to a file PyPI serves for that release, and no locked file is yanked;
  * each locked wheel that can be installed on Linux x86_64 under CPython 3.13 carries a PEP 740 attestation from the
    publisher recorded in the provenance file, or carries none if the file records "-".

A package that loses its attestation or changes publisher (the usual signs of a stolen maintainer account or
token) fails the check, as does any package missing from the provenance file or listed there but no longer locked.
On failure it prints the provenance lines that match PyPI's current state; review them before copying them over.

Attestations are read from PyPI's integrity API, which verifies them when files are uploaded; this script trusts
PyPI's response and does not re-verify the Sigstore bundles. It reports the source commit recorded in each
attestation's signing certificate for reference. Only the Python standard library is used.
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from base64 import b64decode

PYPI = "https://pypi.org"
USER_AGENT = "runner-images-pypi-provenance-check"
UNATTESTED = "-"
# DER encoding of OID 1.3.6.1.4.1.57264.1.13 (Fulcio "Source Repository Digest", the commit the artifact was built from).
SOURCE_DIGEST_OID = bytes.fromhex("060a2b0601040183bf30010d")


def normalize(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_lock(path):
    """Return {normalized name: (version, {sha256, ...})} from a pip/uv hash-locked requirements file."""
    packages = {}
    current = None
    for raw in open(path, encoding="utf-8"):
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if not raw[0].isspace():
            match = re.match(r"([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?==([^\s;\\]+)", line)
            if not match:
                sys.exit(f"Cannot parse requirement line in {path}: {raw.rstrip()}")
            current = normalize(match.group(1))
            if current in packages:
                sys.exit(f"{path} locks {current} more than once")
            packages[current] = (match.group(2), set())
        packages[current][1].update(re.findall(r"--hash=sha256:([0-9a-f]{64})", line))
    for name, (version, hashes) in packages.items():
        if not hashes:
            sys.exit(f"{path} has no hashes for {name}=={version}")
    return packages


def parse_expected(path):
    """Return {normalized name: publisher or "-"} from the provenance file."""
    expected = {}
    for number, raw in enumerate(open(path, encoding="utf-8"), 1):
        fields = raw.split("#", 1)[0].split()
        if not fields:
            continue
        if len(fields) != 2:
            sys.exit(f"{path}:{number}: expected '<package> <publisher>' or '<package> -', got: {raw.rstrip()}")
        name = normalize(fields[0])
        if name in expected:
            sys.exit(f"{path}:{number}: {name} is listed more than once")
        expected[name] = fields[1]
    return expected


def fetch(url, accept="application/json"):
    """GET a PyPI URL; returns parsed JSON, or None on 404. Retries transient failures."""
    request = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": USER_AGENT})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            if error.code < 500 and error.code != 429:
                raise
        except urllib.error.URLError:
            pass
        time.sleep(2 ** attempt)
    sys.exit(f"Giving up on {url} after repeated failures")


def installable_on_linux(filename):
    """True for wheels that CPython 3.13 on manylinux x86_64 could select (deliberately a superset)."""
    if not filename.endswith(".whl"):
        return False
    parts = filename[:-4].split("-")
    if len(parts) < 5:
        return False
    pythons, abis, platforms = (part.split(".") for part in parts[-3:])
    if not any(p == "any" or (p.startswith(("manylinux", "linux")) and p.endswith("_x86_64")) for p in platforms):
        return False
    for abi in abis:
        if abi == "cp313" and "cp313" in pythons:
            return True
        if abi == "abi3" and any(re.fullmatch(r"cp3(\d+)", p) and int(p[3:]) <= 13 for p in pythons):
            return True
        if abi == "none" and any(p in ("py3", "cp313") or re.fullmatch(r"py3\d+", p) for p in pythons):
            return True
    return False


def publisher_of(name, version, filename):
    """Return (publisher, source commit) for a file's PEP 740 attestation, or (None, None) if it has none."""
    provenance = fetch(f"{PYPI}/integrity/{name}/{version}/{filename}/provenance",
                       accept="application/vnd.pypi.integrity.v1+json")
    if not provenance or not provenance.get("attestation_bundles"):
        return None, None
    bundle = provenance["attestation_bundles"][0]
    publisher = bundle.get("publisher", {})
    identity = publisher.get("repository") or publisher.get("email") or "unknown"
    commit = "-"
    try:
        der = b64decode(bundle["attestations"][0]["verification_material"]["certificate"])
        offset = der.find(SOURCE_DIGEST_OID)
        if offset >= 0:
            found = re.search(rb"[0-9a-f]{40}", der[offset:offset + 96])
            commit = found.group(0).decode() if found else "-"
    except (KeyError, IndexError, ValueError):
        pass
    return f"{publisher.get('kind', 'unknown')}:{identity}", commit


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__.split("\n\n")[1])
    lock_path, expected_path = sys.argv[1:]
    locked = parse_lock(lock_path)
    expected = parse_expected(expected_path)
    errors = []
    current = {}

    for name in sorted(locked):
        version, hashes = locked[name]
        release = fetch(f"{PYPI}/pypi/{name}/{version}/json")
        if release is None:
            errors.append(f"{name}=={version}: release not found on PyPI")
            continue
        files = {f["digests"]["sha256"]: f for f in release["urls"]}
        for digest in sorted(hashes - files.keys()):
            errors.append(f"{name}=={version}: locked hash {digest} is not a file PyPI serves for this release")
        for digest in sorted(hashes & files.keys()):
            if files[digest].get("yanked"):
                errors.append(f"{name}=={version}: locked file {files[digest]['filename']} is yanked "
                              f"({files[digest].get('yanked_reason') or 'no reason given'})")

        wheels = sorted(files[d]["filename"] for d in hashes & files.keys() if installable_on_linux(files[d]["filename"]))
        publishers = {}
        for filename in wheels:
            publishers[filename] = publisher_of(name, version, filename)
        observed = sorted({publisher or UNATTESTED for publisher, _ in publishers.values()}) or [UNATTESTED]
        # Wheels of one release with different publishers have no single correct entry; leave those to a human.
        current[name] = observed[0] if len(observed) == 1 else None
        commits = sorted({commit for _, commit in publishers.values() if commit and commit != "-"})
        print(f"{name:<28} {version:<12} {len(wheels):>2} wheel(s)  {' / '.join(observed):<52} {' '.join(commits)}"
              .rstrip())

        if name not in expected:
            errors.append(f"{name}=={version}: not listed in {expected_path}")
            continue
        want = expected[name]
        if want != UNATTESTED and not wheels:
            errors.append(f"{name}=={version}: no locked wheel installable on Linux x86_64 to check against {want}")
        for filename, (publisher, _) in publishers.items():
            if want == UNATTESTED and publisher:
                errors.append(f"{name}=={version}: {filename} is now attested by {publisher}; record the publisher")
            elif want != UNATTESTED and publisher is None:
                errors.append(f"{name}=={version}: {filename} has no attestation; expected one from {want}")
            elif want != UNATTESTED and publisher != want:
                errors.append(f"{name}=={version}: {filename} is attested by {publisher}; expected {want}")

    for name in sorted(expected.keys() - locked.keys()):
        errors.append(f"{name}: listed in {expected_path} but not locked in {lock_path}")

    if not errors:
        print(f"\nAll {len(locked)} locked packages match {expected_path}.")
        return 0
    print(f"\n{len(errors)} problem(s):", file=sys.stderr)
    for error in errors:
        print(f"  {error}", file=sys.stderr)
        if os.environ.get("GITHUB_ACTIONS") == "true":
            print(f"::error title=PyPI Provenance::{error}")
    print("\nProvenance lines matching PyPI's current state (review before copying):", file=sys.stderr)
    for name in sorted(current):
        if current[name] is None:
            print(f"# {name}: wheels have different publishers; resolve by hand", file=sys.stderr)
        elif expected.get(name) != current[name]:
            print(f"{name} {current[name]}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
