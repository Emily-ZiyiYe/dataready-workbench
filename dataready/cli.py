"""Command-line workflow and loopback browser workbench."""

import argparse
import csv
import json
import shutil
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import duckdb

from .audit import compare_runs, verify_run
from .mix import select_mix
from .core import run, sample_config, save_json

HERE = Path(__file__).parent
OUTPUTS = {"report.json", "clean.csv", "selected.csv", "issues.csv"}
PROFILES = {"travel", "survey", "sensor"}


def handler(directory, port):
    gate = threading.BoundedSemaphore(1)
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    origins = {f"http://{host}" for host in hosts}

    class Workbench(BaseHTTPRequestHandler):
        timeout = 30

        def reply(self, code, contents, kind="application/json; charset=utf-8", download=None):
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(contents)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")
            if download:
                self.send_header("Content-Disposition", f'attachment; filename="{download}"')
            self.end_headers()
            self.wfile.write(contents)

        def error(self, code, message):
            self.reply(code, json.dumps({"error":message}).encode())

        def do_GET(self):
            if self.headers.get("Host") not in hosts:
                return self.error(403, "Open the loopback URL printed at launch.")
            path = urlsplit(self.path).path
            if path == "/":
                return self.reply(200, (HERE/"workbench.html").read_bytes(), "text/html; charset=utf-8")
            parts = path.split("/")
            if len(parts)==4 and parts[1]=="download" and len(parts[2])==20 and all(c in "0123456789abcdef" for c in parts[2]) and parts[3] in OUTPUTS:
                artifact = directory/parts[2]/parts[3]
                if artifact.is_file():
                    with artifact.open("rb") as stream:
                        self.send_response(200)
                        self.send_header("Content-Type", "application/octet-stream")
                        self.send_header("Content-Length", str(artifact.stat().st_size))
                        self.send_header("Content-Disposition", f'attachment; filename="{parts[3]}"')
                        self.send_header("Cache-Control", "no-store")
                        self.send_header("X-Content-Type-Options", "nosniff")
                        self.end_headers()
                        shutil.copyfileobj(stream, self.wfile, 64 * 1024)
                    return
            self.error(404,"Unknown result.")

        def do_POST(self):
            if self.headers.get("Host") not in hosts or self.headers.get("Origin") not in origins:
                return self.error(403,"Run requests must originate from the local workbench.")
            parsed = urlsplit(self.path)
            if parsed.path != "/api/run":
                return self.error(404,"Unknown route.")
            if not gate.acquire(blocking=False):
                return self.error(409,"A run is already active. Retry when it finishes.")
            try:
                query = parse_qs(parsed.query)
                profile = query.get("profile",["travel"])[0]
                if profile not in PROFILES:
                    raise ValueError("Select a known field profile.")
                length = int(self.headers.get("Content-Length","0"))
                if not 0 <= length <= 20 * 1024**2:
                    raise ValueError("Maximum browser input size is 20 MiB. Use the CLI for larger runs.")
                budget = int(query["budget"][0]) if "budget" in query else None
                config = sample_config(profile,budget)
                if length:
                    suffix = query.get("suffix",[""])[0]
                    if suffix not in {".csv",".parquet"}:
                        raise ValueError("Choose a CSV or Parquet file.")
                    with tempfile.TemporaryDirectory() as temp:
                        source = Path(temp)/("upload"+suffix)
                        with source.open("wb") as output:
                            remaining = length
                            while remaining:
                                block = self.rfile.read(min(remaining, 64 * 1024))
                                if not block:
                                    raise ValueError("Upload ended early. Select the file and retry.")
                                output.write(block)
                                remaining -= len(block)
                        result = run(source,config,directory)
                else:
                    result = run(HERE/"samples"/f"{profile}.csv",config,directory)
                self.reply(200,json.dumps(result).encode())
            except (ValueError,RuntimeError,OSError,duckdb.Error) as error:
                self.error(400,str(error))
            finally:
                gate.release()

    return Workbench


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command",required=True)
    inspect = sub.add_parser("run",help="Diagnose and process CSV or Parquet")
    inspect.add_argument("--input",type=Path)
    inspect.add_argument("--profile",choices=sorted(PROFILES),default="travel")
    inspect.add_argument("--config",type=Path,help="JSON field schema overriding the built-in profile")
    inspect.add_argument("--budget",type=int)
    inspect.add_argument("--out",type=Path,default=Path("runs"))
    batch = sub.add_parser("batch",help="Prepare multiple files and log each result")
    batch.add_argument("inputs",type=Path,nargs="+")
    batch.add_argument("--profile",choices=sorted(PROFILES),default="travel")
    batch.add_argument("--budget",type=int)
    batch.add_argument("--out",type=Path,default=Path("runs"))
    verify = sub.add_parser("verify-run", help="Verify a prior run ID and export checksums")
    verify.add_argument("directory", type=Path)
    compare = sub.add_parser("compare-runs", help="Compare quality and stratum shares of two verified runs")
    compare.add_argument("reference", type=Path)
    compare.add_argument("candidate", type=Path)
    mix = sub.add_parser("sample-mix", help="Sample a verified run while preserving within-group quality proportions")
    mix.add_argument("directory", type=Path)
    mix.add_argument("--budget", required=True, type=int)
    mix.add_argument("--seed", type=int, default=17)
    mix.add_argument("--out", type=Path, default=Path("samples"))
    server = sub.add_parser("serve",help="Open the browser workbench")
    server.add_argument("--port",type=int,default=8765)
    server.add_argument("--out",type=Path,default=Path("runs"))
    args = parser.parse_args(argv)
    if args.command == "run":
        if args.config and args.budget is not None:
            parser.error("Set the budget in the config when using --config.")
        source = args.input or (HERE/"samples"/f"{args.profile}.csv")
        try:
            config = json.loads(args.config.read_text(encoding="utf-8")) if args.config else sample_config(args.profile,args.budget)
            result = run(source,config,args.out)
        except (ValueError,RuntimeError,OSError,duckdb.Error) as error:
            parser.exit(2,f"{error}\n")
        print(json.dumps(result,ensure_ascii=False,indent=2))
    elif args.command == "batch":
        config = sample_config(args.profile,args.budget)
        args.out.mkdir(parents=True,exist_ok=True)
        completed = []
        for source in args.inputs:
            try:
                result = run(source,config,args.out)
                completed.append({"input":str(source),"status":"complete","run_id":result["run_id"]})
            except (ValueError,RuntimeError,OSError,duckdb.Error) as error:
                completed.append({"input":str(source),"status":"failed","error":str(error)})
        with tempfile.NamedTemporaryFile(dir=args.out,suffix=".json",delete=False) as handle:
            summary = Path(handle.name)
        save_json(summary,completed)
        summary.replace(args.out/"batch-report.json")
        print(json.dumps(completed,ensure_ascii=False,indent=2))
        if any(row["status"]=="failed" for row in completed):
            parser.exit(2)
    elif args.command in {"verify-run", "compare-runs", "sample-mix"}:
        try:
            if args.command == "sample-mix":
                result = select_mix(args.directory, args.budget, args.seed, args.out)
            elif args.command == "verify-run":
                result = verify_run(args.directory)
            else:
                result = compare_runs(args.reference, args.candidate)
        except (ValueError, OSError, csv.Error) as error:
            parser.exit(2, f"{error}\n")
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    else:
        if not 1 <= args.port <= 65535:
            parser.error("Port must be between 1 and 65535.")
        with ThreadingHTTPServer(("127.0.0.1",args.port),handler(args.out.resolve(),args.port)) as httpd:
            print(f"DataReady is running at http://127.0.0.1:{args.port}",flush=True)
            try:
                httpd.serve_forever()
            except KeyboardInterrupt:
                pass


if __name__=="__main__":
    main()
