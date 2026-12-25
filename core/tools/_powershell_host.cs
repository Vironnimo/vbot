using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Management.Automation;
using System.Management.Automation.Host;
using System.Management.Automation.Language;
using System.Management.Automation.Runspaces;
using System.Reflection;
using System.Runtime.ExceptionServices;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using Microsoft.Win32.SafeHandles;
using Microsoft.PowerShell.Commands;
// Observe only ErrorRecords marked for error display by the engine. Out-Default
// still receives each original object and native programs keep their console pipes.
public sealed class VBotErrorObservation {
    // A shell process serves one request, including its nested host formatters.
    // A warm shell has no observer until its request arrives.
    internal static VBotErrorObservation Current;
    static readonly PropertyInfo WriteStream = typeof(PSObject).GetProperty(
        "WriteStream", BindingFlags.Instance | BindingFlags.NonPublic);
    static readonly Type FormatEntry = typeof(PSObject).Assembly.GetType(
        "Microsoft.PowerShell.Commands.Internal.Format.FormatEntryData");
    static readonly Type RawTextEntry = typeof(PSObject).Assembly.GetType(
        "Microsoft.PowerShell.Commands.Internal.Format.RawTextFormatEntry");
    static readonly FieldInfo OutOfBand = FormatEntry == null ? null : FormatEntry.GetField("outOfBand");
    static readonly FieldInfo FormatStream = FormatEntry == null ? null : FormatEntry.GetField("writeStream");
    static readonly FieldInfo FormatInfo = FormatEntry == null ? null : FormatEntry.GetField("formatEntryInfo");
    readonly bool legacyNote;
    bool available, emitted, otherFormatter;
    readonly string receipt, sshFrame;
    public VBotErrorObservation(int version, string receipt, string sshFrame) {
        legacyNote = version == 5;
        available = legacyNote || (WriteStream != null && WriteStream.PropertyType.IsEnum &&
            Enum.IsDefined(WriteStream.PropertyType, "Error"));
        this.receipt = receipt;
        this.sshFrame = sshFrame;
        otherFormatter = FormatEntry == null;
        Current = this;
    }
    static bool MayContainFormattedError(object entry) {
        if (entry == null || entry.GetType() != FormatEntry) return false;
        if (OutOfBand != null && object.Equals(OutOfBand.GetValue(entry), false)) return false;
        var stream = FormatStream == null ? null : FormatStream.GetValue(entry);
        if (stream == null) return true;
        if (stream.ToString() == "Warning") return false;
        var info = FormatInfo == null ? null : FormatInfo.GetValue(entry);
        return !(stream.ToString() == "None" && info != null && info.GetType() == RawTextEntry);
    }
    public void Observe(PSObject value) {
        if (!available || emitted || value == null) return;
        try {
            var entry = value.BaseObject;
            var error = entry as ErrorRecord;
            if (error == null) {
                // A formatting cmdlet can turn both a displayed error and an
                // ordinary object into the very same formatting instruction.
                // In-band table rows, plain text and warnings remain identifiable.
                if (MayContainFormattedError(entry)) otherFormatter = true;
                return;
            }
            // Native stderr merged with 2>&1 travels as ErrorRecords even when
            // the native program succeeds. It has no PowerShell failure status.
            if (error.Exception is RemoteException && (error.FullyQualifiedErrorId == "NativeCommandError" ||
                error.FullyQualifiedErrorId == "NativeCommandErrorMessage")) return;
            if (legacyNote) {
                var flag = value.Properties["writeErrorStream"] as PSNoteProperty;
                if (flag == null || !object.Equals(flag.Value, true)) return;
            } else if (WriteStream.GetValue(value, null).ToString() != "Error") return;
            emitted = true;
            Signal(true);
        } catch { available = false; } // Observation must never alter the command.
    }
    void Signal(bool error) {
        if (!string.IsNullOrEmpty(receipt)) {
            try {
                using (var handle = EventWaitHandle.OpenExisting(receipt + (error ? "-error" : "-clean")))
                    handle.Set();
            } catch { } // Standalone callers can omit the diagnostic events.
        }
        if (!string.IsNullOrEmpty(sshFrame)) {
            try {
                var frame = Encoding.ASCII.GetBytes("\u001e" + sshFrame + (error ? "E" : "C") + "\r\n");
                var stdout = Console.OpenStandardOutput();
                stdout.Write(frame, 0, frame.Length);
                stdout.Flush();
            } catch { } // A lost connection leaves the observation unknown.
        }
    }
    public void Finish(bool completed) {
        if (completed && available && !emitted && !otherFormatter) Signal(false);
    }
    internal void MissedFormatter() { otherFormatter = true; }
}
// No Cmdlet attributes: importing the guarded cmdlets does not export these
// classes. The runner selects them after resolving the original cmdlet.
public sealed class VBotObservedOutDefault : OutDefaultCommand {
    protected override void ProcessRecord() {
        VBotGuard.CheckRedirection(InputObject);
        if (VBotErrorObservation.Current != null) VBotErrorObservation.Current.Observe(InputObject);
        base.ProcessRecord();
    }
}
public sealed class VBotObservedOutHost : OutHostCommand {
    protected override void ProcessRecord() {
        if (VBotErrorObservation.Current != null) VBotErrorObservation.Current.Observe(InputObject);
        base.ProcessRecord();
    }
}
public sealed class VBotPowerShellHost : PSHost, IHostSupportsInteractiveSession {
    readonly PSHost inner;
    bool promptInputEnded;
    public int? ExitCode;
    public PSVariableIntrinsics Variables;
    public Runspace CommandRunspace;
    public IList Errors;
    public object[] Record;
    public object NativeExit;
    public VBotPowerShellHost(PSHost inner) { this.inner = inner; }
    public override string Name { get { return inner.Name; } }
    public override Version Version { get { return inner.Version; } }
    public override Guid InstanceId { get { return inner.InstanceId; } }
    public override PSHostUserInterface UI { get { return inner.UI; } }
    public override CultureInfo CurrentCulture { get { return inner.CurrentCulture; } }
    public override CultureInfo CurrentUICulture { get { return inner.CurrentUICulture; } }
    public override PSObject PrivateData { get { return inner.PrivateData; } }
    public override void SetShouldExit(int code) {
        ExitCode = code;
        inner.SetShouldExit(code);
    }
    public override void EnterNestedPrompt() {
        // The request consumed stdin to EOF. ConsoleHost would evaluate one
        // prompt and return. Its own runspace is waiting for this one, so the
        // prompt must run here; delegating its input loop would deadlock.
        if (ExitCode.HasValue || promptInputEnded) return;
        if (UI.RawUI.CursorPosition.X != 0) UI.WriteLine();
        string prompt = null;
        try {
            using (var pipeline = CommandRunspace.CreateNestedPipeline("prompt", false)) {
                var output = pipeline.Invoke();
                if (output.Count != 0 && output[0] != null && output[0].BaseObject != null)
                    prompt = output[0].BaseObject.ToString();
            }
        }
        catch { } // ConsoleHost falls back when prompt evaluation fails.
        UI.Write(string.IsNullOrEmpty(prompt) ? "PS>" : prompt);
        promptInputEnded = true;
    }
    public override void ExitNestedPrompt() { inner.ExitNestedPrompt(); }
    public override void NotifyBeginApplication() {
        inner.NotifyBeginApplication();
        RecordCommand();
    }
    public override void NotifyEndApplication() {
        try { NativeExit = Variables.GetValue("global:LASTEXITCODE"); }
        catch { Record = null; NativeExit = null; }
        finally { inner.NotifyEndApplication(); }
    }
    public void RecordCommand() {
        try {
            var frames = CommandRunspace.Debugger.GetCallStack().ToArray();
            Record = frames.Length == 0 ? null : new object[] { frames, frames[0].Position,
                Variables.GetValue("global:LASTEXITCODE"), Errors.Count == 0 ? null : Errors[0] };
        }
        catch { Record = null; NativeExit = null; }
    }
    // Direct arguments bind before BeginProcessing. A provider can also end
    // just the statement even with -ErrorAction Stop. Preserve the original
    // exception and typed catches, but let an unhandled failure escape like throw.
    public void WatchFileErrors(bool enabled) {
        if (enabled) AppDomain.CurrentDomain.FirstChanceException += GuardFileError;
        else AppDomain.CurrentDomain.FirstChanceException -= GuardFileError;
    }
    [ThreadStatic] static bool inspectingError;
    void GuardFileError(object sender, FirstChanceExceptionEventArgs args) {
        var error = args.Exception as RuntimeException;
        if (error == null || inspectingError || error.WasThrownFromThrowStatement ||
            error is PipelineStoppedException ||
            System.Management.Automation.Runspaces.Runspace.DefaultRunspace != CommandRunspace) return;
        inspectingError = true;
        try {
            // A provider earlier in the pipeline can wrap a failure from
            // ForEach-Object in its own error, attributed to e.g. Get-Item.
            if (error is CmdletProviderInvocationException && VBotGuard.WrapsWriteFailure(error)) {
                error.WasThrownFromThrowStatement = true;
                return;
            }
            var binding = error as ParameterBindingException;
            var invocation = binding != null ? binding.CommandInvocation :
                error is CmdletInvocationException ? error.ErrorRecord.InvocationInfo : null;
            var cmd = invocation == null ? null : invocation.MyCommand as CmdletInfo;
            var type = cmd == null ? null : cmd.ImplementingType;
            if (binding != null && (type == typeof(VBotSetLocation) || type == typeof(VBotPushLocation))) {
                error.WasThrownFromThrowStatement = true;
                return;
            }
            if (type == typeof(VBotSetContent) || type == typeof(VBotOutFile) ||
                type == typeof(VBotCopyItem)) {
                // Direct binding errors carry the live arguments, before GuardWrite
                // can refresh the decision for this visit to the same command.
                if (binding != null ? VBotGuard.BoundToContinue(invocation) :
                    VBotGuard.ContinuesOnError(invocation)) return;
            } else if (!RedirectionFailure(error)) return;
            var preference = Variables.GetValue("ErrorActionPreference");
            if (preference != null &&
                LanguagePrimitives.ConvertTo<ActionPreference>(preference) != ActionPreference.Continue) return;
            var frame = CommandRunspace.Debugger.GetCallStack().FirstOrDefault();
            if (VBotGuard.ChecksStatus(frame, invocation)) return;
            error.WasThrownFromThrowStatement = true;
            VBotGuard.RememberWriteFailure(error,
                frame != null && (type == null || type == typeof(VBotOutFile)) ? frame.Position : null);
        }
        catch { } // A failed inspection must never replace the engine's exception.
        finally { inspectingError = false; }
    }
    static bool RedirectionFailure(RuntimeException error) {
        // Native stdout goes straight to a byte pipe. Its open error has no
        // cmdlet, as do failures to resolve a drive before Out-File starts.
        if (!(error is System.Management.Automation.DriveNotFoundException) &&
            !(error is ProviderNotFoundException) &&
            error.GetType() != typeof(RuntimeException)) return false;
        var frames = new System.Diagnostics.StackTrace().GetFrames();
        return frames != null && frames.Any(frame => {
            var method = frame.GetMethod();
            return method != null && method.DeclaringType != null &&
                method.DeclaringType.FullName == "System.Management.Automation.FileRedirection";
        });
    }
    public EventHandler<CommandLookupEventArgs> LookupHook { get { return OnCommandLookup; } }
    static bool? LookingUpCommandProcessor() {
        // PostCommandLookupAction also runs for public GetCommand metadata
        // queries. Substitute only during a named command's actual invocation.
        var frames = new System.Diagnostics.StackTrace().GetFrames();
        if (frames == null) return null;
        foreach (var frame in frames) {
            var method = frame.GetMethod();
            if (method == null) continue;
            if (method.DeclaringType == typeof(CommandInvocationIntrinsics)) return false;
            if (method.Name == "LookupCommandProcessor" && method.DeclaringType != null &&
                method.DeclaringType.FullName == "System.Management.Automation.CommandDiscovery") return true;
        }
        return null;
    }
    static void ObserveHostFormatter(CommandLookupEventArgs lookup, CmdletInfo cmdlet) {
        try {
            var invoking = LookingUpCommandProcessor();
            if (invoking == false) return;
            if (invoking == true) {
                lookup.Command = new CmdletInfo(cmdlet.Name, cmdlet.ImplementingType == typeof(OutHostCommand)
                    ? typeof(VBotObservedOutHost) : typeof(VBotObservedOutDefault));
                return;
            }
        } catch { } // Keep the actual command and its native-exit attribution.
        if (VBotErrorObservation.Current != null) VBotErrorObservation.Current.MissedFormatter();
    }
    void OnCommandLookup(object sender, CommandLookupEventArgs lookup) {
        try {
            var command = lookup.Command;
            if (command is AliasInfo) command = ((AliasInfo)command).ResolvedCommand;
            var cmdlet = command as CmdletInfo;
            // Explicit host formatters consume their input before it reaches the
            // outer Out-Default. Preserve user functions and other overrides.
            if (cmdlet != null && (cmdlet.ImplementingType == typeof(OutHostCommand) ||
                cmdlet.ImplementingType == typeof(OutDefaultCommand))) ObserveHostFormatter(lookup, cmdlet);
            if (command is ExternalScriptInfo) RecordCommand();
        }
        catch { Record = null; NativeExit = null; }
    }
    public bool IsRunspacePushed { get { return ((IHostSupportsInteractiveSession)inner).IsRunspacePushed; } }
    public Runspace Runspace { get { return ((IHostSupportsInteractiveSession)inner).Runspace; } }
    public void PushRunspace(Runspace runspace) {
        ((IHostSupportsInteractiveSession)inner).PushRunspace(runspace);
    }
    public void PopRunspace() { ((IHostSupportsInteractiveSession)inner).PopRunspace(); }
}
public sealed class VBotUnwritableVariables {
    static readonly HashSet<string> Setters = new HashSet<string>(StringComparer.OrdinalIgnoreCase) {
        "Set-Variable", "sv", "set", @"Microsoft.PowerShell.Utility\Set-Variable"
    };
    static readonly HashSet<string> Creators = new HashSet<string>(StringComparer.OrdinalIgnoreCase) {
        "New-Variable", "nv", @"Microsoft.PowerShell.Utility\New-Variable"
    };

