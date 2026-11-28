# Personal Finance CLI

A personal finance analysis CLI tool (`pfa`) that connects bank statement
parsing, IR data consolidation, transaction categorization, and financial
analysis into a single workflow.

Supported banks: **DBS/POSB**, **OCBC**, **UOB**, **ICBC** (Singapore).

## Repository Structure

```
packages/
├── pfa-ir-schema/         # Shared IR data models (Account, Transaction, etc.)
├── pfa-parser/            # Bank statement PDF parser (detect → extract → IR)
├── pfa-fx/                # FX rate retrieval & SGD conversion (stdlib-only)
├── pfa-ir-consolidator/   # IR data consolidation & transfer detection
├── pfa-ir-verifier/       # IR verification (internal-transfer reconciliation)
└── pfa-analysis/          # Categorization, financial analysis & reporting
apps/
└── pfa-cli/               # CLI entry point + workflow orchestration
```

## Quick Start

**Windows (PowerShell):** create a virtual environment first, then pass its
Python to the setup script.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
powershell -File scripts/setup_dev.ps1 -VenvPythonDir ".\.venv\Scripts\python.exe"
pfa --help
```

**macOS / Linux:**

```bash
python -m venv .venv
source .venv/bin/activate
bash scripts/setup_dev.sh .venv/bin/python
pfa --help
```

## Development Install

All packages are installed in **editable mode** (`uv pip install -e` or
`pip install -e`), so changes to the source are picked up without reinstalling.
Requires **Python >= 3.12**.

**Option A — setup script (recommended):** installs `pytest`, `pytest-cov`, and
every package in the correct dependency order (`pfa-ir-schema` → `pfa-fx` → `pfa-parser` →
`pfa-ir-consolidator` → `pfa-analysis` → `pfa-cli`). Neither setup script
creates a virtual environment: you provide the venv's Python, and all installs
go into that interpreter. If `uv` is on PATH, installs use `uv pip`; otherwise
they use the venv's `pip`.

```powershell
# Windows — create your venv first (uv or stdlib venv)
uv venv .venv
powershell -File scripts/setup_dev.ps1 -VenvPythonDir ".venv\Scripts\python.exe"

# To use the venv's pip instead of uv pip, add -NoUv
powershell -File scripts/setup_dev.ps1 -VenvPythonDir ".venv\Scripts\python.exe" -NoUv
```

```bash
# macOS / Linux — create your venv first (uv or stdlib venv)
uv venv .venv
bash scripts/setup_dev.sh .venv/bin/python

# To use the venv's pip instead of uv pip, add --no-uv
bash scripts/setup_dev.sh .venv/bin/python --no-uv
```

### setup script options

| Script | Option | Required | Description |
|--------|--------|----------|-------------|
| `setup_dev.ps1` | `-VenvPythonDir <path>` | Yes | Target venv's `python.exe` path, or its `Scripts`/`bin` directory. |
| `setup_dev.ps1` | `-NoUv` | No | Use the venv's `pip` instead of `uv pip`, even when `uv` is on PATH. |
| `setup_dev.sh` | `<venv-python-or-dir>` | Yes | Target venv's `python` path, or its `bin`/`Scripts` directory. |
| `setup_dev.sh` | `--no-uv` | No | Use the venv's `pip` instead of `uv pip`, even when `uv` is on PATH. |

Neither script creates a venv; installs go only into the interpreter you pass.

**Option B — manual:** create a virtual environment first, then install each
package from the repo root.

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate

pip install pytest
pip install pytest-cov
pip install -e packages/pfa-ir-schema
pip install -e packages/pfa-fx
pip install -e packages/pfa-ir-verifier
pip install -e packages/pfa-parser
pip install -e packages/pfa-ir-consolidator
pip install -e packages/pfa-analysis
pip install -e apps/pfa-cli
```

After either option, verify with `pfa --help`.

## Commands

| Command | Description |
|---------|-------------|
| `pfa parse -i <file>` | Parse a bank statement PDF |
| `pfa analyze -m <YYYYMM>` | Run financial analysis for a given month |
| `pfa analyze -s <YYYYMMDD\|YYYYMM> -e <YYYYMMDD\|YYYYMM>` | Run analysis for a date range |
| `pfa run -m <YYYYMM>` | Run full pipeline (parse → consolidate → categorize → analyze) for a month |

## Pipeline

```bash
# Full pipeline (all PDFs in tests/cache/)
pwsh tests/run_full_pipeline.ps1

# Date-filtered range (YYYYMMDD or YYYYMM format)
pwsh tests/run_full_pipeline.ps1 -s 20260601 -e 20260615

# Whole month (YYYYMM → -s uses 1st, -e uses last day)
pwsh tests/run_full_pipeline.ps1 -s 202606 -e 202606
```

Outputs in `tests/outputs/`:
- `ir/*.ir.json` — per-bank parsed IR
- `consolidated.ir.json` — merged & deduplicated IR
- `categories.json` — transaction → category mapping
- `finance_report.md` — balance sheet, cash flow, income/expense/transfer breakdowns

## Try it with your own statements

A ready-to-use sandbox lives in [`examples/`](examples/), driven by two
PowerShell scripts that wrap the `pfa` CLI:

1. Drop each bank's statements under `examples/pdf/<bank>/estatements/`.
2. Run [`examples/convert_estatements_to_ir.ps1`](examples/convert_estatements_to_ir.ps1)
   to convert PDFs → IR (`examples/ir/<bank>/`).
3. Run [`examples/build_monthly_report.ps1`](examples/build_monthly_report.ps1)
   to consolidate and generate the report under `examples/report/monthly/<YYYYMM>/`.

See [`examples/README.md`](examples/README.md) for the full folder layout,
script parameters, and a single-command `pfa run` alternative.

## Dependency Graph

```
pfa-ir-schema          (shared data models)
    ↑
pfa-parser             (PDF extraction, all SG bank support)
    ↑
pfa-ir-consolidator    (merge & deduplicate IR, detect transfers)
    ↑
pfa-ir-verifier        (IR verification: internal-transfer reconciliation)
    ↑
pfa-analysis           (categorization, financial reports & visualization)
    ↑
pfa-cli                (CLI entry point)
```

## Function Naming Conventions

Across the `pfa-ir-*` packages, passes are named by verb so callers can tell at
a glance whether a pass mutates the IR or only reports on it:

| Verb family | Mutates? | Behavior | Returns |
|-------------|----------|----------|---------|
| `link_*` / `promote_*` / `demote_*` | Yes | Writes IR data (`is_internal_transfer`, `linked_txn_ids`, `link_labels`, or adds/removes transactions) | mutated `ParsedStatement` |
| `detect_*` | No | Detects problems, returns a structured `IrVerificationReport` | report |
| `verify_*` | No (warnings only) | Appends human-facing messages to `statement.warnings` | unchanged `ParsedStatement` |

Rule of thumb: **appending a warning is observability, not mutation.** Read-only
checks use `detect_*` (returns a report) or `verify_*` (appends to warnings); only
`link_*` / `promote_*` / `demote_*` write link/data fields. The canonical
docstring lives in
`packages/pfa-ir-verifier/src/pfa_ir_verifier/verify.py`.

## Tech Stack

Python >= 3.12, Click, pdfplumber, Pandas, Pydantic, Matplotlib, Hatchling
