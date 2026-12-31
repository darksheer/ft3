# Catalog verification

Use a clean Python 3.12+ environment from a clean, committed checkout to verify that the YAML source, tests, and generated JSON/CSV files are in sync.

## macOS / Linux (`sh`)

```sh
(
  set -eu
  unset PYTHONPATH PYTHONHOME
  export PYTHONNOUSERSITE=1
  export PYTHONUTF8=1
  python3 -m venv .venv
  .venv/bin/python -m pip --isolated install --no-cache-dir --disable-pip-version-check \
    '--only-binary=:all:' --index-url https://pypi.org/simple -r requirements.txt
  .venv/bin/python -m unittest discover -s tests -v
  .venv/bin/python -m ft3_tools fmt --check
  .venv/bin/python -m ft3_tools check
  .venv/bin/python -m ft3_tools build
  git diff --exit-code
  git_status=$(git status --porcelain)
  test -z "$git_status"
)
```

## Windows (`PowerShell`)

```powershell
& {
  $saved = @{}
  foreach ($k in 'PYTHONPATH', 'PYTHONHOME', 'PYTHONNOUSERSITE', 'PYTHONUTF8') {
    $saved[$k] = [Environment]::GetEnvironmentVariable($k, 'Process')
  }
  try {
    Remove-Item Env:PYTHONPATH, Env:PYTHONHOME -ErrorAction SilentlyContinue
    $env:PYTHONNOUSERSITE = "1"
    $env:PYTHONUTF8 = "1"
    python -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw "venv creation failed ($LASTEXITCODE)" }
    .venv\Scripts\python.exe -m pip --isolated install --no-cache-dir --disable-pip-version-check '--only-binary=:all:' --index-url https://pypi.org/simple -r requirements.txt
    if ($LASTEXITCODE -ne 0) { throw "pip install failed ($LASTEXITCODE)" }
    .venv\Scripts\python.exe -m unittest discover -s tests -v
    if ($LASTEXITCODE -ne 0) { throw "tests failed ($LASTEXITCODE)" }
    .venv\Scripts\python.exe -m ft3_tools fmt --check
    if ($LASTEXITCODE -ne 0) { throw "fmt --check failed ($LASTEXITCODE)" }
    .venv\Scripts\python.exe -m ft3_tools check
    if ($LASTEXITCODE -ne 0) { throw "check failed ($LASTEXITCODE)" }
    .venv\Scripts\python.exe -m ft3_tools build
    if ($LASTEXITCODE -ne 0) { throw "build failed ($LASTEXITCODE)" }
    git diff --exit-code
    if ($LASTEXITCODE -ne 0) { throw "generated files differ ($LASTEXITCODE)" }
    $git_status = git status --porcelain
    if ($LASTEXITCODE -ne 0) { throw "git status failed ($LASTEXITCODE)" }
    if ($git_status) { throw "working tree is not clean" }
  } finally {
    foreach ($k in $saved.Keys) {
      [Environment]::SetEnvironmentVariable($k, $saved[$k], 'Process')
    }
  }
}
```

The `Catalog` workflow runs the same checks across Linux, macOS, and Windows (Python 3.12 and 3.13), plus `ruff` linting, SHA-256-verified workflow linting (`actionlint` v1.7.12 + `shellcheck` v0.10.0 using `.github/actionlint.yaml`), extracted release-workflow shell tests (`FT3_REQUIRE_SHELL_TESTS=1` enforced on `ubuntu-latest` / Python `3.12`), and a pull-request check backed by `catalog/retired-uuids.json` enforcing append-only technique UUID permanence and permanent display-ID reservation (renumbering requires a matching `renumbered_ids` entry; retiring requires a matching `retired` entry; declared `revoked` entries require newly minted active successor UUIDv4s; swapping existing IDs or tampering with prior registry entries fails). Running the full Git-backed unit tests also requires Git 2.31 or newer (for `git rev-parse --path-format=absolute`). The historical migration-time SHA-256 hashes are recorded in [yaml-migration.md](yaml-migration.md) as a baseline for that commit only.