    readonly ScriptBlockAst root;
    readonly SessionStateProxy state;
    string[] protectedNames;
    readonly List<ParseError> errors = new List<ParseError>();
    readonly HashSet<Ast> setOverrides = new HashSet<Ast>();
    readonly HashSet<Ast> newOverrides = new HashSet<Ast>();

    VBotUnwritableVariables(ScriptBlockAst root, SessionStateProxy state) {
        this.root = root;
        this.state = state;
    }

    void Check(Ast target, string name, bool outerScope, bool force) {
        var variable = state.PSVariable.Get(name);
        var fixedValue = force ? ScopedItemOptions.Constant :
            ScopedItemOptions.ReadOnly | ScopedItemOptions.Constant;
        if (variable == null || (variable.Options & fixedValue) == 0) return;
        var everywhere = (variable.Options & ScopedItemOptions.AllScope) != 0;
        if (!everywhere && !outerScope) {
            Ast scope = target.Parent;
            while (scope != null && !(scope is ScriptBlockAst) &&
                !(scope is FunctionDefinitionAst)) {
                scope = scope.Parent;
            }
            if (scope != root) return;
        }
        var message = "Cannot overwrite variable " + variable.Name +
            " because it is read-only or constant.";
        errors.Add(new ParseError(target.Extent, "VariableNotWritable", message));
    }

