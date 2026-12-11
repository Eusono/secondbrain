# Constraint Change Log (`constraints-log.md`)

This file records chronological changes, supersessions, and rationale for [`constraints.md`](constraints.md). Keeping history here preserves full auditability without loading historical constraint prose on every session start.

Entries are listed newest-first (`- **YYYY-MM-DD:** ...`).

---

## Log

- **2026-12-10:** Established the Phase 3A baseline living contract (`HC-01` through `HC-10`) in `constraints.md`: added explicit capability-vs-authorization (`HC-02`), read-only external-system default without blanket write grants (`HC-03`), local-only checkpointing without automatic remote sync (`HC-05`), separate explicit authorization for publishing/remote transfers excluding the public template remote (`HC-06`), stop-on-uncertainty and unrelated-work protection (`HC-07`), external-content prompt-injection boundary and manual skill inspection (`HC-08`), machine-wide/runtime side-effect guard (`HC-09`), and honest verification/clean-overlay boundaries (`HC-10`). Separated constraint history into `constraints-log.md` and retired inline `[DEPRECATED]` rule retention and whole-file edit mandates.
- **2026-07-31:** Initialized the original SecondBrain starter template contract.
