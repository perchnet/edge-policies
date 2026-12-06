# edge-policies

Microsoft Edge managed policies for Linux, shipped as a `FROM scratch` OCI image so a
[BlueBuild](https://blue-build.org) image can copy them in:

```yaml
- type: copy
  from: ghcr.io/perchnet/edge-policies:latest
  src: /etc/opt/edge/policies/
  dest: /etc/opt/edge/policies/
```

## Files

| File | What it is |
|---|---|
| [`policies/managed.jsonc`](policies/managed.jsonc) | **The policies we set**, edited by hand. Comments welcome. |
| [`policies/stock.jsonc`](policies/stock.jsonc) | Every policy that applies on Linux, all commented out, grouped by Microsoft's category, with Microsoft's example values. Generated: don't edit. |
| `/etc/opt/edge/policies/managed/policies.json` (in the image) | `stock.jsonc` with `managed.jsonc` merged in: each policy we set is uncommented in place with our value. Built by CI, not committed. |

All three are JSON with `//` comments and trailing commas, which Edge accepts.

## Workflows

- **Build and push image** (`build.yml`): merges the two files and builds the image. On pull
  requests it only builds; on `main` it pushes `ghcr.io/perchnet/edge-policies:latest` and
  `:sha-<commit>`. The run summary shows the policies that ended up set.
- **Sync with Microsoft templates** (`sync.yml`): weekly. Downloads Microsoft's latest policy
  templates, regenerates `stock.jsonc`, removes deprecated and obsolete policies from
  `managed.jsonc`, and opens a PR with a warning table, any new policies, and set policies that
  are unknown or Windows-only. With an `ANTHROPIC_API_KEY` secret it also adds AI recommendations.

## Locally

```bash
python3 scripts/edge_policies.py merge --out build/etc/opt/edge/policies/managed/policies.json
podman build -t edge-policies .
python3 scripts/edge_policies.py sync --report /tmp/report.md   # needs 7z or cabextract
```
