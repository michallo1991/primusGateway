# Releasing Primus Gateway

Primus Gateway is released as an alpha. GitHub Releases are created as
prereleases until the project reaches a later stability stage.

## Versioning

The package version in `pyproject.toml` and `primus_gateway/__init__.py` uses
PEP 440 (`0.6.0a3`). The human-readable label in `__init__.py` and release
titles uses `0.6.0-alpha.3`. Keep both in sync with `CHANGELOG.md` and the git
tag (`v0.6.0-alpha.3`).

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
   git tag -a v0.6.0-alpha.3 -m "Primus Gateway 0.6.0-alpha.3"
   git push origin v0.6.0-alpha.3
   ```

7. The `release` workflow runs the test suite, builds sdist/wheel, verifies the
   wheel in a clean virtual environment and publishes a GitHub prerelease with
   both artifacts. A release can also be rebuilt with **workflow_dispatch** and
   an existing tag.
8. Manually verify the GitHub Release assets, notes, and the private security
   advisory link.

## Publishing to PyPI

PyPI publication uses **Trusted Publishing** (OpenID Connect): no API token is
stored in GitHub. The `pypi` job in `release.yml` builds on the same artifacts
as the GitHub Release and stays disabled until the repository variable
`PYPI_PUBLISH` is `true`.

One-time setup (needs your PyPI account; nobody else can do it for you):

1. Create an account at <https://pypi.org> with two-factor authentication.
2. Open *Account settings -> Publishing -> Add a new pending publisher* and
   enter: PyPI project name `primus-gateway`, owner `michallo1991`, repository
   `primusGateway`, workflow file `release.yml`, environment `pypi`.
3. In GitHub: *Settings -> Environments -> New environment* named `pypi`.
   Recommended: add yourself as a required reviewer, so every publication
   needs a click of approval.
4. Optional dry run first: repeat step 2 on <https://test.pypi.org> and test the
   flow there before the real index.
5. Enable the job: *Settings -> Secrets and variables -> Actions -> Variables*,
   add `PYPI_PUBLISH` = `true`.

After that, pushing a `v*` tag runs tests, builds, publishes the GitHub
prerelease and (after environment approval) uploads to PyPI. A version can be
uploaded to PyPI only once and can never be replaced; yanking is the only
remedy, so publish only from a tag whose GitHub Release you already verified.
Versions such as `0.6.0a3` are pre-releases. While PyPI holds no stable
version, `pip install primus-gateway` falls back to the newest pre-release
(verified with 0.6.0a3). Once a stable version exists, plain `pip install`
selects only stable versions and users need `pip install --pre primus-gateway`
to get an alpha or beta.
To publish a tag that already exists, run the workflow manually
(*workflow_dispatch*) with that tag.

## Not part of the alpha release

Container images, macOS CI, a plugin catalog and broader external user
testing are planned for later milestones.