    static IEnumerable<string> Names(CommandElementAst argument) {
        var value = argument.SafeGetValue();
        if (value is string) return new[] { (string)value };
        return (value as object[] ?? new object[0]).OfType<string>();
    }

    static bool Matches(CommandElementAst filter, string name) {
        return Names(filter).Any(pattern =>
            new WildcardPattern(pattern, WildcardOptions.IgnoreCase).IsMatch(name));
    }

    IEnumerable<string> Targets(string name, bool create) {
        if (create || !WildcardPattern.ContainsWildcardCharacters(name)) return new[] { name };
        // Only Set-Variable expands wildcards. Read names from the fresh command
        // runspace once, without passing any submitted text to the provider.
        if (protectedNames == null) {
            protectedNames = state.InvokeProvider.ChildItem.Get("Variable:", false)
                .Select(item => item.BaseObject).OfType<PSVariable>()
                .Where(v => (v.Options & (ScopedItemOptions.ReadOnly | ScopedItemOptions.Constant)) != 0)
                .Select(v => v.Name).ToArray();
        }
        var pattern = new WildcardPattern(name, WildcardOptions.IgnoreCase);
        return protectedNames.Where(pattern.IsMatch);
    }

    static bool Enabled(Dictionary<string, ParameterBindingResult> parameters, string name) {
        ParameterBindingResult binding;
        if (!parameters.TryGetValue(name, out binding)) return false;
        // A bare switch is on. The binder drops :$false but retains :($false).
        return binding.Value == null || LanguagePrimitives.IsTrue(binding.Value.SafeGetValue());
    }

