# Computer Agent-facing Text

Reasons for selection and execution failures from `core/computers/computers.py`, surfaced by Terminal, Computer Use and the phone Tools. Native operation-specific failures belong to those owners. These rows describe contract-derived failure modes, not observed Model Evals; the regression evidence is `tests/core/computers/test_computers.py` and `tests/server/test_computer_socket.py`.

| Text | Reason |
|---|---|
| `Only phone Tools can use an Android phone.` | A Session or native Computer call cannot acquire phone authority through a Computer id. |
| `Ask the user to grant this Agent access to the intended phone in Settings.` | Neither a Project Agent nor another Identity Agent can borrow the grant. Gives the user the place to choose the right identity. |
| `Set phone to the intended phone's ID.` and `Granted phones: ...` | A misspelled name or multiple granted phones leave no safe default. The choices reveal only authorized targets, even when some are offline. |
| `Ask the user to reconnect the Android app ...` | Only reconnecting the intended phone can recover an offline target. |
| `Ask the user to enable ... on ...` | A reachable phone can withhold an individual capability. Identifies where the user can enable it. |
| `Phone access was withdrawn.` and `The operation might have run. Check its effects before repeating it.` | A pending call can lose authorization after dispatch. The withheld result does not prove that the file stayed unchanged. |
| `Computer {computer_id!r} is not registered.` | An explicit missing target must not silently resolve to the server or a similar Computer. Names the value the caller must correct. |
| `No request was sent.` | Distinguishes selection or availability failure before execution from an operation whose effects need inspection. |
| `Ask the user to connect the intended computer.` | Connecting a missing target requires the user. |
| `Enabled computer IDs: ...` and `Use the intended computer's ID.` / `Ask the user to connect and enable the intended computer.` | Resolving an unknown target gives alternatives from this Session's registered and enabled IDs only. An empty list needs operator action. |
| `No computer was selected; nothing was sent.` | An invalid explicit selection must not become an omitted default; the caller knows the failure preceded execution. |
| `Computer {info.name!r} is not enabled for this Session.` | Separates a registered Computer from one this Session is allowed to use. |
| `Nothing was sent.` | Request-admission failures permit correction without implying a partially applied mutation. |
| `Ask the user to enable it in the Session's computer settings.` and `To use the selected computer ... omit computer_id.` | Identifies the authority that grants access. The alternative appears only when the selected Computer can serve the operation. |
| `Computer {info.name!r} is offline.` | Keeps loss of availability distinct from a bad target or missing permission and prevents server fallback. |
| `Ask the user to reconnect its Desktop app to this server, then try again.` | Gives the operator action required for an offline target. |
| `Computer {info.name!r} does not share {capability}.` | A connected Computer can share one capability without another; changing the target spelling cannot fix that consent state. |
| `Ask the user to enable that function in its Desktop app.` | Routes capability consent to the operator of the machine whose native resources would be controlled. |
| `The computer connection ended after the request was sent; its effects are unknown.` | A dropped connection cannot prove that input or a process start failed; prevents repeating an uncertain mutation. The registry conservatively treats admitted pending requests this way. |
| `Reconnect and inspect the current state before repeating it.` | Recovery must first determine the native state; transport reconnection alone is not permission to replay. |
| `Computer operation failed; inspect its state before retrying.` | A malformed or incomplete remote error still needs a recovery step and cannot establish that no effect occurred. |
| `The Desktop app restarted.` | Explains why a previously valid process or desktop reference cannot address the replacement instance. |
| `Nothing was sent to the replacement instance.` | Makes the instance fence's outcome explicit so the Agent does not treat a replacement process as the old one. |
| `The computer is not connected.` | Covers a connection disappearing between selection and admission without misreporting a native execution failure. |
| `The computer has too many pending operations.` | Names bounded admission as the failure, so the caller does not change credentials or select another machine. |
| `Nothing was sent; try again after they finish.` | The rejected request needs no effect check; wait for admitted work to free capacity. |
| `The computer request is too large.` | Identifies a request-bound failure rather than target availability. |
| `Nothing was sent; split it into smaller calls.` | Gives a viable recovery for oversized frames without implying that part of the request ran. |
| `The computer is busy.` | Names a full outgoing queue as temporary backpressure. |
| `Nothing was sent; try again after pending work finishes.` | Queued work must drain before another admission attempt; the refused operation itself has no uncertain effects. |
| `The computer did not answer in time; the request's effects are unknown.` | A deadline stops waiting, not native execution; prevents duplicate terminal input or UI actions after a slow reply. |
| `Inspect its state before repeating it.` | A timeout cannot safely choose a replay; callers must recover through their capability's state reads. |
| `No Desktop computer is connected.` | A worker-side call without a serving connection cannot route execution; avoids suggesting that the operation ran locally. |
| `The Desktop app restarted; the earlier process is unavailable.` | A waiter must stop when the native instance changes instead of waiting for an old process to reappear in a new app. |
| `The server's computer connections have closed.` | Ends availability waits on Runtime shutdown; reconnecting to this retired registry cannot recover them. |

Registration-only errors (`computer_protocol`, `computer_store_unavailable`, `computer_identity_conflict`, `computer_registration_failed`, `computers_closed`) report to the Desktop connection, before any capability request. They describe transport/ownership state; they do not grant Session authority or advise replaying an operation.

SSH working-directory setup errors reach the operator. These errors can also
reach an Agent when its selected host or SFTP connection fails during a Tool call.

| Text | Reason |
|---|---|
| `Install the OpenSSH client on the vBot server.` | Identifies which computer lacks the client. Installing software on the target cannot repair that failure. |
| `Use a path on the selected SSH host.` | A URI or network share addresses another target and cannot become a relative file name. |
| `The SSH host uses {self.shell_name}.` | A command for a different shell needs the target's syntax. |
| `The SSH connection timed out.` / `... ended before the operation completed.` | Identifies the transport failure. Mutation callers receive the more specific unknown-outcome message. |
| `Verify the SSH host key in the vBot server account's known_hosts.` | Names the operator's recovery path without weakening verification or exposing keys. |
| `The SSH host refused the vBot server account's authentication.` | OpenSSH explicitly rejected the offered authentication methods. A generic permission failure uses the connection message because it can occur after sign-in. |
| `SSH connected, but the host refused SFTP.` | A working shell alone cannot serve the file Tools. |
| `The vBot server could not resolve the SSH host.` / `The SSH host refused the connection.` | The operator needs to correct the alias, address or availability rather than changing a path. |
| `The SFTP operation was interrupted. Inspect the remote file before repeating it.` | A missing write, close or rename reply cannot establish the state of the destination. |
| `The SFTP connection did not complete the operation.` | The read has no complete result and does not prove file absence. |
| `The remote directory exceeds the listing limit.` / `The remote file exceeds the ... read limit.` | Distinguish bounded transfer from an empty directory or file. |
| `The SFTP server returned ...` / `The SFTP server did not ...` | Missing or invalid directory, file, symbolic link and attribute replies must not be interpreted as a local object or absence. |
