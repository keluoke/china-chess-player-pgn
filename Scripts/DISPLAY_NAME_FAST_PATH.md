# Display-name correction fast path (opt-in)

The normal release command and GitHub workflows use the full build. The
following options are only for an explicitly approved, exclusive local build
checkout. Do not point them at the collector, a live published directory, or
an untrusted checkout. The baseline must be a separate, immutable copy of the
last verified release and its receipt hash must be independently confirmed.

```sh
python3 Scripts/build_release_snapshot.py \
  --display-name-base /path/to/trusted-prior-release \
  --display-name-base-sha256 VERIFIED_PRIOR_SNAPSHOT_JSON_SHA256
```

Both options are required to attempt reuse. Without them the current build is
unchanged. Only one entry in `data/community/name-corrections.csv` may change
an existing registry display name without changing its normalized identity
keys or other identity fields. Rating, federation, source, game or curated
puzzle changes, absent or inconsistent receipts, unexpected algorithm changes
and invalid retained PGNs all select the original full build before any
derived output is reused. A failure after reuse begins aborts the build
instead of publishing or reusing a partial artifact; start again from a fresh
copy without the options. The exclusive worktree must not change while it is
building.

The build still generates a new snapshot and runs all downstream release
validators. It restamps verified facts and retained player details, rebuilds
the target player's standard projection and global rollups, and shares a
brilliancy archive lookup only within this run when both lookup inputs and
archive bytes agree. This does not change R2 certification, deployment,
public API behavior, or any workflow settings. The opt-in is not intended for
tournament imports or a production rollout without a separate decision.
