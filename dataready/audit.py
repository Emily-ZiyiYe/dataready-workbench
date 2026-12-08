"""Verify exported runs and compare the quality of two cleaned batches."""

import csv
import hashlib
import json
import re
from collections import Counter
from pathlib import Path

from .core import sha256, validate_config

EXPORTS = ("clean.csv", "selected.csv", "issues.csv")
IDENTITY = ("input_sha256", "input_format", "config", "version", "duckdb", "pandas")
RULES = ("missing", "type", "range", "duplicate")
PROFILE = ("fields", "identity", "strata")


def read_report(directory: Path) -> dict:
    report = json.loads((directory / "report.json").read_text(encoding="utf-8"))
    if not isinstance(report, dict) or any(key not in report for key in IDENTITY):
        raise ValueError("Invalid run report: missing identity fields.")
    validate_config(report["config"])
    identity = {key: report[key] for key in IDENTITY}
    run_id = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:20]
    if run_id != report.get("run_id"):
        raise ValueError("Run ID does not match the report identity.")

    exports = report.get("outputs")
    if not isinstance(exports, dict) or set(exports) != set(EXPORTS):
        raise ValueError("Expected exactly clean.csv, selected.csv and issues.csv in the report.")
    for name in EXPORTS:
        digest = exports[name]
        if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError(f"Invalid SHA-256 for {name}.")
        artifact = directory / name
        if artifact.is_symlink() or not artifact.is_file():
            raise ValueError(f"Expected a regular export file: {name}.")
        if sha256(artifact) != digest:
            raise ValueError(f"SHA-256 mismatch for {name}.")
    return report


def verify_run(directory: Path) -> dict:
    report = read_report(directory)
    return {
        "run_id": report["run_id"],
        "version": report["version"],
        "input_sha256": report["input_sha256"],
        "verified_exports": report["outputs"],
    }


def clean_counts(directory: Path) -> Counter:
    with (directory / "clean.csv").open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream)
        if "_stratum" not in (reader.fieldnames or []):
            raise ValueError("Missing _stratum column in clean.csv.")
        counts = Counter(row["_stratum"] for row in reader)
        if None in counts or "" in counts:
            raise ValueError("Missing stratum label in clean.csv.")
        return counts


def metrics(report: dict, counts: Counter, directory: Path) -> dict:
    rows_in = report.get("rows_in")
    rows_clean = sum(counts.values())
    if (type(rows_in) is not int or rows_in < rows_clean
            or rows_clean != report.get("rows_clean") or len(counts) != report.get("strata_clean")):
        raise ValueError("Row counts in the report disagree with clean.csv.")
    with (directory / "issues.csv").open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream)
        if not {"rule", "action", "row"} <= set(reader.fieldnames or []):
            raise ValueError("Invalid columns in issues.csv.")
        issues = Counter()
        excluded_rows = set()
        for row in reader:
            issues[row["rule"]] += 1
            if row["action"] == "exclude":
                excluded_rows.add(row["row"])
    if issues != report.get("issues") or rows_in != rows_clean + len(excluded_rows):
        raise ValueError("Counts in the report disagree with issues.csv.")
    if set(issues) - set(RULES):
        raise ValueError("Invalid issue counts in the report.")
    return {
        "run_id": report["run_id"],
        "version": report["version"],
        "rows_in": rows_in,
        "rows_clean": rows_clean,
        "exclusion_rate": (rows_in - rows_clean) / rows_in if rows_in else None,
        "issues_per_1000": {
            rule: 1000 * issues.get(rule, 0) / rows_in if rows_in else None
            for rule in RULES
        },
    }


def difference(reference: float | None, candidate: float | None) -> float | None:
    return candidate - reference if reference is not None and candidate is not None else None


def compare_runs(reference: Path, candidate: Path) -> dict:
    reference_report = read_report(reference)
    candidate_report = read_report(candidate)
    if any(reference_report["config"].get(key, []) != candidate_report["config"].get(key, [])
           for key in PROFILE):
        raise ValueError("Runs must use the same fields, identity and stratum definitions.")

    left = clean_counts(reference)
    right = clean_counts(candidate)
    baseline = metrics(reference_report, left, reference)
    observed = metrics(candidate_report, right, candidate)
    changes = []
    total_variation = None
    if baseline["rows_clean"] and observed["rows_clean"]:
        for group in sorted(left.keys() | right.keys()):
            before = left[group] / baseline["rows_clean"]
            after = right[group] / observed["rows_clean"]
            changes.append({"stratum": group, "reference_share": before, "candidate_share": after,
                            "share_delta": after - before})
        total_variation = sum(abs(row["share_delta"]) for row in changes) / 2
    changes.sort(key=lambda row: (-abs(row["share_delta"]), row["stratum"]))
    return {
        "reference": baseline,
        "candidate": observed,
        "exclusion_rate_delta": difference(baseline["exclusion_rate"], observed["exclusion_rate"]),
        "issues_per_1000_delta": {
            rule: difference(baseline["issues_per_1000"][rule], observed["issues_per_1000"][rule])
            for rule in RULES
        },
        "strata": {
            "reference_count": len(left),
            "candidate_count": len(right),
            "shared_count": len(left.keys() & right.keys()),
            "new_count": len(right.keys() - left.keys()),
            "absent_count": len(left.keys() - right.keys()),
            "total_variation": total_variation,
            "largest_share_changes": [row for row in changes if row["share_delta"]][:10],
        },
    }
