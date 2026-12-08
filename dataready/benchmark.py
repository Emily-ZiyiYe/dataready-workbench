"""Source-pinned benchmarks for TLC trips and NHANES household interviews."""

from __future__ import annotations

import argparse
import json
import platform
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.request import urlopen

import duckdb
import numpy as np
import pandas as pd
import psutil
from scipy.stats import t
from sklearn.linear_model import Ridge
from sklearn.metrics import mean_absolute_error, root_mean_squared_error
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import OneHotEncoder
from threadpoolctl import threadpool_limits

from . import __version__
from .core import quality_pick, save_json, sha256

TLC = "https://d37ci6vzurychx.cloudfront.net/trip-data/"
NHANES = "https://wwwn.cdc.gov/Nchs/Data/Nhanes/Public/2017/DataFiles/"
TLC_NAMES = [f"yellow_tripdata_2024-{month:02}.parquet" for month in (1, 2, 3)]
SOURCES = {**{name: TLC+name for name in TLC_NAMES}, **{name: NHANES+name for name in ("DEMO_J.xpt","MCQ_J.xpt")}}
FEATURES = ["zone", "day", "hour"]
SEEDS = (17, 29, 43)
SOURCE_MANIFEST = Path(__file__).with_name("source-manifest.json")


def files(directory: Path, names: list[str]) -> dict:
    directory.mkdir(parents=True, exist_ok=True)
    pins = json.loads(SOURCE_MANIFEST.read_text(encoding="utf-8"))
    manifests = {}
    for name in names:
        path = directory / name
        if not path.is_file():
            temp = path.with_suffix(".download")
            try:
                with urlopen(SOURCES[name], timeout=60) as response, temp.open("wb") as output:
                    for block in iter(lambda: response.read(1024 * 1024), b""):
                        output.write(block)
                if sha256(temp) != pins[name]["sha256"]:
                    raise ValueError(f"Downloaded source differs from the locked release: {name}.")
                temp.replace(path)
            finally:
                temp.unlink(missing_ok=True)
        digest = sha256(path)
        if digest != pins[name]["sha256"]:
            raise ValueError(f"Local source differs from the locked release: {name}.")
        manifests[name] = {"url": SOURCES[name], "sha256": digest, "bytes": path.stat().st_size}
    return manifests


@contextmanager
def measure(result: dict):
    process = psutil.Process()
    start = time.perf_counter()
    peak = process.memory_info().rss
    done = threading.Event()

    def poll():
        nonlocal peak
        while not done.wait(.01):
            peak = max(peak, process.memory_info().rss)

    sampler = threading.Thread(target=poll, daemon=True)
    sampler.start()
    try:
        yield
    finally:
        done.set()
        sampler.join()
        result["seconds"] = time.perf_counter() - start
        result["peak_rss_mib"] = max(peak, process.memory_info().rss) / 2**20


def load_trip(con, path: Path, month: int, count: int) -> pd.DataFrame:
    lower = f"2024-{month:02}-01"
    upper = f"2024-{month+1:02}-01"
    return con.execute("""
        SELECT *, md5(concat_ws('|', p::VARCHAR, d::VARCHAR, zone::VARCHAR,
                     destination::VARCHAR, vendor::VARCHAR, fare::VARCHAR, distance::VARCHAR,
                     quality_flag::VARCHAR)) AS input_key
        FROM (
          SELECT tpep_pickup_datetime AS p, tpep_dropoff_datetime AS d,
                 PULocationID AS zone, DOLocationID AS destination, VendorID AS vendor,
                 fare_amount AS fare, trip_distance AS distance, store_and_fwd_flag AS quality_flag,
                 date_diff('second',p,d)/60.0 AS target, dayofweek(p) AS day, hour(p) AS hour
          FROM read_parquet(?)
          WHERE p >= ?::TIMESTAMP AND p < ?::TIMESTAMP AND d < ?::TIMESTAMP
                AND date_diff('second',p,d) BETWEEN 1 AND 86400
        )
        ORDER BY input_key
        LIMIT ?
        """, [str(path), lower, upper, upper, count]).df()


