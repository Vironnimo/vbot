import { onDestroy } from 'svelte';
import { checkSshDirectory } from '$lib/api.js';
import { sshSetupError } from '$lib/sshSetup.js';
import { sshLocation } from '$lib/computers.svelte.js';
import { t } from '$lib/i18n.js';

// Keep an SSH check tied to the draft that opened the editor. The Project
// picker and the execution menu both describe this same working directory.
export function createComposerProject(context) {
  const view = $derived(context.view);
  const projects = $derived(context.projects);
  const sshChoice = ':ssh';
  let sshEditor = $state(null);
  let sshForm = $derived(
    context.active &&
      sshEditor &&
      sshEditor.key === view.key &&
      view.kind === 'draft'
      ? sshEditor.directory
      : null,
  );
  $effect(() => {
    if (sshEditor && !sshForm) closeSshEditor();
  });
  onDestroy(closeSshEditor);

  const projectValue = $derived(view.project.value ?? null);
  const selectedProject = $derived(
    projects.find((project) => project.project_id === projectValue),
  );
  const remoteDirectory = $derived(
    view.sshDirectory ?? selectedProject?.ssh_directory,
  );
  const canUseSsh = $derived(
    Boolean(
      !sshEditor?.checking && sshForm?.host.trim() && sshForm.path.trim(),
    ),
  );
  let remoteLabel = $derived(sshLocation(remoteDirectory));
  function chooseProject(value) {
    if (value === sshChoice) {
      sshEditor = {
        key: view.key,
        directory: { ...(view.sshDirectory ?? { host: '', path: '' }) },
        error: '',
        checking: false,
      };
    } else {
      context.onSelectProject(value);
    }
  }

  function closeSshEditor() {
    sshEditor = null;
  }

  async function useSsh(event) {
    event.preventDefault();
    const editor = sshEditor;

    if (!canUseSsh) return;
    const directory = { host: sshForm.host, path: sshForm.path };
    editor.checking = true;
    editor.error = '';
    try {
      await checkSshDirectory(directory);
      if (sshEditor === editor && sshForm) {
        context.onSelectSshDirectory(directory);
        closeSshEditor();
      }
    } catch (error) {
      if (sshEditor === editor && sshForm) {
        editor.error =
          sshSetupError(error) ||
          t('computers.sshCheckFailed', {
            reason: error?.message || t('common.unknown'),
          });
      }
    } finally {
      editor.checking = false;
    }
  }

  const projectListed = $derived(!projectValue || Boolean(selectedProject));
  // Only a loaded list can say a Project is no longer registered.
  let projectMissing = $derived(
    view.project.known &&
      !view.project.team &&
      context.projectsLoaded &&
      !projectListed,
  );
  // A draft's own choice reads like a Model or effort override.
  let projectChosen = $derived(
    view.project.editable &&
      (Boolean(view.sshDirectory) ||
        projectValue !== (view.project.defaultValue ?? null)),
  );
  let projectLabel = $derived(
    view.sshDirectory ? remoteLabel : projectName(projectValue),
  );
  let projectOptions = $derived.by(() => {
    const defaultValue = view.project.defaultValue ?? null;
    const agentDefault = t('chat.sessionSettings.agentDefault');
    const options = [
      {
        value: '',
        label: t('chat.sessionSettings.workspace'),
        secondaryLabel: defaultValue === null ? agentDefault : '',
      },
      ...projects.map((project) => ({
        value: project.project_id,
        label: project.display_name || project.project_id,
        secondaryLabel: [
          sshLocation(project.ssh_directory),
          project.project_id === defaultValue && agentDefault,
        ]
          .filter(Boolean)
          .join(' · '),
      })),
    ];
    if (!projectListed) {
      // Not (yet) listed: shown by id, marked unavailable once the list says
      // so.
      options.push({
        value: projectValue,
        label: projectValue,
        secondaryLabel: projectMissing
          ? t('chat.sessionSettings.projectUnavailable')
          : '',
        disabled: projectMissing,
      });
    }
    options.push({
      value: sshChoice,
      label: view.sshDirectory
        ? remoteLabel
        : t('computers.chooseSshDirectory'),
      secondaryLabel: view.sshDirectory
        ? t('computers.chooseSshDirectory')
        : '',
    });
    return options;
  });
  let projectTooltip = $derived({
    title: projectLabel,
    text: remoteDirectory && !view.sshDirectory ? remoteLabel : projectHint(),
    placement: 'top',
  });

  function projectName(projectId) {
    if (!projectId) {
      return t('chat.sessionSettings.workspace');
    }
    const project = projects.find(
      (candidate) => candidate.project_id === projectId,
    );
    return project?.display_name || projectId;
  }

  function projectHint() {
    if (view.project.team) {
      return t('chat.sessionSettings.teamProjectHint');
    }
    if (projectMissing) {
      return t('chat.sessionSettings.projectMissing');
    }
    if (view.sshDirectory) return t('computers.sshDirectory');
    return view.project.editable
      ? t('chat.sessionSettings.projectDraftHint')
      : t('chat.sessionSettings.projectFixedHint');
  }

  return {
    get value() {
      return view.sshDirectory ? sshChoice : (projectValue ?? '');
    },
    get chosen() {
      return projectChosen;
    },
    get missing() {
      return projectMissing;
    },
    get options() {
      return projectOptions;
    },
    get label() {
      return projectLabel;
    },
    get tooltip() {
      return projectTooltip;
    },
    get remote() {
      return Boolean(remoteDirectory);
    },
    get remoteLabel() {
      return remoteLabel;
    },
    get editor() {
      return sshForm ? sshEditor : null;
    },
    get canUseSsh() {
      return canUseSsh;
    },
    updateDirectory(next) {
      sshEditor.directory = next;
      sshEditor.error = '';
    },
    projectName,
    chooseProject,
    useSsh,
    closeSshEditor,
  };
}
