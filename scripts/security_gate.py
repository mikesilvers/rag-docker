#!/usr/bin/env python3
"""Fail a security-scan job on new High or Critical findings only (#1230).

Usage: security_gate.py {semgrep,osv,gitleaks,trivy} REPORT --baseline FILE

Each job in .github/workflows/security-scan.yml writes every finding to a
report, uploads it, and then runs this on the report:

  semgrep   Semgrep --json-output: a result whose rule severity is ERROR,
            HIGH or CRITICAL. Key: "<check_id> <path>".
  osv       OSV-Scanner --format json: a vulnerability group whose
            max_severity (a CVSS base score) is 7.0 or more, or, when the
            group has no score, an advisory in it rated HIGH or CRITICAL in
            database_specific.severity. Keys: "<id> <package> <lock file>",
            one for each id in the group; any one of them matches.
  gitleaks  gitleaks SARIF: any result. Key: "<rule> <path> <commit SHA>".
            Secret values are never printed or keyed.
  trivy     Trivy --format json: a vulnerability, or a failed
            misconfiguration, whose Severity is HIGH or CRITICAL. Keys:
            "<VulnerabilityID> <PkgName>" and "<ID> <Target>".

A finding whose key is in the baseline's list for the tool (FILE, the
committed .github/security-baseline.json: an object of tool name to a list
of key strings) is known and doesn't fail the job; keys carry no line
numbers, so a known finding that moves still matches. A path that is
absolute and inside the current directory is made relative first.

Prints each new finding and the number the baseline matched. Exit 0: no new
finding; 1: at least one; 2: bad arguments, or the report or the baseline
can't be read or isn't the expected shape. Standard library only; runs on
Python 3.9 and later.
"""
import json
import os
import sys

HIGH = {"HIGH", "CRITICAL"}
SEMGREP_HIGH = {"ERROR", "HIGH", "CRITICAL"}


class ReportError(Exception):
    pass


def _list(value, what):
    if value is None:
        return []
    if not isinstance(value, list):
        raise ReportError("%s is not a list" % what)
    return value


def _dict(value, what):
    if not isinstance(value, dict):
        raise ReportError("%s is not an object" % what)
    return value


def _upper(value):
    return value.upper() if isinstance(value, str) else ""


def _relative(path):
    """A path inside the current directory, made relative to it."""
    if not isinstance(path, str) or not os.path.isabs(path):
        return path
    here = os.getcwd()
    try:
        if os.path.commonpath([here, path]) == here:
            return os.path.relpath(path, here)
    except ValueError:
        pass
    return path


def semgrep(report):
    found = []
    for result in _list(_dict(report, "report").get("results"), "results"):
        result = _dict(result, "a result")
        extra = result.get("extra") or {}
        if _upper(extra.get("severity")) in SEMGREP_HIGH:
            line = (result.get("start") or {}).get("line", "?")
            rule, path = result.get("check_id", "?"), _relative(result.get("path", "?"))
            found.append(("%s %s %s:%s" % (_upper(extra.get("severity")), rule, path, line),
                          ["%s %s" % (rule, path)]))
    return found