    void CheckCommand(CommandAst command) {
        var called = command.GetCommandName();
        var create = Creators.Contains(called);
        if (!create && !Setters.Contains(called)) return;
        // A preceding function declaration can shadow a cmdlet, including via its aliases.
        if (called.IndexOf('\\') < 0) {
            var overrides = create ? newOverrides : setOverrides;
            for (Ast frame = command.Parent; frame != null; frame = frame.Parent)
                if (overrides.Contains(frame)) return;
        }
        // Let PowerShell bind positional, named and abbreviated arguments. Never
        // run code to determine a target, or interpret the value as its name.
        var binding = StaticParameterBinder.BindCommand(command, true);
        var parameters = binding.BoundParameters;
        if (binding.BindingExceptions.Count != 0 || !parameters.ContainsKey("Name") ||
            Enabled(parameters, "WhatIf")) return;
        var pipeline = command.Parent as PipelineAst;
        // Set-Variable without a value can just inspect an existing variable.
        if (!create && !parameters.ContainsKey("Value") && !parameters.ContainsKey("Option") &&
            (pipeline == null || pipeline.PipelineElements[0] == command)) return;
        var scope = parameters.ContainsKey("Scope") ? parameters["Scope"].ConstantValue as string : null;
        var outer = string.Equals(scope, "Global", StringComparison.OrdinalIgnoreCase) ||
            string.Equals(scope, "Script", StringComparison.OrdinalIgnoreCase);
        var force = Enabled(parameters, "Force");
        var target = parameters["Name"].Value;
        // A computed sibling does not hide a literal in -Name $other,HOME.
        var array = target as ArrayLiteralAst;
        var names = array == null ? Names(target) :
            array.Elements.OfType<StringConstantExpressionAst>().Select(element => element.Value);
        foreach (var name in names.SelectMany(value => Targets(value, create))) {
            if (string.IsNullOrEmpty(name)) continue;
            if (parameters.ContainsKey("Include") && !Matches(parameters["Include"].Value, name)) continue;
            if (parameters.ContainsKey("Exclude") && Matches(parameters["Exclude"].Value, name)) continue;
            var path = new VariablePath(name);
            if (path.IsVariable) Check(target, name, outer || path.IsGlobal || path.IsScript, force);
        }
    }

    public static ParseError[] Find(ScriptBlockAst root, SessionStateProxy state) {
        return new VBotUnwritableVariables(root, state).Find();
    }

    ParseError[] Find() {
        foreach (var found in root.FindAll(ast => ast is VariableExpressionAst ||
            ast is CommandAst || ast is FunctionDefinitionAst, true)) {
            var function = found as FunctionDefinitionAst;
            if (function != null) {
                if (function.Name.Equals("Set-Variable", StringComparison.OrdinalIgnoreCase))
                    setOverrides.Add(function.Parent);
                if (function.Name.Equals("New-Variable", StringComparison.OrdinalIgnoreCase))
                    newOverrides.Add(function.Parent);
                continue;
            }
            if (found is CommandAst) {
                try { CheckCommand((CommandAst)found); }
                catch (InvalidOperationException) { } // SafeGetValue refused a computed expression.
                catch (WildcardPatternException) { } // PowerShell diagnoses a malformed filter.
                continue;
            }
            var node = (VariableExpressionAst)found;
            var path = node.VariablePath;
            if (!path.IsVariable) continue;
            Ast target = node, parent = node.Parent;
            while ((parent is AttributedExpressionAst && ((AttributedExpressionAst)parent).Child == target) ||
                parent is ArrayLiteralAst) {
                target = parent;
                parent = parent.Parent;
            }
            var written = false;
            if (parent is AssignmentStatementAst) written = ((AssignmentStatementAst)parent).Left == target;
            else if (parent is UnaryExpressionAst) {
                var kind = ((UnaryExpressionAst)parent).TokenKind;
                written = kind == TokenKind.PlusPlus || kind == TokenKind.MinusMinus ||
                    kind == TokenKind.PostfixPlusPlus || kind == TokenKind.PostfixMinusMinus;
            }
            else if (parent is ForEachStatementAst) written = ((ForEachStatementAst)parent).Variable == node;
            else if (parent is ParameterAst) written = ((ParameterAst)parent).Name == node;
            if (!written) continue;
            var name = path.UserPath.Substring(path.UserPath.LastIndexOf(':') + 1);
            Check(node, name, path.IsGlobal || path.IsScript, false);
        }
        return errors.ToArray();
    }
}
public static class VBotUnassignedVariables {
    // Set by PowerShell only while code runs, or absent until first used.
    static readonly HashSet<string> Runtime = new HashSet<string>(StringComparer.OrdinalIgnoreCase) {
        "_", "PSItem", "args", "input", "this", "Matches", "LASTEXITCODE", "PSBoundParameters",
        "MyInvocation", "PSCmdlet", "PSScriptRoot", "PSCommandPath", "foreach", "switch", "Event",
        "EventArgs", "EventSubscriber", "Sender", "SourceArgs", "SourceEventArgs", "StackTrace",
        "OFS", "PSDebugContext", "PSSenderInfo", "PSModuleAutoLoadingPreference", "PSLogUserData",
        "null", "true", "false", "?", "^", "$"
    };
    // Commands that create variables whose names the text does not show.
    static readonly HashSet<string> Dynamic = new HashSet<string>(StringComparer.OrdinalIgnoreCase) {
        "Invoke-Expression", "iex", "Import-Module", "ipmo", "Set-Variable", "sv", "set",
        "New-Variable", "nv", "Import-LocalizedData"
    };
    static readonly HashSet<string> Short = new HashSet<string>(StringComparer.OrdinalIgnoreCase) {
        "ov", "ev", "wv", "iv", "pv", "sv"
    };
    static string Name(VariableExpressionAst node) {
        var path = node.VariablePath.UserPath;
        return path.Substring(path.LastIndexOf(':') + 1);
    }
    public static ParseError[] Find(ScriptBlockAst root, PSVariableIntrinsics variables) {
        var none = new ParseError[0];
        var text = root.Extent.Text;
        if (text.IndexOf("variable:", StringComparison.OrdinalIgnoreCase) >= 0 ||
            text.IndexOf("PSVariable", StringComparison.OrdinalIgnoreCase) >= 0 ||
            text.IndexOf("InvokeScript", StringComparison.OrdinalIgnoreCase) >= 0) return none;
        var assigned = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        var reads = new List<VariableExpressionAst>();
        var externalWrites = new Dictionary<Ast, int>();
        foreach (var found in root.FindAll(ast => true, true)) {
            if (found is UsingStatementAst) return none;
            var command = found as CommandAst;
            if (command != null) {
                if (command.InvocationOperator == TokenKind.Dot) return none;
                var called = command.GetCommandName();
                if (called != null &&
                    Dynamic.Contains(called.Substring(called.LastIndexOf('\\') + 1))) return none;
                var elements = command.CommandElements;
                // An external script can assign a global that this AST cannot see.
                // Only reads after its pipeline in the same statement sequence can rely on it.
                var pipeline = command.Parent as PipelineAst;
                var sequence = pipeline == null ? null : pipeline.Parent;
                if ((sequence is NamedBlockAst || sequence is StatementBlockAst) &&
                    ((called != null && called.EndsWith(".ps1", StringComparison.OrdinalIgnoreCase)) ||
                    (called == null && command.InvocationOperator == TokenKind.Ampersand &&
                        !(elements[0] is ScriptBlockExpressionAst)))) {
                    var end = pipeline.Extent.EndOffset;
                    int first;
                    if (!externalWrites.TryGetValue(sequence, out first) || end < first)
                        externalWrites[sequence] = end;
                }
                for (var index = 1; index < elements.Count; index++) {
                    var option = elements[index] as CommandParameterAst;
                    if (option == null) continue;
                    if (!Short.Contains(option.ParameterName) && option.ParameterName.IndexOf(
                        "var", StringComparison.OrdinalIgnoreCase) < 0) continue;
                    var value = option.Argument ??
                        (index + 1 < elements.Count ? elements[index + 1] : null);
                    var named = value as StringConstantExpressionAst;
                    if (named != null) {
                        assigned.Add(named.Value.TrimStart('+'));
                    }
                    else if (value != null && !(value is CommandParameterAst)) return none;
                }
                continue;
            }
            var node = found as VariableExpressionAst;
            if (node == null || !node.VariablePath.IsVariable) continue;
            Ast target = node, parent = node.Parent;
            if (parent is UsingExpressionAst) continue;
            var reference = parent as ConvertExpressionAst;
            if (reference != null && reference.Type.TypeName.Name.Equals(
                "ref", StringComparison.OrdinalIgnoreCase)) {
                assigned.Add(Name(node));
                continue;
            }
            while ((parent is AttributedExpressionAst && ((AttributedExpressionAst)parent).Child == target) ||
                parent is ArrayLiteralAst || parent is ParenExpressionAst) {
                target = parent;
                parent = parent.Parent;
            }
            var written = false;
            if (parent is AssignmentStatementAst) written = ((AssignmentStatementAst)parent).Left == target;
            else if (parent is UnaryExpressionAst) {
                var kind = ((UnaryExpressionAst)parent).TokenKind;
                written = kind == TokenKind.PlusPlus || kind == TokenKind.MinusMinus ||
                    kind == TokenKind.PostfixPlusPlus || kind == TokenKind.PostfixMinusMinus;
            }
            else if (parent is ForEachStatementAst) written = ((ForEachStatementAst)parent).Variable == node;
            else if (parent is ParameterAst) written = ((ParameterAst)parent).Name == node;
            if (written) assigned.Add(Name(node));
            else reads.Add(node);
        }
        var errors = new List<ParseError>();
        var reported = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        foreach (var node in reads) {
            var name = Name(node);
            if (assigned.Contains(name) || Runtime.Contains(name) ||
                CanReadFromScript(node, externalWrites) || !reported.Add(name) ||
                variables.Get(name) != null) continue;
            errors.Add(new ParseError(node.Extent, "VariableIsUndefined",
                "The variable '$" + name + "' cannot be retrieved because it has not been set."));
        }
        return errors.ToArray();
    }

