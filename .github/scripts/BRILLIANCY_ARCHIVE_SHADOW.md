# Brilliancy original-game shadow

Before automatic brilliancy publication, the report step verifies the existing
release artifact against its pinned checkout and runs the normal brilliancy
builder and validator in disposable output. It does not use API credentials, push,
change the approved bundle, or publish outputs. Unchanged packages skip the scan.
The step is deliberately non-blocking and time-bounded.

A candidate pass/rejection is on the pinned **reference** only. The report
identifies the base, release manifest hash and content checksum. The exact rebuild
rechecks that checksum after regeneration (player PGN bytes, registry, manual
inputs, and all approved shards). A newer batched SHA is not comparable; a
different checksum is not confirmed even if the shadow passed. Keep the full
production gates. Use the next organic publication to collect both receipts; do
not manually publish a candidate merely to exercise this mode.
