# build/ is produced by: python3 scripts/edge_policies.py merge --out build/etc/opt/edge/policies/managed/policies.json
FROM scratch
COPY build/ /
