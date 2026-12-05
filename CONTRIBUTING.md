# Contributing to ticktick-mcp

Thanks for your interest in contributing. This is a community MCP server for TickTick.

## Getting started

### Prerequisites

- Python 3.13+
- [uv](https://docs.astral.sh/uv/) (recommended) or pip
- A [TickTick developer app](https://developer.ticktick.com/) with `CLIENT_ID` and `CLIENT_SECRET`, plus a TickTick account

### Set up the dev environment

```bash
git clone https://github.com/partymola/ticktick-mcp
cd ticktick-mcp
uv venv --python 3.13 .venv
uv pip install -e ".[dev]"
```

Every command below names the interpreter the POSIX way; on Windows it is `.venv\Scripts\python`.

### Install the pre-commit hook

The repo ships with `scripts/check-no-data.sh`, which blocks commits that stage database or backup files, files under `config/` other than `.gitkeep` and examples, or large files:

```bash
ln -sf ../../scripts/check-no-data.sh .git/hooks/pre-commit
```

Please install it before your first commit. It does not read file contents, so it cannot catch a secret pasted into code.

CI runs the same script over each commit a pull request adds, once it is pushed. A commit that adds or changes a refused file fails the check even if a later commit removes, shrinks or moves the file. By then the file is public on GitHub, and rewriting the branch does not take it back: the old commit stays reachable by its SHA and in forks. So:

1. If the file held a credential, revoke or rotate it first.
2. Remove the file from every commit that adds or changes it, for example with `git rebase -i`. Mark each such commit `edit`. At each stop, run `git rm --cached <file>`, move the file out of the repository folder so a later commit that touches it cannot stop the rebase, then run `git commit --amend` and `git rebase --continue`. If the branch has merge commits, ask the maintainer first: `git rebase -i` drops them by default.
3. Force-push the branch.
4. If real data went up, tell the maintainer privately, as described under [Security](#security).

If a refused file really belongs in the repo, say so in the pull request.

### Run the test suite

```bash
.venv/bin/python -m pytest tests/ -v
```

CI runs this on Linux, macOS and Windows. Tests are fully offline - no real API calls, no real tokens. Fixtures use mocked clients.

### Run lint and formatting checks

```bash
.venv/bin/python -m ruff check src tests
.venv/bin/python -m ruff format --check src tests
```

## Making changes

- **Open an issue first** for non-trivial changes (new tools, schema changes, breaking changes). Small fixes (typos, bug fixes, docs) can go straight to a PR.
- Keep PRs small and focused.
- Add tests for new behaviour.
- Update `CHANGELOG.md` under `[Unreleased]`.

## Releases (maintainers)

1. Bump `version` in `pyproject.toml`, run `uv lock` so the tracked lockfile records the new version, and turn the `[Unreleased]` CHANGELOG heading into `## [X.Y.Z] - YYYY-MM-DD`, adding the compare link at the foot of the file.
2. Push to `main` and wait for CI to pass on that commit.
3. Tag it `vX.Y.Z` and push the tag by name.
4. Create the GitHub Release.

Step 4 is what publishes: `publish-registry.yml` runs on `release: published`, not on the tag push, so the tag on its own ships nothing. It builds the `Dockerfile`, pushes `ghcr.io/partymola/ticktick-mcp:vX.Y.Z` and `:latest`, and publishes to the MCP registry. Because the Release event is what builds the image, do not create it until CI is green on the tagged commit.

**Do not hand-edit `server.json`'s `version` or `packages[0].identifier`.** The workflow rewrites both from the tag before publishing, so the values committed to the repo are deliberately left behind and are not a bug. To see what actually published, query the registry rather than reading the file:

```bash
curl -s "https://registry.modelcontextprotocol.io/v0/servers?search=io.github.partymola/ticktick-mcp"
```

`--version` reads the installed package metadata, so it follows `pyproject.toml`; the root `version` in `uv.lock` is metadata only and does not affect what the container reports.

## Data safety

- Never commit `.env`, `config/*.env`, OAuth tokens, completion-tracking databases, or anything matching the patterns in `scripts/check-no-data.sh`.
- Test fixtures must use mocked clients with synthetic data - no real task content, project IDs, or account identifiers from a live TickTick account.

## Security

Please do not open a public issue for credential, OAuth-flow, or token-leak issues. Use [GitHub's private vulnerability reporting](https://github.com/partymola/ticktick-mcp/security/advisories/new) instead.
