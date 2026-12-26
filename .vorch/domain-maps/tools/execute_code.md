# code_mode Tool

Runs a fresh Python program that calls the current Run's allowed Tools and processes their results before choosing what to print for the Model.

## Ownership and entry points

`core/tools/execute_code.py` owns the `code_mode` Tool definition, dynamic `tool:code_mode` System Prompt block, argument reading, process admission and result/display projection. `_code_process.py` owns one child process, its authenticated loopback bridge, bounded output and cleanup; `_code_worker.py` is the standard-library child; `_code_client.py` is copied beside each program as the importable `vbot_tools.py` client. The child imports no vBot runtime. Chat's `core/chat/_programmatic_tools.py` owns nested dispatch and durable child activity; its shared contract lives in `tools/registry-dispatch.md` -> ToolContext.

The Tool is an independent configurable Tool in the `execution` family (decoupled from `bash` by user decision 2026-12-07). Its definition follows the ordinary On-demand Tool policy, and `tool:code_mode` renders a dynamic guidance block (pinned per prompt epoch by Chat) that adds the shell-fallback boundary only while `context.tool_available("bash")` is true. `called_tool_name` (`core/tools/model_names.py`) maps incoming `execute_code`, `code_execution` and `run_code` calls to `code_mode` while `code_mode` is offered. The outer call is a scheduling barrier in its batch. Chat dispatches its children in a separate batch so they can run while their parent waits.

## Program and client contract

Only `code` is advertised. The normalizer accepts plain Python source and the `python`, `script`, `source` and `command` aliases without rewriting the program. Each call starts a new interpreter in `ToolContext.effective_cwd`, with a 300-second hard deadline. Imports, variables and threads never carry into another call. The bundled vBot interpreter runs the child; a project's activated environment does not select another interpreter. The child runs with `-S`: the standard library is available and vBot's own third-party dependencies are excluded. Without it they were importable in packaged installs but not in a checkout running a system interpreter, so the definition could not say what is available (review 2026-10-27). After the trusted bootstrap imports finish, the working directory joins Python's import path, so the project's own modules import; their third-party imports fail.

Preparing the program files and allocating the optional Scratch capture share one worker admission and a live command check. The worker records capture ownership immediately so cancellation also cleans up its file. The child launch rechecks after file preparation. At each check, newly classified login credentials are removed from the environment used for both authorization and the child. A call without Scratch skips capture allocation.

Packaged Windows role hosts select their sibling `runtime/python.exe` for both
command preflight and the child launch. `sys.executable` there names a native
role host, which inserts its own module before those Python options;
the native generic host also supplies vBot's application/dependency paths.
Direct CPython preserves the worker's `-I -S` isolation. Development and Linux
keep their current interpreter; selection never searches `PATH`.

The program runs like `python program.py`: the host writes the unchanged source to a temporary `program.py` (removed with the cell), and the child runs it as `__main__` with that `__file__`, so `multiprocessing` and `ProcessPoolExecutor` can import its functions and `vbot_tools`. The host puts the bridge port, token and timeout in the child environment, which pool children inherit; their Tool calls share the same Run authority and aggregate limits. Both returned Tool data and raised `ToolError` objects survive the pool's pickle transport. After the program, the child takes Python's exit steps: it waits for non-daemon threads and runs `atexit` handlers before reporting its exit code. Tracebacks omit the child's own frames and identify the submitted source as `program.py`, with source lines retained in Python's line cache. The worker's stdout/stderr use LF line endings; closing them in the program does not turn a completed program into a flush failure. A Model call with an unpaired Unicode surrogate in its arguments is refused before dispatch, and a direct call checks the source before preparation; source that Python cannot compile is reported as not run (`CodeExecutionResult.ran`).

Before compiling or executing the program, the worker acknowledges startup through the authenticated bridge. Missing acknowledgement reports `started=False`, `ran=False`, preserves available diagnostics and logs an ERROR (except a user stop); even a zero exit from the wrong executable is a startup failure. A pre-start stop or deadline retains its own status and says that nothing ran. Once startup is acknowledged, effects remain possible unless the worker confirms a compile refusal.

- `from vbot_tools import tools` supplies synchronous `tools.<name>(**arguments)` calls using the ordinary Tool names and parameters. `from vbot_tools import read` is accepted too. Name resolution and argument repair remain the normal dispatch owners' responsibility.
- `tools.call(name, arguments_dict)` handles a dynamic name or a parameter that cannot be written as a Python keyword. Both forms also accept one argument dictionary plus additional keyword arguments; an argument given in both with different values is refused as `invalid_arguments` before sending (equal JSON values merge, including numbers such as 1 and 1.0; booleans remain distinct from numbers even in arrays and objects). Other positional values fill the Tool's parameters in schema order, as in a Python call (`tools.read("a.pdf")` means `path`; written so in the 2026-10-26 eval): the client sends them as `positional`, and `ProgrammaticTools.call` maps them after resolving the name, refusing more values than parameters and a parameter given by position and by name with different values. The routing name is positional-only, so a Tool's own `name` or `arguments` fields do not collide with the client.
- A successful call returns the Tool envelope's `data`, decoded as Python data. Decoded objects are `dict` subclasses whose missing key raises a `KeyError` naming the keys the result has, so a guessed key corrects itself from the traceback. A failure raises `ToolError`, importable from `vbot_tools`, with `tool`, `code`, `message` and the complete `result` envelope. Catching it does not remove the failure from the outer execution's failure count and bounded failure summary.
- User decision 2026-12-13: a Tool called from Python returns the requested data before any shortening for Model Context. The owning handler selects it via `context.programmatic`. Keep explicit ranges, filters, the source's actual retention and access limits, and the Tool's semantics (such as a terminal viewport). A direct call, including through `call_tool`, still receives the Model view. For example, `tools.read` returns the requested text without line numbers, while a shell result's `output` contains no head/tail omission marker. Scripts can parse either directly. The program's own selected output is bounded separately (Output and recovery).
- Inputs must serialize as finite JSON. Values with one obvious JSON form convert silently: an `os.PathLike` to its path string, a set to a list, a `date`, `time` or `datetime` to ISO 8601. The client refuses any other unserializable value (such as `bytes` or NaN) or an oversized request before sending it. Calls from ordinary Python threads have independent connections, while Chat's child batch still enforces Tool concurrency limits and serial barriers.
- MCP Tools return the complete preserved protocol payload, including content blocks and any `structuredContent`, before the Model-facing preview and text-flattening step. Binary media still follows MCP's attachment preservation; this is not a promise to return the original base64 bytes. See `extensions/mcp.md`.
- Tool definitions still come from ordinary `load_tools` and MCP discovery. Calling `load_tools` inside Python does not mark its unprinted definitions as known by the Model. Explicit Skill activation and Project-context changes retain their normal context effects; hiding a child Result is not a way to suppress those effects.

The bridge permits at most 1,000 Tool calls per execution, 2 MiB per request and 32 MiB per response. `_programmatic_results.py` owns the host's response encoding and size limit. Count the entire UTF-8 envelope, including JSON escaping and the framing newline. Handlers can fail early when assembling a larger result. Chat checks the final envelope after hooks and masking, before emitting the result and recording the child in History. The bridge checks the wire bytes again. A result over the bound raises `ToolError` with `code_result_too_large` after the Tool ran. Recursive `code_mode` calls are refused. An outer `call_tool` may dispatch Python; the host-authored `parent_tool_name` distinguishes that transport from recursion. The bridge never reconnects and replays an unanswered request: after a connection loss, whether a mutation ran is unknown.

## Authority and lifetime

The user chose the existing shell/process trust model for Python execution (2026-10-26, confirmed 2026-11-30). Before launch, `code_mode` checks `context.can_call("code_mode")`, the working directory and `python <script>` with the same command checker as the shell. The script path names the actual `program.py` the worker will run, in a fresh directory under the Session's Scratch `tmp` when available or the system temporary directory otherwise. The Tool creates the script after admission. Once admitted, Python's own file, network and subprocess operations run with the host user's rights (`permissions.md` -> Requirements and honest limits). Calls through `vbot_tools` still pass the current Run's Tool checks.

An admitted call uses the shell environment with `PIP_REQUIRE_VIRTUALENV=1`. The child is vBot's own interpreter, and `sys.executable -m pip install` would otherwise write into the packaged runtime, whose verified inventory then fails the next update (`cli/application.md` -> Update operation). A virtual environment the program creates still accepts installs.

Nested calls keep the same Agent, Session, Run, Permission Boundary, grants and live denials. They pass normal Extension hooks, secret handling, result validation and persistence acknowledgement. Each child has its own invocation identity and its parent Tool-call id. The durable child declarations, Results and media remain visible in History, but the child messages are excluded from Provider requests, Compaction input and Recall content. The printed outer result is the Model-facing record. Persistence and projection details belong to Chat and Sessions, not the Python worker.

The process owner stops and drains its process tree and bridge requests on completion, failure, deadline or cancellation. Normal cleanup terminates daemon threads and subprocesses that are still running; if the operating system refuses termination, the result reports that termination could not be confirmed instead of waiting indefinitely. Stopping only this Tool ends the program like the deadline does and returns its result with status `stopped` and the output printed until then (the timeline shows it as cancelled, like a stopped `bash` call); a stop that arrives before launch returns `cancelled_by_user` with nothing run. Cancelling the Run propagates through normal Run cancellation. Completed child effects remain durable even when the parent fails or stops. There is no transaction rollback or automatic rerun of the program.

The bridge parses requests up to 64 KiB on the Event Loop. Larger requests and variable Tool replies use bounded workers. Cleanup terminates and closes the process tree in the same worker admission before draining the bridge and output.

## Output and recovery

The result reports the Python execution's status, selected stdout, stderr when present, and Tool failures. Only an execution that did not complete also reports its Tool-call count and, when known, its exit code, the facts its partial-effects note asks the Agent to weigh; a completed one leaves them out as noise. A successful Tool envelope alone does not imply that the Python program completed successfully: inspect its execution status. Error and timeout outcomes carry an explicit notice in the Tool display. Ordinary program failures point to stderr when present and mention earlier Tool calls only if any occurred; timeouts, stops and infrastructure failures after startup retain the full partial-effects warning. A completed program with neither stdout nor stderr has an informational `The program printed nothing.` notice. Truncation is stated in the note, without duplicate boolean fields in Model data; the WebUI and Timeline do not consume those fields. The source program and its output have normal input/output detail blocks.

Inline stdout keeps up to 64 KiB and stderr up to 16 KiB, preserving head and tail with an omission marker. When a Scratch Area is available, a capture file keeps stdout and stderr up to 8 MiB; shortened output and execution-infrastructure failures name and retain that file. Successful unshortened output drops its redundant capture best-effort; a deletion error never replaces the execution result. The file's own truncation is stated separately, so it is never presented as complete after reaching its cap. Read the saved output instead of rerunning a program that already produced effects. A script that catches Tool errors still reports up to 20 distinct `(tool, code)` summaries with a first-example message of at most 300 characters; repeated pairs add a count. The total `tool_failure_count` appears only when failures are omitted from those summaries (including their counts). After process start, capture and cleanup errors preserve stdout, stderr, child-call outcomes and any known exit code. `execution_error` names the failed operation; even an exit code of zero can accompany failed cleanup. Ordinary exceptions are recorded as failed execution infrastructure, while Run cancellation remains cancellation and propagates. Output capture can be incomplete after a failed read/write or forced pipe close; a retained file is the available capture, not a promise of complete output.

## Usage examples

These examples illustrate the client contract; choose Tools from the actual Session's definitions. A normal loop filters results before printing:

```python
from vbot_tools import tools

matches = []
for path in ["a.txt", "b.txt"]:
    result = tools.read(path=path)
    if "TODO" in result["content"]:
        matches.append(path)
print(matches)
```

A dynamically selected Tool uses the same arguments, with Python-only objects converted before the call:

```python
from pathlib import Path
from vbot_tools import tools

name = "read"
arguments = {"path": str(Path("notes.txt"))}
print(tools.call(name, arguments)["content"])
```

Catch a Tool failure only when the program has a deliberate continuation; this example reports it without replaying it:

```python
from vbot_tools import ToolError, tools

try:
    print(tools.read(path="notes.txt")["content"])
except ToolError as error:
    print({"tool": error.tool, "code": error.code, "message": error.message})
```

## Agent-facing text

This file owns the rationale for the definition and execution-specific results/errors in `execute_code.py`, `_code_process.py` and `_code_worker.py`. Shared Tool refusals and validation text remain in `tools/agent-facing-text.md`. The import and decoded-result guidance is supported by Hermes' documented production failure classes in its `code_execution_tool.py::_FAILURE_HINT_RULES` (source inspected 2026-10-26): wrong imports, treating result dictionaries as strings and absent interpreter packages. Other rows describe the contract's concrete first-use or recovery requirement, not a measured vBot Model failure.

| Text | Reason |
|---|---|
| `Permission Rules changed while Python was prepared. Call it again.` | The interpreter environment must be prepared again under the current Rules before starting. |
| `Call multiple Tools from Python, process their results, and feed them into further Tool calls in one step.` | Leads with Tool orchestration rather than generic Python execution; in 255 real Sessions (inspected 2026-12-07), `execute_code` with `Run Python ...` was used without `vbot_tools` in 97.6% of calls. |
| `Intermediate Tool results stay out of context; only what you print enters the conversation.` | Explains the context-saving purpose instead of reading merely as a `print()` mechanics reminder. |
| `Run, chain, and process multiple Tool calls in Python, printing only a summary to save context.` | Gives the On-demand Tool list the concrete batching/context-saving trigger; the earlier `Combine Tool calls with Python.` was loaded 0 of 210 times in real Sessions (2026-12-07). |
| Block `Use code_mode to save context and round trips ...` | Balances `core:tools`'s direct-parallel-call rule in the System Prompt so Agents know when programmatic orchestration wins, even while `code_mode` is On-demand. |
| Block `For a few calls whose full results you need, call those Tools directly.` | Prevents wrapping 1-2 small direct calls in Python overhead. |
| Block `For shell commands or plain Python without Tool calls, use <shell> instead.` | Stops Agents from using `code_mode` as a shell/Python runner (97.6% of prior calls were plain Python/`subprocess`); emitted only when `context.tool_available("bash")` is true. |
| `Python source.` | Fixes the language of `code`; a shell command or JSON argument object is not executable source here. |
| `Import from vbot_tools import tools and call any allowed Tool as ...; tools is thread-safe, so concurrent.futures.ThreadPoolExecutor runs calls in parallel.` | Supplies the first-call pattern and makes concurrent Tool execution discoverable via standard Python (0 of 255 prior calls used threading). |
| `Each call returns a dictionary (text under content or output); failures raise vbot_tools.ToolError.` | Prevents double JSON parsing and treating an error envelope as successful loop data. The Model sees a result's text body without its field name, so both eval Models (2026-10-26) spent a first call on `print(type(r))`; naming `content`/`output` removes that probe. |
| `Only the standard library and local modules are available.` | Agents imported pypdf or pandas, or ran `pip install` through the bundled interpreter (eval 2026-10-26). The child exposes the working directory for project-local imports. |
| `You receive the requested data before it is shortened for the conversation.` | The Agent can parse the requested output in Python without guessing where a preview ends, repeating the command, or fetching a separate log. A shell marker in a successful JSON response broke parsing in the 2026-12-13 review. |
| `tools.read returns text without line numbers.` | A script following the direct Tool definition would strip actual file content. Changes to `parameters.code` are announced so existing Sessions learn the Python result contract. |
| `Results over 32 MiB raise ToolError after the Tool ran.` | Lets scripts request a smaller range and prevents treating a size failure as proof that a mutation did not run. |
| `MCP results keep content blocks and structuredContent.` | Prevents assuming the Model's flattened MCP text or a bare `structuredContent` value is the whole Python result. |
| `Each call starts fresh in the working directory and stops after 300 seconds.` | Prevents relying on a previous call's variables, an implicit temporary working directory or an unbounded execution. |
| `Nothing was run: code_mode cannot call itself.` | Identifies recursion as a pre-execution refusal instead of letting nested interpreters consume capacity indefinitely. |
| `Continue in this Python program.` | Names the available continuation after a recursive-call refusal. |
| `Nothing was run: code_mode is not allowed in this Run.` | Explains a live Run-level revocation of `code_mode` before child spawn. |
| `Nothing was run: code_mode needs an active conversation Run.` | Explains why an invocation without Run-bound dispatch cannot execute. |
| `Nothing was run: Python could not compile the program. Fix the error in stderr.` | Replaces the partial-effects note for a syntax error, which otherwise sent Agents to inspect effects of a program that never started. |
| `Nothing was run: the user stopped this Python execution before it started.` | States that a stop before launch left nothing to inspect. |
| `The user stopped this Python execution.` | Identifies the user-requested stop instead of reporting a program defect; the `stopped` result keeps the output printed until then for the inspection the next sentences ask for. |
| `Earlier Tool calls and Python changes remain applied.` | Prevents treating cancellation, a timeout or an infrastructure failure after startup as rollback. Ordinary script errors no longer trigger a blanket inspection request (review 2026-11-11). |
| `Inspect their outcomes before repeating any changes.` | Gives the safe next step after interruption or infrastructure failure; omitted for an ordinary program error to avoid extra checks after read-only scripts. |
| `Output was shortened.` | Makes omitted output observable instead of presenting the retained head and tail as complete. |
| `The program already ran; do not repeat its effects.` | Prevents rerunning a mutating script merely to recover omitted output. |
| `Read output_file for the captured output.` | Gives the recovery path when a capture file exists. |
| `The captured output file reached its size limit and is incomplete.` | Prevents the file recovery path from implying unlimited retention. |
| `Python reached its 300-second time limit.` | Names the execution deadline as the cause of a stop. |
| `Python execution did not finish cleanly.` | A successful Python exit can be followed by failed capture or cleanup; it must not be called a program failure. |
| `execution_error`: the failed phase, such as `Writing the captured output file failed: <error>`, `Stopping the Python process tree failed: <error>` or `Closing the captured output file failed: <error>` | Keeps the actual operation and diagnostic beside retained output, instead of discarding results or claiming every kind of cleanup is unconfirmed. |
| `Read output_file for the output captured before the failure.` | Offers surviving evidence without suggesting replay or promising that an interrupted capture is complete. |
| `Remaining output capture may be incomplete.` | A failed process-tree shutdown forces pipe closure; already retained data survives, but remaining bytes cannot be promised. |
| `Nothing was run: Python could not be started.` | Distinguishes a missing worker startup acknowledgement from a program failure. The review on 2026-11-11 reported repeated retries after a native Server host was launched instead of CPython. |
| `Nothing was run: Python startup reached its 300-second time limit.` | A deadline before startup acknowledgement proves the submitted program never started, rather than implying partial program effects. |
| `Repeating this call will not fix the startup failure.` | Prevents retrying identical source when the interpreter/worker startup failed. |
| `Use <shell> for Python-only work, or call the Tools directly.` / `Call the Tools directly.` | Gives recovery without implying that the private `vbot_tools` client exists in shell-launched scripts; names the platform's shell Tool only when `context.can_call("bash")` is true. |
| `The Python program failed.` | Distinguishes a script failure from a Tool admission refusal. |
| `See stderr for the error.` | Points to the diagnostic already returned instead of asking for extra inspection calls. Only present when stderr exists. |
| `The Python program exited with a non-zero exit code.` | Reports `SystemExit(n)` without directing the Agent to an absent stderr field. |
| `Earlier Tool calls remain applied.` | Reports lack of rollback only when the failed program actually called Tools, without prescribing unnecessary checks. |
| `The program printed nothing.` | Makes a silent successful program explicit, including a final expression that Python does not print automatically. |
| `Nothing was run: code contains an unpaired Unicode surrogate.` | Refuses unencodable source before preparation, rather than returning an infrastructure error with unknown effects. |
| `Replace it with a valid character or write it as a Python escape sequence.` | Gives a source correction that preserves the intended character value without rewriting the payload. |
| `Nothing was sent: Tool arguments must be finite JSON data within 2 MiB.` | States that serialization or size failure happened before remote effects. |
| `Convert unsupported values or reduce the input.` | Gives the correction for Python-only objects or an oversized request. |
| `Nothing was sent: the Python Tool bridge is unavailable.` | Distinguishes a connection failure before sending from an unknown outcome after sending. |
| `The Tool connection ended without a usable result.` | Reports lost response evidence without claiming success or refusal. |
| `Whether the call took effect is unknown.` | Prevents interpreting a disconnected mutation as unapplied. |
| `Check its state before repeating a change.` | Gives the recovery step for an unanswered Tool call. |
| `The Tool ran, but its result exceeds the Python bridge's 32 MiB limit.` | Makes clear that a large response fails after execution, not before effects. |
| `Request a smaller page or range.` | Gives the next request shape for an oversized result. |
| `Check the current state before repeating a call that changes anything.` | Keeps the size-recovery advice from blindly replaying a mutation. |
| `A Tool call needs its name and arguments.` | Explains a malformed bridge message before dispatch. |
| `Tool arguments must be a Python dictionary.` | Names the required argument representation before dispatch. |
| `The Python execution has ended.` | Prevents a late request from appearing to have executed after its parent finished. |
| `The Python execution reached its ... Tool-call limit.` | Identifies the admission bound reached by a loop; further child calls did not run. |
| `The Python execution ended while this Tool call was unfinished.` | Preserves an unfinished child's outcome when parent cleanup cancels it. |
| `Nothing was sent: <name> received <key> twice with different values, in the dictionary and as a keyword. Pass it once.` | Refuses two contradictory values before either can be silently selected. |
| `Nothing was sent: <name> received <n> positional values, but its parameters are ...` | Names the parameters a surplus value could not fill and the keyword form that works. |
| `Nothing was sent: <name> received <parameter> twice with different values, by position and by name. Pass it once.` | Refuses a contradictory call instead of picking one value. |
| `'<key>' is not in this Tool result. Its keys: ...` | Lets a program that guessed a `data` key (no Tool definition documents `data`) correct it from the traceback instead of an exploratory call. |

## Verification

`tests/core/tools/test_execute_code.py` covers Tool admission, unchanged source, shared Permission Rules/environment, partial output and per-Tool versus Run cancellation. `tests/core/tools/test_code_process.py` covers the real child/client boundary, threaded calls, keyed result data, `__main__` script semantics with real spawned process pools (Tool data and errors), startup acknowledgement and launch failures, compile failures, closed output streams, grouped bounded failures, keyword collisions, positional values and JSON forms, finite-JSON inputs, bounded capture, no replay, process-tree cleanup on stop and cancellation, and the hard deadline. `tests/core/chat/test_programmatic_tools.py` covers positional values in schema order, inherited authority, hooks, durable payload acknowledgement, context exclusion, serial barriers and cancellation. MCP payload preservation is covered by its existing content tests; projection ownership and tests are linked from `tools/registry-dispatch.md`.
