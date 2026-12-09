# Releasing the Python package

Releases go to PyPI through [`.github/workflows/release-python.yml`](../.github/workflows/release-python.yml) with **trusted publishing**: PyPI trusts that one workflow in this repository, and GitHub Actions authenticates with short-lived OIDC credentials. No API token is stored anywhere.

## One-time setup

1. **PyPI.** Sign in at <https://pypi.org> (create an account and enable 2FA if needed). Go to **Your account → Publishing → Add a new pending publisher → GitHub**, and enter exactly:

   | Field | Value |
   |---|---|
   | PyPI Project Name | `rsym-mcp` |
   | Owner | `OmnisMutus` |
   | Repository name | `rsym-mcp` |
   | Workflow name | `release-python.yml` |
   | Environment name | `pypi` |

   A *pending* publisher reserves the project name: the first successful run creates the project on PyPI.

2. **TestPyPI (optional, for a dry run).** Same steps at <https://test.pypi.org> (a separate account), with environment name `testpypi`.

3. **Manual approval gate (recommended).** On GitHub: **Settings → Environments → `pypi`** (created on the first run, or create it now) **→ Required reviewers →** add yourself. Every PyPI publish then waits for your click in the Actions run.

## Cutting a release

1. **Bump the version** in all three places, in a PR:
   - `rsym-mcp/pyproject.toml` (`version`)
   - `rsym-mcp/src/rsym_mcp/protocol.py` (`SERVER_VERSION`)
   - `rsym-mcp/CITATION.cff` (`version`)
2. **Merge it**, then create a GitHub release from `main` with the tag **`v<version>`** (for example `v0.3.1`).
3. **Publishing the release starts the workflow:**
   - it checks that the tag equals `v` + the `pyproject.toml` version;
   - it runs the test suite;
   - it builds the sdist and wheel and runs `twine check --strict`;
   - it publishes to PyPI (after your approval, if you set up the gate).

   If the tag and version don't match, nothing is published.

PyPI never accepts the same version twice. If a publish fails after upload, bump the version; don't retry the same one.

## Dry run on TestPyPI

**Actions → Release Python package → Run workflow:** choose target `testpypi`, and optionally a git ref. Then check it:

```bash
pip install -i https://test.pypi.org/simple/ rsym-mcp
```

## Publishing an existing tag

A manual run with target `pypi` and ref set to a tag (for example `v0.3.0`) builds and publishes that tag's code. Its PyPI page shows that tag's `README.md`.
