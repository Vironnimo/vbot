// Public Projects surface. Internal modules own editor reconciliation,
// dialog workflows and pure form/team/scan projections.
export { createProjectsController } from './projectsView/controller.js';
export {
  createProjectsState,
  PROJECT_THINKING_EFFORT_NO_DEFAULT,
  PROJECT_THINKING_EFFORT_OPTIONS,
  projectTeamToolNames,
  buildSkillToggleSections,
  hasManageChanges,
  hasProjectLocation,
  buildDefaultAgentOptions,
  needsRePoint,
  projectTeam,
  projectAgentTargetSummary,
  memberFieldIsOverridden,
  normalizeScanReport,
  folderSourcePath,
  sourceKind,
  reorderSourcesOfKind,
  addSkillFolderSource,
} from './projectsView/presentation.js';