def _score(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _osv_keys(ids, package, path):
    return ["%s %s %s" % (vuln_id, package, path) for vuln_id in ids]


def osv(report):
    found = []
    for source in _list(_dict(report, "report").get("results"), "results"):
        source = _dict(source, "a result")
        path = _relative((source.get("source") or {}).get("path", "?"))
        for package in _list(source.get("packages"), "packages"):
            package = _dict(package, "a package")
            info = package.get("package") or {}
            name = "%s %s" % (info.get("name", "?"), info.get("version", "?"))
            package_name = info.get("name", "?")
            ratings = {}
            for vuln in _list(package.get("vulnerabilities"), "vulnerabilities"):
                vuln = _dict(vuln, "a vulnerability")
                rating = _upper((vuln.get("database_specific") or {}).get("severity"))
                ratings[vuln.get("id")] = rating
            for group in _list(package.get("groups"), "groups"):
                group = _dict(group, "a group")
                ids = _list(group.get("ids"), "group ids")
                score = _score(group.get("max_severity"))
                if score is not None:
                    if score >= 7.0:
                        text = "CVSS %s %s in %s (%s)" % (group.get("max_severity"), ",".join(map(str, ids)),
                                                         name, path)
                        found.append((text, _osv_keys(ids, package_name, path)))
                    continue
                rated = sorted({ratings.get(i) for i in ids} & HIGH)
                if rated:
                    level = "CRITICAL" if "CRITICAL" in rated else "HIGH"
                    text = "%s %s in %s (%s)" % (level, ",".join(map(str, ids)), name, path)
                    found.append((text, _osv_keys(ids, package_name, path)))
    return found


def gitleaks(report):
    found = []
    for run in _list(_dict(report, "report").get("runs"), "runs"):
        run = _dict(run, "a run")
        for result in _list(run.get("results"), "results"):
            result = _dict(result, "a result")
            uri, where = "?", "?"
            for location in _list(result.get("locations"), "locations"):
                physical = (location or {}).get("physicalLocation") or {}
                uri = _relative((physical.get("artifactLocation") or {}).get("uri", "?"))
                line = (physical.get("region") or {}).get("startLine", "?")
                where = "%s:%s" % (uri, line)
                break
            commit = (result.get("partialFingerprints") or {}).get("commitSha") or ""
            rule = result.get("ruleId", "?")
            found.append(("secret %s at %s%s" % (rule, where, " (commit %s)" % commit[:12] if commit else ""),
                          ["%s %s %s" % (rule, uri, commit or "?")]))
    return found


def trivy(report):
    found = []
    for result in _list(_dict(report, "report").get("Results"), "Results"):
        result = _dict(result, "a result")
        target = _relative(result.get("Target", "?"))
        for vuln in _list(result.get("Vulnerabilities"), "Vulnerabilities"):
            vuln = _dict(vuln, "a vulnerability")
            if _upper(vuln.get("Severity")) in HIGH:
                vid, package = vuln.get("VulnerabilityID", "?"), vuln.get("PkgName", "?")
                found.append(("%s %s in %s %s (%s)" % (_upper(vuln.get("Severity")), vid, package,
                                                     vuln.get("InstalledVersion", "?"), target),
                              ["%s %s" % (vid, package)]))
        for misconf in _list(result.get("Misconfigurations"), "Misconfigurations"):
            misconf = _dict(misconf, "a misconfiguration")
            if _upper(misconf.get("Status")) == "FAIL" and _upper(misconf.get("Severity")) in HIGH:
                check = misconf.get("ID", "?")
                found.append(("%s %s %s (%s)" % (_upper(misconf.get("Severity")), check,
                                               misconf.get("Title", ""), target),
                              ["%s %s" % (check, target)]))
    return found


TOOLS = {"semgrep": semgrep, "osv": osv, "gitleaks": gitleaks, "trivy": trivy}


def load_baseline(path):
    """The baseline: tool name -> set of keys. Raises ReportError on a bad shape."""
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    _dict(data, "the baseline")
    baseline = {}
    for tool, keys in data.items():
        if tool not in TOOLS:
            raise ReportError("the baseline names an unknown tool %r" % tool)
        if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
            raise ReportError("the baseline's %s entry is not a list of strings" % tool)
        baseline[tool] = set(keys)
    return baseline


def main(argv):
    args = argv[1:]
    if len(args) != 4 or args[0] not in TOOLS or args[2] != "--baseline":
        print("usage: security_gate.py {%s} REPORT --baseline FILE" % ",".join(sorted(TOOLS)), file=sys.stderr)
        return 2
    tool, path, baseline_path = args[0], args[1], args[3]
    try:
        known = load_baseline(baseline_path).get(tool, set())
    except (OSError, ValueError, ReportError) as error:
        print("%s: can't read the baseline %s: %s" % (argv[0], baseline_path, error), file=sys.stderr)
        return 2
    try:
        with open(path, encoding="utf-8") as handle:
            report = json.load(handle)
        found = TOOLS[tool](report)
    except (OSError, ValueError, ReportError) as error:
        print("%s: can't read the %s report %s: %s" % (argv[0], tool, path, error), file=sys.stderr)
        return 2
    new = [text for text, keys in found if not known.intersection(keys)]
    matched = len(found) - len(new)
    if not new:
        print("%s: no new High or Critical findings in %s (%d in the baseline)" % (tool, path, matched))
        return 0
    print("%s: %d new High or Critical finding(s) in %s (%d more in the baseline):" % (tool, len(new), path, matched))
    for line in new:
        print("  " + line)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
