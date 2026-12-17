# AGENTS.md

## Project Overview

Mésange Finances is a Python 3.14 web app built with FastAPI, DuckDB, Jinja2, and HTMX.
Python tasks are managed with `poe` (run directly in the active virtualenv or via `uv run poe <task>`), and CSS tooling is managed with `pnpm`.

## Required Quality Checks After Changes

After making any code, template, or style changes—and before concluding your task—you **must** run the quality checks below and fix every reported issue. Do not make edits after running checks without re-running them.

### 1. Formatters (run as needed while editing)

- Python & Jinja templates:
  ```sh
  uv run poe fmt
  ```
  (Runs `ruff format .`, `ruff check --fix .`, and `djlint app/templates --reformat`.)
- CSS (`app/static/*.css`):
  ```sh
  pnpm format
  ```

### 2. Verification Suite (mandatory before finishing)

Run the Python/template checks and tests:

- Standard verification (lint, typecheck, fast tests):
  ```sh
  uv run poe check
  ```
- Full verification including Playwright E2E tests (required when changing UI, templates, HTMX/JS behavior, routing, auth, or anything affecting end-to-end flows):
  ```sh
  uv run poe check-all
  ```

If you touched or added CSS in `app/static/`, also run:

```sh
pnpm lint:css && pnpm format:check
```

### Individual Check Commands

If you want to iterate on a single failing check before re-running the full suite:

- Python & template lint/format check: `uv run poe lint`
- Static type checking (`basedpyright` on `app` and `tests`): `uv run poe typecheck`
- Fast unit & API tests: `uv run poe test`
- Browser E2E tests: `uv run poe test-e2e`
- CSS lint: `pnpm lint:css`
- CSS format check: `pnpm format:check`

## Strict Standards & Zero-Warning Policy

1. **Zero type errors AND zero type warnings (`basedpyright`)**:
   - `basedpyright` runs in `recommended` mode across both `app/` and `tests/` and treats warnings as failures.
   - Fix **all** errors and warnings properly by adding accurate type annotations, narrowing types, or fixing underlying code.
   - **Do not** silence type issues with `# type: ignore`, `# pyright: ignore`, `typing.Any`, or unnecessary `cast(...)` unless interfacing with genuinely untyped external behavior where no stub or proper typing is possible—and explain why if used.
   - **Do not** weaken `[tool.basedpyright]` settings or exclude files in `pyproject.toml`.

2. **Ruff & Security Rules**:
   - Ruff enforces `S` (security/Bandit) rules in addition to default lints. Resolve security and lint findings properly rather than adding `# noqa` suppressions.
   - Note that `tests/**/*.py` only exempts `S101` (`assert`) and `S603` (`subprocess` calls); all other rules and full type checking apply to tests too.

3. **Templates & CSS**:
   - Keep `app/templates` passing `djlint --lint` and `djlint --check` (2-space indentation, `jinja` profile).
   - Keep `app/static/*.css` passing both `stylelint` and `prettier --check`.
   - If you add or modify translatable strings, update/compile catalogs with `uv run poe i18n-update` / `uv run poe i18n-compile` as appropriate.

4. **Do Not Bypass Checks**:
   - Never report a task as complete while any linter, formatter check, `basedpyright` error/warning, or test fails.
   - If an environment constraint prevents running Playwright E2E tests (`uv run poe test-e2e` / `uv run poe check-all`), state that explicitly rather than implying it passed.
