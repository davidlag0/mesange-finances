# Mésange Finances

Personal ledger web app built with FastAPI, DuckDB, Jinja2, and HTMX.

## Prerequisites

- [uv](https://docs.astral.sh/uv/)
- Podman (for container builds/runs)

Install dev dependencies locally:

```bash
uv sync
```

## Development

Local changes ship to the cluster through ArgoCD: the `dev` branch deploys to
https://mesange-dev.k8s.home.arpa/ and `main` deploys to
https://mesange.k8s.home.arpa/. The image tag pinned in `k8s/deployment.yaml`
is the release trigger — pushing a `v*` git tag builds the image.

1. Commit the feature on `dev`, bumping the image tag in
   `k8s/deployment.yaml` (e.g. `0.1.0` → `0.2.0`).
2. Push the branch and tag:

   ```bash
   git push origin dev
   git tag v0.2.0
   git push origin v0.2.0
   ```

   The tag triggers `.github/workflows/build.yml`, which builds and pushes
   `ghcr.io/davidlag0/mesange-finances:0.2.0`.
3. ArgoCD `mesange-dev` auto-syncs and rolls out the new image. A brief
   `ImagePullBackOff` can occur if the sync beats the CI build; it resolves
   itself.
4. Verify at https://mesange-dev.k8s.home.arpa/.
5. Promote to production by merging `dev` into `main`:

   ```bash
   git checkout main
   git merge dev
   git push origin main
   ```

   ArgoCD `mesange` picks up the same image tag for production.
