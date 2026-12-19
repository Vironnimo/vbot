import { expect, it } from 'vitest';

import { t } from '$lib/i18n.js';
import { remainingRunsLabel, scheduleRowDetails } from '../presentation.js';

it('distinguishes a consumed startup attempt from a failure before admission', () => {
  const failed = {
    schedule_type: 'startup',
    startup_mode: 'once',
    status: 'failed',
  };
  expect(remainingRunsLabel({ ...failed, remaining_runs: 0 })).toBe('0');
  expect(remainingRunsLabel({ ...failed, remaining_runs: 1 })).toBe('1');
  expect(remainingRunsLabel({ ...failed, remaining_runs: null })).toBe('1');
});

it('shows the calling program and any additional recipient on the Automation card', () => {
  function targetTrail(delivery) {
    const card = scheduleRowDetails({ schedule_type: 'task', delivery });
    return card.rows.find(({ label }) => label === t('cron.detail.target'))
      .trail;
  }
  expect(targetTrail({ kind: 'none' })).toContain(t('cron.card.toCaller'));
  expect(targetTrail({ kind: 'app' })).toContain(
    t('cron.card.toCallerAndTarget', { target: t('cron.delivery.app') }),
  );
  expect(
    targetTrail({
      kind: 'chat',
      channel_id: 'team',
      platform_target: 'room',
      thread_id: '7',
    }),
  ).toContain(
    t('cron.card.toCallerAndTarget', {
      target: t('cron.delivery.chatThread', {
        chat: 'room',
        channel: 'team',
        thread: '7',
      }),
    }),
  );
});