    static bool CanReadFromScript(VariableExpressionAst node, Dictionary<Ast, int> externalWrites) {
        if (externalWrites.Count == 0) return false;
        for (Ast scope = node.Parent; scope != null && !(scope is ScriptBlockAst); scope = scope.Parent) {
            int end;
            if (externalWrites.TryGetValue(scope, out end) && node.Extent.StartOffset >= end)
                return true;
        }
        return false;
    }
}
public static class VBotGuard {
    static string[] folders = new string[0];
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    static extern uint GetFullPathNameW(string path, uint size, StringBuilder full, IntPtr filePart);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    static extern SafeFileHandle CreateFileW(string path, uint access, FileShare share,
        IntPtr security, FileMode mode, uint flags, IntPtr template);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    static extern uint GetFinalPathNameByHandleW(SafeFileHandle handle, StringBuilder path,
        uint size, uint flags);
    static string Normal(string path) {
        try {
            if (path.StartsWith(@"\\?\UNC\", StringComparison.OrdinalIgnoreCase)) {
                path = @"\\" + path.Substring(8);
            } else if (path.StartsWith(@"\\?\", StringComparison.Ordinal) &&
                path.Length >= 7 && path[5] == ':' && path[6] == '\\') {
                path = path.Substring(4);
            }
            // Lexical only. Path.GetFullPath may query the filesystem to expand a
            // short name, including a registered folder on an unrelated, offline share.
            uint size = GetFullPathNameW(path, 0, null, IntPtr.Zero);
            if (size == 0) return null;
            var buffer = new StringBuilder(checked((int)size));
            uint length = GetFullPathNameW(path, size, buffer, IntPtr.Zero);
            if (length == 0 || length >= size) return null;
            var full = buffer.ToString();
            var root = Path.GetPathRoot(full);
            return full.Length > root.Length && full.EndsWith(@"\", StringComparison.Ordinal)
                ? full.Substring(0, full.Length - 1) : full;
        }
        catch { return null; }
    }
    // Resolve short names and intermediate junctions from the open directory itself.
    // Removing or moving the link as a leaf operates on the link; folder/* follows it.
    static string DirectoryPath(string path, bool followLeaf) {
        const uint directoryHandle = 0x02000000, openReparsePoint = 0x00200000;
        try {
            if (!Directory.Exists(path)) return null;
            using (var handle = CreateFileW(path, 0, FileShare.ReadWrite | FileShare.Delete,
                IntPtr.Zero, FileMode.Open, directoryHandle | (followLeaf ? 0 : openReparsePoint),
                IntPtr.Zero)) {
                if (handle.IsInvalid) return null;
                var buffer = new StringBuilder(260);
                uint size = GetFinalPathNameByHandleW(handle, buffer, (uint)buffer.Capacity, 0);
                if (size >= buffer.Capacity) {
                    buffer = new StringBuilder(checked((int)size));
                    size = GetFinalPathNameByHandleW(handle, buffer, (uint)buffer.Capacity, 0);
                }
                return size > 0 && size < buffer.Capacity ? Normal(buffer.ToString()) : null;
            }
        }
        catch { return null; }
    }
    public static void Protect(string[] more) {
        var all = new List<string>();
        foreach (var known in new[] {
            Environment.SpecialFolder.UserProfile, Environment.SpecialFolder.MyDocuments,
            Environment.SpecialFolder.DesktopDirectory, Environment.SpecialFolder.ApplicationData,
            Environment.SpecialFolder.LocalApplicationData, Environment.SpecialFolder.ProgramFiles,
            Environment.SpecialFolder.ProgramFilesX86, Environment.SpecialFolder.Windows,
            Environment.SpecialFolder.CommonApplicationData }) {
            try {
                all.Add(Environment.GetFolderPath(known, Environment.SpecialFolderOption.DoNotVerify));
            }
            catch { }
        }
        if (all.Count != 0 && !string.IsNullOrEmpty(all[0])) {
            all.Add(Path.Combine(all[0], "Downloads"));
        }
        all.AddRange(more);
        folders = all.Where(folder => !string.IsNullOrWhiteSpace(folder)).Select(Normal)
            .Where(folder => folder != null).Distinct(StringComparer.OrdinalIgnoreCase).ToArray();
    }
    // The protected folder that *path* is or contains; null when it is neither.
    static string Holds(string full) {
        if (full == null) return null;
        if (string.Equals(Path.GetPathRoot(full), full, StringComparison.OrdinalIgnoreCase)) {
            return full;
        }
        var inside = full + Path.DirectorySeparatorChar;
        foreach (var folder in folders) {
            if (string.Equals(folder, full, StringComparison.OrdinalIgnoreCase) ||
                folder.StartsWith(inside, StringComparison.OrdinalIgnoreCase)) return folder;
        }
        return null;
    }
    static void Stop(PSCmdlet cmdlet, RuntimeException error) {
        // Ends the command like `throw`: try/catch still catches it, -ErrorAction does not.
        try {
            var setter = typeof(ErrorRecord).GetMethod("SetInvocationInfo",
                BindingFlags.Instance | BindingFlags.NonPublic);
            if (setter != null) setter.Invoke(error.ErrorRecord, new object[] { cmdlet.MyInvocation });
        }
        catch { }
        error.WasThrownFromThrowStatement = true;
        throw error;
    }
    static void Refuse(PSCmdlet cmdlet, string message, string id, ErrorCategory category,
        object target) {
        var record = new ErrorRecord(new InvalidOperationException(message), id, category, target);
        Stop(cmdlet, new RuntimeException(message, record.Exception, record));
    }
    static bool Bound(PSCmdlet cmdlet, string name) {
        return cmdlet.MyInvocation.BoundParameters.ContainsKey(name);
    }
    static bool FileSystem(ProviderInfo provider) {
        return provider != null && provider.Name.Equals("FileSystem", StringComparison.OrdinalIgnoreCase);
    }
    // Refuses to remove or move a protected folder, a folder that contains one,
    // or everything directly in one at once (`folder\*`).
    public static void Keep(PSCmdlet cmdlet, string[] paths, bool literal, string verb) {
        object whatIf;
        if (paths == null || (cmdlet.MyInvocation.BoundParameters.TryGetValue("WhatIf",
            out whatIf) && LanguagePrimitives.IsTrue(whatIf))) return;
        var selective = Bound(cmdlet, "Include") || Bound(cmdlet, "Filter");
        foreach (var path in paths) {
            if (string.IsNullOrEmpty(path)) continue;
            try {
                ProviderInfo provider;
                PSDriveInfo drive;
                var session = cmdlet.SessionState.Path;
                if (literal || !WildcardPattern.ContainsWildcardCharacters(path)) {
                    var one = session.GetUnresolvedProviderPathFromPSPath(
                        path, out provider, out drive);
                    if (FileSystem(provider)) Check(cmdlet, one, false, path, verb);
                    continue;
                }
                var cut = path.LastIndexOfAny(new[] { '\\', '/' });
                var leaf = path.Substring(cut + 1);
                var parent = cut < 0 ? "." : path.Substring(0, cut + 1);
                if (!selective && leaf.Contains("*") && leaf.Trim('*', '.').Length == 0 &&
                    !WildcardPattern.ContainsWildcardCharacters(parent)) {
                    var directory = session.GetUnresolvedProviderPathFromPSPath(
                        parent, out provider, out drive);
                    if (FileSystem(provider)) Check(cmdlet, directory, true, path, verb);
                }
                foreach (var one in session.GetResolvedProviderPathFromPSPath(path, out provider)) {
                    if (FileSystem(provider)) Check(cmdlet, one, false, path, verb);
                }
            }
            catch (RuntimeException error) {
                if (error.WasThrownFromThrowStatement) throw;
                // The cmdlet reports a path it cannot resolve.
            }
        }
    }
    static void Check(PSCmdlet cmdlet, string resolved, bool content, string path, string verb) {
        var full = Normal(resolved);
        var kept = Holds(full);
        if (kept == null) {
            full = DirectoryPath(resolved, content);
            kept = Holds(full);
            if (kept == null) return;
        }
        var message = "Cannot " + verb + (content ? " everything in '" : " '") + full + "'" +
            (content ? " at once" : "") +
            (string.Equals(kept, full, StringComparison.OrdinalIgnoreCase) ? "" :
                ", which contains '" + kept + "'") + ": vBot protects this folder.";
        Refuse(cmdlet, message, "VBotProtectedFolder", ErrorCategory.PermissionDenied, path);
    }
    // An explicitly passed empty path, which the cmdlet would read as another folder.
    public static void Named(PSCmdlet cmdlet, string[] paths, string parameter = "Path") {
        if (!Bound(cmdlet, parameter)) return;
        var missing = paths == null || paths.Length == 0 || paths.Contains(null);
        if (!missing && !paths.Contains("")) return;
        Refuse(cmdlet, "Cannot bind argument to parameter '" + parameter + "' because it is " +
            (missing ? "null." : "an empty string."), "ParameterArgumentValidationError",
            ErrorCategory.InvalidData, null);
    }
    // A thrown cmdlet error has a copy of MyInvocation without its bound
    // arguments. The copy shares the engine's script extent. Track explicit
    // opt-outs only, refreshing the decision on each visit (e.g. splatting).
    static readonly PropertyInfo Position = typeof(InvocationInfo).GetProperty(
        "ScriptPosition", BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic);
    [ThreadStatic] static HashSet<object> optedOut;
    internal static bool ContinuesOnError(InvocationInfo invocation) {
        return optedOut != null && optedOut.Contains(Position.GetValue(invocation, null));
    }
    internal static bool BoundToContinue(InvocationInfo invocation) {
        object action;
        return invocation.BoundParameters.TryGetValue("ErrorAction", out action) &&
            LanguagePrimitives.ConvertTo<ActionPreference>(action) != ActionPreference.Stop;
    }
    internal static void GuardWrite(PSCmdlet cmdlet) {
        try {
            var invocation = cmdlet.MyInvocation;
            var allow = BoundToContinue(invocation);
            if (Position != null && (allow || optedOut != null)) {
                var key = Position.GetValue(invocation, null);
                if (allow) {
                    if (optedOut == null) optedOut = new HashSet<object>();
                    optedOut.Add(key);
                } else optedOut.Remove(key);
            }
            if (allow) return;
            var frame = Runspace.DefaultRunspace.Debugger.GetCallStack().FirstOrDefault();
            if (!ChecksStatus(frame, invocation)) StopOnError(cmdlet);
        }
        catch { } // Unavailable invocation metadata must not break a valid write.
    }
    [ThreadStatic] static RuntimeException failedWrite;
    [ThreadStatic] static IScriptExtent redirectPosition;
    internal static void RememberWriteFailure(RuntimeException error, IScriptExtent position) {
        failedWrite = error;
        redirectPosition = position;
    }
    internal static bool WrapsWriteFailure(RuntimeException error) {
        if (failedWrite == null) return false;
        for (var inner = error.InnerException; inner != null; inner = inner.InnerException)
            if (object.ReferenceEquals(inner, failedWrite)) return true;
        return false;
    }
    // With multiple file redirects on an expression, PowerShell 7 can mask
    // the open failure with a NullReferenceException while completing the
    // uninitialized redirect. Restore the real error only at that instruction.
    internal static void CheckRedirection(PSObject value) {
        if (redirectPosition == null || value == null) return;
        var record = value.BaseObject as ErrorRecord;
        if (record == null || !(record.Exception is NullReferenceException)) return;
        var frame = Runspace.DefaultRunspace.Debugger.GetCallStack().FirstOrDefault();
        if (frame == null || !object.ReferenceEquals(frame.Position, redirectPosition)) return;
        var error = failedWrite;
        failedWrite = null;
        redirectPosition = null;
        throw error;
    }
    // Leave a pipeline's own success/failure handling in control. The debugger
    // can point at the whole assignment for the first command inside $(...).
    // For an implicit Out-File or native byte pipe with no command position,
    // find the command owning the redirect before looking inside its arguments.
    internal static bool ChecksStatus(CallStackFrame frame, InvocationInfo invocation) {
        if (frame == null || frame.Position == null) return false;
        var command = frame.InvocationInfo.MyCommand;
        var script = command is ScriptInfo ? ((ScriptInfo)command).ScriptBlock :
            command is FunctionInfo ? ((FunctionInfo)command).ScriptBlock :
            command is ExternalScriptInfo ? ((ExternalScriptInfo)command).ScriptBlock : null;
        if (script == null) return false;
        var pos = invocation == null || Position == null ? null : Position.GetValue(invocation, null) as IScriptExtent;
        var statement = pos != null && pos.EndOffset > pos.StartOffset
            ? script.Ast.Find(node => node is CommandAst &&
                node.Extent.StartOffset == pos.StartOffset && node.Extent.EndOffset == pos.EndOffset, true)
            : script.Ast.Find(node => node is CommandBaseAst &&
                node.Extent.StartOffset >= frame.Position.StartOffset &&
                node.Extent.EndOffset <= frame.Position.EndOffset &&
                ((CommandBaseAst)node).Redirections.Any(r => r is FileRedirectionAst), true);
        while (statement != null && !(statement is PipelineAst) && !(statement is AssignmentStatementAst))
            statement = statement.Parent;
        if (statement == null) return false;
        return PipelineStatusChecked(statement);
    }
    // PowerShell 7 introduced both pipeline chains and status propagation
    // through (...), $(...) and @(...). Windows PowerShell resets $? to true.
    static readonly Type PipelineChain = typeof(Ast).Assembly.GetType(
        "System.Management.Automation.Language.PipelineChainAst");
    static bool PipelineStatusChecked(Ast statement) {
        var parent = statement.Parent;
        while (parent != null) {
            // A later operand of a left-associative chain can have several chain parents.
            if (parent.GetType() == PipelineChain) {
                if (statement.Extent.EndOffset < parent.Extent.EndOffset) return true;
            } else if (PipelineChain != null && parent is StatementBlockAst &&
                (parent.Parent is SubExpressionAst || parent.Parent is ArrayExpressionAst) &&
                ((StatementBlockAst)parent).Statements.LastOrDefault() == statement) {
                // Only the last statement in $(...) or @(...) can pass its
                // status to an enclosing assignment or pipeline.
                parent = parent.Parent;
            } else if (!(parent is AssignmentStatementAst || (PipelineChain != null && parent is ParenExpressionAst) ||
                parent is CommandExpressionAst ||
                (parent is PipelineAst && ((PipelineAst)parent).PipelineElements.Count == 1))) break;
            statement = parent;
            parent = parent.Parent;
        }
        var statements = parent is NamedBlockAst ? ((NamedBlockAst)parent).Statements :
            parent is StatementBlockAst ? ((StatementBlockAst)parent).Statements : null;
        if (statements == null) return false;
        var index = statements.IndexOf(statement as StatementAst);
        if (index < 0 || index + 1 >= statements.Count) return false;
        return ReadsStatus(statements[index + 1]);
    }
    static bool ReadsStatus(StatementAst next) {
        var check = next as IfStatementAst;
        var save = next as AssignmentStatementAst;
        // A command earlier in the condition can already have replaced the
        // status being tested. Only skip constants on the left, e.g. $false -eq $?.
        Ast expression = check != null ? (Ast)check.Clauses[0].Item1 : save != null ? save.Right : null;
        while (expression != null) {
            if (expression is PipelineAst) expression = ((PipelineAst)expression).GetPureExpression();
            else if (expression is CommandExpressionAst) expression = ((CommandExpressionAst)expression).Expression;
            else if (expression is ParenExpressionAst) expression = ((ParenExpressionAst)expression).Pipeline;
            else if (expression is UnaryExpressionAst) expression = ((UnaryExpressionAst)expression).Child;
            else if (expression is ConvertExpressionAst) expression = ((ConvertExpressionAst)expression).Child;
            else if (expression is BinaryExpressionAst) {
                var binary = (BinaryExpressionAst)expression;
                var variable = binary.Left as VariableExpressionAst;
                var name = variable == null ? "" : variable.VariablePath.UserPath.ToLowerInvariant();
                expression = (binary.Left is ConstantExpressionAst || name == "true" || name == "false" || name == "null") &&
                    (binary.Operator == TokenKind.Ieq || binary.Operator == TokenKind.Ine ||
                     binary.Operator == TokenKind.Ceq || binary.Operator == TokenKind.Cne)
                    ? binary.Right : binary.Left;
            }
            else return expression is VariableExpressionAst &&
                ((VariableExpressionAst)expression).VariablePath.UserPath == "?";
        }
        return false;
    }
    // Set the cmdlet's error action before pipeline input binds, so errors
    // written by that binder or by the provider end the command.
    // PowerShell exposes ErrorAction on its command runtime only internally.
    public static void StopOnError(PSCmdlet cmdlet) {
        try {
            if (Bound(cmdlet, "ErrorAction")) return;
            var runtime = cmdlet.CommandRuntime;
            var action = runtime == null ? null : runtime.GetType().GetProperty("ErrorAction",
                BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic);
            if (action != null && action.CanWrite &&
                Equals(action.GetValue(runtime), ActionPreference.Continue)) {
                action.SetValue(runtime, ActionPreference.Stop);
            }
        }
        catch { } // A runtime without a writable error action keeps its ordinary behavior.
    }
}
[Cmdlet(VerbsCommon.Set, "Content", DefaultParameterSetName = "Path", SupportsShouldProcess = true,
    SupportsTransactions = true, HelpUri = "https://go.microsoft.com/fwlink/?LinkID=2097142")]
public class VBotSetContent : SetContentCommand {
    protected override void BeginProcessing() {
        VBotGuard.GuardWrite(this);
        base.BeginProcessing();
    }
}
[Cmdlet(VerbsCommon.Copy, "Item", DefaultParameterSetName = "Path", SupportsShouldProcess = true,
    SupportsTransactions = true, HelpUri = "https://go.microsoft.com/fwlink/?LinkID=2096990")]
public class VBotCopyItem : CopyItemCommand {
    protected override void BeginProcessing() {
        VBotGuard.GuardWrite(this);
        base.BeginProcessing();
    }
}
[Cmdlet(VerbsData.Out, "File", DefaultParameterSetName = "ByPath", SupportsShouldProcess = true,
    HelpUri = "https://go.microsoft.com/fwlink/?LinkID=2096621")]
public class VBotOutFile : OutFileCommand {
    protected override void BeginProcessing() {
        VBotGuard.GuardWrite(this);
        base.BeginProcessing();
    }
}
[Cmdlet(VerbsCommon.Remove, "Item", DefaultParameterSetName = "Path", SupportsShouldProcess = true,
    SupportsTransactions = true, HelpUri = "https://go.microsoft.com/fwlink/?LinkID=2097103")]
public class VBotRemoveItem : RemoveItemCommand {
    protected override void ProcessRecord() {
        var literal = ParameterSetName == "LiteralPath";
        VBotGuard.Keep(this, literal ? LiteralPath : Path, literal, "remove");
        base.ProcessRecord();
    }
}
[Cmdlet(VerbsCommon.Move, "Item", DefaultParameterSetName = "Path", SupportsShouldProcess = true,
    SupportsTransactions = true, HelpUri = "https://go.microsoft.com/fwlink/?LinkID=2096591")]
public class VBotMoveItem : MoveItemCommand {
    protected override void ProcessRecord() {
        var literal = ParameterSetName == "LiteralPath";
        VBotGuard.Keep(this, literal ? LiteralPath : Path, literal, "move");
        base.ProcessRecord();
    }
}
[Cmdlet(VerbsCommon.Set, "Location", DefaultParameterSetName = "Path", SupportsTransactions = true,
    HelpUri = "https://go.microsoft.com/fwlink/?LinkID=2097049")]
[OutputType(typeof(PathInfo), typeof(PathInfoStack))]
public class VBotSetLocation : SetLocationCommand {
    protected override void BeginProcessing() {
        VBotGuard.StopOnError(this);
        base.BeginProcessing();
    }
    protected override void ProcessRecord() {
        if (ParameterSetName == "Path") VBotGuard.Named(this, new[] { Path });
        base.ProcessRecord();
    }
}
[Cmdlet(VerbsCommon.Push, "Location", DefaultParameterSetName = "Path", SupportsTransactions = true,
    HelpUri = "https://go.microsoft.com/fwlink/?LinkID=2097105")]
public class VBotPushLocation : PushLocationCommand {
    protected override void BeginProcessing() {
        VBotGuard.StopOnError(this);
        base.BeginProcessing();
    }
    protected override void ProcessRecord() {
        if (ParameterSetName == "Path") VBotGuard.Named(this, new[] { Path });
        // Unlike Set-Location, Push-Location accepts an empty LiteralPath
        // and pushes the current directory.
        if (ParameterSetName == "LiteralPath") {
            VBotGuard.Named(this, new[] { LiteralPath }, "LiteralPath");
        }
        base.ProcessRecord();
    }
}
[Cmdlet(VerbsCommon.Get, "ChildItem", DefaultParameterSetName = "Items", SupportsTransactions = true,
    HelpUri = "https://go.microsoft.com/fwlink/?LinkID=2096492")]
public class VBotGetChildItem : GetChildItemCommand {
    protected override void ProcessRecord() {
        if (ParameterSetName == "Items") VBotGuard.Named(this, Path);
        base.ProcessRecord();
    }
}
