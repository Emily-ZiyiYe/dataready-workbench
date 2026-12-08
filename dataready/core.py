"""Deterministic CSV and Parquet diagnostics with auditable outputs."""

from __future__ import annotations

import hashlib
import json
import math
import platform
import re
import shutil
import tempfile
from pathlib import Path

import duckdb
import pandas as pd

from . import __version__

NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def save_json(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def quality_pick(frame: pd.DataFrame, budget: int, seed: int) -> pd.DataFrame:
    """Give each observed stratum a place when feasible, then apportion by capacity."""
    if not 1 <= budget <= len(frame):
        raise ValueError("Sample budget is outside the clean data size.")
    groups = frame.groupby("_stratum", sort=True).size()
    if budget < len(groups):
        raise ValueError(f"Sample budget must cover {len(groups)} observed strata.")
    capacity = groups - 1
    remaining = budget - len(groups)
    extra = capacity * remaining / capacity.sum() if capacity.sum() else capacity
    quota = extra.astype(int) + 1
    remainder = budget - int(quota.sum())
    if remainder:
        winners = (extra % 1).sort_values(ascending=False, kind="stable").index[:remainder]
        quota.loc[winners] += 1
    shuffled = frame.sort_values("_row", kind="stable").sample(frac=1, random_state=seed)
    ordered = shuffled.sort_values("_quality", ascending=False, kind="stable")
    rank = ordered.groupby("_stratum", sort=False).cumcount()
    return ordered[rank < ordered["_stratum"].map(quota)]


def validate_config(config: dict) -> None:
    if not isinstance(config, dict) or type(config.get("seed")) is not int:
        raise ValueError("Config requires an integer seed.")
    if not 0 <= config["seed"] <= 2**32-1:
        raise ValueError("Seed must be between 0 and 4294967295.")
    fields = config.get("fields", {})
    if not isinstance(fields, dict) or not fields or len(fields) > 64:
        raise ValueError("Specify between 1 and 64 fields.")
    for label, spec in fields.items():
        if not NAME.fullmatch(label) or not isinstance(spec, dict):
            raise ValueError("Field names must be simple identifiers.")
        if label.lower() in {"_row", "_quality", "_stratum"} or sum(c.lower() == label.lower() for c in fields) > 1:
            raise ValueError("Use distinct field names outside the reserved audit columns.")
        if spec.get("kind") not in {"text", "number", "integer"}:
            raise ValueError(f"Unsupported field type for {label}.")
        for limit in ("min", "max"):
            if limit in spec and (type(spec[limit]) not in (float, int) or not math.isfinite(spec[limit])):
                raise ValueError(f"Expected a number for {label}.{limit}.")
        if "min" in spec and "max" in spec and spec["min"] > spec["max"]:
            raise ValueError(f"Minimum exceeds maximum for {label}.")
    for key in ("identity", "strata", "quality"):
        columns = config.get(key, [])
        if not isinstance(columns, list) or any(c not in fields for c in columns):
            raise ValueError(f"{key} must list fields in the schema.")
    if not config.get("identity"):
        raise ValueError("Specify at least one identity field.")
    budget = config.get("budget")
    if budget is not None and (type(budget) is not int or budget < 1):
        raise ValueError("Budget must be a positive integer.")


def diagnose(source: Path, config: dict) -> tuple[pd.DataFrame, pd.DataFrame]:
    validate_config(config)
    if source.suffix.lower() not in {".csv", ".parquet"}:
        raise ValueError("Choose a CSV or Parquet input.")
    with duckdb.connect(config={"threads": 2}) as con:
        if source.suffix.lower() == ".csv":
            relation = con.read_csv(str(source), all_varchar=True, header=True, sample_size=2048)
        else:
            relation = con.read_parquet(str(source))
        missing = set(config["fields"]) - set(relation.columns)
        if missing:
            raise ValueError("Missing fields: " + ", ".join(sorted(missing)))
        raw = relation.select(", ".join(f'CAST("{c}" AS VARCHAR) AS "{c}"' for c in config["fields"])).df()
    clean = pd.DataFrame(index=raw.index)
    issues = []
    bad = pd.Series(False, index=raw.index)
    quality = pd.Series(0, index=raw.index, dtype="int64")

    def record(mask: pd.Series, field: str, rule: str, exclude: bool) -> None:
        nonlocal bad
        issues.extend((int(i)+1, field, rule, "exclude" if exclude else "retain") for i in mask[mask].index)
        if exclude:
            bad |= mask

    for column, spec in config["fields"].items():
        value = raw[column].astype("string").str.strip()
        standardized = {str(v) for v in spec.get("missing_codes", [])}
        missing = value.isna() | value.fillna("").isin({"", *standardized})
        record(missing, column, "missing", bool(spec.get("required", False)))
        value = value.mask(missing)
        if spec["kind"] == "text":
            clean[column] = value
            invalid = pd.Series(False, index=raw.index)
        else:
            numeric = pd.to_numeric(value, errors="coerce").astype("Float64")
            invalid = ~missing & (numeric.isna() | numeric.isin([float("inf"), float("-inf")]))
            if spec["kind"] == "integer":
                invalid |= ~missing & numeric.notna() & ((numeric % 1).fillna(0) != 0)
            record(invalid, column, "type", True)
            outside = pd.Series(False, index=raw.index)
            if "min" in spec:
                outside |= (numeric < spec["min"]).fillna(False)
            if "max" in spec:
                outside |= (numeric > spec["max"]).fillna(False)
            outside &= ~invalid
            record(outside, column, "range", True)
            clean[column] = numeric.mask(invalid | outside)
            invalid |= outside
        if column in config.get("quality", []):
            quality += (~missing & ~invalid).astype(int)

    clean["_row"] = raw.index + 1
    candidates = clean.loc[~bad, config["identity"]]
    duplicate = pd.Series(False, index=raw.index)
    duplicate.loc[candidates.index] = candidates.duplicated(keep="first")
    record(duplicate, ",".join(config["identity"]), "duplicate", True)
    clean = clean.loc[~bad]
    strata = config.get("strata", [])
    clean["_stratum"] = "all"
    if strata:
        # Group on the exported strings to preserve distinctions such as signed zero.
        keys = clean[strata].astype("string")
        keys.columns = range(len(strata))
        group_ids = keys.groupby(list(keys.columns), sort=False, dropna=False).ngroup()
        first = ~group_ids.duplicated()
        labels = [
            json.dumps([None if pd.isna(value) else value for value in values], ensure_ascii=False)
            for values in keys.loc[first].itertuples(index=False, name=None)
        ]
        clean["_stratum"] = group_ids.map(pd.Series(labels, index=group_ids.loc[first], dtype=object))
    clean["_quality"] = quality.reindex(clean.index)
    trace = pd.DataFrame(issues, columns=["row", "field", "rule", "action"])
    return clean, trace


def run(source: Path, config: dict, directory: Path) -> dict:
    validate_config(config)
    source = source.resolve()
    fingerprint = sha256(source)
    identity = { "input_sha256": fingerprint, "input_format": source.suffix.lower(), "config": config, "version": __version__,
                 "duckdb": duckdb.__version__, "pandas": pd.__version__ }
    run_id = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:20]
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / run_id
    if target.is_dir():
        from .audit import read_report
        result = read_report(target)
        if result["run_id"] != run_id:
            raise ValueError("Cached report belongs to a different run.")
        return result
    stage = Path(tempfile.mkdtemp(prefix="run-", dir=directory))
    try:
        snapshot = stage / ("input" + source.suffix.lower())
        shutil.copyfile(source, snapshot)
        if sha256(snapshot) != fingerprint:
            raise ValueError("Input changed while DataReady was reading it.")
        clean, trace = diagnose(snapshot, config)
        snapshot.unlink()
        issues = trace.groupby("rule").size().to_dict()
        sample = quality_pick(clean, config["budget"], config["seed"]) if config.get("budget") else clean
        clean.sort_values("_row").to_csv(stage / "clean.csv", index=False, lineterminator="\n")
        sample.sort_values("_row").to_csv(stage / "selected.csv", index=False, lineterminator="\n")
        trace.sort_values(["row", "field", "rule"]).to_csv(stage / "issues.csv", index=False, lineterminator="\n")
        rows_in = len(clean) + int(trace.loc[trace["action"] == "exclude", "row"].nunique())
        result = dict(identity, run_id=run_id, input_file=source.name, rows_in=rows_in,
                      rows_clean=len(clean), rows_selected=len(sample),
                      issues=issues, strata_clean=int(clean["_stratum"].nunique()),
                      strata_selected=int(sample["_stratum"].nunique()), platform=platform.platform(),
                      outputs={name:sha256(stage / name) for name in ("clean.csv", "selected.csv", "issues.csv")})
        save_json(stage / "report.json", result)
        try:
            stage.rename(target)
        except OSError:
            if not (target / "report.json").is_file():
                raise
            verified = run(source, config, directory)
            if verified["outputs"] != result["outputs"]:
                raise RuntimeError("Concurrent run produced different output hashes.")
            return verified
        return result
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def sample_config(profile: str, budget: int | None = None) -> dict:
    if profile == "travel":
        fields = {
            "trip_id": {"kind":"text", "required":True},
            "zone": {"kind":"text", "required":True},
            "hour": {"kind":"integer", "required":True, "min":0, "max":23},
            "duration": {"kind":"number", "required":True, "min":0.01, "max":180},
            "note": {"kind":"text"}
        }
        return dict(fields=fields, identity=["trip_id"], strata=["zone"], quality=["note"], seed=17, budget=budget)
    if profile == "sensor":
        fields = {
            "reading_id": {"kind": "text", "required": True},
            "site": {"kind": "text", "required": True},
            "temperature_c": {"kind": "number", "required": True, "min": -40, "max": 85},
            "humidity_pct": {"kind": "number", "min": 0, "max": 100},
            "calibration": {"kind": "text", "missing_codes": ["UNKNOWN"]},
        }
        return dict(fields=fields, identity=["reading_id"], strata=["site"],
                    quality=["humidity_pct", "calibration"], seed=17, budget=budget)
    if profile == "survey":
        fields = {
            "respondent": {"kind":"text", "required":True},
            "age": {"kind":"integer", "required":True, "min":0, "max":120},
            "asthma": {"kind":"integer", "min":1, "max":2, "missing_codes":[7,9]},
            "weight": {"kind":"number", "required":True, "min":0.000001},
        }
        return dict(fields=fields, identity=["respondent"], strata=[], quality=["asthma"], seed=17, budget=budget)
    raise ValueError("Unknown profile.")
