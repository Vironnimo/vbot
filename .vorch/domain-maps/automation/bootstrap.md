# Bootstrap change subscriptions

`BootstrapService.add_changed_callback` reports committed job and Run-state changes, including direct core writes, activation, completion and restart reconciliation. It returns an idempotent unsubscribe function. Failed persistence and unchanged edits publish nothing; a callback exception is logged without changing a committed result or skipping other subscribers.

The server's Bootstrap bridge in `server/_app_lifecycle.py` publishes the `bootstrap` resource through the normal event bus and detaches on shutdown. All Bootstrap application services declare this resource; Extension observers and page invalidations therefore refresh regardless of which accessor made the change. Bootstrap has no core WebUI view or separate refresh-token group.

Coverage: `tests/core/automation/test_bootstrap.py`, `tests/server/test_app_events.py`, and `webui/src/lib/__tests__/appController.test.js`. Job scheduling and persistence contracts remain in `automation/cron.md`.

## SSH targets

Creating, updating and enabling a Bootstrap job resolve its actual SSH directory from the existing Session, its address Project or the Identity Agent's current default. Remote targets require operator authority. The job stores its approved host, directory and platform. Startup checks the current binding under that exact authorization before Chat admission, including for a queued Run. A job with no recorded SSH target can run locally. An operator can authorize a changed or legacy SSH target by updating or enabling the job.

## Once recovery

Bootstrap writes a private `last_work_id` before sending a once job to Chat. Immediate, fresh-Session and queued Runs carry it through the usual admission. Sessions saves its receipt with Run admission and updates it with Run completion (including startup interruption). The receipt stores the exact Run and Session generation and survives history removal. The job's own Run reference can therefore be saved later.

Restart retries an active once job only when a successful read finds no receipt for its work id. A temporary read failure holds the job. An admitted or historically uncertain attempt needs a verified terminal outcome or explicit re-arming through `bootstrap.enable`. Legacy attempts with a known exact terminal Run can still reconcile. An edit or explicit re-arm clears the work id. Older writers are fenced by Session migration `sessions.0017_bootstrap_run_receipts`.
