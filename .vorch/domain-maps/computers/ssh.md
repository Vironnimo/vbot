# SSH working directories

An SSH target is an OpenSSH host or alias (optionally user@host), an absolute
directory and its verified shell family. The operator can bind it directly to
a Session or configure it on a Project. Directory equality alone never identifies
a Computer. The Computer id hashes the exact SSH target spelling, including login.
A server-account SSH configuration change to an alias changes where it connects.
OpenSSH splits the login at the last `@`, so `user@domain@host` preserves the
full user principal name. IPv6 literals may use a matched pair of brackets.

The vBot server account requires the system OpenSSH client, a known host key and
noninteractive authentication. Configure the alias, port, user and keys in that account's
OpenSSH configuration or load a key into its SSH agent. The remote account needs working
shell and SFTP access to the same directory. It needs Bash on a POSIX target or native
Windows PowerShell on a Windows target. Applications called by an Agent need to exist
on the SSH host. vBot installs nothing there.

- The setup probe runs off the Event Loop. It asks SFTP for the canonical directory
  and its attributes, identifies the SSH account's actual shell family, and checks
  that its shell can enter the returned path. On Windows, setup also runs the guarded
  PowerShell launcher, which must load its command checks successfully.
  A human Accessor can call `computers.check_ssh_directory {ssh_directory: {host, path}}`
  to run the same check before choosing a location. Success returns the checked
  `ssh_directory`. The probe creates no Session, Project or execution grant.
  Creating a Session or saving a Project still validates the submitted target.
  An operator setup failure uses the existing `invalid_request` response with
  `data.reason` (`client`, `host_key`, `authentication`, `reachability`,
  `connection`, `sftp`, `directory` or `shell`). The message describes the
  failed check and its recovery. Server-side account and computer names come
  from the vBot process. Raw SSH stderr and remote error text stay private.
  For a Bash target the same check reads `uname -s`. The optional OS name is
  display metadata. Older Bash bindings report POSIX. Adding an observed OS
  never changes a Session grant, an input credential, or a Project's identity.
  A Windows SFTP drive path uses `/C:/repo`; both `/C:` and `C:/` identify
  the drive root. Root-relative and drive-relative Windows arguments are ambiguous.
  Backslashes in slash-prefixed POSIX paths are literal filename characters.
  Agent-supplied relative paths retain symlink-sensitive `..` components until
  remote traversal. A home-relative file or workdir uses SFTP's canonical home.
- All SSH launches use the server account's system client, home and a minimal
  environment. They verify known host keys, disable prompts, interactive SSH escape
  commands, proxies, multiplexing and forwarding, and send only the requested remote
  command or subsystem. Account SSH configuration and private keys stay on the server.
  On Bash targets the login shell receives a single line. Bash decodes the
  directory and command from positional arguments, including embedded newlines,
  before starting the command in that directory.
  A missing directory ends a launch, including interactive Windows PowerShell.
- A file operation uses one call-scoped SFTP subsystem connection (`_sftp.py`). Paramiko supplies
  the binary SFTP protocol over system SSH stdin/stdout, including seekable read
  handles, bounded listings with metadata, exclusive creates and OpenSSH POSIX rename
  for overwrite. Windows CRT pipe errors and SFTP connection-loss statuses are
  transport failures. Each write, handle close and namespace or permission change
  requires a STATUS reply with an explicit success code. A dropped
  mutation raises `SshOutcomeUnknown`; reconnecting never replays it. No operation
  falls back to a server-side path or process. Setup and SFTP each have bounded waits.
  `core.computers.ssh.buffer_sftp_read` wraps an open handle after any required
  handle stat and path checks. `decode_sftp_read` accepts its result or a byte
  snapshot. Callers choose buffer size and decoding options. Each wrapper owns
  the underlying stream, including when wrapper construction fails.
  File and directory reads report a handle-close failure after a successful read.
  If the read already failed, its original error survives cleanup. A broken pipe or
  invalid protocol response retires the connection and its open handles locally.
  Further requests, including handle closes, never reach that connection. After a successful
  SFTP session, closing stdin lets OpenSSH exit on EOF. A stalled client is killed
  after a short grace period. Failed sessions skip this wait.
  SSH stderr is drained independently (`_ssh_process.py`), retains at most 4 KiB for classification,
  and can be released without waiting for EOF from a local SSH helper.
- File Tools and the Project source reader own their path scopes, read limits,
  mutation conflict checks and read-only repository projections. Shell and Terminal
  own command policy, process lifetime, events and output.

- A Run binds file and process Tools to the operator's SSH directory from its Working Project or directly from its Session. Chat passes this through normal and programmatic Tool dispatch and rechecks the binding before remote work. A changed target interrupts the Run. Server-only path consumers refuse remote paths; Assistant file markers in SSH Sessions never resolve against the server.
- For Assistant file markers, `core/chat/_ssh_output.py` checks Full Access and
  the admitted directory before sharing one SFTP connection across a reply.
  Live links, including oversized `attach:` outputs (`chat/request-building.md`),
  retain the SSH directory and canonical remote filename. Each signed HTTP request reopens
  that file on the original host and checks its location and regular-file
  attributes around OPEN. SFTP lacks a portable atomic no-follow open.
  `server/_ssh_delivery.py` limits concurrent transports per host and keeps
  the handle open through the response, including ranges and image previews.
  HTML is a single sandboxed file without access to neighboring files.
- The Extension temporary-execution catalog offers Projects with a server working directory. Its execution API accepts a server path and refuses a Project on SSH during preparation. Recovered Tool receipts use the Session's current SSH selection and permissions.

An SSH working directory requires Full Access with no restricted inherited ceiling. File and process Tools check `PermissionBoundary.require_ssh_access()` before connecting. The server's path, protected-folder and command checks cannot enforce rules against the remote filesystem. An OpenSSH alias also hides the resolved account and may point back to this server.

Evidence: `tests/core/computers/test_ssh.py`, `tests/server/test_file_delivery_ssh.py`,
the SSH file/Project/Session contracts,
and real loopback validation with a separate known-hosts file and sshd.
