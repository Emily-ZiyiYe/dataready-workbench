import json
import socket
import subprocess
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import duckdb

from dataready.cli import HERE
from dataready.core import diagnose, run, sample_config


class WorkbenchTests(unittest.TestCase):
    def test_travel_defect_truth_and_replay(self):
        with TemporaryDirectory() as temp:
            root=Path(temp)
            source=HERE/"samples"/"travel.csv"
            config=sample_config("travel",4)
            first=run(source,config,root/"first")
            second=run(source,config,root/"second")
            self.assertEqual(first["outputs"],second["outputs"])
            self.assertEqual((first["rows_in"],first["rows_clean"],first["rows_selected"]),(12,8,4))
            self.assertEqual(first["issues"],{"duplicate":1,"range":1,"type":1,"missing":4})
            self.assertEqual(first["strata_clean"],first["strata_selected"])
            self.assertEqual(run(source,config,root/"first"),first)

    def test_survey_profile(self):
        with TemporaryDirectory() as temp:
            result=run(HERE/"samples"/"survey.csv",sample_config("survey"),Path(temp))
            self.assertEqual((result["rows_in"],result["rows_clean"]),(10,8))
            self.assertEqual(result["issues"],{"duplicate":1,"missing":3,"range":1})

    def test_strata_preserve_text_null_and_signed_zero(self):
        with TemporaryDirectory() as temp:
            source = Path(temp)/"strata.csv"
            source.write_text('id,label,amount\na,北区,-0.0\nb,北区,0.0\nc,,0.0\nd,北区,-0.0\ne,北区,invalid\n',
                              encoding="utf-8")
            config = {
                "fields": {
                    "id": {"kind": "text", "required": True},
                    "label": {"kind": "text"},
                    "amount": {"kind": "number"},
                },
                "identity": ["id"], "strata": ["label", "amount", "label"], "seed": 17,
            }
            clean, trace = diagnose(source, config)
            self.assertEqual(clean["_stratum"].tolist(), [
                '["北区", "-0.0", "北区"]', '["北区", "0.0", "北区"]',
                '[null, "0.0", null]', '["北区", "-0.0", "北区"]',
            ])
            self.assertEqual(clean["_row"].tolist(), [1, 2, 3, 4])
            self.assertIn({"row": 5, "field": "amount", "rule": "type", "action": "exclude"},
                          trace.to_dict("records"))

    def test_parquet_ingestion(self):
        with TemporaryDirectory() as temp:
            root=Path(temp)
            target=root/"test.parquet"
            with duckdb.connect() as con:
                con.read_csv(str(HERE/"samples"/"travel.csv"),all_varchar=True).write_parquet(str(target))
            result=run(target,sample_config("travel",4),root/"runs")
            self.assertEqual(result["rows_selected"],4)

    def test_failed_run_then_recover(self):
        with TemporaryDirectory() as temp:
            root=Path(temp)
            path=root/"sample.csv"
            path.write_text("other\n1\n",encoding="utf-8")
            with self.assertRaisesRegex(ValueError,"Missing fields"):
                run(path,sample_config("travel",4),root/"runs")
            self.assertEqual(list((root/"runs").iterdir()),[])
            path.write_bytes((HERE/"samples"/"travel.csv").read_bytes())
            self.assertEqual(run(path,sample_config("travel",4),root/"runs")["rows_selected"],4)

    def test_browser_http_route(self):
        with TemporaryDirectory() as temp:
            with socket.socket() as probe:
                probe.bind(("127.0.0.1",0))
                port=probe.getsockname()[1]
            url=f"http://127.0.0.1:{port}"
            proc=subprocess.Popen([sys.executable,"-m","dataready.cli","serve","--port",str(port),"--out",temp],
                                  stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            try:
                for _ in range(150):
                    try:
                        with urlopen(url,timeout=.3) as response:
                            self.assertIn(b"Run preparation",response.read())
                        break
                    except URLError:
                        time.sleep(.1)
                else:
                    self.fail("Local HTTP server did not start.")
                request=Request(url+"/api/run?profile=travel&budget=4",data=b"",headers={"Origin":url})
                with urlopen(request,timeout=10) as response:
                    report=json.load(response)
                self.assertEqual(report["rows_selected"],4)
                with urlopen(url+"/download/"+report["run_id"]+"/issues.csv",timeout=5) as response:
                    self.assertIn(b"duplicate",response.read())
                with self.assertRaises(HTTPError) as error:
                    urlopen(Request(url+"/api/run",data=b"",headers={"Origin":"https://example.com"}),timeout=5)
                self.assertEqual(error.exception.code,403)
            finally:
                proc.terminate()
                proc.wait(timeout=8)


if __name__=="__main__":
    unittest.main()
