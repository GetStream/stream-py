#!/usr/bin/env python3
"""Passes a failed integration run only when every failure is a route the API does not serve yet.

A route may go unserved for 14 days after it reaches this SDK while the API rolls it out.
Usage: route_gate.py REPORT...  (JUnit XML files or directories, a TRX file, or RSpec JSON)
Same file in getstream-php, getstream-net, getstream-ruby, stream-sdk-java and stream-py; getstream-go has the Go version and the daily all-edge census.
"""

import concurrent.futures
import datetime
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

GRACE_DAYS = 14
# The edge's answer for a route its control plane does not know; the API's own errors name the controller. Quotes may arrive JSON-escaped when an SDK puts the raw body in its message.
SIGNATURE = re.compile(r'Request failed with error: \\*"Not Found\\*"')
# (pattern, quote around the path in source), one per SDK's generated client.
ROUTE_PATTERNS = [
    # PHP
    (
        r"\$path = '(?P<path>/api/[^']+)';.*?makeRequest\('(?P<method>[A-Z]+)', \$path",
        "'",
    ),
    # Ruby
    (
        r"path = '(?P<path>/api/[^']+)'.*?make_request\(\s*:(?P<method>[a-z]+),\s*path",
        "'",
    ),
    # Java and .NET
    (r'"(?P<method>GET|POST|PUT|PATCH|DELETE)",\s*"(?P<path>/api/[^"]+)"', '"'),
    # Python, whose uploads always POST
    (r'self\.(?P<method>get|post|put|patch|delete)\(\s*"(?P<path>/api/[^"]+)"', '"'),
    (r'self\._upload_multipart\(\s*"(?P<path>/api/[^"]+)"', '"'),
]
SOURCE = re.compile(r"\.(php|rb|java|cs|py)$")
NOT_SOURCE = re.compile(
    r"(^|/)(tests?|spec|\.github)/|Tests?\.\w+$|_test\.py$|test_[^/]*\.py$"
)


def git(*args):
    return subprocess.run(
        ["git", *args], check=True, capture_output=True, text=True
    ).stdout


def judge_junit(root):
    for case in root.iter("testcase"):
        name = f"{case.get('classname', '')}::{case.get('name', '')}"
        problems = case.findall("failure") + case.findall("error")
        if problems:
            # The message only, since pytest's text quotes the test source; PHPUnit has no message attribute and puts its message before the first blank line.
            yield (
                name,
                [p.get("message") or (p.text or "").split("\n\n")[0] for p in problems],
            )


def judge_trx(root):
    ns = {"t": root.tag.split("}")[0][1:]} if root.tag.startswith("{") else {"t": ""}
    for info in root.iterfind(".//t:RunInfos/t:RunInfo", ns):
        if info.get("outcome") in ("Error", "Aborted"):
            yield "test run", [ET.tostring(info, encoding="unicode")]
    for result in root.iterfind(".//t:UnitTestResult", ns):
        outcome = result.get("outcome")
        if outcome in ("Passed", "NotExecuted"):
            continue
        message = result.findtext("t:Output/t:ErrorInfo/t:Message", "", ns)
        # Only a plain failure can be a route; a timeout or an aborted test never is.
        yield (
            result.get("testName", "?"),
            [message if outcome == "Failed" else f"outcome {outcome}"],
        )


def judge_rspec(report):
    if report.get("summary", {}).get("errors_outside_of_examples_count"):
        yield "spec files", ["errors outside of examples"]
    for example in report.get("examples", []):
        if example.get("status") == "failed":
            exc = example.get("exception") or {}
            message = exc.get("message") or ""
            # aggregate_failures lists each failure as "  1) ...", "  2) ...".
            parts = re.split(r"\n\s+\d+\) ", message)[1:] or [message]
            yield example.get("full_description", "?"), parts


