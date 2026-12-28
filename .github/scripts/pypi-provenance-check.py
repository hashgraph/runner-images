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
"""Verify that every package in a hash-locked requirements file was published by its recorded PyPI publisher.

Usage: pypi-provenance-check.py <requirements.txt> <expected.provenance>

Needs the packages in pypi-provenance-requirements.txt (pypi-attestations and Sigstore). Set GITHUB_TOKEN to avoid
GitHub API rate limits.

For each locked package it checks:
  * every locked hash belongs to a file PyPI serves for that release, and no locked file is yanked;
  * for a package recorded with a publisher, every locked wheel installable on Linux x86_64 under CPython 3.13 has
    PEP 740 attestations whose Sigstore bundles verify locally against the lock's SHA-256 and a GitHub Trusted
    Publisher identity built from the provenance file (repository and workflow; the certificate must come from
    GitHub Actions);
  * the certificate's source ref is the recorded one: for a tag pattern such as refs/tags/v{version}, the ref must
    be that tag for the locked version, and the tag must currently point at the certificate's source commit; for a
    branch, the source commit must be in that branch's history;
  * PyPI's publisher record names the recorded environment. Certificates don't carry the environment, so this part
    relies on PyPI's (unsigned) record;
  * for a package recorded as "-", no installable wheel has an attestation.

Packages missing from the provenance file, or listed there but no longer locked, also fail. On failure it prints
provenance lines matching what the attestations show now; review them before copying them over.
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from cryptography import x509
from pypi_attestations import AttestationError, Distribution, GitHubPublisher, Provenance

PYPI = "https://pypi.org"
GITHUB_API = "https://api.github.com"
USER_AGENT = "runner-images-pypi-provenance-check"
UNATTESTED = "-"
PUBLISH_PREDICATE = "https://docs.pypi.org/attestations/publish/v1"
# Fulcio certificate extensions (https://github.com/sigstore/fulcio/blob/main/docs/oid-info.md).
SOURCE_DIGEST_OID = x509.ObjectIdentifier("1.3.6.1.4.1.57264.1.13")
SOURCE_REF_OID = x509.ObjectIdentifier("1.3.6.1.4.1.57264.1.14")


def normalize(name):
    return re.sub(r"[-_.]+", "-", name).lower()


class Expected:
    """One provenance file entry: '<package> -' or '<package> GitHub:<owner/repo> <workflow> <environment|-> <ref>'."""

    def __init__(self, fields):
        self.attested = fields[0] != UNATTESTED
        if not self.attested:
            return
        kind, _, self.repository = fields[0].partition(":")
        if kind != "GitHub" or "/" not in self.repository:
            raise ValueError(f"unsupported publisher {fields[0]!r}; only GitHub:<owner/repo> is supported")
        self.workflow, environment, self.ref = fields[1:]
        self.environment = None if environment == UNATTESTED else environment
        if not self.ref.startswith(("refs/tags/", "refs/heads/")):
            raise ValueError(f"ref {self.ref!r} must start with refs/tags/ or refs/heads/")

    def line(self, name):
        if not self.attested:
            return f"{name} {UNATTESTED}"
        return f"{name} GitHub:{self.repository} {self.workflow} {self.environment or UNATTESTED} {self.ref}"

    def __eq__(self, other):
        return isinstance(other, Expected) and self.line("") == other.line("")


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
    """Return {normalized name: Expected} from the provenance file."""
    expected = {}
    for number, raw in enumerate(open(path, encoding="utf-8"), 1):
        fields = raw.split("#", 1)[0].split()
        if not fields:
            continue
        if len(fields) not in (2, 5):
            sys.exit(f"{path}:{number}: expected '<package> -' or "
                     f"'<package> GitHub:<owner/repo> <workflow> <environment|-> <ref>', got: {raw.rstrip()}")
        name = normalize(fields[0])
        if name in expected:
            sys.exit(f"{path}:{number}: {name} is listed more than once")
        try:
            expected[name] = Expected(fields[1:])
        except ValueError as error:
            sys.exit(f"{path}:{number}: {error}")
    return expected


def fetch(url, accept="application/json", token=None):
    """GET a JSON URL; returns the parsed body, or None on 404. Retries transient failures."""
    headers = {"Accept": accept, "User-Agent": USER_AGENT}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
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


def github(path):
    return fetch(f"{GITHUB_API}{path}", accept="application/vnd.github+json", token=os.environ.get("GITHUB_TOKEN"))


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


def der_utf8(cert, oid):
    """Return a Fulcio extension's DER UTF8String value, or None if the certificate lacks it."""
    try:
        raw = cert.extensions.get_extension_for_oid(oid).value.value
    except x509.ExtensionNotFound:
        return None
    if len(raw) < 2 or raw[0] != 0x0C:
        raise ValueError(f"extension {oid.dotted_string} is not a DER UTF8String")
    length, offset = raw[1], 2
    if length & 0x80:
        size = length & 0x7F
        length, offset = int.from_bytes(raw[2:2 + size], "big"), 2 + size
    return raw[offset:offset + length].decode()


