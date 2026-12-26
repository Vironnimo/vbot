<script>
  import { qualifyAgentAddress } from '$lib/agentAddress.js';
  import { revealApprovalCard } from '$lib/permissionApprovals.js';
  import { t } from '$lib/i18n.js';
  import {
    isSubAgentSpawnTool,
    subAgentAgentId,
    subAgentNavigationTarget,
  } from '$lib/chatTimelinePresentation.js';

  let { child, runId, requests } = $props();
  const subAgent = $derived(isSubAgentSpawnTool(child));
  // A Tool waits on its own call. A Sub-Agent waits on the first
  // unanswered request in the Session it started.
  const waiting = $derived.by(() => {
    if (subAgent) {
      const target = subAgentNavigationTarget(child);
      if (!target) return null;
      return requests.find(
        (request) =>
          request.session_id === target.sessionId &&
          qualifyAgentAddress(request.agent_id, request.project_id) ===
            target.agentId,
      );
    }
    if (!child?.toolCallId) return null;
    return requests.find(
      (request) =>
        request.run_id === runId && request.tool_call_id === child.toolCallId,
    );
  });
</script>

{#if waiting}
  <button
    type="button"
    class="run-approval-wait"
    onclick={() => revealApprovalCard(waiting.id)}
  >
    <span
      >{subAgent
        ? t('approvals.subAgentWaiting', {
            agent: subAgentAgentId(child),
          })
        : t('approvals.waiting')}</span
    >
    <span class="run-approval-wait__action">{t('approvals.answerBelow')}</span>
  </button>
{/if}
