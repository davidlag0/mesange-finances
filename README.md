# Mésange Finances

Personal ledger and balance sheet web app built with FastAPI, DuckDB, Jinja2, and HTMX.

## Prerequisites

- [uv](https://docs.astral.sh/uv/) (Python 3.14+)
- [pnpm](https://pnpm.io/) + Node.js (for CSS linting/formatting)
- Podman or Docker (optional, for local container builds)

Install dependencies locally:

```bash
uv sync
pnpm install
```

## Local Development

Start the local dev server:

```bash
uv run poe dev
```

Run formatting, lints, type checks, and tests before committing:

```bash
uv run poe fmt && pnpm format
uv run poe check-all && pnpm lint:css && pnpm format:check
```

If you add or modify translatable strings (`_("...")`), extract, update, and compile the `fr_CA` catalog:

```bash
uv run poe i18n-update
```

## Deployment

Mésange Finances uses **trunk-based development** on `main` and separates Kubernetes manifests into [`mesange-finances-gitops`](https://github.com/davidlag0/mesange-finances-gitops), synced by ArgoCD:

- **Dev (`overlays/dev`)** → https://mesange-dev.k8s.home.arpa/
- **Prod (`overlays/prod`)** → https://mesange.k8s.home.arpa/

### Release Flow (Build Once, Promote Everywhere)

1. Open a Pull Request into `main`. `.github/workflows/ci.yml` runs all Python, template, Playwright E2E, and CSS checks.
2. Merging to `main` triggers `.github/workflows/build.yml`, which:
   - Re-runs CI checks, builds an immutable image (`ghcr.io/davidlag0/mesange-finances:sha-<short>`), scans it with Trivy, and attaches SLSA build provenance.
   - Commits that exact `sha-<short>` tag and `@sha256:` digest to `overlays/dev/kustomization.yaml` in `mesange-finances-gitops` for automatic rollout to Dev.
   - Opens or updates a `promote-prod` Pull Request in `mesange-finances-gitops` targeting `overlays/prod/kustomization.yaml` with the exact same image digest.
3. Verify https://mesange-dev.k8s.home.arpa/, then merge the `promote-prod` PR in `mesange-finances-gitops` to deploy that exact verified image to Production.