def tag_commit(repository, tag):
    """Return the commit a tag points at (peeling annotated tags), or None if the tag doesn't exist."""
    ref = github(f"/repos/{repository}/git/ref/tags/{urllib.parse.quote(tag)}")
    if not ref:
        return None
    target = ref["object"]
    while target["type"] == "tag":
        target = github(f"/repos/{repository}/git/tags/{target['sha']}")["object"]
    return target["sha"]


def check_source(name, version, want, ref, commit):
    """Check a verified certificate's source ref and commit against the recorded ref. Returns (errors, note)."""
    if want.ref.startswith("refs/tags/"):
        expected_ref = want.ref.replace("{version}", version)
        if ref != expected_ref:
            return [f"built from {ref}; expected {expected_ref}"], ""
        tagged = tag_commit(want.repository, expected_ref[len("refs/tags/"):])
        if tagged is None:
            return [f"tag {expected_ref} no longer exists in {want.repository}"], ""
        if tagged != commit:
            return [f"tag {expected_ref} points at {tagged}, but the attestation was built from {commit}"], ""
        return [], f"{expected_ref} = {commit[:12]}"
    if ref != want.ref:
        return [f"built from {ref}; expected {want.ref}"], ""
    branch = want.ref[len("refs/heads/"):]
    comparison = github(f"/repos/{want.repository}/compare/{urllib.parse.quote(branch)}...{commit}")
    if not comparison or comparison.get("status") not in ("identical", "behind"):
        status = comparison.get("status") if comparison else "unknown commit"
        return [f"commit {commit} is not in the history of {want.ref} ({status})"], ""
    note = f"{want.ref} @ {commit[:12]}"
    for tag in (version, f"v{version}"):
        tagged = tag_commit(want.repository, tag)
        if tagged:
            relation = github(f"/repos/{want.repository}/compare/{tagged}...{commit}") or {}
            note += (f", tag {tag} {'is the same commit' if tagged == commit else relation.get('status', '?')}"
                     f" (+{relation.get('ahead_by', '?')}/-{relation.get('behind_by', '?')})")
            break
    return [], note


