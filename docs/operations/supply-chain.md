# Container supply chain

## Image hardening

The runtime image (`Dockerfile`):

- Builds the Mojo binary in a separate builder stage; runtime is
  `python:3.12-slim` with only runtime dependencies and `/app` source.
- Runs as numeric non-root `USER 1000:1000` (matches chart/ADR-012).
- Sets `PYTHONDONTWRITEBYTECODE=1`, `HOME=/tmp`, `TMPDIR=/tmp`,
  `HOST=0.0.0.0`, `PORT=8080` for read-only-rootfs container use.
- Adds OCI image labels (title, description, source, version, revision,
  created) supplied via build args.
- Includes a Docker `HEALTHCHECK` against `/health` (Kubernetes uses
  chart probes).
- `.dockerignore` excludes git metadata, tests, docs, local env files
  and build outputs.

## SBOM and provenance

`.github/workflows/container.yml` builds and publishes the image to
GHCR on pushes to `main`, `v*` tags and manual dispatch using
`docker buildx build --push --provenance=mode=max --sbom=true`. Buildx
attaches SBOM and SLSA provenance attestations to the image manifest in
the registry, and the workflow records the immutable digest in the job
summary. Tags include `sha-<12>`, the ref name, and `main`/`latest` for
main.

Retrieve attestations/verify with your registry tooling (e.g.
`docker buildx imagetools inspect ghcr.io/<owner>/<repo>:<tag>` or
`gh attestation verify`). Pin the chart's `image.digest` to the digest
from the workflow summary for reproducible production deploys:

```yaml
image:
  repository: ghcr.io/echohello-dev/opengateway
  digest: sha256:...
```

Optional follow-ups: add keyless cosign signature verification and a
vulnerability scan gate in the container workflow once a registry policy
is chosen. Base image digests are not pinned in the Dockerfile yet;
pinning them requires a digest-update automation step. The workflow uses
the standard runner's Buildx; the external release process may replace
it when the GHCR publishing pipeline is finalized (see
[release-process.md](../release-process.md)).
