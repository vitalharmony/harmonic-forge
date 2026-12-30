# cleat's duplication check

- **Source:** https://github.com/svetdev/cleat, folder `quality/bin/`
- **Commit:** `f53ebbb0e5a81de3fe5b69b63f6add59eca34a82`
- **License:** MIT, in `LICENSE`
- **Only user:** `tools/rules/check_copies.py`

Nine files are copied here and kept as they are, so they can be compared with
their source: `check-duplication.py`, `quality_config.py`, `ratchet.py`, and in
`extractors/` the files `__init__.py`, `census.py`, `changed.py`,
`duplication.py`, `languages.py` and `patterns.py`.

## Changes from the source

1. `ratchet.py`: a `Size analysis:` line was added to its docstring. The file is
   past this repo's size threshold.

Nothing else differs. Put a fix in the wrapper, not here.
