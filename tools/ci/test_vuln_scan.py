# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Tests of the dependency scan (vuln_scan.py) and of scripts/session-snapshot.sh.

No network and no real scanner: the verdicts are tested on saved output (testdata/vuln-scan), the running on a throwaway
copy of the script with stub govulncheck, osv-scanner, docker and curl first on PATH, the snapshot with a stub gh.

    python3 tools/ci/test_vuln_scan.py
"""

import copy
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone

HERE = os.path.dirname(os.path.realpath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
DATA = os.path.join(HERE, "testdata", "vuln-scan")
SNAPSHOT = os.path.join(ROOT, "scripts", "session-snapshot.sh")
PUBLIC_REF = "ghcr.io/abt-nz/it-support:latest"
LOCAL_REF = "it-support-scan:test-1"

sys.dont_write_bytecode = True
sys.path.insert(0, HERE)
import vuln_scan  # noqa: E402


def fixture(name):
    with open(os.path.join(DATA, name), encoding="utf-8") as handle:
        return handle.read()


def write(path, text, mode=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    if mode is not None:
        os.chmod(path, mode)


def brief(hits):
    return sorted((hit.id, hit.package, hit.version, hit.red) for hit in hits)


# one date for the whole run, given to the script under test too (RUNNER): no test can straddle midnight UTC
TODAY = datetime.now(timezone.utc).date()


def today_utc():
    return TODAY


def entry(expires, scan="python", advisory="GHSA-aaaa-bbbb-cccc", package="pillow", reason="The function is not used."):
    """One [[exception]] table; `expires` is a date, or a string that is written as it is."""
    when = expires if isinstance(expires, str) else expires.isoformat()
    return (
        "[[exception]]\n"
        f"scan = {json.dumps(scan)}\n"
        f"id = {json.dumps(advisory)}\n"
        f"package = {json.dumps(package)}\n"
        f"reason = {json.dumps(reason)}\n"
        f"expires = {when}\n"
    )


# ---- govulncheck output ------------------------------------------------------------------------------------------

GO_MOD = "module example.org/app\n\ngo 1.22\n"


def messages(text):
    decoder, found, position = json.JSONDecoder(), [], 0
    text = text.strip()
    while position < len(text):
        value, position = decoder.raw_decode(text, position)
        found.append(value)
        while position < len(text) and text[position].isspace():
            position += 1
    return found


def stream(items):
    return "\n".join(json.dumps(item, indent=2) for item in items) + "\n"


class GoOutput(unittest.TestCase):
    def parse(self, text, go_mod=GO_MOD):
        return vuln_scan.parse_govulncheck(text, go_mod)

    def refused(self, text, go_mod=GO_MOD):
        with self.assertRaises(vuln_scan.CouldNotCheck) as caught:
            self.parse(text, go_mod)
        return caught.exception

    def test_called_is_red_imported_and_required_are_listed(self):
        hits = self.parse(fixture("go-called.json"))
        self.assertEqual(
            brief(hits),
            [
                ("GO-2000-0001", "stdlib", "v1.0.0", True),
                ("GO-2000-0002", "golang.org/x/example", "v0.1.0", False),
                ("GO-2000-0003", "golang.org/x/example", "v0.1.0", False),
            ],
        )

    def test_red_wins_whatever_the_order_of_the_levels(self):
        items = messages(fixture("go-called.json"))
        findings = [item for item in items if "finding" in item]
        others = [item for item in items if "finding" not in item]
        hits = self.parse(stream(others + findings[::-1]))
        self.assertEqual([hit.red for hit in hits if hit.id == "GO-2000-0001"], [True])

    def test_aliases_come_from_the_osv_message(self):
        hits = {hit.id: hit for hit in self.parse(fixture("go-called.json"))}
        self.assertEqual(set(hits["GO-2000-0001"].aliases), {"CVE-2000-0001", "GHSA-aaaa-bbbb-cccc"})

    def test_one_advisory_in_two_modules_is_two_hits(self):
        items = messages(fixture("go-imported.json"))
        items.append({"finding": {"osv": "GO-2000-0002", "trace": [{"module": "stdlib", "version": "v1.0.0"}]}})
        self.assertEqual(len(self.parse(stream(items))), 2)

    def test_imported_only_is_not_red(self):
        self.assertEqual(
            brief(self.parse(fixture("go-imported.json"))),
            [("GO-2000-0002", "golang.org/x/example", "v0.1.0", False)],
        )

    def test_clean(self):
        self.assertEqual(list(self.parse(fixture("go-clean.json"))), [])

    def test_empty_truncated_or_followed_by_garbage(self):
        good = fixture("go-called.json").rstrip()
        for name, text in (
            ("empty", ""),
            ("blank", " \n\n"),
            ("truncated", good[:-5]),
            ("half", good[: len(good) // 2]),
            ("garbage", good + "\nsomething went wrong\n"),
            ("not json", "no vulnerabilities found"),
        ):
            with self.subTest(name):
                self.refused(text)

    def test_wrong_shape(self):
        items = messages(fixture("go-called.json"))
        config, sbom = items[0], items[1]
        osv = {"osv": {"id": "GO-2000-0002"}}
        cases = {
            "a list": "[]",
            "a string": '"clean"',
            "an empty object": "{}",
            "no config": stream(items[1:]),
            "config not first": stream([sbom, config] + items[2:]),
            "config is a list": stream([{"config": []}, sbom]),
            "no SBOM": stream([item for item in items if "SBOM" not in item]),
            "roots without the main module": stream(
                [config, {"SBOM": {**sbom["SBOM"], "roots": ["golang.org/x/example"]}}]
            ),
            "no roots": stream([config, {"SBOM": {"go_version": "go1.22.5", "modules": []}}]),
            "finding without its osv": stream(
                [config, sbom, {"finding": {"osv": "GO-2000-0009", "trace": [{"module": "m", "version": "v1.0.0"}]}}]
            ),
            "finding without trace": stream([config, sbom, osv, {"finding": {"osv": "GO-2000-0002"}}]),
            "empty trace": stream([config, sbom, osv, {"finding": {"osv": "GO-2000-0002", "trace": []}}]),
            "trace without module": stream(
                [config, sbom, osv, {"finding": {"osv": "GO-2000-0002", "trace": [{"version": "v1.0.0"}]}}]
            ),
            "finding is a list": stream([config, sbom, {"finding": []}]),
            "osv without id": stream([config, sbom, {"osv": {"aliases": []}}]),
        }
        for name, text in cases.items():
            with self.subTest(name):
                self.refused(text)

    def test_only_a_symbol_scan_of_the_source_counts(self):
        for key, value in (("scan_level", "module"), ("scan_level", "package"), ("scan_mode", "binary")):
            items = messages(fixture("go-clean.json"))
            items[0]["config"][key] = value
            with self.subTest(f"{key}={value}"):
                self.refused(stream(items))
        for key in ("scan_level", "scan_mode", "go_version"):
            items = messages(fixture("go-clean.json"))
            del items[0]["config"][key]
            with self.subTest(f"no {key}"):
                self.refused(stream(items))

    def test_go_version_must_be_the_one_of_go_mod(self):
        cases = [
            ("go 1.24", "go1.24.13", True),
            ("go 1.24", "go1.25.1", False),
            ("go 1.24", "go1.240.1", False),
            ("go 1.24.3", "go1.24.3", True),
            ("go 1.24.3", "go1.24.4", False),
            ("go 1.24.3", "go1.24.30", False),
            ("go 1.24\n\ntoolchain go1.25.1", "go1.25.1", True),
            ("go 1.24\n\ntoolchain go1.25.1", "go1.24.13", False),
            ("go 1.24\n\ntoolchain go1.25.1", "go1.25.10", False),
        ]
        for lines, version, accepted in cases:
            go_mod = f"module example.org/app\n\n{lines}\n"
            items = messages(fixture("go-clean.json"))
            items[0]["config"]["go_version"] = version
            with self.subTest(go_mod=lines, go_version=version):
                if accepted:
                    self.assertEqual(list(self.parse(stream(items), go_mod)), [])
                else:
                    self.assertFalse(self.refused(stream(items), go_mod).retry, "a version mismatch is not retried")


# ---- osv-scanner output ------------------------------------------------------------------------------------------

PY_LOCK = (
    "# a comment\n"
    "pillow==13.0.0 \\\n"
    "    --hash=sha256:0000\n"
    "Typing_Extensions==4.0.0 ; python_version >= '3.10' \\\n"
    "    --hash=sha256:1111\n"
)
PY_TEST_LOCK = "pytest==8.0.0 \\\n    --hash=sha256:2222\n"
PY_BUILD_LOCK = "setuptools==1.0.0 \\\n    --hash=sha256:3333\n"
PY_PATH = "/repo/server/requirements.lock.txt"
PY_TEST_PATH = "/repo/server/requirements-test.lock.txt"


def py_expected():
    return {PY_PATH: vuln_scan.lock_entries(PY_LOCK), PY_TEST_PATH: vuln_scan.lock_entries(PY_TEST_LOCK)}


def filled(total):
    """The image fixture padded or cut to `total` packages, the vulnerable ones first."""
    document = json.loads(fixture("osv-image.json"))
    packages = document["results"][0]["packages"]
    while len(packages) < total:
        number = len(packages)
        packages.append({"package": {"name": f"filler{number}", "version": "1", "ecosystem": "Debian:13"}})
    del packages[total:]
    return document


class LockFiles(unittest.TestCase):
    def test_entries_are_normalised_name_and_version(self):
        self.assertEqual(
            vuln_scan.lock_entries(PY_LOCK), {("pillow", "13.0.0"), ("typing-extensions", "4.0.0")}
        )

    def test_the_lock_files_of_the_repository_are_read_completely(self):
        for name in ("requirements.lock.txt", "requirements-test.lock.txt", "requirements-build.lock.txt"):
            with open(os.path.join(ROOT, "server", name), encoding="utf-8") as handle:
                text = handle.read()
            lines = re.findall(r"^([A-Za-z0-9._-]+)==([^ ;\\\n]+)", text, re.MULTILINE)
            with self.subTest(name):
                self.assertTrue(lines)
                expected = {(re.sub(r"[-_.]+", "-", package).lower(), version) for package, version in lines}
                self.assertEqual(vuln_scan.lock_entries(text), expected)

    def test_a_line_of_another_form_is_not_left_out(self):
        for line in (
            "pillow[extra]==13.0.0",
            "git+https://example.org/pkg.git@v1",
            "pkg @ https://example.org/pkg.tar.gz",
            "pkg>=1.0",
            "-r other.txt",
        ):
            with self.subTest(line):
                with self.assertRaises(vuln_scan.CouldNotCheck) as caught:
                    vuln_scan.lock_entries(PY_LOCK + line + "\n")
                self.assertFalse(caught.exception.retry)


class PythonOutput(unittest.TestCase):
    def parse(self, document, expected=None):
        text = document if isinstance(document, str) else json.dumps(document)
        return vuln_scan.parse_osv(text, "python", expected or py_expected())

    def refused(self, document, expected=None):
        with self.assertRaises(vuln_scan.CouldNotCheck):
            self.parse(document, expected)

    def document(self):
        return json.loads(fixture("osv-python.json"))

    def test_every_hit_is_red_even_without_a_fix(self):
        hits = self.parse(self.document())
        self.assertEqual(brief(hits), [("GHSA-aaaa-bbbb-cccc", "pillow", "13.0.0", True)])
        self.assertEqual(set(hits[0].aliases) - {hits[0].id}, {"CVE-2000-0001", "PYSEC-2000-1"})

    def test_no_hit_is_clean(self):
        document = self.document()
        package = document["results"][0]["packages"][0]
        del package["vulnerabilities"], package["groups"]
        self.assertEqual(list(self.parse(document)), [])

    def test_reported_names_are_normalised_too(self):
        document = self.document()
        document["results"][0]["packages"][1]["package"]["name"] = "Typing.Extensions"
        self.assertEqual(len(self.parse(document)), 1)

    def test_a_locked_package_that_was_not_scanned(self):
        document = self.document()
        del document["results"][0]["packages"][1]
        self.refused(document)

    def test_a_locked_package_reported_in_another_version(self):
        document = self.document()
        document["results"][0]["packages"][1]["package"]["version"] = "4.0.1"
        self.refused(document)

    def test_a_package_of_one_lock_file_does_not_cover_the_other(self):
        document = self.document()
        moved = document["results"][1]["packages"].pop()
        document["results"][0]["packages"].append(moved)
        self.refused(document)

    def test_a_lock_file_that_was_not_scanned(self):
        document = self.document()
        del document["results"][1]
        self.refused(document)

    def test_an_empty_expectation_is_not_a_clean_result(self):
        self.refused(self.document(), {PY_PATH: set(), PY_TEST_PATH: vuln_scan.lock_entries(PY_TEST_LOCK)})

    def test_empty_truncated_or_wrong_shape(self):
        good = fixture("osv-python.json").rstrip()
        cases = {
            "empty": "",
            "truncated": good[:-3],
            "half": good[: len(good) // 2],
            "garbage after it": good + "\nerror",
            "empty object": "{}",
            "no results": '{"results": []}',
            "null results": '{"results": null}',
            "results is an object": '{"results": {}}',
            "a list": "[]",
            "a result is a string": '{"results": ["clean"]}',
        }
        for name, text in cases.items():
            with self.subTest(name):
                self.refused(text)

    def test_a_missing_key_or_a_wrong_type_is_never_no_hits(self):
        def first(document):
            return document["results"][0]["packages"][0]

        breaks = {
            "no source": lambda d: d["results"][0].pop("source"),
            "no source path": lambda d: d["results"][0]["source"].pop("path"),
            "no packages": lambda d: d["results"][0].pop("packages"),
            "packages is an object": lambda d: d["results"][0].update(packages={}),
            "no package": lambda d: first(d).pop("package"),
            "no name": lambda d: first(d)["package"].pop("name"),
            "no version": lambda d: first(d)["package"].pop("version"),
            "version is a number": lambda d: first(d)["package"].update(version=13),
            "vulnerabilities is an object": lambda d: first(d).update(vulnerabilities={}),
            "vulnerability without id": lambda d: first(d)["vulnerabilities"][0].pop("id"),
            "vulnerability is a string": lambda d: first(d).update(vulnerabilities=["GHSA-aaaa-bbbb-cccc"]),
        }
        for name, damage in breaks.items():
            document = self.document()
            damage(document)
            with self.subTest(name):
                self.refused(document)


class ImageOutput(unittest.TestCase):
    def parse(self, document, minimum=1):
        text = document if isinstance(document, str) else json.dumps(document)
        return vuln_scan.parse_osv(text, "image", minimum)

    def refused(self, document, minimum=1):
        with self.assertRaises(vuln_scan.CouldNotCheck):
            self.parse(document, minimum)

    def document(self):
        return json.loads(fixture("osv-image.json"))

    def test_red_only_with_a_fix_in_the_release_of_the_image(self):
        self.assertEqual(
            brief(self.parse(self.document())),
            [
                ("DEBIAN-CVE-2000-0012", "examplelib", "1.0-1", False),  # fixed in other releases only
                ("DEBIAN-CVE-2021-4214", "libpng1.6", "1.6.48-1", False),  # no fix listed
                ("DEBIAN-CVE-2025-64505", "libpng1.6", "1.6.48-1", True),
            ],
        )

    def test_upstream_is_not_an_alias(self):
        for hit in self.parse(self.document()):
            with self.subTest(hit.id):
                self.assertNotIn("CVE-2025-64505", hit.aliases)
                self.assertNotIn("CVE-2021-4214", hit.aliases)

    def test_the_aliases_of_the_group_count(self):
        hits = {hit.id: hit for hit in self.parse(self.document())}
        self.assertIn("CVE-2000-0012", hits["DEBIAN-CVE-2000-0012"].aliases)

    def test_no_affected_entry_for_the_release_and_name(self):
        for name, key, value in (("release", "ecosystem", "Debian:11"), ("name", "name", "libpng")):
            document = self.document()
            record = document["results"][0]["packages"][0]["vulnerabilities"][1]
            record["affected"][0]["package"][key] = value
            with self.subTest(name):
                self.refused(document)

    def test_a_record_without_affected(self):
        document = self.document()
        del document["results"][0]["packages"][0]["vulnerabilities"][0]["affected"]
        self.refused(document)

    def test_fewer_packages_than_an_image_has(self):
        self.refused(filled(49), 50)
        self.assertEqual(len(self.parse(filled(50), 50)), 3)

    def test_every_package_needs_a_debian_release(self):
        for ecosystem in ("Debian", "Debian:", "Debian:sid", "Ubuntu:24.04", "PyPI"):
            document = self.document()
            document["results"][0]["packages"][2]["package"]["ecosystem"] = ecosystem
            with self.subTest(ecosystem):
                self.refused(document)

    def test_empty_truncated_or_wrong_shape(self):
        good = fixture("osv-image.json").rstrip()
        for name, text in (
            ("empty", ""),
            ("truncated", good[: len(good) // 2]),
            ("empty object", "{}"),
            ("no results", '{"results": []}'),
            ("no packages", '{"results": [{"source": {"path": "x", "type": "os"}, "packages": []}]}'),
        ):
            with self.subTest(name):
                self.refused(text)


# ---- exceptions and the verdict ----------------------------------------------------------------------------------

TODAY = date(2030, 3, 1)


def hit(advisory="GHSA-aaaa-bbbb-cccc", aliases=("CVE-2000-0001",), package="pillow", version="13.0.0", red=True):
    return vuln_scan.Hit(advisory, tuple(aliases), package, version, red)


class Exceptions(unittest.TestCase):
    def load(self, text):
        return vuln_scan.load_exceptions(text, TODAY)

    def judge(self, hits, text, scan="python"):
        return vuln_scan.judge(hits, self.load(text), scan, TODAY)

    def refused(self, text):
        with self.assertRaises(vuln_scan.CouldNotCheck) as caught:
            self.load(text)
        self.assertFalse(caught.exception.retry, "a bad exceptions file is not retried")

    def test_no_entries(self):
        self.assertEqual(list(self.load("# nothing excepted\n")), [])

    def test_without_an_entry_the_red_hit_stays_red(self):
        verdict = self.judge([hit()], "")
        self.assertEqual(brief(verdict.red), brief([hit()]))
        self.assertEqual((list(verdict.excepted), list(verdict.expired), list(verdict.unused)), ([], [], []))

    def test_hides_by_id_and_by_alias(self):
        for advisory in ("GHSA-aaaa-bbbb-cccc", "CVE-2000-0001"):
            verdict = self.judge([hit()], entry(TODAY + timedelta(days=30), advisory=advisory))
            with self.subTest(advisory):
                self.assertEqual(list(verdict.red), [])
                self.assertEqual(brief(verdict.excepted), brief([hit()]))
                self.assertEqual(list(verdict.unused), [])

    def test_does_not_hide_another_package_scan_or_advisory(self):
        for name, text in (
            ("package", entry(TODAY, package="pillow2")),
            ("scan", entry(TODAY, scan="image")),
            ("advisory", entry(TODAY, advisory="CVE-2000-9999")),
        ):
            with self.subTest(name):
                self.assertEqual(len(self.judge([hit()], text).red), 1)

    def test_one_entry_hides_one_advisory_not_its_siblings(self):
        hits = [hit("DSA-0000-1", (), "libpng1.6"), hit("DEBIAN-CVE-2000-0002", (), "libpng1.6")]
        text = entry(TODAY, scan="image", advisory="DSA-0000-1", package="libpng1.6")
        verdict = self.judge(hits, text, "image")
        self.assertEqual([item.id for item in verdict.red], ["DEBIAN-CVE-2000-0002"])

    def test_listed_hits_stay_listed_and_leave_the_entry_unused(self):
        verdict = self.judge([hit(red=False)], entry(TODAY))
        self.assertEqual(brief(verdict.listed), brief([hit(red=False)]))
        self.assertEqual((list(verdict.red), list(verdict.excepted)), ([], []))
        self.assertEqual([item.id for item in verdict.unused], ["GHSA-aaaa-bbbb-cccc"])

    def test_an_unused_entry_is_reported_for_its_own_scan_only(self):
        text = entry(TODAY, advisory="CVE-2000-0005") + entry(TODAY, scan="go", advisory="GO-2000-0005", package="stdlib")
        verdict = self.judge([], text)
        self.assertEqual([item.id for item in verdict.unused], ["CVE-2000-0005"])

    def test_the_day_of_expiry_is_still_valid(self):
        verdict = self.judge([hit()], entry(TODAY))
        self.assertEqual((list(verdict.red), list(verdict.expired)), ([], []))

    def test_after_the_day_of_expiry(self):
        verdict = self.judge([hit()], entry(TODAY - timedelta(days=1)))
        self.assertEqual(len(verdict.red), 1)
        self.assertEqual(list(verdict.excepted), [])
        self.assertEqual([item.id for item in verdict.expired], ["GHSA-aaaa-bbbb-cccc"])

    def test_an_expired_entry_counts_without_a_hit_in_its_own_scan_only(self):
        text = entry(TODAY - timedelta(days=1))
        self.assertEqual(len(self.judge([], text).expired), 1)
        self.assertEqual(list(self.judge([], text, "go").expired), [])

    def test_at_most_90_days_ahead(self):
        self.assertEqual(len(self.load(entry(TODAY + timedelta(days=90)))), 1)
        self.refused(entry(TODAY + timedelta(days=91)))

    def test_reason(self):
        self.assertEqual(len(self.load(entry(TODAY, reason="x" * 200))), 1)
        for name, reason in (
            ("empty", ""),
            ("blank", "   "),
            ("two lines", "one\ntwo"),
            ("carriage return", "one\rtwo"),
            ("too long", "x" * 201),
        ):
            with self.subTest(name):
                self.refused(entry(TODAY, reason=reason))

    def test_duplicates(self):
        self.refused(entry(TODAY) + entry(TODAY + timedelta(days=1)))
        for other in (entry(TODAY, scan="image"), entry(TODAY, advisory="CVE-2000-0002"), entry(TODAY, package="other")):
            self.assertEqual(len(self.load(entry(TODAY) + other)), 2)

    def test_malformed(self):
        good = entry(TODAY)
        cases = {
            "not toml": "[[exception]\n",
            "a sixth key": good + 'comment = "x"\n',
            "unknown scan": entry(TODAY, scan="npm"),
            "published-image is not a scan": entry(TODAY, scan="published-image"),
            "date as a string": entry(f'"{TODAY.isoformat()}"'),
            "date and time": entry(f"{TODAY.isoformat()}T00:00:00"),
            "impossible date": entry("2030-13-01"),
            "id is a number": good.replace('id = "GHSA-aaaa-bbbb-cccc"', "id = 5"),
            "exception is not an array": good.replace("[[exception]]", "[exception]"),
        }
        for key in ("scan", "id", "package", "reason", "expires"):
            cases[f"no {key}"] = "".join(line for line in good.splitlines(True) if not line.startswith(f"{key} = "))
        for name, text in cases.items():
            with self.subTest(name):
                self.refused(text)


# ---- the running, with stub tools --------------------------------------------------------------------------------

STUB = r'''
import json, os, re, subprocess, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.basename(__file__)
with open(os.path.join(HERE, "scenario.json"), encoding="utf-8") as handle:
    CFG = json.load(handle)
ARGV = sys.argv[1:]


def read(path):
    with open(path, encoding="utf-8", errors="replace") as handle:
        return handle.read()


def tree(top):
    files = {}
    for folder, _, names in os.walk(top):
        for name in names:
            path = os.path.join(folder, name)
            files[os.path.relpath(path, top)] = read(path)
    return files


def record(key, files=None):
    """Append the call to the log; return how many calls with this key came before."""
    log = os.path.join(HERE, "calls.jsonl")
    before = 0
    if os.path.exists(log):
        before = sum(1 for line in read(log).splitlines() if json.loads(line)["key"] == key)
    env = {name: value for name, value in os.environ.items() if name.startswith(("GO", "CGO"))}
    call = {"key": key, "argv": ARGV, "cwd": os.getcwd(), "env": env, "files": files or {}}
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(call) + "\n")
    return before


def action(key, before):
    actions = CFG.get("actions", {}).get(key) or [{}]
    return actions[min(before, len(actions) - 1)]


def finish(act, default_exit=0):
    time.sleep(act.get("sleep", 0))
    sys.stdout.write(act.get("stdout", ""))
    sys.stderr.write(act.get("stderr", ""))
    sys.exit(act.get("exit", default_exit))


def govulncheck():
    module = re.search(r"^module\s+(\S+)", read("go.mod"), re.M).group(1)
    canary = module == "canary"
    key = "go.canary" if canary else "go.real"
    act = action(key, record(key, tree(".") if canary else None))
    time.sleep(act.get("sleep", 0))
    if canary:
        known = CFG["canary"]["go"]
        blind = act.get("blind")
        findings = [] if blind == "none" else [{**known, "levels": ["module"] if blind == "weak" else ["module", "symbol"]}]
    else:
        findings = CFG.get("go_findings", [])
    version = act.get("go_version", CFG["go_version"])
    out = [
        {"config": {"go_version": version, "scan_level": "symbol", "scan_mode": "source"}},
        {"SBOM": {"go_version": version, "modules": [{"path": module}], "roots": [module]}},
    ]
    for found in findings:
        out.append({"osv": {"id": found["id"], "aliases": found.get("aliases", []), "summary": "PLANTED-SUMMARY"}})
        for level in found["levels"]:
            frame = {"module": found["module"], "version": found["version"]}
            if level != "module":
                frame["package"] = found["module"] + "/pkg"
            trace = [frame]
            if level == "symbol":
                frame["function"] = "PlantedCallee"
                frame["position"] = {"filename": "planted_callee.go", "line": 3}
                trace.append({"module": module, "package": module, "function": "plantedCaller",
                              "position": {"filename": "planted_caller.go", "line": 9}})
            out.append({"finding": {"osv": found["id"], "fixed_version": "v9.9.9-PLANTED-FIX", "trace": trace}})
    text = act.get("output", "\n".join(json.dumps(item, indent=1) for item in out) + "\n")
    sys.stdout.write(text)
    sys.stderr.write(act.get("stderr", ""))
    sys.exit(act.get("exit", 0))


def package(name, version, ecosystem, records):
    found = {"package": {"name": name, "version": version, "ecosystem": ecosystem}}
    if records:
        found["vulnerabilities"] = records
        found["groups"] = [{"ids": [r["id"]], "aliases": [r["id"]] + r.get("aliases", [])} for r in records]
    return found


def osv_scanner():
    image = ARGV[1] == "image"
    files, locks = {}, []
    if image:
        canary = ARGV[-1] != CFG["image_ref"]
    else:
        locks = [ARGV[i + 1].split(":", 1)[1] for i, arg in enumerate(ARGV[:-1]) if arg == "-L"]
        canary = not any(path.startswith(CFG["repo"] + os.sep) for path in locks)
        if canary:
            files = {os.path.basename(path): read(path) for path in locks}
    key = "osv.canary" if canary else "osv.real"
    if "--config" in ARGV:
        files["@config"] = read(ARGV[ARGV.index("--config") + 1])
    act = action(key, record(key, files))
    time.sleep(act.get("sleep", 0))
    blind = act.get("blind")
    results, hits = [], 0
    if image:
        packages = []
        if canary:
            known = json.loads(json.dumps(CFG["canary"]["image"]))
            if blind == "weak":
                known["affected"][0]["ranges"][0]["events"] = [{"introduced": "0"}]
            records = [] if blind == "none" else [known]
            packages.append(package("libpng1.6", "1.6.48-1", "Debian:13", records))
            hits += len(records)
        else:
            for found in CFG.get("image_hits", []):
                packages.append(package(found["name"], found["version"], "Debian:13", found["records"]))
                hits += len(found["records"])
            for number in range(CFG.get("filler", 60)):
                packages.append(package("filler%d" % number, "1", "Debian:13", []))
        results.append({"source": {"path": "/var/lib/dpkg/status", "type": "os"}, "packages": packages})
    else:
        for path in locks:
            packages = []
            for name, version in re.findall(r"^([A-Za-z0-9._-]+)==([^ ;\\\n]+)", read(path), re.M):
                if name in CFG.get("drop", []) and not canary:
                    continue
                if canary:
                    known = CFG["canary"]["python"]
                    records = [known] if (name, version) == ("pillow", "10.0.0") and blind != "none" else []
                else:
                    records = CFG.get("vulns", {}).get(name + "==" + version, [])
                packages.append(package(name, version, "PyPI", records))
                hits += len(records)
            results.append({"source": {"path": path, "type": "lockfile"}, "packages": packages})
    text = act.get("output", json.dumps({"results": results}))
    if text is None:
        pass
    elif "--output-file" in ARGV:
        with open(ARGV[ARGV.index("--output-file") + 1], "w", encoding="utf-8") as handle:
            handle.write(text)
    else:
        sys.stdout.write(text)
    sys.stdout.write(act.get("stdout", ""))
    sys.stderr.write(act.get("stderr", ""))
    sys.exit(act.get("exit", 1 if hits else 0))


def docker():
    key, files = "docker.other", {}
    if "build" in ARGV:
        key = "docker.build"
        if os.path.isdir(ARGV[-1]):
            files = tree(ARGV[-1])
        for flag in ("-f", "--file"):
            if flag in ARGV:
                files["@dockerfile"] = read(ARGV[ARGV.index(flag) + 1])
    elif "pull" in ARGV:
        key = "docker.pull"
    finish(action(key, record(key, files)))


def curl():
    url, out, fmt, position = "", None, "", 0
    while position < len(ARGV):
        arg = ARGV[position]
        if arg in ("-o", "--output"):
            position += 1
            out = ARGV[position]
        elif arg in ("-w", "--write-out"):
            position += 1
            fmt = ARGV[position]
        elif arg in ("-H", "--header", "--retry", "--max-time"):
            position += 1
        elif arg.startswith("https://"):
            url = arg
        position += 1
    key = "curl.token" if "/token" in url else "curl.manifest"
    act = action(key, record(key))
    body = act.get("body", '{"token": "stub-token"}')
    if out and out != os.devnull:
        with open(out, "w", encoding="utf-8") as handle:
            handle.write(body)
    elif not out:
        sys.stdout.write(body)
    sys.stdout.write(fmt.replace("%{http_code}", str(act.get("code", 200))))
    finish(act)


def gh():
    """`gh api <path>`, with --jq and -f as gh takes them."""
    record("gh")
    gh_cfg = CFG["gh"]
    time.sleep(gh_cfg.get("sleep", 0))
    path, query, expression, position = "", [], None, 1
    while position < len(ARGV):
        arg = ARGV[position]
        if arg in ("--jq", "-q"):
            position += 1
            expression = ARGV[position]
        elif arg.startswith("--jq="):
            expression = arg[len("--jq="):]
        elif arg in ("-f", "-F", "--field", "--raw-field"):
            position += 1
            query.append(ARGV[position])
        elif arg in ("-X", "--method", "-H", "--header"):
            position += 1
        elif "repos/" in arg:
            path = arg
        position += 1
    base = path.partition("?")[0].lstrip("/")
    prefix = "repos/abt-nz/it-support/"
    rest = base[len(prefix):] if base.startswith(prefix) else ""
    response = None
    if rest == "actions/workflows/dependency-scan.yml":
        response = gh_cfg.get("workflow")
    elif rest == "actions/workflows/dependency-scan.yml/runs":
        response = gh_cfg.get("runs")
    elif re.fullmatch(r"actions/runs/\d+/jobs", rest):
        response = gh_cfg.get("jobs")
    else:
        match = re.fullmatch(r"check-runs/(\d+)/annotations", rest)
        if match:
            response = gh_cfg.get("annotations", {}).get(match.group(1))
    if ARGV[:1] != ["api"] or response is None:
        sys.stdout.write('{"message": "Not Found"}\n')
        sys.stderr.write("gh: Not Found (HTTP 404)\n")
        sys.exit(1)
    text = json.dumps(response)
    if expression is None:
        sys.stdout.write(text + "\n")
        sys.exit(0)
    sys.exit(subprocess.run(["jq", "-rc", expression], input=text, text=True).returncode)


{"govulncheck": govulncheck, "osv-scanner": osv_scanner, "docker": docker, "curl": curl, "gh": gh}[TOOL]()
'''

# Loads the copy of the script, sets its constants and calls main(). A pause between two attempts (10 s or more) is
# written down instead of slept.
RUNNER = r'''
import importlib.util, json, sys, time

script, settings = sys.argv[1], json.loads(sys.argv[2])
real_sleep = time.sleep


def sleep(seconds):
    if seconds < 10:
        return real_sleep(seconds)
    with open(settings["pauses"], "a", encoding="utf-8") as handle:
        handle.write("%g\n" % seconds)


time.sleep = sleep
spec = importlib.util.spec_from_file_location("vuln_scan", script)
module = importlib.util.module_from_spec(spec)
sys.modules["vuln_scan"] = module
spec.loader.exec_module(module)


class Clock(module.datetime):
    @classmethod
    def now(cls, tz=None):
        return cls.fromisoformat(settings["today"] + "T12:00:00+00:00")


module.datetime = Clock
for name, value in settings["constants"].items():
    if not hasattr(module, name):
        sys.exit("no constant " + name)
    setattr(module, name, value)
sys.exit(module.main(sys.argv[3:]))
'''


def install_stub(folder, name):
    write(os.path.join(folder, name), f"#!{sys.executable} -IS\n{STUB}", 0o755)


def read_calls(folder):
    path = os.path.join(folder, "calls.jsonl")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle]


def py_record(advisory, aliases=()):
    return {
        "id": advisory,
        "aliases": list(aliases),
        "summary": "PLANTED-SUMMARY",
        "details": "PLANTED-DETAILS",
        "affected": [{"ranges": [{"events": [{"introduced": "0"}, {"fixed": "9.9.9-PLANTED-FIX"}]}]}],
    }


def deb_record(advisory, name, fixed=None, release="Debian:13"):
    events = [{"introduced": "0"}]
    affected = [{"package": {"ecosystem": "Debian:13", "name": name}, "ranges": [{"events": events}]}]
    if fixed:
        if release != "Debian:13":
            events = [{"introduced": "0"}]
            affected.append({"package": {"ecosystem": release, "name": name}, "ranges": [{"events": events}]})
        events.append({"fixed": fixed})
    return {"id": advisory, "affected": affected}


class Running(unittest.TestCase):
    """A repository of its own: the script takes every path from where it lies."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        work = os.path.realpath(temporary.name)
        self.repo = os.path.join(work, "repo")
        self.bin = os.path.join(work, "bin")
        self.tmp = os.path.join(work, "tmp")
        self.elsewhere = os.path.join(work, "elsewhere")
        self.pause_log = os.path.join(work, "pauses")
        for folder in (self.bin, self.tmp, self.elsewhere, os.path.join(self.repo, "tools", "ci")):
            os.makedirs(folder, exist_ok=True)
        for name in ("vuln_scan.py", "check-public-image.sh"):
            shutil.copy(os.path.join(HERE, name), os.path.join(self.repo, "tools", "ci", name))
        os.chmod(os.path.join(self.repo, "tools", "ci", "check-public-image.sh"), 0o755)
        write(os.path.join(self.repo, "daemon", "go.mod"), "module example.org/app\n\ngo 1.24\n")
        write(os.path.join(self.repo, "server", "requirements.lock.txt"), PY_LOCK)
        write(os.path.join(self.repo, "server", "requirements-test.lock.txt"), PY_TEST_LOCK)
        write(os.path.join(self.repo, "server", "requirements-build.lock.txt"), PY_BUILD_LOCK)
        self.exceptions("")
        for name in ("govulncheck", "osv-scanner", "docker", "curl"):
            install_stub(self.bin, name)
        self.scenario = {
            "repo": self.repo,
            "image_ref": LOCAL_REF,
            "go_version": "go1.24.13",
            "canary": json.loads(fixture("canary-records.json")),
            "actions": {},
        }

    # ---- helpers

    def exceptions(self, text):
        write(os.path.join(self.repo, "tools", "ci", "vuln-exceptions.toml"), text)

    def on(self, key, *actions):
        self.scenario["actions"][key] = list(actions)

    def scan(self, *argv, constants=None, env=None):
        write(os.path.join(self.bin, "scenario.json"), json.dumps(self.scenario))
        for path in (os.path.join(self.bin, "calls.jsonl"), self.pause_log):
            if os.path.exists(path):
                os.remove(path)
        settings = {"pauses": self.pause_log, "constants": constants or {}, "today": today_utc().isoformat()}
        environment = {"PATH": f"{self.bin}:/usr/bin:/bin", "HOME": self.elsewhere, "TMPDIR": self.tmp, **(env or {})}
        script = os.path.join(self.repo, "tools", "ci", "vuln_scan.py")
        done = subprocess.run(
            [sys.executable, "-B", "-c", RUNNER, script, json.dumps(settings), *argv],
            cwd=self.elsewhere,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        return done.returncode, done.stdout

    def calls(self, key):
        return [call for call in read_calls(self.bin) if call["key"] == key]

    def pauses(self):
        if not os.path.exists(self.pause_log):
            return []
        with open(self.pause_log, encoding="utf-8") as handle:
            return [float(line) for line in handle]

    def errors(self, out):
        return [line for line in out.splitlines() if line.startswith("::error")]

    def assert_clean(self, result):
        code, out = result
        self.assertEqual(code, 0, out)
        self.assertEqual(self.errors(out), [], out)
        self.assertNotIn("VULNERABLE", out)

    def assert_vulnerable(self, result, *lines):
        code, out = result
        self.assertEqual(code, 1, out)
        self.assertEqual(len(self.errors(out)), 1, out)
        self.assertTrue(self.errors(out)[0].startswith("::error title=Vulnerability found::"), out)
        for line in lines:
            self.assertIn(line, out.splitlines())

    def assert_could_not_check(self, result):
        code, out = result
        self.assertEqual(code, 2, out)
        self.assertEqual(len(self.errors(out)), 1, out)
        self.assertTrue(self.errors(out)[0].startswith("::error title=Could not check::"), out)
        self.assertNotIn("Traceback", out)
        self.assertNotIn("PLANTED", out)


class RunningPython(Running):
    def hit(self):
        self.scenario["vulns"] = {"pillow==13.0.0": [py_record("GHSA-aaaa-bbbb-cccc", ["CVE-2000-0001"])]}

    def test_the_constants_of_the_design(self):
        self.assertEqual(tuple(vuln_scan.PAUSES), (20, 60))
        self.assertEqual(vuln_scan.OSV_TIMEOUT, 240)
        self.assertEqual(vuln_scan.GO_CANARY_TIMEOUT, 300)
        self.assertEqual(vuln_scan.GO_TIMEOUT, 420)

    def test_clean_canary_first_then_the_lock_files(self):
        result = self.scan("python")
        self.assert_clean(result)
        self.assertIn("dependency scan: python", result[1].splitlines())
        self.assertEqual([call["key"] for call in read_calls(self.bin)], ["osv.canary", "osv.real"])
        self.assertIn("pillow==10.0.0", "".join(self.calls("osv.canary")[0]["files"].values()))
        self.assertEqual(self.pauses(), [])
        self.assertEqual(os.listdir(self.tmp), [], "the scanner output is removed")

    def test_the_command_line(self):
        self.scan("python")
        argv = self.calls("osv.real")[0]["argv"]
        self.assertEqual(argv[:2], ["scan", "source"])
        for flag in ("--no-resolve", "--all-packages"):
            self.assertIn(flag, argv)
        for flag, value in (("--verbosity", "error"), ("--format", "json")):
            self.assertEqual(argv[argv.index(flag) + 1], value)
        self.assertIn("--output-file", argv)
        self.assertEqual(
            sorted(argv[i + 1] for i, arg in enumerate(argv) if arg == "-L"),
            sorted(
                "requirements.txt:" + os.path.join(self.repo, "server", name)
                for name in ("requirements.lock.txt", "requirements-test.lock.txt", "requirements-build.lock.txt")
            ),
        )

    def test_a_hit_in_the_build_requirements(self):
        self.scenario["vulns"] = {"setuptools==1.0.0": [py_record("GHSA-aaaa-bbbb-cccc", ["CVE-2000-0001"])]}
        self.assert_vulnerable(self.scan("python"), "VULNERABLE GHSA-aaaa-bbbb-cccc setuptools 1.0.0")

    def test_only_the_exceptions_file_can_hide_a_hit(self):
        self.scan("python")
        for key in ("osv.canary", "osv.real"):
            with self.subTest(key):
                self.assertEqual(self.calls(key)[0]["files"].get("@config"), "", "an empty --config is given")

    def test_a_lock_line_that_cannot_be_read(self):
        write(os.path.join(self.repo, "server", "requirements.lock.txt"), PY_LOCK + "git+https://example.org/p.git\n")
        self.assert_could_not_check(self.scan("python"))
        self.assertEqual(read_calls(self.bin), [])
        self.assertEqual(self.pauses(), [])

    def test_a_hit(self):
        self.hit()
        result = self.scan("python")
        self.assert_vulnerable(result, "VULNERABLE GHSA-aaaa-bbbb-cccc pillow 13.0.0")
        self.assertEqual(self.errors(result[1]), ["::error title=Vulnerability found::python: 1 advisory"])
        self.assertNotIn("PLANTED", result[1])
        self.assertEqual(len(self.calls("osv.real")), 1, "a finding is not retried")

    def test_a_hit_is_read_even_when_the_scanner_exits_0(self):
        self.hit()
        self.on("osv.real", {"exit": 0})
        self.assert_vulnerable(self.scan("python"))

    def test_an_excepted_hit(self):
        self.hit()
        self.exceptions(entry(today_utc() + timedelta(days=30), advisory="CVE-2000-0001"))
        result = self.scan("python")
        self.assert_clean(result)
        self.assertIn("excepted GHSA-aaaa-bbbb-cccc pillow 13.0.0", result[1].splitlines())

    def test_an_exception_on_its_last_day(self):
        self.hit()
        self.exceptions(entry(today_utc()))
        self.assert_clean(self.scan("python"))

    def test_an_expired_exception_no_longer_hides(self):
        self.hit()
        self.exceptions(entry(today_utc() - timedelta(days=1)))
        code, out = self.scan("python")
        self.assertEqual(code, 1, out)
        self.assertEqual(len(self.errors(out)), 1, out)
        self.assertIn("VULNERABLE GHSA-aaaa-bbbb-cccc pillow 13.0.0", out.splitlines())

    def test_an_expired_exception_is_red_by_itself(self):
        self.exceptions(entry(today_utc() - timedelta(days=1)))
        code, out = self.scan("python")
        self.assertEqual(code, 1, out)
        self.assertEqual(len(self.errors(out)), 1, out)
        self.assertTrue(self.errors(out)[0].startswith("::error title=Exception expired::"), out)

    def test_an_expired_exception_of_another_scan(self):
        self.exceptions(entry(today_utc() - timedelta(days=1), scan="go", advisory="GO-2000-0001", package="stdlib"))
        self.assert_clean(self.scan("python"))

    def test_an_unused_exception_is_a_note(self):
        self.exceptions(entry(today_utc() + timedelta(days=5)))
        result = self.scan("python")
        self.assert_clean(result)
        self.assertIn("note: unused exception GHSA-aaaa-bbbb-cccc pillow", result[1].splitlines())

    def test_exceptions_do_not_touch_the_canary(self):
        self.exceptions(entry(today_utc(), advisory="GHSA-3f63-hfp8-52jq"))
        self.assert_clean(self.scan("python"))

    def test_a_bad_exceptions_file_is_not_retried(self):
        self.exceptions(entry(today_utc() + timedelta(days=91)))
        self.assert_could_not_check(self.scan("python"))
        self.assertEqual(self.pauses(), [])

    def test_the_exceptions_command(self):
        self.exceptions(entry(today_utc() + timedelta(days=90)))
        code, out = self.scan("exceptions")
        self.assertEqual(code, 0, out)
        self.exceptions(entry(today_utc() - timedelta(days=1)))
        code, out = self.scan("exceptions")
        self.assertEqual(code, 0, "an expired entry must not fail the required check: " + out)
        self.assertEqual(self.errors(out), [], out)
        self.assertIn("GHSA-aaaa-bbbb-cccc", out)
        self.exceptions(entry(today_utc(), reason=""))
        self.assert_could_not_check(self.scan("exceptions"))
        self.assertEqual(read_calls(self.bin), [], "no scanner runs for this command")

    def test_usage(self):
        for argv in ((), ("nonsense",), ("image",), ("published-image",)):
            with self.subTest(argv):
                code, out = self.scan(*argv)
                self.assertEqual(code, 2, out)
                self.assertNotIn("Traceback", out)

    def test_the_canary_is_not_red(self):
        self.hit()
        self.on("osv.canary", {"blind": "none"})
        self.assert_could_not_check(self.scan("python"))
        self.assertEqual(self.calls("osv.real"), [])

    def test_a_package_missing_from_the_scanned_list(self):
        self.scenario["drop"] = ["pytest"]
        self.assert_could_not_check(self.scan("python"))

    def test_empty_truncated_and_wrong_shaped_output(self):
        for name, text in (
            ("empty", ""),
            ("truncated", '{"results": [{"source": {"path": "PLANTED-PATH'),
            ("empty object", "{}"),
            ("no results", '{"results": []}'),
            ("a list", '["PLANTED-VALUE"]'),
        ):
            self.on("osv.real", {"output": text})
            with self.subTest(name):
                self.assert_could_not_check(self.scan("python"))

    def test_no_output_file_at_all(self):
        for exit_code in (0, 1, 127):
            self.on("osv.real", {"output": None, "exit": exit_code})
            with self.subTest(exit_code):
                self.assert_could_not_check(self.scan("python"))

    def test_stderr_means_incomplete_whatever_the_exit_code(self):
        self.hit()
        for exit_code in (0, 1):
            self.on("osv.real", {"exit": exit_code, "stderr": "PLANTED-STDERR query timed out\n"})
            with self.subTest(exit_code):
                self.assert_could_not_check(self.scan("python"))
                self.assertEqual(len(self.calls("osv.real")), 3)

    def test_stderr_in_the_canary(self):
        self.on("osv.canary", {"stderr": "PLANTED-STDERR\n"})
        self.assert_could_not_check(self.scan("python"))
        self.assertEqual(self.calls("osv.real"), [])

    def test_error_exit_codes_three_attempts_and_the_pauses(self):
        for exit_code in (127, 128, 129, 130):
            self.on("osv.real", {"exit": exit_code})
            with self.subTest(exit_code):
                result = self.scan("python")
                self.assert_could_not_check(result)
                self.assertIn(str(exit_code), result[1])
                self.assertEqual(len(self.calls("osv.real")), 3)
                self.assertEqual(self.pauses(), [20, 60])

    def test_a_failure_then_success(self):
        self.on("osv.real", {"exit": 129}, {})
        self.assert_clean(self.scan("python"))
        self.assertEqual(len(self.calls("osv.real")), 2)
        self.assertEqual(self.pauses(), [20])

    def test_the_message_names_the_failing_plugin_but_not_its_text(self):
        stderr = "Error running vulnmatch/osvdev PLANTED-STDERR deadline\nPLANTED-SECOND-LINE\n"
        self.on("osv.real", {"exit": 127, "stderr": stderr})
        result = self.scan("python")
        self.assert_could_not_check(result)
        self.assertIn("vulnmatch/osvdev", result[1])

    def test_scanner_missing(self):
        os.remove(os.path.join(self.bin, "osv-scanner"))
        self.assert_could_not_check(self.scan("python"))

    def test_a_scanner_that_hangs(self):
        self.on("osv.real", {"sleep": 30})
        self.assert_could_not_check(self.scan("python", constants={"OSV_TIMEOUT": 5}))
        self.assertEqual(len(self.calls("osv.real")), 3)
        self.assertEqual(os.listdir(self.tmp), [])

    def test_the_log_holds_nothing_of_the_scanner_text(self):
        self.hit()
        noise = "PLANTED-SECRET-token\nTraceback (most recent call last):\n  File \"PLANTED-CALL.py\", line 1\n"
        self.on("osv.canary", {"stdout": noise})
        self.on("osv.real", {"stdout": noise})
        result = self.scan("python")
        self.assert_vulnerable(result)
        self.assertNotIn("PLANTED", result[1])
        self.assertNotIn("Traceback", result[1])


class RunningGo(Running):
    def finding(self, levels, advisory="GO-2000-0001", module="stdlib", version="v1.0.0"):
        self.scenario.setdefault("go_findings", []).append(
            {"id": advisory, "module": module, "version": version, "levels": levels}
        )

    def test_clean_and_the_canary_input(self):
        result = self.scan("go")
        self.assert_clean(result)
        self.assertIn("dependency scan: go", result[1].splitlines())
        self.assertEqual([call["key"] for call in read_calls(self.bin)], ["go.canary", "go.real"])
        files = self.calls("go.canary")[0]["files"]
        for text in ("module canary", "go 1.21", "golang.org/x/text v0.3.5"):
            self.assertIn(text, files["go.mod"])
        self.assertIn("language.Parse(os.Args[0])", "".join(files.values()))

    def test_command_directory_and_environment(self):
        self.scan("go", env={"GOVERSION": "go1.99.0", "GOFLAGS": "-tags=x"})
        real, canary = self.calls("go.real")[0], self.calls("go.canary")[0]
        self.assertEqual(real["argv"], ["-format", "json", "./..."])
        self.assertEqual(real["cwd"], os.path.join(self.repo, "daemon"))
        for call in (real, canary):
            env = call["env"]
            self.assertEqual(
                [env.get(name) for name in ("GOOS", "GOARCH", "CGO_ENABLED", "GOTOOLCHAIN", "GOWORK")],
                ["windows", "amd64", "0", "local", "off"],
            )
            self.assertNotIn("GOVERSION", env)
        self.assertNotIn("GOFLAGS", real["env"])
        self.assertEqual(canary["env"].get("GOFLAGS"), "-mod=mod")

    def test_a_called_symbol_of_the_standard_library(self):
        self.finding(["module", "package", "symbol"])
        result = self.scan("go")
        self.assert_vulnerable(result, "VULNERABLE GO-2000-0001 stdlib v1.0.0")
        self.assertEqual(self.errors(result[1]), ["::error title=Vulnerability found::go: 1 advisory"])

    def test_imported_but_not_called_is_listed(self):
        self.finding(["module", "package"], "GO-2000-0002", "golang.org/x/example", "v0.1.0")
        result = self.scan("go")
        self.assert_clean(result)
        lines = result[1].splitlines()
        self.assertIn("::group::listed, not failing (1)", lines)
        self.assertIn("listed GO-2000-0002 golang.org/x/example v0.1.0", lines)
        self.assertIn("::endgroup::", lines)

    def test_no_call_path_summary_or_fixed_version_in_the_log(self):
        self.finding(["module", "symbol"])
        self.on("go.real", {"stderr": "PLANTED-SECRET-stderr planted_stderr.go\n"})
        result = self.scan("go")
        self.assert_vulnerable(result)
        for text in ("PLANTED", "planted", "Planted"):
            self.assertNotIn(text, result[1])

    def test_stderr_on_exit_0_does_not_matter(self):
        self.on("go.real", {"stderr": "PLANTED-STDERR progress\n"})
        result = self.scan("go")
        self.assert_clean(result)
        self.assertNotIn("PLANTED", result[1])

    def test_any_other_exit_code(self):
        for exit_code in (1, 2):
            self.on("go.real", {"exit": exit_code, "stderr": "PLANTED-STDERR\n"})
            with self.subTest(exit_code):
                self.assert_could_not_check(self.scan("go"))
                self.assertEqual(len(self.calls("go.real")), 3)

    def test_empty_truncated_and_wrong_shaped_output(self):
        for name, text in (
            ("empty", ""),
            ("truncated", '{"config": {"go_version": "PLANTED'),
            ("empty object", "{}"),
            ("text", "PLANTED-TEXT no vulnerabilities found\n"),
        ):
            self.on("go.real", {"output": text})
            with self.subTest(name):
                self.assert_could_not_check(self.scan("go"))

    def test_another_go_version_is_not_retried(self):
        self.on("go.canary", {"go_version": "go1.25.1"})
        self.assert_could_not_check(self.scan("go"))
        self.assertEqual((len(self.calls("go.canary")), len(self.calls("go.real"))), (1, 0))
        self.assertEqual(self.pauses(), [])
        self.on("go.canary", {})
        self.on("go.real", {"go_version": "go1.25.1"})
        self.assert_could_not_check(self.scan("go"))
        self.assertEqual(len(self.calls("go.real")), 1)
        self.assertEqual(self.pauses(), [])

    def test_the_canary_is_not_red(self):
        for blind in ("none", "weak"):
            self.on("go.canary", {"blind": blind})
            with self.subTest(blind):
                self.assert_could_not_check(self.scan("go"))
                self.assertEqual(self.calls("go.real"), [])

    def test_scanner_missing(self):
        os.remove(os.path.join(self.bin, "govulncheck"))
        self.assert_could_not_check(self.scan("go"))

    def test_a_scanner_that_hangs(self):
        self.on("go.real", {"sleep": 30})
        self.assert_could_not_check(self.scan("go", constants={"GO_TIMEOUT": 5}))
        self.assertEqual(len(self.calls("go.real")), 3)

    def test_a_name_cannot_write_a_workflow_command(self):
        module = "evil\n::error title=injected::x\n::stop-commands::y " + "a" * 300
        self.finding(["module"], "GO-2000-0002", module, "v0.1.0\r\n::warning::z")
        result = self.scan("go")
        self.assert_clean(result)
        for line in result[1].splitlines():
            self.assertFalse(line.startswith(("::error", "::stop-commands", "::warning")), line)
        self.assertNotIn("a" * 121, result[1])
        self.assertEqual(len([line for line in result[1].splitlines() if line.startswith("listed ")]), 1)


class RunningImage(Running):
    def hit(self, fixed="1.0-2", advisory="DEBIAN-CVE-2000-0010", release="Debian:13"):
        record = deb_record(advisory, "examplelib", fixed, release)
        self.scenario["image_hits"] = [{"name": "examplelib", "version": "1.0-1", "records": [record]}]

    def test_clean_the_command_line_and_the_canary_image(self):
        self.assert_clean(self.scan("image", LOCAL_REF))
        argv = self.calls("osv.real")[0]["argv"]
        self.assertEqual(argv[:2], ["scan", "image"])
        self.assertIn("--x-no-default-plugins", argv)
        self.assertIn("--all-packages", argv)
        for flag, value in (("--x-plugins", "os/dpkg"), ("--verbosity", "error"), ("--format", "json")):
            self.assertEqual(argv[argv.index(flag) + 1], value)
        self.assertEqual(argv[-1], LOCAL_REF)
        for key in ("osv.canary", "osv.real"):
            self.assertEqual(self.calls(key)[0]["files"].get("@config"), "", "an empty --config is given")
        build = self.calls("docker.build")[0]
        built = "\n".join(list(build["files"]) + list(build["files"].values()))
        for text in (
            "FROM scratch",
            "etc/os-release",
            "ID=debian",
            'VERSION_ID="13"',
            "var/lib/dpkg/status",
            "Package: libpng16-16t64",
            "Source: libpng1.6",
            "Version: 1.6.48-1",
        ):
            self.assertIn(text, built)
        canary_ref = self.calls("osv.canary")[0]["argv"][-1]
        removed = [c["argv"] for c in self.calls("docker.other") if {"rm", "rmi"} & set(c["argv"])]
        self.assertTrue(any(canary_ref in argv for argv in removed), "the canary image is removed")
        self.assertEqual(self.calls("docker.pull"), [])

    def test_a_hit_with_a_fix(self):
        self.hit()
        result = self.scan("image", LOCAL_REF)
        self.assert_vulnerable(result, "VULNERABLE DEBIAN-CVE-2000-0010 examplelib 1.0-1")

    def test_a_hit_without_a_fix_or_with_one_in_another_release(self):
        for name, fixed, release in (("no fix", None, "Debian:13"), ("fixed in 12", "0.9-1", "Debian:12")):
            self.hit(fixed, release=release)
            with self.subTest(name):
                result = self.scan("image", LOCAL_REF)
                self.assert_clean(result)
                self.assertIn("listed DEBIAN-CVE-2000-0010 examplelib 1.0-1", result[1].splitlines())

    def test_an_exception_for_the_image(self):
        self.hit()
        self.exceptions(
            entry(today_utc(), scan="image", advisory="DEBIAN-CVE-2000-0010", package="examplelib")
        )
        self.assert_clean(self.scan("image", LOCAL_REF))

    def test_too_few_packages(self):
        self.scenario["filler"] = 49
        self.assert_could_not_check(self.scan("image", LOCAL_REF))
        self.scenario["filler"] = 50
        self.assert_clean(self.scan("image", LOCAL_REF))

    def test_the_canary_is_not_red(self):
        self.hit()
        for blind in ("none", "weak"):
            self.on("osv.canary", {"blind": blind})
            with self.subTest(blind):
                self.assert_could_not_check(self.scan("image", LOCAL_REF))
                self.assertEqual(self.calls("osv.real"), [])

    def test_the_canary_cannot_be_built(self):
        self.on("docker.build", {"exit": 1, "stderr": "PLANTED-STDERR\n", "stdout": "PLANTED-STDOUT\n"})
        self.assert_could_not_check(self.scan("image", LOCAL_REF))
        self.assertEqual(self.calls("osv.real"), [])

    def test_stderr_with_exit_1(self):
        self.hit()
        self.on("osv.real", {"exit": 1, "stderr": "PLANTED-STDERR\n"})
        self.assert_could_not_check(self.scan("image", LOCAL_REF))


class RunningPublishedImage(Running):
    def setUp(self):
        super().setUp()
        self.scenario["image_ref"] = PUBLIC_REF

    def published(self):
        return self.scan("published-image", PUBLIC_REF)

    def assert_not_scanned(self, result):
        code, out = result
        self.assertEqual(code, 0, out)
        self.assertEqual(self.errors(out), [], out)
        self.assertIn(
            f"::notice title=Published image not scanned::{PUBLIC_REF} cannot be pulled without credentials",
            out.splitlines(),
        )
        self.assertEqual(self.calls("docker.pull"), [])
        self.assertEqual(self.calls("osv.real"), [])

    def test_refused_at_the_token(self):
        for status in (401, 403, 404):
            self.on("curl.token", {"code": status})
            with self.subTest(status):
                self.assert_not_scanned(self.published())

    def test_refused_at_the_manifest(self):
        self.on("curl.manifest", {"code": 404})
        self.assert_not_scanned(self.published())

    def test_another_answer_is_not_a_refusal(self):
        for key in ("curl.token", "curl.manifest"):
            self.scenario["actions"] = {}
            self.on(key, {"code": 500})
            with self.subTest(key):
                result = self.published()
                self.assert_could_not_check(result)
                self.assertNotIn("Published image not scanned", result[1])
                self.assertEqual(len(self.calls(key)), 3)
                self.assertEqual(self.calls("docker.pull"), [])

    def test_the_pull_fails(self):
        self.on("docker.pull", {"exit": 1, "stderr": "PLANTED-STDERR\n"})
        self.assert_could_not_check(self.published())
        self.assertEqual(len(self.calls("docker.pull")), 3)
        self.assertEqual(self.calls("osv.real"), [])

    def test_found_pulled_and_scanned(self):
        self.assert_clean(self.published())
        self.assertIn(PUBLIC_REF, self.calls("docker.pull")[0]["argv"])
        self.assertEqual(len(self.calls("osv.real")), 1)

    def test_found_and_vulnerable_and_the_image_exceptions_apply(self):
        record = deb_record("DEBIAN-CVE-2000-0010", "examplelib", "1.0-2")
        self.scenario["image_hits"] = [{"name": "examplelib", "version": "1.0-1", "records": [record]}]
        self.assert_vulnerable(self.published(), "VULNERABLE DEBIAN-CVE-2000-0010 examplelib 1.0-1")
        self.exceptions(
            entry(today_utc(), scan="image", advisory="DEBIAN-CVE-2000-0010", package="examplelib")
        )
        self.assert_clean(self.published())


# ---- scripts/session-snapshot.sh ---------------------------------------------------------------------------------

MARK = "\u26a0 "
RUN_URL = "https://github.com/abt-nz/it-support/actions/runs/42"


def hours_ago(hours):
    return datetime.now(timezone.utc) - timedelta(hours=hours)


def run_time(hours):
    return hours_ago(hours).strftime("%Y-%m-%dT%H:%M:%SZ")


def workflow(state="active", age_hours=1000):
    # the workflows endpoint answers with milliseconds and an offset, unlike the runs endpoint
    created = hours_ago(age_hours).astimezone(timezone(timedelta(hours=1))).isoformat(timespec="milliseconds")
    return {"id": 7, "name": "Dependency scan", "state": state, "created_at": created}


def runs(conclusion=None, hours=5):
    found = []
    if conclusion:
        found.append(
            {
                "id": 42,
                "status": "completed",
                "conclusion": conclusion,
                "created_at": run_time(hours),
                "html_url": RUN_URL,
            }
        )
    return {"total_count": len(found), "workflow_runs": found}


def jobs(**conclusions):
    found = [
        {"id": 100 + number, "name": name.replace("_", "-"), "status": "completed", "conclusion": conclusion}
        for number, (name, conclusion) in enumerate(conclusions.items())
    ]
    return {"total_count": len(found), "jobs": found}


def annotation(title, level="failure"):
    return {"annotation_level": level, "title": title, "message": "text", "path": ".github", "start_line": 1}


class Snapshot(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.tools = temporary.name
        # every system tool but gh (and, in the second folder, jq): the machine's own gh must never be reached
        for folder, left_out in (("with-jq", {"gh"}), ("without-jq", {"gh", "jq"})):
            target = os.path.join(cls.tools, folder)
            os.mkdir(target)
            for source in ("/usr/bin", "/bin"):
                for name in os.listdir(source):
                    link = os.path.join(target, name)
                    if name not in left_out and not os.path.lexists(link):
                        os.symlink(os.path.join(source, name), link)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = temporary.name
        self.bin = os.path.join(self.work, "bin")
        install_stub(self.bin, "gh")

    def snapshot(self, gh=None, tools="with-jq", stub=True):
        write(os.path.join(self.bin, "scenario.json"), json.dumps({"gh": gh or {}}))
        path = os.path.join(self.tools, tools)
        if stub:
            path = f"{self.bin}:{path}"
        done = subprocess.run(
            [shutil.which("bash"), SNAPSHOT],
            cwd=self.work,
            env={"PATH": path, "HOME": self.work, "TMPDIR": self.work},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            timeout=45,
        )
        self.assertEqual(done.returncode, 0, done.stdout)
        lines = [line for line in done.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, done.stdout)
        return lines[0]

    def assert_unknown(self, line):
        self.assertRegex(line, r"^dependency scan: state unknown \(.+\)$")

    def red(self):
        return {
            "workflow": workflow(),
            "runs": runs("failure"),
            "jobs": jobs(scan_go="failure", scan_python="success", scan_image="failure", scan_published_image="success"),
            "annotations": {
                "100": [annotation("Vulnerability found"), annotation(None)],
                "101": [],
                "102": [annotation("Vulnerability found")],
                "103": [annotation("Published image not scanned", "notice")],
            },
        }

    def test_the_script_is_executable(self):
        self.assertTrue(os.access(SNAPSHOT, os.X_OK))

    def test_green(self):
        gh = {"workflow": workflow(), "runs": runs("success")}
        created = gh["runs"]["workflow_runs"][0]["created_at"]
        self.assertEqual(self.snapshot(gh), f"dependency scan: ok, {created}")

    def test_green_and_not_yet_old(self):
        line = self.snapshot({"workflow": workflow(), "runs": runs("success", hours=47)})
        self.assertTrue(line.startswith("dependency scan: ok, "), line)

    def test_only_reads_and_asks_for_the_last_scheduled_run_on_main(self):
        self.snapshot(self.red())
        calls = [call["argv"] for call in read_calls(self.bin)]
        self.assertTrue(calls)
        for argv in calls:
            self.assertEqual(argv[0], "api", argv)
            methods = [argv[i + 1] for i, arg in enumerate(argv[:-1]) if arg in ("-X", "--method")]
            methods += [arg.split("=", 1)[1] for arg in argv if arg.startswith("--method=")]
            methods += [arg[2:] for arg in argv if arg.startswith("-X") and len(arg) > 2]
            self.assertIn(methods, ([], ["GET"]), argv)
            if {"-f", "-F", "--field", "--raw-field"} & set(argv):
                self.assertEqual(methods, ["GET"], "gh sends a POST when a field is given")
        asked = [" ".join(argv) for argv in calls if any("yml/runs" in arg for arg in argv)]
        self.assertEqual(len(asked), 1, calls)
        for parameter in ("event=schedule", "branch=main", "status=completed", "per_page=1"):
            self.assertIn(parameter, asked[0])

    def test_red(self):
        gh = self.red()
        created = gh["runs"]["workflow_runs"][0]["created_at"]
        line = self.snapshot(gh)
        self.assertTrue(line.startswith(MARK + "dependency scan: "), line)
        self.assertEqual(line.count("Vulnerability found"), 1, line)
        for text in (" in ", "scan-go", "scan-image", created, RUN_URL):
            self.assertIn(text, line)
        for text in ("scan-python", "scan-published-image", "null", "Published image"):
            self.assertNotIn(text, line)

    def test_two_kinds_of_red(self):
        gh = self.red()
        gh["annotations"]["102"] = [annotation("Could not check")]
        line = self.snapshot(gh)
        self.assertIn("Vulnerability found", line)
        self.assertIn("Could not check", line)

    def test_red_but_the_annotations_cannot_be_read(self):
        for missing in ("jobs", "annotations"):
            gh = self.red()
            del gh[missing]
            with self.subTest(missing):
                line = self.snapshot(gh)
                self.assertTrue(line.startswith(MARK + "dependency scan: "), line)
                self.assertIn("failure", line)
                self.assertIn(RUN_URL, line)

    def test_cancelled_is_not_ok(self):
        gh = self.red()
        gh["runs"] = runs("cancelled")
        gh["jobs"] = jobs(scan_go="cancelled")
        gh["annotations"] = {"100": []}
        line = self.snapshot(gh)
        self.assertTrue(line.startswith(MARK + "dependency scan: "), line)
        self.assertIn(RUN_URL, line)

    def test_stale(self):
        for conclusion in ("success", "failure"):
            with self.subTest(conclusion):
                line = self.snapshot({"workflow": workflow(), "runs": runs(conclusion, hours=72.5)})
                self.assertRegex(line, f"^{MARK}dependency scan: the last scheduled run is 7[23] h old$")

    def test_never_run_and_new(self):
        line = self.snapshot({"workflow": workflow(age_hours=3), "runs": runs()})
        self.assertFalse(line.startswith(MARK), line)
        self.assertIn("no scheduled run yet", line)

    def test_never_run_for_more_than_two_days(self):
        line = self.snapshot({"workflow": workflow(age_hours=72), "runs": runs()})
        self.assertTrue(line.startswith(MARK + "dependency scan: "), line)

    def test_disabled(self):
        for state in ("disabled_inactivity", "disabled_manually"):
            with self.subTest(state):
                line = self.snapshot({"workflow": workflow(state), "runs": runs("success")})
                self.assertEqual(line, f"{MARK}dependency scan: the workflow is {state}")

    def test_no_gh(self):
        self.assert_unknown(self.snapshot(stub=False))

    def test_no_jq(self):
        gh = {"workflow": workflow(), "runs": runs("success")}
        self.assert_unknown(self.snapshot(gh, tools="without-jq"))

    def test_gh_failing(self):
        self.assert_unknown(self.snapshot({}))
        self.assert_unknown(self.snapshot({"workflow": workflow()}))

    def test_gh_hanging(self):
        self.assert_unknown(self.snapshot({"sleep": 30}))


if __name__ == "__main__":
    unittest.main()
