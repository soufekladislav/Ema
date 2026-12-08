# P0.4/5 pilot – not production accepted
Run existing upgrade-db after DB backup. Register Ema in Fresh Chat using its
exact HTTPS origin and a unique host secret, and verify an existing local user
mapping. Enable EMA_FRESH_CHAT_ENABLED=1 only for explicit pilot IDs in
EMA_FRESH_CHAT_USER_IDS. Default legacy drawer stays unchanged. New drawer uses
the central bundle and reads real authorized projects/tasks. Logout/password
change revoke host grants; context changes create a fresh grant. Legacy history
is exportable and preserved, not silently migrated. Disable flag for rollback.

Separate EMA_FRESH_WORK_SECRET allows AI Engine server-only account verification
and typed Ema work requests. Ema performs its own ACL checks and transaction;
request IDs prevent duplicate writes. No direct SQL access from other workers.
The Engine-side registry, verified mapping, natural-language tool orchestration
and actual user confirmation are still prerequisites: do not configure the
work secret for production before these are implemented and accepted.
