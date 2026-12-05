export default Object.freeze({
  'permissions.profiles.title': 'Permission profiles',
  'permissions.profiles.description':
    'Changes to a profile apply to every Agent using it.',
  'permissions.profiles.add': 'Add profile',
  'permissions.profiles.name': 'Profile name',
  'permissions.profiles.exists': 'A profile with this name already exists.',
  'permissions.profiles.edit': 'Edit {name}',
  'permissions.profiles.close': 'Close profile editor',
  'permissions.profiles.remove': 'Delete profile',
  'permissions.profiles.deleteTitle': 'Delete “{name}”?',
  'permissions.profiles.deleteBody':
    'A profile can be deleted once its Agents have been assigned another profile.',
  'permissions.profiles.sharedRules': 'Inherited rules',
  'permissions.profiles.sharedDescription':
    'These rules apply to Agents without a selected profile. Local rules can override them.',
  // Permission Rules editor (components/permissions/PermissionRulesEditor.svelte)
  'permissions.title': 'Permissions',
  'permissions.agentDescription':
    'Choose a shared profile or follow the shared defaults. Selecting a profile replaces this Agent’s own rules.',
  'permissions.defaultsTitle': 'Permissions',
  'permissions.defaultsDescription':
    'Manage reusable permission profiles and the default access for Agents.',
  'permissions.overrideDescription':
    'Choose a complete profile for this Agent in this Project, or follow its inherited rules.',
  'permissions.refuseApprovals.default': 'Refuse without asking',
  'permissions.refuseApprovals.defaultHelp':
    'New and existing Sessions with limits refuse requests for more access at once instead of asking you. Each Session can change this in its access menu. Sub-Agents keep asking unless their Session chose otherwise.',
  'permissions.limits':
    'The rules limit vBot’s own Tools and check shell commands before they run; programs those commands start, MCP servers and Extensions are not confined.',
  'permissions.limitsHelp':
    'A script, interpreter or build tool started by a command acts with the server user’s full rights and is not inspected inside. In a terminal, only command lines typed at the shell’s own prompt are checked; input to programs running there is not. Web search and page reading are not restricted by destination rules. MCP servers and Extensions run outside these checks; Tool access decides whether the Agent may use them. Hardlinks to files outside the area are not detected on read. Git can show the contents of files from its history. Git commands that work on a whole folder or repository, such as pull, switch, restore . or add ., can read and change denied files and a repository’s permission settings files below it; only paths that name such files are refused. If you go back to an older vBot version, it ignores these rules.',
  'permissions.createHelp':
    'Manage reusable permission profiles in Agents under Shared defaults.',
  'permissions.profile.label': 'Permission profile',
  'permissions.profile.groupLimit': 'Group permission limit',
  'permissions.profile.noGroupLimit': 'No group profile',
  'permissions.profile.groupLimitHelp':
    'Every participant must also follow this profile. Each Agent’s own restrictions still apply.',
  'permissions.profile.agentDefault': 'Use the global Agent default',
  'permissions.profile.restricted': 'Restricted',
  'permissions.profile.inherited': 'Inherited rules',
  'permissions.profile.inheritedFull': 'Inherited rules · Full access',
  'permissions.profile.local': 'Agent-specific rules',
  'permissions.profile.missing': '{name} (unavailable)',
  'permissions.profile.restrictedSummary':
    'Read outside the working directory. Ask before writing outside the work area or connecting shell commands to additional hosts.',
  'permissions.profile.fullSummary':
    'Files, shell commands and network destinations are accessible with the operating system account’s permissions.',
  'permissions.profile.loadError': 'Could not load the permission profiles.',
  'permissions.preset': 'Preset',
  'permissions.presetHelp':
    'A preset sets where the Agent may read and change files. Full access lifts every limit, also inherited ones; the other presets keep your own rules.',
  'permissions.preset.full_access': 'Full access',
  'permissions.preset.work_dir': 'Work in the working directory',
  'permissions.preset.work_dir_read_only': 'Read-only in the working directory',
  'permissions.preset.custom': 'Custom',
  'permissions.preset.ignoresDefault':
    'This Agent ignores the default restrictions.',
  'permissions.preset.ignoresInherited':
    'This Agent ignores the inherited restrictions in this Project.',
  'permissions.part.read': 'Read files',
  'permissions.part.write': 'Change files',
  'permissions.part.commands': 'Shell commands',
  'permissions.part.web': 'Shell network destinations',
  'permissions.base.read.anywhere': 'Anywhere',
  'permissions.base.read.work_area': 'Only in the work area',
  'permissions.base.write.anywhere': 'Anywhere',
  'permissions.base.write.work_area': 'Only in the work area',
  'permissions.base.write.scratch': 'Only in the scratch area',
  'permissions.base.commands.any': 'Any command',
  'permissions.base.commands.listed': 'Only allowed commands',
  'permissions.base.web.any': 'Any destination',
  'permissions.base.web.listed': 'Only allowed destinations',
  'permissions.base.writeNarrowed':
    'Changing files now stays in the work area: an Agent can change only files it can read.',
  'permissions.base.writeStaysInWorkArea':
    'Changing files stays in the work area, because reading is limited to it: an Agent can change only files it can read.',
  'permissions.base.writeWithinRead':
    'Not available while reading stays in the work area: an Agent can change only files it can read.',
  'permissions.base.workAreaHelp':
    'The work area is the folder a Session works in plus its scratch area. An Agent can always read and change its own Workspace.',
  'permissions.allowTitle': 'Allow rules',
  'permissions.allowDescription':
    'Extra folders, commands and shell network destinations the Agent may use beyond the settings above.',
  'permissions.denyTitle': 'Deny rules',
  'permissions.denyDescription':
    'Refused even where the settings above or an allow rule permit them.',
  'permissions.rulesHelp':
    'Write paths or globs: Read(docs/**), Edit({workdir}/src/**). Shell(git push *) matches a command, Web(*.github.com) a shell network destination. {workdir} is the folder a Session works in, {project} the Working Project’s repository, {scratch} the Session’s scratch area, {workspace} the Agent’s Workspace and ~ the home folder. A relative path starts in {workdir}.',
  'permissions.rulesInherited': 'Inherited rules',
  'permissions.rulesNone': 'No rules.',
  'permissions.rulesChange': 'Change',
  'permissions.rulesChangeHint':
    'Copies the inherited rules into this level’s own list so you can change them.',
  'permissions.rulesReset': 'Use inherited',
  'permissions.rulesResetHint':
    'Removes this level’s own list, so the inherited rules apply again.',
  'permissions.ruleKind': 'Kind of rule {index}',
  'permissions.rulePattern': 'Pattern of rule {index}',
  'permissions.rulePatternPlaceholder': 'Path, command or destination',
  'permissions.ruleRemove': 'Remove rule {rule}',
  'permissions.ruleAdd': 'Add rule',
  'permissions.paste': 'Paste rules',
  'permissions.pasteHelp':
    'One rule per line, or Claude Code settings JSON with permissions.allow and permissions.deny. Bash(…) and Write(…) become Shell(…) and Edit(…).',
  'permissions.pasteLabel': 'Rules to add',
  'permissions.pasteAllow': 'Add as allow rules',
  'permissions.pasteDeny': 'Add as deny rules',
  'permissions.pasteCancel': 'Cancel',
  'permissions.checking': 'Checking rules…',
  'permissions.checkFailed': 'The rules could not be checked: {message}',
  'permissions.incomplete': 'Every rule needs a pattern before it is saved.',
  'permissions.preview': 'New Sessions can',
  'permissions.preview.read': 'Read',
  'permissions.preview.write': 'Change',
  'permissions.preview.commands': 'Run',
  'permissions.preview.web': 'Shell network destinations',
  'permissions.preview.deny': 'Never',
  'permissions.preview.inactive': 'Skipped here',
  'permissions.preview.inactiveHint':
    'These rules use a placeholder without a value for this Agent, so its Runs skip them.',
  'permissions.preview.anywhere': 'Anywhere',
  'permissions.preview.anyCommand': 'Any command',
  'permissions.preview.anySite': 'Any destination',
  'permissions.preview.nothing': 'Nothing',
  'permissions.preview.fullAccess': 'Full access: no Permission Rules apply.',
  'permissions.preview.scratch':
    '{scratch} is the conversation’s scratch area.',

  // Session badge (components/permissions/SessionPermissionsBadge.svelte)
  'permissions.session.badge': 'Restricted',
  'permissions.session.badgeLabel': 'Access in this Session: {access}',
  'permissions.session.source.agent': 'This Agent’s rules',
  'permissions.session.source.parent':
    'Inherited from the Agent that started it',
  'permissions.session.source.extension': 'Set by an Extension',
  'permissions.session.source.cron':
    'Inherited from the Session that scheduled this Run',
  'permissions.session.source.other': 'Inherited limit',
  'permissions.session.workdir': 'Works in',
  'permissions.session.scratch': 'the conversation’s scratch area',
  'permissions.session.clear': 'Remove inherited limits',
  'permissions.session.clearTitle': 'Remove inherited limits?',
  'permissions.session.clearText':
    'Later Runs in this Session then follow only this Agent’s own rules. A scheduled job or the Session that started this one adds its limits again when it runs here.',
  'permissions.session.clearConfirm': 'Remove limits',
  'permissions.session.clearFailed': 'The limits could not be removed.',
  'permissions.session.access': 'Access in this Session',
  'permissions.session.accessHelp':
    'Applies to this Session only. A reply in progress uses it from its next Tool call, and the Agent is told about the change.',
  'permissions.session.customRules': 'Custom rules',
  'permissions.session.fullAccessHint': 'No limits',
  'permissions.session.restrictedHint':
    'Reads anywhere, changes the work area, asks for more',
  'permissions.session.customProfileHint': 'Your profile',
  'permissions.session.useAgentRules': 'Use Agent rules',
  'permissions.session.defaultHint': '{hint} · Agent default',
  'permissions.session.only': 'Only this Session',
  'permissions.session.agentAccess': 'Access for {agent}',
  'permissions.session.agentAccessHelp':
    'Use this profile in this Session and as the starting profile for new Sessions of this Agent.',
  'permissions.session.details': 'Rules and limits',
  'permissions.session.detailsWithGrants':
    'Rules and limits · {count} allowed while approving',
  'permissions.session.accessFailed': 'The access could not be changed.',
  'permissions.session.refuseApprovals': 'Refuse without asking',
  'permissions.session.refuseApprovalsHelp':
    'Requests for more access are refused at once instead of waiting for you. The Agent continues with what it can do and names the refused accesses in its reply; they are also listed under the Run.',
  'permissions.session.refuseApprovalsFailed':
    'The approval setting could not be changed.',
  'permissions.session.fullConfirmTitle': 'Give this Session full access?',
  'permissions.session.fullConfirmText':
    'This also removes the limits it inherited from a scheduled job or the Session that started it. They return when that job or Session runs here again.',
  'permissions.session.fullConfirm': 'Give full access',
  'permissions.session.grants': 'Allowed while approving',
  'permissions.session.readFolder': 'Read folder {folder} on {computer}',
  'permissions.session.grantsHelp':
    'Access you allowed while approving a Tool call. A folder allows reading it and its subfolders in the requesting Session.',
  'permissions.session.grantRemove': 'Remove',
  'permissions.session.grantRemoveRule': 'Remove {rule}',
  'permissions.session.grantsFailed': 'The rule could not be removed.',
});
