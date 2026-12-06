# edge-policies

Microsoft Edge managed policies for Linux, shipped as a `FROM scratch` OCI image so a
[BlueBuild](https://blue-build.org) image can copy them in:

```yaml
- type: copy
  from: ghcr.io/perchnet/edge-policies:latest
  src: /etc/opt/edge/policies/
  dest: /etc/opt/edge/policies/
```

The policy file is [`rootfs/etc/opt/edge/policies/managed/policies.json`](rootfs/etc/opt/edge/policies/managed/policies.json).
Edge reads it as JSON with `//` comments and trailing commas allowed.

## Workflows

- **Build and push image** (`build.yml`): on every change to `rootfs/` or the `Containerfile`,
  checks the file parses, then pushes `ghcr.io/perchnet/edge-policies:latest` and `:sha-<commit>`.
- **Sync with Microsoft templates** (`sync.yml`): weekly. Downloads Microsoft's latest policy
  templates and opens a PR that
  - removes deprecated and obsolete policies (set or commented out), with a warning table;
  - keeps a generated block at the end of the file listing every unset Linux policy, commented
    out and grouped by category. To use one, move it above the block.
  - flags set policies Microsoft doesn't know, and ones that are Windows-only;
  - optionally adds AI recommendations, if the repository has an `ANTHROPIC_API_KEY` secret.

Merging the PR triggers a new image build.

Run the sync locally (needs `7z` or `cabextract`):

```bash
python3 scripts/sync_edge_policies.py --policies rootfs/etc/opt/edge/policies/managed/policies.json --report /tmp/report.md
```
