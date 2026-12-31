#!/usr/bin/env python3
"""Fail a security-scan job on High or Critical findings only (#1230).

Usage: security_gate.py {semgrep,osv,gitleaks,trivy} REPORT

Each job in .github/workflows/security-scan.yml writes every finding to a
report, uploads it, and then runs this on the report:

  semgrep   Semgrep --json-output: a result whose rule severity is ERROR,
            HIGH or CRITICAL.
  osv       OSV-Scanner --format json: a vulnerability group whose
            max_severity (a CVSS base score) is 7.0 or more, or, when the
            group has no score, an advisory in it rated HIGH or CRITICAL in
            database_specific.severity.
  gitleaks  gitleaks SARIF: any result. Secret values are never printed.
  trivy     Trivy --format json: a vulnerability, or a failed
            misconfiguration, whose Severity is HIGH or CRITICAL.

Prints each finding it fails on. Exit 0: none; 1: at least one; 2: the
report can't be read or isn't the expected shape. Standard library only;
runs on Python 3.9 and later.
"""
import json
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


def semgrep(report):
    found = []
    for result in _list(_dict(report, "report").get("results"), "results"):
        result = _dict(result, "a result")
        extra = result.get("extra") or {}
        if _upper(extra.get("severity")) in SEMGREP_HIGH:
            line = (result.get("start") or {}).get("line", "?")
            found.append("%s %s %s:%s" % (_upper(extra.get("severity")), result.get("check_id", "?"),
                                          result.get("path", "?"), line))
    return found


def _score(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def osv(report):
    found = []
    for source in _list(_dict(report, "report").get("results"), "results"):
        source = _dict(source, "a result")
        path = (source.get("source") or {}).get("path", "?")
        for package in _list(source.get("packages"), "packages"):
            package = _dict(package, "a package")
            info = package.get("package") or {}
            name = "%s %s" % (info.get("name", "?"), info.get("version", "?"))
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
                        found.append("CVSS %s %s in %s (%s)" % (group.get("max_severity"), ",".join(map(str, ids)),
                                                               name, path))
                    continue
                rated = sorted({ratings.get(i) for i in ids} & HIGH)
                if rated:
                    level = "CRITICAL" if "CRITICAL" in rated else "HIGH"
                    found.append("%s %s in %s (%s)" % (level, ",".join(map(str, ids)), name, path))
    return found


def gitleaks(report):
    found = []
    for run in _list(_dict(report, "report").get("runs"), "runs"):
        run = _dict(run, "a run")
        for result in _list(run.get("results"), "results"):
            result = _dict(result, "a result")
            where = "?"
            for location in _list(result.get("locations"), "locations"):
                physical = (location or {}).get("physicalLocation") or {}
                uri = (physical.get("artifactLocation") or {}).get("uri", "?")
                line = (physical.get("region") or {}).get("startLine", "?")
                where = "%s:%s" % (uri, line)
                break
            commit = ((result.get("partialFingerprints") or {}).get("commitSha") or "")[:12]
            found.append("secret %s at %s%s" % (result.get("ruleId", "?"), where,
                                                " (commit %s)" % commit if commit else ""))
    return found


def trivy(report):
    found = []
    for result in _list(_dict(report, "report").get("Results"), "Results"):
        result = _dict(result, "a result")
        target = result.get("Target", "?")
        for vuln in _list(result.get("Vulnerabilities"), "Vulnerabilities"):
            vuln = _dict(vuln, "a vulnerability")
            if _upper(vuln.get("Severity")) in HIGH:
                found.append("%s %s in %s %s (%s)" % (_upper(vuln.get("Severity")), vuln.get("VulnerabilityID", "?"),
                                                    vuln.get("PkgName", "?"), vuln.get("InstalledVersion", "?"),
                                                    target))
        for misconf in _list(result.get("Misconfigurations"), "Misconfigurations"):
            misconf = _dict(misconf, "a misconfiguration")
            if _upper(misconf.get("Status")) == "FAIL" and _upper(misconf.get("Severity")) in HIGH:
                found.append("%s %s %s (%s)" % (_upper(misconf.get("Severity")), misconf.get("ID", "?"),
                                              misconf.get("Title", ""), target))
    return found


TOOLS = {"semgrep": semgrep, "osv": osv, "gitleaks": gitleaks, "trivy": trivy}


def main(argv):
    if len(argv) != 3 or argv[1] not in TOOLS:
        print("usage: security_gate.py {%s} REPORT" % ",".join(sorted(TOOLS)), file=sys.stderr)
        return 2
    tool, path = argv[1], argv[2]
    try:
        with open(path, encoding="utf-8") as handle:
            report = json.load(handle)
        found = TOOLS[tool](report)
    except (OSError, ValueError, ReportError) as error:
        print("%s: can't read the %s report %s: %s" % (argv[0], tool, path, error), file=sys.stderr)
        return 2
    if not found:
        print("%s: no High or Critical findings in %s" % (tool, path))
        return 0
    print("%s: %d High or Critical finding(s) in %s:" % (tool, len(found), path))
    for line in found:
        print("  " + line)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