def travel(directory: Path, output: Path) -> dict:
    inputs = files(directory, TLC_NAMES)
    assessments = []
    scaling = []
    groups = []
    selection = []
    with duckdb.connect(config={"threads": 2}) as con, threadpool_limits(limits=2):
        train, validation, test = [
            load_trip(con, directory / name, month, count)
            for month, (name, count) in enumerate(zip(TLC_NAMES, [100_000, 25_000, 35_000]), 1)
        ]
        validation = validation.drop_duplicates("input_key")
        test = test.drop_duplicates("input_key")
        train["_row"] = np.arange(1,len(train)+1)
        train["_stratum"] = train["zone"].floordiv(25).fillna(-1).astype(int).astype(str) + ":" + train["hour"].floordiv(6).astype(str)
        train["_quality"] = train["quality_flag"].isin(["Y","N"]).astype(int) + train["vendor"].isin([1,2]).astype(int)
        clean = train.loc[train["zone"].between(1,263) & train["target"].le(180)].drop_duplicates("input_key")
        budget = max(len(clean) // 5, clean["_stratum"].nunique())
        train[["_row","input_key","_stratum","_quality"]].assign(
            pass_cleaning=train.index.isin(clean.index)).to_csv(output/"training_trace.csv",index=False)
        data = [("A",0,train),("B",0,clean)]
        for seed in SEEDS:
            data += [("C",seed,clean.sample(n=budget,random_state=seed)),("D",seed,quality_pick(clean,budget,seed))]
        features = lambda x: x[FEATURES].fillna(-1).astype(str)
        test_features = features(test)
        valid_features = features(validation)
        for arm, seed, subset in data:
            resource = {}
            with measure(resource):
                model = make_pipeline(OneHotEncoder(handle_unknown="ignore"), Ridge(alpha=10,solver="lsqr"))
                model.fit(features(subset),subset["target"])
                prediction = model.predict(test_features)
                validation_mae = mean_absolute_error(validation["target"], model.predict(valid_features))
            assessments.append(dict(arm=arm,seed=seed,train_rows=len(subset),test_rows=len(test),
                                    strata_covered=int(subset["_stratum"].nunique()),
                                    mae=mean_absolute_error(test["target"],prediction),
                                    rmse=root_mean_squared_error(test["target"],prediction),
                                    validation_mae=validation_mae,**resource))
            if arm in {"C","D"}:
                picked = subset[["_row","_stratum","_quality"]].assign(arm=arm,seed=seed)
                selection.append(picked)
            group_frame = test.assign(error=np.abs(test["target"]-prediction), band=test["hour"]//6)
            for column in ("zone","band"):
                for group, rows in group_frame.groupby(column, dropna=False):
                    groups.append(dict(arm=arm,seed=seed,dimension=column,value=str(group),
                                       n=len(rows),mae=float(rows.error.mean()),unstable=len(rows)<30))
        for requested in (100_000,500_000,1_000_000):
            res = {}
            with measure(res):
                rows, invalid = con.execute("""
                    SELECT count(*), count(*) FILTER (WHERE PULocationID IS NULL
                    OR date_diff('second',tpep_pickup_datetime,tpep_dropoff_datetime) <= 0)
                    FROM (SELECT * FROM read_parquet(?) LIMIT ?)
                    """,[str(directory/TLC_NAMES[0]),requested]).fetchone()
            scaling.append(dict(requested=requested,rows=rows,invalid=invalid,**res))
    pd.DataFrame(assessments).to_csv(output/"tlc_metrics.csv",index=False)
    pd.DataFrame(groups).to_csv(output/"tlc_group_errors.csv",index=False)
    pd.concat(selection).to_csv(output/"tlc_selection.csv",index=False)
    pd.DataFrame(scaling).to_csv(output/"tlc_scale.csv",index=False)
    return dict(data=inputs,model="OneHotEncoder + Ridge(alpha=10, solver=lsqr)",features=FEATURES,
                strata="25-zone-ID bands × six-hour pickup bands",test_rows=len(test),validation_rows=len(validation),
                train_rows=len(train),clean_rows=len(clean),equal_budget=budget,seeds=list(SEEDS),
                measures=assessments,scale=scaling,
                limitations="One city and quarter; deterministic limited samples. Scaling is a scan of pre-specified checks, not full model throughput.")


def estimate(frame: pd.DataFrame, domain: pd.Series) -> dict:
    weights = frame["WTINT2YR"]
    denom = float(weights.where(domain,0).sum())
    if denom <= 0:
        raise ValueError("The requested analytic domain has zero weighted denominator.")
    yes = frame["MCQ010"].eq(1)
    prop = float(weights.where(domain & yes,0).sum()/denom)
    linear = weights.where(domain,0) * (yes.astype(float)-prop) / denom
    psus = frame.assign(linear=linear).groupby(["SDMVSTRA","SDMVPSU"])["linear"].sum()
    variance = 0.0
    degrees = 0
    for _, clusters in psus.groupby(level=0):
        size = len(clusters)
        if size < 2:
            raise ValueError("A survey stratum has fewer than two design PSUs.")
        degrees += size-1
        variance += size/(size-1)*float(((clusters-clusters.mean())**2).sum())
    std = variance**.5
    radius = float(t.ppf(.975,degrees))*std
    return dict(n=int(domain.sum()),weight_sum=denom,estimate=prop,se=std,df=degrees,
                ci95_low=max(0,prop-radius),ci95_high=min(1,prop+radius))


def survey(directory: Path, output: Path) -> dict:
    inputs = files(directory, ["DEMO_J.xpt","MCQ_J.xpt"])
    demo = pd.read_sas(directory/"DEMO_J.xpt")
    mcq = pd.read_sas(directory/"MCQ_J.xpt")[["SEQN","MCQ010"]]
    merged = demo.merge(mcq,how="left",on="SEQN",validate="one_to_one",indicator=True)
    subject_frame = merged.loc[merged["WTINT2YR"].gt(0) & merged[["SDMVSTRA","SDMVPSU"]].notna().all(axis=1)].copy()
    valid = subject_frame["MCQ010"].isin([1,2])
    estimates = []
    for age in (20,18):
        adults = subject_frame["RIDAGEYR"].ge(age)
        groups = [("all",adults)]
        if age == 20:
            groups += [(f"sex_code_{code}",adults & subject_frame["RIAGENDR"].eq(code)) for code in (1,2)]
            groups += [(f"age_{lo}_{hi}",adults & subject_frame["RIDAGEYR"].between(lo,hi)) for lo,hi in [(20,39),(40,59),(60,80)]]
        for name, domain in groups:
            estimates.append(dict(age_threshold=age,group=name,excluded_response=int((domain & ~valid).sum()),
                                  **estimate(subject_frame,domain & valid)))
    pd.DataFrame(estimates).to_csv(output/"nhanes_estimates.csv",index=False)
    return dict(data=inputs,demo_rows=len(demo),mcq_rows=len(mcq),matched_rows=int(merged["_merge"].eq("both").sum()),
                estimates=estimates,method="Household interview weights, masked PSU and stratum, Taylor linearization and t interval",
                limitations="Cross-sectional self/proxy report among respondents with valid answers; no clinical or causal inference.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario",choices=["travel","survey"])
    parser.add_argument("--data",type=Path,required=True)
    parser.add_argument("--out",type=Path,required=True)
    args=parser.parse_args(argv)
    args.out.mkdir(parents=True,exist_ok=False)
    result=(travel if args.scenario=="travel" else survey)(args.data,args.out)
    summary=dict(workbench_version=__version__,system=platform.platform(),python=platform.python_version(),
                 scenario=args.scenario,**result)
    summary["outputs"]={file.name:sha256(file) for file in args.out.iterdir() if file.is_file()}
    save_json(args.out/"report.json",summary)
    print(json.dumps({"scenario":args.scenario,"report":str(args.out/"report.json")},ensure_ascii=False))


if __name__=="__main__":
    main()