def verify_wheel(name, version, filename, digest, want):
    """Verify a wheel's attestations. Returns (errors, observed Expected or None, note)."""
    response = fetch(f"{PYPI}/integrity/{name}/{version}/{filename}/provenance",
                     accept="application/vnd.pypi.integrity.v1+json")
    if not response or not response.get("attestation_bundles"):
        if want is not None and want.attested:
            return [f"{filename} has no attestation; expected one from GitHub:{want.repository}"], None, ""
        return [], None, ""
    provenance = Provenance.model_validate(response)
    publisher = provenance.attestation_bundles[0].publisher
    observed = None
    if isinstance(publisher, GitHubPublisher):
        # For the suggested provenance line only; nothing here is trusted until verified below.
        first = provenance.attestation_bundles[0].attestations[0]
        ref = der_utf8(x509.load_der_x509_certificate(first.verification_material.certificate), SOURCE_REF_OID)
        if ref in (f"refs/tags/{version}", f"refs/tags/v{version}"):
            ref = ref.replace(version, "{version}")
        observed = Expected([f"GitHub:{publisher.repository}", publisher.workflow, publisher.environment or UNATTESTED,
                             ref or "refs/heads/unknown"])
    if want is None or not want.attested:
        found = f"GitHub:{publisher.repository}" if observed else publisher.kind
        return ([f"{filename} is attested by {found}; record the publisher"] if want else []), observed, ""

    errors, notes, published = [], [], False
    identity = GitHubPublisher(repository=want.repository, workflow=want.workflow)
    dist = Distribution(name=filename, digest=digest)
    for bundle in provenance.attestation_bundles:
        recorded = bundle.publisher
        if not (isinstance(recorded, GitHubPublisher) and recorded.repository == want.repository
                and recorded.workflow == want.workflow and recorded.environment == want.environment):
            errors.append(f"{filename}: PyPI records publisher {recorded.model_dump(exclude_none=True)}; "
                          f"expected {want.line(name).split(' ', 1)[1]}")
        for attestation in bundle.attestations:
            try:
                predicate_type, _ = attestation.verify(identity, dist)
            except AttestationError as error:
                errors.append(f"{filename}: attestation does not verify against {want.repository} "
                              f"{want.workflow}: {error}")
                continue
            published |= predicate_type == PUBLISH_PREDICATE
            cert = x509.load_der_x509_certificate(attestation.verification_material.certificate)
            ref, commit = der_utf8(cert, SOURCE_REF_OID), der_utf8(cert, SOURCE_DIGEST_OID)
            if not ref or not commit:
                errors.append(f"{filename}: certificate lacks a source ref or commit")
                continue
            source_errors, note = check_source(name, version, want, ref, commit)
            errors += [f"{filename}: {error}" for error in source_errors]
            notes.append(note)
    if not published and not errors:
        errors.append(f"{filename}: no verified PyPI publish attestation")
    return errors, observed, "; ".join(sorted(set(filter(None, notes))))


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__.split("\n\n")[1])
    lock_path, expected_path = sys.argv[1:]
    locked = parse_lock(lock_path)
    expected = parse_expected(expected_path)
    if not os.environ.get("GITHUB_TOKEN"):
        print("GITHUB_TOKEN is not set; GitHub API requests are limited to 60 an hour.", file=sys.stderr)
    errors = []
    current = {}

    for name in sorted(locked):
        version, hashes = locked[name]
        want = expected.get(name)
        if want is None:
            errors.append(f"{name}=={version}: not listed in {expected_path}")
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

        wheels = sorted((files[d]["filename"], d) for d in hashes & files.keys()
                        if installable_on_linux(files[d]["filename"]))
        if want is not None and want.attested and not wheels:
            errors.append(f"{name}=={version}: no locked wheel installable on Linux x86_64 to verify")
        observed, notes = set(), set()
        for filename, digest in wheels:
            wheel_errors, seen, note = verify_wheel(name, version, filename, digest, want)
            errors += [f"{name}=={version}: {error}" for error in wheel_errors]
            observed.add(seen.line(name) if seen else f"{name} {UNATTESTED}")
            notes.add(note)
        observed = observed or {f"{name} {UNATTESTED}"}
        # Wheels of one release with different publishers have no single correct entry; leave those to a human.
        current[name] = observed.pop() if len(observed) == 1 else None
        status = "verified" if want is not None and want.attested else "unattested"
        print(f"{name:<28} {version:<12} {len(wheels):>2} wheel(s)  {status:<10}  {'; '.join(filter(None, notes))}"
              .rstrip())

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
    print("\nProvenance lines matching the current attestations (review before copying):", file=sys.stderr)
    for name in sorted(current):
        if current[name] is None:
            print(f"# {name}: wheels have different publishers; resolve by hand", file=sys.stderr)
        elif name not in expected or expected[name].line(name) != current[name]:
            print(current[name], file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
