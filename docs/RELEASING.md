# Releasing Primus Gateway

Primus Gateway is released as an alpha. GitHub Releases are created as
prereleases until the project reaches a later stability stage.

## Versioning

The package version in `pyproject.toml` and `primus_gateway/__init__.py` uses
PEP 440 (`0.6.0a1`). The human-readable label in `__init__.py` and release
titles uses `0.6.0-alpha.1`. Keep both in sync with `CHANGELOG.md` and the git
tag (`v0.6.0-alpha.1`).

## Release checklist

1. Update `pyproject.toml`, `primus_gateway/__init__.py`, `README.md`,
   `SECURITY.md` and `CHANGELOG.md`.
2. Run locally on Windows and Linux:
   - `python -m compileall -q primus_gateway tests`
   - `python -m unittest discover -s tests -v`
   - `python examples/run_demo.py`
3. Build and inspect distributions in a clean environment:
   - `python -m build`
   - `python -m twine check dist/*`
   - install `dist/*.whl` in a fresh virtual environment outside the checkout;
   - run `python -I -m primus_gateway --version`, `--diagnose` and the token
     helper (`create`/`check`), then reinstall the wheel to exercise upgrade.
4. Confirm CI is green on Linux and Windows for the release commit.
5. Confirm secret scanning and private vulnerability reporting are enabled on
   GitHub (`SECURITY.md`). Do not put real tokens, private keys, credentials,
   journals or private campaign data in the repository or history.
6. Tag and push:

   ```bash
   git tag -a v0.6.0-alpha.1 -m "Primus Gateway 0.6.0-alpha.1"
   git push origin v0.6.0-alpha.1
   ```

7. The `release` workflow runs the test suite, builds sdist/wheel, verifies the
   wheel in a clean virtual environment and publishes a GitHub prerelease with
   both artifacts. A release can also be rebuilt with **workflow_dispatch** and
   an existing tag.
8. Manually verify the GitHub Release assets, notes, and the private security
   advisory link.

## Not part of the alpha release

PyPI publication, container images, macOS CI, first-run setup wizard, plugin
catalog and broader external user testing are planned for later milestones.
