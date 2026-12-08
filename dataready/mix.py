"""Select a fixed budget while tracking the observed quality mix within strata."""

import csv
import hashlib
import heapq
import json
import shutil
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

from . import __version__
from .audit import read_report
from .core import save_json, sha256


def apportion(counts, budget, floor):
    """Allocate by integer largest remainders. Resolve ties by sorted key."""
    available = sum(counts.values()) - floor * len(counts)
    remaining = budget - floor * len(counts)
    if remaining < 0 or remaining > available:
        raise ValueError("Budget cannot cover the observed strata or exceeds the clean population.")
    quota = dict.fromkeys(counts, floor)
    if not remaining:
        return quota
    remainders = {}
    for key, count in counts.items():
        whole, remainder = divmod((count - floor) * remaining, available)
        quota[key] += whole
        remainders[key] = remainder
    shortfall = budget - sum(quota.values())
    for key in sorted(counts, key=lambda key: (-remainders[key], key))[:shortfall]:
        quota[key] += 1
    return quota


def select_mix(directory: Path, budget: int, seed: int, out: Path) -> dict:
    if type(budget) is not int or budget < 1 or type(seed) is not int or not 0 <= seed < 2**32:
        raise ValueError("Use a positive budget and an unsigned 32-bit seed.")
    source = read_report(directory)
    identity = dict(method="stratum-score-mix-v1", version=__version__, parent_run=source["run_id"],
                    clean_sha256=source["outputs"]["clean.csv"], budget=budget, seed=seed)
    sample_id = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:20]
    out.mkdir(parents=True, exist_ok=True)
    target = out / sample_id
    with tempfile.TemporaryDirectory(prefix="mix-", dir=out) as scratch:
        work = Path(scratch)
        snapshot = work / "input.csv"
        shutil.copyfile(directory / "clean.csv", snapshot)
        if sha256(snapshot) != identity["clean_sha256"]:
            raise ValueError("Clean export changed while being copied.")
        strata = Counter()
        scores = defaultdict(Counter)
        with snapshot.open(newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            if not {"_row", "_stratum", "_quality"} <= set(reader.fieldnames or ()):
                raise ValueError("Missing selection columns in the clean export.")
            last = 0
            for row in reader:
                index = int(row["_row"])
                if index <= last:
                    raise ValueError("Expected unique, increasing source row numbers.")
                last = index
                group = row["_stratum"]
                strata[group] += 1
                scores[group][int(row["_quality"])] += 1
        if sum(strata.values()) != source["rows_clean"]:
            raise ValueError("Clean row count disagrees with the run report.")
        groups = apportion(strata, budget, floor=1)
        quotas = {(g, s): n for g, limit in groups.items()
                  for s, n in apportion(scores[g], limit, floor=0).items()}
        heaps = defaultdict(list)
        with snapshot.open(newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                cell = (row["_stratum"], int(row["_quality"]))
                limit = quotas[cell]
                if limit:
                    index = int(row["_row"])
                    digest = hashlib.blake2b(f"{seed}/{index}".encode("ascii"), digest_size=16).digest()
                    priority = (-int.from_bytes(digest, "big"), -index)
                    heap = heaps[cell]
                    if len(heap) < limit:
                        heapq.heappush(heap, priority)
                    else:
                        heapq.heappushpop(heap, priority)
        selected = {-index for heap in heaps.values() for _, index in heap}
        if len(selected) != budget:
            raise ValueError("Selected row count disagrees with the budget.")
        staged = work / "result"
        staged.mkdir()
        with snapshot.open(newline="", encoding="utf-8") as handle, (staged / "selected.csv").open(
                "w", newline="", encoding="utf-8") as output:
            reader = csv.DictReader(handle)
            writer = csv.DictWriter(output, fieldnames=reader.fieldnames, lineterminator="\n")
            writer.writeheader()
            writer.writerows(row for row in reader if int(row["_row"]) in selected)
        cells = [dict(stratum=g, score=s, available=scores[g][s], selected=quotas[g, s])
                 for g, s in sorted(quotas)]
        result = dict(identity, sample_id=sample_id, cells=cells, selected_sha256=sha256(staged / "selected.csv"))
        save_json(staged / "sample.json", result)
        try:
            staged.rename(target)
        except OSError:
            if not target.is_dir():
                raise
            if (sha256(target / "selected.csv") != result["selected_sha256"]
                    or json.loads((target / "sample.json").read_text(encoding="utf-8")) != result):
                raise ValueError("Existing sample differs from the replay. Choose a fresh output directory.")
        return result
