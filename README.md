# lightcone-cli

[![License](https://img.shields.io/badge/License-BSD_3--Clause-426b78.svg?style=flat)](https://opensource.org/licenses/BSD-3-Clause)
[![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-4e5a70?style=flat)](https://pypi.org/project/lightcone-cli/)
[![PyPI](https://img.shields.io/pypi/v/lightcone-cli?style=flat&color=f8f7f3)](https://pypi.org/project/lightcone-cli/)
[![Tests](https://img.shields.io/github/actions/workflow/status/LightconeResearch/lightcone-cli/tests.yml?style=flat&color=darkgreen)](https://github.com/LightconeResearch/lightcone-cli/actions/workflows/tests.yml)

**lightcone-cli** (`lc`) is the execution layer for
[ASTRA](https://astra-spec.org/latest/) (Agentic Schema for Transparent
Research Analysis). Describe your analysis in an `astra.yaml`
specification and `lc` takes care of the rest — execution, environments,
and provenance.

## Quick Start

**lightcone-cli** requires `uv` ([installation](https://docs.astral.sh/uv/getting-started/installation)) and git-annex 10.20261026 or later, from conda-forge (`conda install -c conda-forge git-annex`) or [git-annex's own builds](https://git-annex.branchable.com/install/). Then:
```bash
uv tool install lightcone-cli
```

On a host with glibc 2.34 or later (or macOS), lc can bring git-annex itself:
```bash
uv tool install --with-executables-from git-annex 'lightcone-cli[bundled-annex]'
```

Create an ASTRA project and launch the built-in local compute offer; no compute
configuration is needed. [Configure resource offers](https://docs.lightconeresearch.org) for
larger local allocations or Slurm:

```bash
lc init my-analysis
cd my-analysis
# describe your analysis in astra.yaml, write your scripts,
# declare what they import through normal uv interactions:
uv add numpy
# When you are done with your edits, commit:
git add -A && git commit -m "First analysis"
CLUSTER=$(lc compute launch --wait)
# Make every result, each committed with its record
lc materialize "$CLUSTER"
lc compute down "$CLUSTER"
```

ASTRA specs are plain, structured YAML — they work well hand-written or
drafted with any AI coding assistant.

## Capabilities

- **Multiverse analysis** — declare methodological decisions with multiple defensible options; `lc` materializes your analysis across every universe you define
- **Provenance by construction** — every result is committed to git together with its ASTRA provenance record and a re-runnable run record; figures, metrics, tables and reports are committed to git itself and git-annex carries the data, so results travel with the repository
- **External data** — `lc register` pins a mounted file, a versioned HTTPS download, or a file in another annex. Workers can read verified inputs in place. `lc publish` checks their read routes and sends generated outputs to the project’s store.
- **Locked, isolated execution** — a project's environment is `pyproject.toml` + `uv.lock`; recipes run in it under a sandbox (Landlock on Linux, Seatbelt on macOS) that keeps undeclared files out and stray writes contained
- **Containers and HPC** — declare `[tool.lightcone.image]` and recipes run in a content-addressed image archived in the repository itself; allocate local or Slurm Dask clusters explicitly with `lc compute`, then pass the cluster name or full ID to `run` or `materialize`

→ [Full documentation](https://docs.lightconeresearch.org)

## License

BSD 3-Clause — see [LICENSE](LICENSE) for details.
