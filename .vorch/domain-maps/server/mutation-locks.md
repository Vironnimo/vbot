# Server: mutation locks

How mutating RPC handlers sequence Settings, Skill and Agent changes and stay safe under caller cancellation. Read before changing such a handler, its lock order or its cancellation handling.

## Sequencing and lock order

`rpc/_mutations.py` owns cancellation-safe mutation sequencing: Settings and Skill handlers each use a state-local lock that spans persistence, live refresh and publication. Cancelling a waiting caller starts no mutation; cancelling an admitted caller waits for its sequence to settle before releasing the lock.

Failures while settling a cancelled mutation remain observable: expected RPC errors log only their code, while unexpected errors retain their traceback. Request parameters are never added to these logs.

The Agent reference lock (`app.state.agent_delete_lock`) is `Runtime.automation_references.lock` (`automation.md`), so core callers that check or create references, such as the Agent Takeover and the cron and calendar Tools' reference changes, serialize with the RPC handlers below.

Private Skill mutations (including archive uploads), sharing and package enable/disable acquire the existing Agent reference lock before the Skill mutation lock. Scope validation, persistence, invalidation and publication remain protected against Agent rename/delete, including cancellation settlement; cancellation while waiting for either lock starts no mutation. Global Skill content writes do not acquire the Agent reference lock.

Agent create/update/rename/delete likewise enter through the reference lock before cancellation-safe mutation admission; each Agent store operation, including its Session work, runs as one unit on the Session database's pool (`ChatSessionManager.run_async`) while resource publication stays on the Event Loop. An admitted operation finishes its worker mutation, Skill invalidation and resource publication before cancellation propagates; a caller cancelled while waiting for the reference lock changes nothing.
