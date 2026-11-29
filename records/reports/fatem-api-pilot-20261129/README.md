# FATE-M pilot checkpoint

Stopped at the user's request on 2026-11-29T12:36:19.992706+00:00. The fixed draw was 7, 29, 58, 63 and 71. The first four searches all reached their probe limit without a verified proof. The fifth search was interrupted after its API request settled. The observed result was 0 of 4 completed, with no five-case score. The separately verified training warm-up is excluded.

The final accounting and per-task results are in [stop.json](stop.json). Settled USD 0.125368, outstanding USD 0, five requests. The local SQLite ledger remains in runs/fatem-api-pilot-20261129/provider-budget.sqlite.

The 32-update frozen checkpoint, optimizer updates, return memory, search limits and reviewed premise indexes are archived here. Complete target traces are under records/failed/fatem-api-pilot-20261129/. The fourth case had no eligible move after probing. The first three cases produced four policy decisions in total, whose Q scores were recomputed from the frozen checkpoint. No target contributed training transitions.

Runner revision e0fc8e8. A continuation would require restoring the checkpoint and running only the interrupted target as a new attempt. The pilot CLI currently starts from the warm-up.
