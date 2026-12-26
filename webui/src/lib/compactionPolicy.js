import { t } from './i18n.js';

export const DEFAULT_COMPACTION_POLICY = Object.freeze({
  enabled: true,
  trigger: Object.freeze({ type: 'context_ratio', threshold: 0.8 }),
  strategy: Object.freeze({
    type: 'summary_tail',
    tail_tokens: 15000,
    summary_model: null,
  }),
});

export const COMPACTION_TRIGGER_TYPES = Object.freeze([
  'context_ratio',
  'input_tokens',
]);
export const COMPACTION_STRATEGY_TYPES = Object.freeze([
  'summary_tail',
  'continuation',
]);

export function normalizeCompactionPolicy(value) {
  const policy = isObject(value) ? value : DEFAULT_COMPACTION_POLICY;
  const trigger = isObject(policy.trigger) ? policy.trigger : {};
  const strategy = isObject(policy.strategy) ? policy.strategy : {};
  const triggerType = COMPACTION_TRIGGER_TYPES.includes(trigger.type)
    ? trigger.type
    : 'context_ratio';
  const strategyType = COMPACTION_STRATEGY_TYPES.includes(strategy.type)
    ? strategy.type
    : 'summary_tail';
  return {
    enabled: policy.enabled !== false,
    trigger: normalizeTrigger(trigger, triggerType),
    strategy:
      strategyType === 'continuation'
        ? { type: strategyType }
        : {
            type: strategyType,
            tail_tokens: tokenCount(strategy.tail_tokens, 15000),
            summary_model: textOrNull(strategy.summary_model),
          },
  };
}

function normalizeTrigger(trigger, triggerType) {
  if (triggerType === 'input_tokens') {
    return {
      type: triggerType,
      tokens: tokenCount(trigger.tokens, 100000),
    };
  }
  const normalized = {
    type: triggerType,
    threshold: ratio(trigger.threshold),
  };
  // Invalid drafts must remain distinct from explicitly clearing the cap.
  if (trigger.tokens != null && trigger.tokens !== '') {
    normalized.tokens = tokenCount(trigger.tokens);
  }
  return normalized;
}

export function compactionPoliciesEqual(left, right) {
  return (
    JSON.stringify(normalizeCompactionPolicy(left)) ===
    JSON.stringify(normalizeCompactionPolicy(right))
  );
}

export function buildCompactionPolicyPayload(value) {
  return normalizeCompactionPolicy(value);
}

// Only missing fields receive defaults. Keep invalid input in the draft
// through comparisons, edits to other fields and autosave retries.
function tokenCount(value, fallback) {
  if (value === undefined) return fallback;
  return validTokenCount(value) ? Number(value) : value;
}

function validTokenCount(value) {
  return (
    /^\d+$/.test(String(value)) &&
    Number.isSafeInteger(Number(value)) &&
    Number(value) > 0
  );
}

export function invalidCompactionCap(policy) {
  const trigger = policy?.trigger;
  const value = trigger?.tokens;
  if (trigger?.type === 'input_tokens' || value == null || value === '')
    return false;
  return !validTokenCount(value);
}

function ratio(value = 0.8) {
  const parsed = Number(String(value).replace(',', '.'));
  return validRatio(parsed) ? parsed : value;
}

function validRatio(value) {
  return Number.isFinite(value) && value > 0 && value <= 1;
}

// Key errors by the editor's control id suffix for inline feedback and focus.
export function compactionPolicyErrors(value) {
  if (!value) return null;
  const { trigger, strategy } = normalizeCompactionPolicy(value);
  const errors = {};
  if (
    strategy.type === 'summary_tail' &&
    !validTokenCount(strategy.tail_tokens)
  )
    errors['tail-tokens'] = t('compaction.invalidTokenCount');
  if (trigger.type === 'input_tokens') {
    if (!validTokenCount(trigger.tokens))
      errors.tokens = t('compaction.invalidTokenCount');
  } else {
    if (!validRatio(trigger.threshold))
      errors.threshold = t('compaction.trigger.invalidThreshold');
    if (invalidCompactionCap({ trigger }))
      errors['max-tokens'] = t('compaction.trigger.invalidCap');
  }
  return Object.keys(errors).length ? errors : null;
}

function textOrNull(value) {
  const text =
    value === null || value === undefined ? '' : String(value).trim();
  return text || null;
}

function isObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}
