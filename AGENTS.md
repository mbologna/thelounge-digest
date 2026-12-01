# AGENTS.md: thelounge-digest

Scheduled IRC digests for TheLounge: reads its SQLite logs and sends nick-coloured HTML digests with trending links and keyword highlights through Apprise. User-facing docs: `README.md`.

## Layout

- `src/thelounge_digest/digest.py`: the whole digest run; its `main()` is
  the console script `thelounge-digest` (`--init`, `--dry-run`), the
  image's entry point.
- `tests/`: pytest. Keep I/O out of the logic so it tests without mocks.
- `Dockerfile`: two stages, `uv sync --locked` into `/opt/venv`, then a
  runtime without pip.

## Conventions

- Conventional Commits, header at most 72 characters. The commit subjects
  that reach main are the release notes: `feat`/`fix`/`perf`/`revert` release, `refactor`,
  `test`, `docs`, `ci`, `chore` don't (a dependency update to runtime files
  ships in the weekly maintenance release). CI lints every commit with
  [commitlint-config-mbologna](https://github.com/mbologna/commitlint-config)
  and rejects `fixup!` commits; pull requests merge with a merge commit.
- Coverage may not drop below `fail_under` in `pyproject.toml`; raise it
  when tests are added, through the template answer so the two stay equal:
  `uvx copier update --defaults --vcs-ref=:current: -d coverage_fail_under=N`.
- Dependencies: `uv add <pkg>`; uv.lock is committed and the image installs
  it with `--locked`. `exclude-newer` keeps releases younger than 7 days out.
- The pre-commit hooks run ruff, mypy and bandit. Type stubs
  (`types-requests` and the like) go in the `dev` group,
  `uv add --dev <stubs>`.
- Configuration is environment variables only (the README lists them),
  read by `load_config()` when `main()` runs, never at import: functions
  take the settings they need as arguments.
- Notifications go through `post_to_apprise()` (the apprise library) with the
  `APPRISE_URL` environment variable: one URL or several space-separated
  ones, each its own priority group, tried in order. It returns False rather
  than raising; check it when sending matters.
- The image (`ghcr.io/mbologna/thelounge-digest`): non-root (uid 1000), no
  pip, nothing written outside `/tmp` or a mounted volume.
- One program in the image is its `ENTRYPOINT`, and flags go in the
  container's arguments. With several programs the image has a default
  `CMD`, or none, and a deployment's command picks one.

## Versioning

Plain SemVer: `vX.Y.Z` tags, each building and pushing the image as
`X.Y.Z`, `X.Y` and `latest`, per the
[versioning standard](https://github.com/mbologna/.github/blob/main/VERSIONING.md).

- Never create, move or delete tags, and never edit a version number to cut
  a release: auto-release tags from the commit types (`feat` minor; `fix`,
  `perf`, `revert` patch; `!` or a `BREAKING CHANGE:` footer major).
- Write Conventional Commit subjects; they decide the next version.
- `version` in `pyproject.toml` is a placeholder and stays `0.0.0`; the
  image's `org.opencontainers.image.version` label comes from the tag.

## Template

The skeleton comes from https://github.com/mbologna/python-app-template
(`.copier-answers.yml`). Renovate's copier manager opens a pull request
for each template release; resolve conflicts in favour of this project's
code. By hand: `uvx copier update`, then `uv lock` if dependencies changed.
To change an answer: `uvx copier update -d <question>=<value>`.

`README.md` and this file are the project's after the first copy, but keep
the template's skeleton: README's badges, then Development, Why not an
existing tool, Versioning and Licence; here Layout, Conventions, then the
project's own sections, Versioning and Template. The Versioning, Licence
and Template text matches what the template renders for these answers.
The template's `scripts/check-project-docs.py` compares them.