def failed_tests(paths):
    files = []
    for p in paths:
        if not os.path.exists(p):
            raise SystemExit(f"no test report at {p}: the run failed before writing it")
        files += (
            [os.path.join(p, f) for f in sorted(os.listdir(p)) if f.endswith(".xml")]
            if os.path.isdir(p)
            else [p]
        )
    if not files:
        raise SystemExit("no test report found")
    for f in files:
        if f.endswith(".json"):
            with open(f) as fh:
                yield from judge_rspec(json.load(fh))
            continue
        root = ET.parse(f).getroot()
        yield from (
            judge_trx(root) if root.tag.endswith("TestRun") else judge_junit(root)
        )


def routes():
    files = [
        f
        for f in git("ls-files").splitlines()
        if SOURCE.search(f) and not NOT_SOURCE.search(f)
    ]
    found = {}
    for f in files:
        with open(f, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
        for pattern, quote in ROUTE_PATTERNS:
            for m in re.finditer(pattern, text, re.S):
                found[((m.groupdict().get("method") or "POST").upper(), m["path"])] = (
                    quote
                )
    return found, files


def probe(base, key, method, path):
    """Returns "served", "missing" or "unknown CODE"; a served route answers through its controller."""
    url = f"{base.rstrip('/')}{re.sub(r'{[^}]+}', 'x', path)}?api_key={key}"
    data = None if method in ("GET", "DELETE") else b"{}"
    for attempt in range(3):
        req = urllib.request.Request(
            url, data=data, method=method, headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(req, timeout=10):
                return "served"
        except urllib.error.HTTPError as e:
            code, body = e.code, e.read()
        except (urllib.error.URLError, TimeoutError, OSError):
            code, body = 0, b""
        if code == 404:
            try:
                message = json.loads(body).get("message", "")
            except ValueError:
                message = ""
            named = re.match(
                r"[A-Za-z0-9]+ failed with error", message
            ) and not message.startswith("Request ")
            return "served" if named else "missing"
        # Any other answer, a 5xx included, means the edge knew the route and passed it on.
        if code and code != 429:
            return "served"
        time.sleep(attempt + 1)
    return f"unknown {code}"


def added(path, quote, files):
    dates = git(
        "log", "--reverse", "--format=%cs", f"-S{path}{quote}", "--", *files
    ).split()
    return datetime.date.fromisoformat(dates[0]) if dates else datetime.date(1970, 1, 1)


def main():
    if git("rev-parse", "--is-shallow-repository").strip() == "true":
        raise SystemExit(
            "route_gate.py needs the full git history (checkout fetch-depth: 0)"
        )

    verdicts = [
        (name, all(SIGNATURE.search(t) for t in texts))
        for name, texts in failed_tests(sys.argv[1:])
    ]
    if not verdicts or not all(ok for _, ok in verdicts):
        for name, ok in verdicts:
            if not ok:
                print(f"other {name}")
        if not verdicts:
            print("the run failed outside its tests")
        return 1

    base = os.environ.get("STREAM_BASE_URL") or "https://chat.stream-io-api.com"
    key = os.environ["STREAM_API_KEY"]
    found, files = routes()
    with concurrent.futures.ThreadPoolExecutor(16) as pool:
        answers = dict(zip(found, pool.map(lambda r: probe(base, key, *r), found)))
    unknown = [
        f"{m} {p} ({a})" for (m, p), a in answers.items() if a.startswith("unknown")
    ]
    if unknown:
        print("\n".join(unknown))
        print(
            "probes above got no clear answer, so the gate cannot rule out an old unserved route"
        )
        return 1

    today = datetime.datetime.now(datetime.timezone.utc).date()
    pending = stale = 0
    for (method, path), answer in sorted(answers.items()):
        if answer != "missing":
            continue
        day = added(path, found[(method, path)], files)
        if (today - day).days < GRACE_DAYS:
            red_after = day + datetime.timedelta(days=GRACE_DAYS)
            print(
                f"::warning title=Pending rollout::{method} {path} (red after {red_after})"
            )
            pending += 1
        else:
            print(f"::error title=Route not served::{method} {path} (added {day})")
            stale += 1
    if stale:
        return 1
    if not pending:
        print("every route answers, so these 404s are not a rollout gap")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
