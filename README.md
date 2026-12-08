# DataReady 0.2.0

DataReady prepares tabular data locally and records every quality decision. The browser workbench ships with travel, survey and sensor examples. The separately callable TLC and NHANES benchmarks use pinned public inputs.

## Install and open the workbench

Requires CPython 3.12. The browser interface runs on your machine and uses no remote service. First installation needs access to a Python package index.

macOS and Linux:

    python3.12 -m venv .venv
    .venv/bin/python -m pip install -r requirements.lock
    .venv/bin/python -m pip install --no-deps .
    .venv/bin/dataready serve

Windows PowerShell:

    py -3.12 -m venv .venv
    .\.venv\Scripts\python.exe -m pip install -r requirements.lock
    .\.venv\Scripts\python.exe -m pip install --no-deps .
    .\.venv\Scripts\dataready.exe serve

Open http://127.0.0.1:8765. Keep the terminal open while using the workbench and stop it with Ctrl+C. The server listens on loopback. The interface supports three field profiles and a 20 MiB file limit. Put arbitrary schemas and larger files through the CLI. For safety use inputs you trust, and treat CSV fields as text when opening externally supplied data in spreadsheet software.

## Examples, output and recovery

- Travel profile: leave the file input empty. Set a budget of 4. The sample has 12 input rows, 8 retained rows and 4 selected rows spanning all 4 zones.
- Survey profile: clear the budget and run the built-in survey sample. This applies the profile's missing codes and keeps 8 of 10 input rows. It does not calculate a national estimate from this small fixture.
- Use Run report to see the input hash, configuration and output hashes. Issue trace records the one-based source row, field, rule and action. Clean data and Selected data are separate exports.
- Resolve a reported input or budget error and run again. A completed equivalent run is reused after its outputs are checked. For a fresh replay point the command at a different output directory. Do not place input files inside a run folder.

Once the environment is activated, use:

    dataready run --profile travel --budget 4
    dataready run --profile survey
    dataready run --input my-data.parquet --config examples/travel-profile.json --out runs
    dataready batch --profile travel --out runs file1.csv file2.parquet
    python -m unittest discover -s tests -v

In a custom profile, fields are simple identifiers. Supported types are text, integer and number. Fields may declare required values, numeric min/max bounds and missing codes. Identity fields drive duplicate handling. Strata define coverage groups. Quality fields score observed, valid values. A budget must be sufficient to represent every observed stratum. Store reported issue rows by run ID and source hash.

## Verify and compare completed runs

Use the run directories named by the `run_id` in each report.

    dataready verify-run runs/<run_id>
    dataready compare-runs runs/<reference_id> runs/<candidate_id> > comparison.json

Keep `report.json`, `clean.csv`, `selected.csv`, and `issues.csv` together. Verification
recomputes the run ID and hashes the three exports. A mismatch exits with code 2.
The hashes check consistency with the supplied report. They provide no signature
or proof of provenance.

Compare runs that share field rules, identity keys and strata definitions.
The command uses all clean rows, so the selection seed and budget can differ.
It reports exclusion rates, issue occurrences per 1,000 source rows, strata
gained or lost, and the ten largest absolute share changes. The total variation
distance is half the sum of absolute share differences across the union of
strata. Its range is 0 to 1. The output uses JSON null where a denominator is
zero. Drift is descriptive and can reflect changes in source coverage or collection.

## Public data replay

Run the following with empty output directories. The benchmark fetches the public inputs listed in dataready/source-manifest.json when needed and checks each SHA-256.

    python -m dataready.benchmark travel --data data-cache --out runs/tlc
    python -m dataready.benchmark survey --data data-cache --out runs/nhanes

The TLC comparison is a held-out trip-duration benchmark with January training, February validation and March testing. The NHANES analysis uses household interview weights and survey-design fields to estimate the share of valid adult respondents who had ever been told they had asthma. Data owners provide source files. The bundle contains synthetic samples, code and source pins. See DATA-SOURCES.md for citations and scope.

## Platforms and public release status

Designed for Windows, macOS and Linux using CPython 3.12. Consult the delivered test record for verified systems. The included GitHub Actions matrix runs the installed application and smoke checks on the three hosted operating systems. The software tag, repository URL and DOI are recorded once they exist. See PUBLICATION.md for candidate metadata, authorship and licensing status.

## Preserve the quality mix in a review sample

Run `dataready run --profile sensor --out runs`. The 14 synthetic readings
include a duplicate and an out-of-range temperature. The 12 clean readings
span three sites. Use the run ID printed by that command in the following call.

    dataready sample-mix runs/<run_id> --budget 6 --seed 17 --out review

A sample directory contains selected.csv and sample.json. The receipt links the
parent run, seed, counts per site and quality score, and export SHA-256.
Any completed DataReady run with compatible trace columns can be used, including
0.1.2 exports. This policy allocates at least one place per stratum, then divides
each stratum's places proportionally across observed completeness scores using
integer largest remainders. Equal remainders use ascending keys. A seeded hash
of the original row number breaks ties within cells. The result is deterministic
for the same ordered run. Rare scores can receive zero at small budgets. Choose
the original preparation policy for highest available completeness within quotas.
Sampling reads a private temporary copy three times and keeps only the configured
budget of row priorities plus observed cell counts in memory. Ordinary preparation
still materializes a data frame. Allow temporary disk space for a clean export
and the sample. The CLI removes its temporary copy on success or handled failure.

## Published archive

[Download DataReady Workbench 0.2.0](https://github.com/Emily-ZiyiYe/dataready-workbench/releases/download/v0.2.0/DataReady-Workbench-0.2.0.zip) or [cite the Zenodo record](https://doi.org/10.5281/zenodo.24749221). The named release attachment is the original Zenodo archive, including its validation workflow. The project source is publicly downloadable. All other rights are reserved. Third-party components retain their respective licenses.
