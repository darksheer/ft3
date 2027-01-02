# Contributing

Contributions of any kind are welcome! If you've found a bug, want to propose a new technique, or want to update an existing record, please [open an issue](https://github.com/stripe/ft3/issues/new/choose) (review the [methodology guide](docs/methodology.md) for scope and inclusion criteria).

<!-- We will try and respond to your issue or pull request within a week. -->

To make changes yourself, follow these steps:

1. [Fork](https://help.github.com/articles/fork-a-repo/) this repository and [clone](https://help.github.com/articles/cloning-a-repository/) it locally.
2. Create a Python 3.12+ virtual environment and install `requirements.txt`.

   macOS/Linux:

   ```sh
   python3 -m venv .venv &&
     .venv/bin/python -m pip install -r requirements.txt
   ```

   Windows (PowerShell):

   ```powershell
   & {
     python -m venv .venv
     if ($LASTEXITCODE -ne 0) { throw "venv creation failed" }
     .venv\Scripts\python.exe -m pip install -r requirements.txt
     if ($LASTEXITCODE -ne 0) { throw "pip install failed" }
   }
   ```

3. Edit the appropriate record under `catalog/tactics/` or `catalog/techniques/`. Add or remove an ID in `catalog/order.yaml` only when the reviewed catalog change requires it. The four root JSON/CSV catalogs are generated files—never hand-edit them.
   - Dates (`created`, `last_modified`) must use strict zero-padded `MM/DD/YYYY` format with `created <= last_modified`.
   - When proposing a new technique, you can use `.venv/bin/python -m ft3_tools new --name ... --tactic ... --description ...` (or `.venv\Scripts\python.exe` on Windows), or generate a fresh lowercase RFC 4122 version 4 UUID (`python3 -c "import uuid; print(uuid.uuid4())"` on macOS/Linux or `python -c "import uuid; print(uuid.uuid4())"` on Windows) and set both `uuid` and `stix_id: attack-pattern--<uuid>`. Tactic `stix_id` stays empty.
   - Use `.venv/bin/python -m ft3_tools fmt --check` (or `.venv\Scripts\python.exe` on Windows) to verify canonical YAML/registry formatting and `.venv/bin/python -m ft3_tools diff --base <ref> [--json | --markdown]` to inspect technique and registry changes.
4. Regenerate outputs and verify.

   macOS/Linux:

   ```sh
   .venv/bin/python -m ft3_tools build &&
     .venv/bin/python -m unittest discover -s tests -v &&
     .venv/bin/python -m ft3_tools fmt --check &&
     .venv/bin/python -m ft3_tools check
   ```

   Windows (PowerShell):

   ```powershell
   & {
     .venv\Scripts\python.exe -m ft3_tools build
     if ($LASTEXITCODE -ne 0) { throw "build failed" }
     .venv\Scripts\python.exe -m unittest discover -s tests -v
     if ($LASTEXITCODE -ne 0) { throw "tests failed" }
     .venv\Scripts\python.exe -m ft3_tools fmt --check
     if ($LASTEXITCODE -ne 0) { throw "fmt --check failed" }
     .venv\Scripts\python.exe -m ft3_tools check
     if ($LASTEXITCODE -ne 0) { throw "check failed" }
   }
   ```

5. Include both the YAML and generated-file changes in your [pull request](https://help.github.com/articles/creating-a-pull-request-from-a-fork/). Explain any change to the field contract, IDs, order, or `catalog/reference-exceptions.json`. See [the maintenance guide](docs/development/maintaining.md) for day-2 lifecycle playbooks and bulk-update rules.

## Contributor License Agreement ([CLA](https://en.wikipedia.org/wiki/Contributor_License_Agreement))

Once you have submitted a pull request, sign the CLA by clicking on the badge in the comment from [@CLAassistant](https://github.com/CLAassistant).

<img width="910" alt="image" src="https://user-images.githubusercontent.com/62121649/198740836-70aeb322-5755-49fc-af55-93c8e8a39058.png">

<br />
Thanks for contributing to Stripe! :sparkles:
