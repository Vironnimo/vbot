param($__vbotRequestInput, [int]$__vbotNotRun)

# The runner. The command runs unchanged as its own script (AddScript without a
# local scope) in a fresh runspace, followed by Out-Default and a status reader.
# The original ConsoleHost is delegated through the public PSHost interface;
# the outer runspace owns the runner and can still finish after the command
# changes its language mode. InitialSessionState supplies the normal defaults,
# with ConsoleHost's PROFILE copied explicitly. Runspace.Open happens after the
# request applies the environment and workdir. The pipeline exposes control-flow
# exceptions; a terminating error is formatted in the command's own runspace.
#
# The exit code follows the contract in _powershell.py. It starts from the
# success the command's last statement left ($?), which the reader records at the
# end of the pipeline, or in its clean block when the command's own clean block
# ran statements after its end block. A native program's or a script's code
# replaces 1, or 0 for a call of a function, script block or script, only when
# the runtime shows that it decided that status. The host observes native starts
# and completions directly, including CommandInfo and debugger-hidden calls.
# A command-lookup hook covers external scripts and their aliases. Both capture
# the call stack, $LASTEXITCODE and newest $Error entry before execution; native
# completion records the resulting code. The code counts when execution changed
# $LASTEXITCODE, no unrelated error followed, and its statement ends every frame up to
# the command's last statement. $walk checks the frames from the innermost one
# out, and $climb checks one statement's way up to its frame's root: no later
# statement in its block except a bare return or an exit, no later named block
# that runs statements, no finally block after it, and no loop it does not end on
# every pass. A program in the command's own last statement skips the walk.
#
# Prepare also finds the command's assignments to read-only or constant variables
# (VBotUnwritableVariables, compiled with the host), such as `$home = ...`,
# `foreach ($home in ...)`, `param($home)` or `Set-Variable HOME ...`.
# Each fails only where it runs, and the command goes on with the variable's old
# value and could act on the user's profile. Every such target becomes a parse
# error at the variable with PowerShell's own message, so nothing runs. Whether a
# variable is read-only comes from the command's runspace. One without AllScope,
# such as $Error, fails only in the command's own scope: a function or script
# block assigns a local one. A check that fails itself refuses nothing.
& {
    $state = @{ Host = [VBotPowerShellHost]::new($Host); Profile = $PROFILE }
    $state.Fail = Get-Command Microsoft.PowerShell.Utility\Write-Error -CommandType Cmdlet
    $state.OutDefault = [System.Management.Automation.CmdletInfo]::new(
        'Out-Default', [VBotObservedOutDefault])
    $state.Settings = [System.Management.Automation.PSInvocationSettings]@{
        ExposeFlowControlExceptions = $true
    }
    $reader = '[System.Diagnostics.DebuggerHidden()] param($state) ' +
        'begin { $PSDefaultParameterValues = @{} } ' +
        # Recording $? changes it. Restore a failure without output or an $Error
        # entry so the command's clean block observes the original status. The
        # bound cmdlet cannot be replaced by a user function or disabled autoload.
        # Only its local scope clears defaults, preventing helper side effects.
        'end { $state.Ended = $?; if (-not $state.Ended) { & $state.Fail "" -ErrorAction Ignore } }'
    if ([enum]::IsDefined([System.Management.Automation.Language.TokenKind], 'Clean')) {
        $reader += ' clean { $state.Cleaned = $?; $state.CleanRan = $true; ' +
            '$state.CleanExit = $state.Variables.GetValue(''global:LASTEXITCODE'') }'
        $state.ReaderCleans = $true
    }
    $state.Prepare = {
        param($text)
        foreach ($name in 'Ended', 'Cleaned', 'CleanExit', 'CleanRan') {
            $state[$name] = $null
        }
        if ($state.Pipeline) { $state.Pipeline.Dispose(); $state.Runspace.Dispose() }
        $state.Host.ExitCode = $null
        $state.Host.Record = $null
        $state.Host.NativeExit = $null
        $initial = [System.Management.Automation.Runspaces.InitialSessionState]::CreateDefault2()
        $initial.LanguageMode = $ExecutionContext.SessionState.LanguageMode
        $state.Runspace = [runspacefactory]::CreateRunspace($state.Host, $initial)
        $state.Runspace.Open()
        $state.Host.CommandRunspace = $state.Runspace
        $state.Variables = $state.Runspace.SessionStateProxy.PSVariable
        $state.Variables.Set('PROFILE', $state.Profile)
        if ($__vbotSshFrame -and $PSVersionTable.PSVersion.Major -le 5) {
            $state.Variables.Set('ProgressPreference', 'SilentlyContinue')
        }
        $state.Errors = $state.Variables.GetValue('Error')
        $state.Host.Variables = $state.Variables
        $state.Host.Errors = $state.Errors
        # The guarded file cmdlets take the place of PowerShell's own.
        try {
            $guards = [PowerShell]::Create()
            $guards.Runspace = $state.Runspace
            # Load both first. Autoloading Utility later would shadow guarded Out-File.
            $modules = [string[]]@(
                [IO.Path]::Combine($PSHOME, 'Modules', 'Microsoft.PowerShell.Management')
                [IO.Path]::Combine($PSHOME, 'Modules', 'Microsoft.PowerShell.Utility')
            )
            $null = $guards.AddCommand('Microsoft.PowerShell.Core\Import-Module').AddParameter(
                'Name', $modules).AddStatement().AddCommand(
                'Microsoft.PowerShell.Core\Import-Module').AddParameter(
                'Assembly', [VBotGuard].Assembly).Invoke()
            if ($guards.HadErrors) { return $false }
        } catch { return $false }
        finally { if ($null -ne $guards) { $guards.Dispose() } }
        $state.Errors.Clear()
        $state.Pipeline = [PowerShell]::Create()
        $state.Pipeline.Runspace = $state.Runspace
        # ConsoleHost supplies an empty input stream only when the outer script
        # refers to $input. An empty upstream stage gives the command pipeline
        # the same distinction between no input and a standalone invocation.
        $syntaxErrors = $null
        $ast = [System.Management.Automation.Language.Parser]::ParseInput(
            $text, [ref]$null, [ref]$syntaxErrors)
        [System.Management.Automation.Language.ParseError[]]$state.Refused = if ($syntaxErrors) { $syntaxErrors } else {
            [System.Management.Automation.Language.ParseError[]]@(
                try { [VBotUnwritableVariables]::Find($ast, $state.Runspace.SessionStateProxy) } catch {}
                try { [VBotUnassignedVariables]::Find($ast, $state.Variables) } catch {})
        }
        $usesInput = $ast.Find({
            param($node)
            $node -is [System.Management.Automation.Language.VariableExpressionAst] -and
                $node.VariablePath.IsVariable -and
                ($node.VariablePath.UserPath -split ':', 2)[-1] -eq 'input'
        }, $false)
        if ($usesInput) {
            $null = $state.Pipeline.AddScript(
                '[System.Diagnostics.DebuggerHidden()] param() begin {}', $true)
        }
        $null = $state.Pipeline.AddScript($text, $false)
        $commands = $state.Pipeline.Commands.Commands
        $commands[$commands.Count - 1].MergeMyResults('Error', 'Output')
        $null = $state.Pipeline.AddCommand($state.OutDefault)
        $null = $state.Pipeline.AddScript($reader, $true).AddArgument($state)
        $state.Runspace.SessionStateProxy.InvokeCommand.PostCommandLookupAction =
            $state.Host.LookupHook
        return $true
    }.GetNewClosure()
    $climb = {
        [System.Diagnostics.DebuggerHidden()] param($node, $root, $direct)
        $leaves = {
            [System.Diagnostics.DebuggerHidden()] param($ast)
            $ast -is [System.Management.Automation.Language.BreakStatementAst] -or
                $ast -is [System.Management.Automation.Language.ContinueStatementAst] -or
                $ast -is [System.Management.Automation.Language.ReturnStatementAst] -or
                $ast -is [System.Management.Automation.Language.ExitStatementAst] -or
                $ast -is [System.Management.Automation.Language.ThrowStatementAst]
        }
        $conditional = $false
        $leaving = $false
        while (-not [object]::ReferenceEquals($node.Parent, $root)) {
            $parent = $node.Parent
            if ($leaving -and
                $parent -isnot [System.Management.Automation.Language.TryStatementAst] -and
                $parent -isnot [System.Management.Automation.Language.NamedBlockAst]) {
                $node = $parent
                continue
            }
            if ($parent -is [System.Management.Automation.Language.StatementBlockAst] -or
                $parent -is [System.Management.Automation.Language.NamedBlockAst]) {
                $after = $false
                foreach ($statement in $parent.Statements) {
                    if ($leaving) { break }
                    if ([object]::ReferenceEquals($statement, $node)) { $after = $true }
                    elseif ($after) {
                        $type = $statement.GetType().Name
                        $leaving = $type -eq 'ExitStatementAst' -or
                            ($type -eq 'ReturnStatementAst' -and -not $statement.Pipeline)
                        if (-not $leaving) { return $false }
                        # The return skips later statements, but finally and clean still run.
                        break
                    } elseif ($statement.Find($leaves, $false)) { $conditional = $true }
                }
                if ($parent -is [System.Management.Automation.Language.NamedBlockAst]) {
                    $kind = "$($parent.BlockKind)"
                    $blocks = $parent.Parent
                    $clean = $blocks.PSObject.Properties['CleanBlock']
                    $later = @(if ($clean) { $clean.Value })
                    if ($kind -eq 'Begin') { $later += $blocks.ProcessBlock, $blocks.EndBlock }
                    elseif ($kind -eq 'Process' -and -not $conditional) {
                        $later += $blocks.EndBlock
                    }
                    elseif ($kind -eq 'Clean') { $later = @() }
                    elseif ($kind -ne 'End') { return $false }
                    foreach ($block in $later) {
                        if ($block -and $block.Statements.Count) { return $false }
                    }
                }
            } elseif ($parent -is [System.Management.Automation.Language.IfStatementAst]) {
                if ($node -isnot [System.Management.Automation.Language.StatementBlockAst]) {
                    return $false
                }
                $conditional = $true
            } elseif ($parent -is [System.Management.Automation.Language.LoopStatementAst]) {
                if ($conditional -or -not [object]::ReferenceEquals($node, $parent.Body)) {
                    return $false
                }
                $conditional = $true
            } elseif ($parent -is [System.Management.Automation.Language.TryStatementAst]) {
                if (-not [object]::ReferenceEquals($node, $parent.Finally) -and $parent.Finally -and
                    $parent.Finally.Statements.Count) { return $false }
            } elseif ($parent -is [System.Management.Automation.Language.CatchClauseAst]) {
                $conditional = $true
            } elseif ($parent -is [System.Management.Automation.Language.AssignmentStatementAst]) {
                if (-not [object]::ReferenceEquals($node, $parent.Right)) { return $false }
            } elseif ($parent -is [System.Management.Automation.Language.ParenExpressionAst] -or
                $parent -is [System.Management.Automation.Language.ArrayExpressionAst] -or
                $parent -is [System.Management.Automation.Language.SubExpressionAst] -or
                $parent -is [System.Management.Automation.Language.CommandExpressionAst] -or
                $parent -is [System.Management.Automation.Language.PipelineAst] -or
                $parent -is [System.Management.Automation.Language.ReturnStatementAst]) {
                # A returned expression executes unchanged; its native status
                # survives the return just as its output does.
            } elseif ($parent.GetType().FullName -eq
                'System.Management.Automation.Language.PipelineChainAst') {
                # A function can succeed after a native failure in its own frame.
                # Only its own failed pipeline can show that && skipped the right side.
                if ([object]::ReferenceEquals($node, $parent.LhsPipelineChain) -and
                    (-not $direct -or "$($parent.Operator)" -ne 'AndAnd')) { return $false }
            } else { return $false }
            $node = $parent
        }
        $true
    }
    $walk = {
        [System.Diagnostics.DebuggerHidden()] param($frames, $position)
        $last = $frames.Count - 1
        for ($index = 0; $index -le $last; $index++) {
            $invocation = $frames[$index].InvocationInfo
            $root = $invocation.MyCommand.ScriptBlock.Ast
            if ($root -is [System.Management.Automation.Language.FunctionDefinitionAst]) {
                $root = $root.Body
            }
            if ($root -isnot [System.Management.Automation.Language.ScriptBlockAst]) { return -1 }
            if ($index -eq 0) {
                $node = $null
                foreach ($node in $root.FindAll({
                    [System.Diagnostics.DebuggerHidden()] param($ast)
                    $ast.Extent.StartOffset -le $position.StartOffset -and
                        $ast.Extent.EndOffset -ge $position.EndOffset -and
                        $ast -is [System.Management.Automation.Language.StatementAst] -and
                        $ast -isnot [System.Management.Automation.Language.CommandBaseAst]
                }, $true)) {}
            } else {
                $call = $frames[$index - 1].InvocationInfo
                $node = $root.Find({
                    [System.Diagnostics.DebuggerHidden()] param($ast)
                    $ast.Extent.StartLineNumber -eq $call.ScriptLineNumber -and
                        $ast.Extent.StartColumnNumber -eq $call.OffsetInLine -and
                        $ast -is [System.Management.Automation.Language.CommandAst]
                }, $true)
                if ($node) { $node = $node.Parent }
            }
            if (-not $node -or -not (& $climb $node $root ($index -eq 0))) { return -1 }
            if ($index -lt $last) {
                $kind = $invocation.MyCommand
                if (-not ($kind -is [System.Management.Automation.FunctionInfo] -or
                    $kind -is [System.Management.Automation.ExternalScriptInfo] -or
                    $kind -is [System.Management.Automation.ScriptInfo]) -or
                    $invocation.PipelinePosition -ne $invocation.PipelineLength) { return -1 }
            }
        }
        $last
    }.GetNewClosure()
    $decide = {
        [System.Diagnostics.DebuggerHidden()] param($caught)
        $lastExit = $state.Variables.GetValue('global:LASTEXITCODE')
        if ($caught) {
            $exception = $caught.Exception
            if ($exception -is [System.Management.Automation.MethodInvocationException] -and
                $exception.InnerException) { $exception = $exception.InnerException }
            if ($exception -is [System.Management.Automation.ActionPreferenceStopException]) {
                $cause = $exception.ErrorRecord.Exception
                # Older PowerShell 7 releases lack this exception type.
                if ($cause -and $cause.GetType().FullName -eq
                    'System.Management.Automation.NativeCommandExitException') {
                    return $cause.ExitCode
                }
            }
            if ($exception -isnot [System.Management.Automation.LoopFlowException]) {
                return 1
            }
            return $(if ($state.Cleaned -eq $false) { 1 } else { 0 })
        }
        if ($null -eq $state.Ended -or
            ($state.CleanRan -and -not [object]::ReferenceEquals($lastExit, $state.CleanExit))) {
            return $(if ($lastExit -is [int]) { $lastExit } else { 0 })
        }
        # An error in the command's clean block ends the pipeline before the reader's.
        if ($state.ReaderCleans -and -not $state.CleanRan) { return 1 }
        $code = 1
        try {
            $succeeded = $state.Ended
            if ($state.CleanRan) { $succeeded = $state.Cleaned }
            if ($succeeded) { $code = 0 }
            $record = $state.Host.Record
            if ($record -and $lastExit -is [int] -and $lastExit -ne 0 -and
                -not [object]::ReferenceEquals($lastExit, $record[2]) -and
                -not ($state.Errors.Count -and
                    -not [object]::ReferenceEquals($state.Errors[0], $record[3]) -and
                    -not ($state.Errors[0].Exception.GetType().FullName -eq
                        'System.Management.Automation.NativeCommandExitException' -and
                        $state.Errors[0].Exception.ExitCode -eq $state.Host.NativeExit))) {
                $frames = $record[0]
                $position = $record[1]
                $depth = $null
                if ($frames.Count -eq 1) {
                    $root = $frames[0].InvocationInfo.MyCommand.ScriptBlock.Ast
                    $statements = $root.EndBlock.Statements
                    $statement = if ($statements.Count) { $statements[$statements.Count - 1] }
                    $clean = $root.PSObject.Properties['CleanBlock']
                    if ($statement -is [System.Management.Automation.Language.PipelineAst] -and
                        -not ($clean -and $clean.Value)) {
                        foreach ($ast in @($statement) + $statement.PipelineElements) {
                            if ($ast.Extent.StartOffset -eq $position.StartOffset -and
                                $ast.Extent.EndOffset -eq $position.EndOffset) { $depth = 0 }
                        }
                    }
                }
                if ($null -eq $depth) { $depth = & $walk $frames $position }
                if ($depth -ge 1 -or ($depth -eq 0 -and -not $succeeded)) { $code = $lastExit }
            }
        } catch {}
        $code
    }.GetNewClosure()
    $state.Finish = {
        [System.Diagnostics.DebuggerHidden()] param($caught)
        if ($caught) {
            $exception = $caught.Exception
            if ($exception -is [System.Management.Automation.MethodInvocationException] -and
                $exception.InnerException) { $exception = $exception.InnerException }
            if ($exception -is [System.Management.Automation.RuntimeException]) {
                # A terminating error escapes Invoke. Format its original record
                # in the command's runspace, with its ErrorView and type data.
                # ConsoleHost resolves Out-Default again for such an error, so a
                # user override must apply here too (unlike the initial pipeline).
                $formatter = [PowerShell]::Create()
                $formatter.Runspace = $state.Runspace
                $null = $formatter.AddCommand('Out-Default')
                $null = $formatter.Invoke(@($exception.ErrorRecord))
                $formatter.Dispose()
            }
        }
        $state.Observer.Finish(-not $caught -or
            $exception -is [System.Management.Automation.FlowControlException])
        if ($null -ne $state.Host.ExitCode) {
            exit $state.Host.ExitCode
        }
        exit (& $decide $caught)
    }.GetNewClosure()
    $state.WarmUp = {
        [System.Diagnostics.DebuggerHidden()] param()
        $record = $state.Host.Record
        if ($record) { $null = & $walk $record[0] $record[1] }
        $null = & $decide $null
    }.GetNewClosure()
    $state.Run = {
        [System.Diagnostics.DebuggerHidden()] param()
        $runner = [AppDomain]::CurrentDomain.GetData('vBot.PowerShell')
        try {
            $runner.Host.WatchFileErrors($true)
            try { $null = $runner.Pipeline.Invoke($null, $runner.Settings) }
            finally { $runner.Host.WatchFileErrors($false) }
        } catch {
            & $runner.Finish $_
        }
        & $runner.Finish $null
    }
    [AppDomain]::CurrentDomain.SetData('vBot.PowerShell', $state)
}

# A shell started ahead of its command waits in Windows' system directory
# (_command_launch.py). While it waits it pays the first use of what follows:
# type lookups, the parser, PowerShell's utility and file cmdlets, formatting, the
# runner with an empty command and its walk through a call stack, removing
# variables, and moving back and forth, which leaves the location history as the
# shell started. A shell started for its command skips it, since the request is
# already there. None of it writes output or leaves a variable; an error it
# records is cleared before the command runs.
if (-not $__vbotSshFrame -and [Environment]::CurrentDirectory -eq [Environment]::SystemDirectory) {
    & {
        try {
            $null = [Convert]::FromBase64String('LA=='), [NullString]::Value
            $null = [System.Management.Automation.Language.Parser]::ParseInput(
                '"$a" | % { $_ }', [ref]$null, [ref]$null)
            Import-Module -ErrorAction Stop -Name (
                'Microsoft.PowerShell.Utility', 'Microsoft.PowerShell.Management')
            $null = [pscustomobject]@{ Name = 1 } | Out-String
            $runner = [AppDomain]::CurrentDomain.GetData('vBot.PowerShell')
            if (-not (& $runner.Prepare "[AppDomain]::CurrentDomain.GetData('vBot.PowerShell').Host.RecordCommand()")) { return }
            $null = $runner.Pipeline.Invoke($null, $runner.Settings)
            $ExecutionContext.InvokeCommand.PostCommandLookupAction = $null
            & $runner.WarmUp
            $ExecutionContext.SessionState.InvokeProvider.Item.Remove(
                'Variable:\__vbotWarm*', $false)
            Set-Location - -ErrorAction Stop
            Set-Location -LiteralPath ([Environment]::CurrentDirectory) -ErrorAction Stop
        } catch {}
    }
}

# Wait for the request, then apply it: the environment layer, then the location of
# PowerShell and of the process, unless the shell started there. [NullString]::Value
# removes a variable, since PowerShell passes $null to a string parameter as ''.
# A shell that waited elsewhere first undoes its move there, back to where
# PowerShell opened, so the move to the workdir leaves the location history of a
# shell started in it; the drive it waited on returns to its root. Either failure
# exits with the request's not-run code, or the code after it, and prints nothing.
$__vbotRequest = @($__vbotRequestInput)
try {
    if (-not [regex]::IsMatch($__vbotRequest[0], '^[0-9]{9}$')) { throw 'no not-run code' }
    $__vbotNotRun = [int]$__vbotRequest[0]
    if ($__vbotRequest.Count -lt 5) { throw 'ended early' }
    $__vbotReceipt = $null
    if ($__vbotRequest[-1] -cmatch '^@Local\\vBot-shell-[0-9a-f]{32}$') {
        $__vbotReceipt = $__vbotRequest[-1].Substring(1)
    } elseif ($__vbotRequest[-1] -ne '.') { throw 'ended early' }
    $__vbotUtf8 = [System.Text.UTF8Encoding]::new($false, $true)
    $__vbotWorkdir = $__vbotUtf8.GetString([Convert]::FromBase64String($__vbotRequest[1]))
    $__vbotCommand = $__vbotUtf8.GetString([Convert]::FromBase64String($__vbotRequest[2]))
    [VBotGuard]::Protect($__vbotUtf8.GetString(
        [Convert]::FromBase64String($__vbotRequest[3])).Split(
        [char]10, [StringSplitOptions]::RemoveEmptyEntries))
    for ($__vbotIndex = 4; $__vbotIndex -lt $__vbotRequest.Count - 1; $__vbotIndex++) {
        $__vbotPair = $__vbotRequest[$__vbotIndex].Split(' ')
        $__vbotValue = if ($__vbotPair.Count -gt 1) {
            $__vbotUtf8.GetString([Convert]::FromBase64String($__vbotPair[1]))
        } else { [NullString]::Value }
        [Environment]::SetEnvironmentVariable(
            $__vbotUtf8.GetString([Convert]::FromBase64String($__vbotPair[0])), $__vbotValue)
    }
} catch {
    if ($__vbotSshFrame) { Write-Output ($__vbotSshFrame + '0') }
    exit $__vbotNotRun
}
if ($PWD.ProviderPath -ne $__vbotWorkdir) {
    try {
        $__vbotDrive = $PWD.Drive
        try { Set-Location - -ErrorAction Stop } catch {}
        Set-Location -LiteralPath $__vbotWorkdir -ErrorAction Stop
        [Environment]::CurrentDirectory = $__vbotWorkdir
        if ($__vbotDrive -and $PWD.Drive -ne $__vbotDrive) { $__vbotDrive.CurrentLocation = '' }
    } catch {
        if ($__vbotSshFrame) { Write-Output ($__vbotSshFrame + '1') }
        exit ($__vbotNotRun + 1)
    }
}
# Confirm preparation only once the guarded cmdlets are available. Syntax and
# variable errors still use PowerShell's own diagnostic after this receipt.
if (-not (& ([AppDomain]::CurrentDomain.GetData('vBot.PowerShell').Prepare) $__vbotCommand)) {
    if ($__vbotSshFrame) { Write-Output ($__vbotSshFrame + '3') }
    exit ($__vbotNotRun + 3)
}
if ($__vbotReceipt) {
    try {
        $__vbotEvent = [Threading.EventWaitHandle]::OpenExisting($__vbotReceipt)
        try { if (-not $__vbotEvent.Set()) { throw 'receipt failed' } }
        finally { $__vbotEvent.Dispose() }
    } catch { exit $__vbotNotRun }
}
if ($__vbotSshFrame) { Write-Output ($__vbotSshFrame + 'R') }

# The bootstrap's variables are removed before the command runs globally.
[AppDomain]::CurrentDomain.GetData('vBot.PowerShell').Observer = [VBotErrorObservation]::new(
    $PSVersionTable.PSVersion.Major, $__vbotReceipt, $__vbotSshFrame)
if ([AppDomain]::CurrentDomain.GetData('vBot.PowerShell').Refused.Count) {
    throw [System.Management.Automation.ParseException]::new(
        [AppDomain]::CurrentDomain.GetData('vBot.PowerShell').Refused)
}
$ExecutionContext.SessionState.InvokeProvider.Item.Remove('Variable:\__vbot*', $false)
$Error.Clear()
. ([AppDomain]::CurrentDomain.GetData('vBot.PowerShell').Run)
