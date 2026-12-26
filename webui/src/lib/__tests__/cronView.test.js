import { describe, expect, it } from 'vitest';

import {
  applyCronListResponse,
  buildCreateCronPayload,
  buildCronExpression,
  buildUpdateCronPayload,
  createCronFormValues,
  createCronViewState,
  cronFormFingerprint,
  cronNeedsProjectChoice,
  cronScheduleFields,
  describeCronExpression,
  renameCronJob,
  updateCronFormField,
  updateCronSchedule,
  visibleCronJobs,
} from '../cronView.js';

describe('cron form payloads and history projection', () => {
  it('preserves explicit Project choices and patches only changed Run overrides', () => {
    const legacy = createCronFormValues({
      agent_id: 'main',
      schedule_type: 'webhook',
    });
    expect(cronNeedsProjectChoice(legacy)).toBe(true);
    expect(buildUpdateCronPayload(legacy)).not.toHaveProperty(
      'working_project_id',
    );

    const agents = [{ id: 'main', created_at: 'main-stamp' }];
    const form = createCronFormValues(
      {
        agent_id: 'main',
        schedule_type: 'webhook',
        working_project_id: null,
        run_overrides: { model: 'fake/model', thinking_effort: 'high' },
      },
      'UTC',
      agents,
    );
    expect(form.working_project_choice).toBe('workspace');
    expect(cronNeedsProjectChoice(form)).toBe(false);
    const saved = JSON.parse(cronFormFingerprint(form));
    expect(buildUpdateCronPayload(form, saved)).not.toHaveProperty(
      'expected_incarnation',
    );
    expect(buildUpdateCronPayload(form, saved)).not.toHaveProperty(
      'working_project_id',
    );
    expect(buildCreateCronPayload(form)).toMatchObject({
      working_project_id: null,
    });
    expect(buildUpdateCronPayload(form)).not.toHaveProperty('run_overrides');
    form.model_override = '';
    expect(buildUpdateCronPayload(form).run_overrides).toEqual({ model: null });
    form.thinking_effort_override = 'low';
    expect(buildUpdateCronPayload(form).run_overrides).toEqual({
      model: null,
      thinking_effort: 'low',
    });
    updateCronFormField(form, 'session_mode', 'same');
    // Calendar may have pinned another Session since this form opened.
    // Changing only the rule still needs the chosen Agent and Workspace.
    expect(buildUpdateCronPayload(form, saved)).toMatchObject({
      agent_id: 'main',
      expected_incarnation: 'main-stamp',
      working_project_id: null,
      session_id: null,
      session_rule: 'same',
    });
    updateCronFormField(form, 'working_project_choice', 'project:work');
    expect(buildCreateCronPayload(form)).toMatchObject({
      expected_incarnation: 'main-stamp',
      working_project_id: 'work',
      session_rule: 'same',
      run_overrides: { thinking_effort: 'low' },
    });
    expect(buildUpdateCronPayload(form, saved)).toMatchObject({
      working_project_id: 'work',
      session_id: null,
      session_rule: 'same',
    });
    updateCronFormField(form, 'session_mode', 'existing');
    updateCronFormField(form, 'session_id', 'ses-fixed');
    expect(buildUpdateCronPayload(form)).not.toHaveProperty(
      'working_project_id',
    );
    expect(cronNeedsProjectChoice(form)).toBe(false);
    updateCronFormField(form, 'session_mode', 'new');
    expect(cronNeedsProjectChoice(form)).toBe(true);
    updateCronFormField(form, 'agent_id', 'main@work', agents);
    expect(buildCreateCronPayload(form)).not.toHaveProperty(
      'expected_incarnation',
    );
    expect(buildUpdateCronPayload(form, saved)).not.toHaveProperty(
      'expected_incarnation',
    );
    expect(cronNeedsProjectChoice(form)).toBe(false);
    expect(buildCreateCronPayload(form)).not.toHaveProperty(
      'working_project_id',
    );
    updateCronFormField(form, 'agent_id', 'main');
    expect(cronNeedsProjectChoice(form)).toBe(true);
    const providerDefault = createCronFormValues({
      agent_id: 'main',
      run_overrides: { thinking_effort: 'low' },
    });
    providerDefault.thinking_effort_override = '';
    expect(buildUpdateCronPayload(providerDefault).run_overrides).toEqual({
      thinking_effort: null,
    });
  });

  it('sends the job’s own Permission Rules only when they change', () => {
    const rules = { write: 'scratch' };
    const form = createCronFormValues({
      agent_id: 'main',
      permission_rules: rules,
    });
    expect(buildUpdateCronPayload(form)).not.toHaveProperty('permission_rules');
    const fingerprint = cronFormFingerprint(form);
    form.permission_rules = null;
    expect(cronFormFingerprint(form)).not.toBe(fingerprint);
    expect(buildUpdateCronPayload(form).permission_rules).toBeNull();
    const fresh = createCronFormValues();
    expect(buildCreateCronPayload(fresh)).not.toHaveProperty(
      'permission_rules',
    );
    fresh.permission_rules = rules;
    expect(buildCreateCronPayload(fresh).permission_rules).toEqual(rules);
  });

  it('builds interval and repeat payloads while allowing an omitted name', () => {
    const form = createCronFormValues();
    form.agent_id = 'main';
    form.prompt = 'Check status';
    updateCronSchedule(form, {
      frequency: 'interval',
      interval_value: '120',
      interval_unit: 'minutes',
    });
    form.repeat = '3';

    expect(buildCreateCronPayload(form)).toEqual({
      agent_id: 'main',
      prompt: 'Check status',
      schedule_type: 'interval',
      interval_seconds: 7200,
      repeat: 3,
      notification_policy: 'all',
      delivery: { kind: 'app' },
    });
  });

  it('delivers a new job to vBot and round-trips a chat delivery and the last answer', () => {
    // A new job's answers reach vBot unless the form says otherwise.
    expect(createCronFormValues().delivery_kind).toBe('app');

    const job = {
      id: 'job-chat',
      agent_id: 'main',
      name: 'Inbox check',
      prompt: 'Check the inbox',
      schedule_type: 'interval',
      interval_seconds: 3600,
      status: 'active',
      notification_policy: 'all',
      delivery: {
        kind: 'chat',
        channel_id: 'tg-main',
        platform_target: '42',
        thread_id: '7',
      },
      last_outcome: 'success',
      last_run_silent: true,
      last_result: {
        text: 'Two new mails.',
        at: '2026-07-18T16:00:00+00:00',
        run_id: 'run-1',
      },
    };
    const [listed] = visibleCronJobs([job], 'Europe/Berlin');
    expect(listed.last_run_silent).toBe(true);
    expect(listed.last_result).toMatchObject({
      text: 'Two new mails.',
      run_id: 'run-1',
    });
    expect(listed.last_result.at_display).toContain('18:00');

    const form = createCronFormValues(job);
    const saved = cronFormFingerprint(form);
    expect(buildUpdateCronPayload(form).delivery).toEqual(job.delivery);

    // The thread is optional; only a chat carries Channel and chat.
    form.delivery_thread_id = ' ';
    expect(buildUpdateCronPayload(form).delivery).toEqual({
      kind: 'chat',
      channel_id: 'tg-main',
      platform_target: '42',
    });
    form.delivery_kind = 'none';
    expect(cronFormFingerprint(form)).not.toBe(saved);
    expect(buildUpdateCronPayload(form).delivery).toEqual({ kind: 'none' });

    // A job without delivery, as RPC callers create it, delivers nowhere.
    const plain = createCronFormValues({ ...job, delivery: undefined });
    expect(plain.delivery_kind).toBe('none');
    expect(
      visibleCronJobs([{ ...job, last_result: null }])[0].last_result,
    ).toBe(null);
  });

  it('round-trips a watch and sends none for a schedule that cannot watch', () => {
    const job = {
      id: 'job-watch',
      agent_id: 'main',
      name: 'Release check',
      prompt: 'Summarize the new release.',
      schedule_type: 'interval',
      interval_seconds: 3600,
      status: 'active',
      watch: { url: 'https://example.com/releases' },
      last_checked_at: '2026-07-18T16:00:00+00:00',
      last_changed_at: '2026-07-18T15:00:00+00:00',
      last_check_error: 'The watched URL answered HTTP 503',
    };
    const [listed] = visibleCronJobs([job], 'Europe/Berlin');
    expect(listed.watch).toEqual({
      kind: 'url',
      target: 'https://example.com/releases',
      always: false,
    });
    expect(listed.last_checked_at_display).toContain('18:00');
    expect(listed.last_changed_at_display).toContain('17:00');
    expect(listed.last_check_error).toBe('The watched URL answered HTTP 503');
    // The view normalizes listed jobs again.
    expect(visibleCronJobs([listed])[0].watch).toEqual(listed.watch);

    const form = createCronFormValues(job);
    const saved = cronFormFingerprint(form);
    expect(buildUpdateCronPayload(form).watch).toEqual(job.watch);
    form.watch_kind = 'command';
    form.watch_target = ' git log -1 --oneline ';
    expect(cronFormFingerprint(form)).not.toBe(saved);
    expect(buildUpdateCronPayload(form, JSON.parse(saved))).toEqual({
      id: job.id,
      watch: { command: 'git log -1 --oneline' },
      trigger_base: { watch: job.watch },
    });
    // A watch that starts a Run at every due time says so.
    form.watch_always = true;
    expect(buildUpdateCronPayload(form).watch).toEqual({
      command: 'git log -1 --oneline',
      always: true,
    });
    expect(
      createCronFormValues({ ...job, watch: { ...job.watch, always: true } })
        .watch_always,
    ).toBe(true);
    form.watch_kind = 'none';
    expect(buildUpdateCronPayload(form).watch).toBeNull();

    // A new job watches nothing unless the form says so; a one-time job
    // cannot watch, so its check is dropped.
    const draft = createCronFormValues();
    expect(draft.watch_kind).toBe('none');
    draft.agent_id = 'main';
    draft.prompt = 'Check';
    expect(buildCreateCronPayload(draft)).not.toHaveProperty('watch');
    draft.watch_kind = 'url';
    draft.watch_target = 'https://example.com/releases';
    expect(buildCreateCronPayload(draft).watch).toEqual(job.watch);
    updateCronSchedule(draft, { frequency: 'once' });
    expect(buildCreateCronPayload(draft)).not.toHaveProperty('watch');
    expect(visibleCronJobs([{ ...job, watch: null }])[0].watch).toBe(null);
  });

  it('round-trips interval cadence and the repeat limit through the edit form', () => {
    const job = {
      id: 'job-interval',
      agent_id: 'main',
      name: 'Status check',
      prompt: 'Check status',
      schedule_type: 'interval',
      interval_seconds: 10800,
      remaining_runs: 2,
      status: 'active',
    };

    const [normalized] = visibleCronJobs([job]);
    const form = createCronFormValues(job);

    expect(normalized.schedule_description).toBe('every 3h');
    expect(form.frequency).toBe('interval');
    expect(form.interval_value).toBe('3');
    expect(form.interval_unit).toBe('hours');
    expect(form.repeat).toBe('2');
    const saved = JSON.parse(cronFormFingerprint(form));
    form.repeat = '02';
    const unchanged = buildUpdateCronPayload(form, saved);
    expect(unchanged).toEqual({ id: job.id });
    form.interval_value = '4';
    expect(buildUpdateCronPayload(form, saved)).toEqual({
      id: job.id,
      interval_seconds: 14400,
    });
    form.repeat = '4';
    expect(buildUpdateCronPayload(form, saved).repeat).toBe(4);
    form.repeat = '';
    expect(buildUpdateCronPayload(form, saved).repeat).toBeNull();

    updateCronSchedule(form, { frequency: 'once' });
    form.run_at = '2027-01-01T10:00';
    expect(buildUpdateCronPayload(form, { ...saved, repeat: '1' }).repeat).toBe(
      1,
    );
    const once = createCronFormValues({
      ...job,
      schedule_type: 'once',
      interval_seconds: null,
      remaining_runs: 1,
      run_at: '2027-01-01T10:00:00Z',
    });
    expect(cronFormFingerprint(form)).toBe(cronFormFingerprint(once));
    updateCronSchedule(once, { frequency: 'interval' });
    expect(
      buildUpdateCronPayload(once, JSON.parse(cronFormFingerprint(form)))
        .repeat,
    ).toBeNull();
  });

  it('shows persisted instants in the server timezone and sends them back without a per-job timezone', () => {
    const job = {
      id: 'job-once',
      agent_id: 'main',
      name: 'One-time run',
      prompt: 'Run once',
      schedule_type: 'once',
      run_at: '2026-07-18T16:00:00+00:00',
      status: 'active',
    };
    const state = createCronViewState();

    const [normalized] = applyCronListResponse(state, {
      jobs: [job],
      system_timezone: 'Europe/Berlin',
    });
    const form = createCronFormValues(job, state.systemTimezone);

    expect(state.systemTimezone).toBe('Europe/Berlin');
    expect(normalized.schedule_description).toContain('18:00');
    expect(form.name).toBe('One-time run');
    expect(form.run_at).toBe('2026-07-18T18:00');
    expect(buildCreateCronPayload(form)).not.toHaveProperty('timezone');
    expect(buildUpdateCronPayload(form)).not.toHaveProperty('timezone');
    expect(buildUpdateCronPayload(form).run_at).toBe(
      '2026-07-18T16:00:00+00:00',
    );
  });

  it('edits an event job as its event time and sends it as event time text', () => {
    const job = {
      id: 'job-event',
      agent_id: 'main',
      name: 'Prepare review',
      prompt: 'Collect the agenda',
      schedule_type: 'event',
      event_id: 'evt-1',
      event_title: 'Review',
      event_edge: 'start',
      event_offset_minutes: -90,
      remaining_runs: null,
      status: 'active',
    };
    const form = createCronFormValues(job);

    // 90 minutes stay minutes; whole hours or days use the larger unit.
    expect(form).toMatchObject({
      frequency: 'event',
      event_id: 'evt-1',
      event_title: 'Review',
      event_edge: 'start',
      event_direction: 'before',
      event_amount: '90',
      event_unit: 'm',
    });
    // The event's occurrences repeat it, so neither payload has a repeat.
    expect(buildUpdateCronPayload(form)).toMatchObject({
      schedule_type: 'event',
      event_id: 'evt-1',
      event_time: 'start - 90m',
    });
    expect(buildUpdateCronPayload(form)).not.toHaveProperty('repeat');

    updateCronSchedule(form, {
      event_direction: 'after',
      event_edge: 'end',
      event_amount: '2',
      event_unit: 'd',
    });
    expect(form.frequency).toBe('event');
    expect(buildCreateCronPayload({ ...form, repeat: '3' })).toEqual({
      agent_id: 'main',
      name: 'Prepare review',
      prompt: 'Collect the agenda',
      schedule_type: 'event',
      event_id: 'evt-1',
      event_time: 'end + 2d',
      notification_policy: 'all',
      delivery: { kind: 'none' },
    });
    // More than 31 days from the event is no event time.
    updateCronSchedule(form, { event_amount: '32' });
    expect(buildUpdateCronPayload(form).event_time).toBe('');
  });

  it('keeps a webhook job a webhook job and lists its URL and requests', () => {
    const job = {
      id: 'job-hook',
      agent_id: 'main',
      name: 'Triage issues',
      prompt: 'Triage the issue',
      schedule_type: 'webhook',
      remaining_runs: 5,
      status: 'active',
      next_fire_at: null,
      webhook: {
        url: 'https://vbot.example.com/api/hooks/job-hook',
        path: '/api/hooks/job-hook',
        reach: 'internet',
        last_received_at: '2026-07-18T16:00:00+00:00',
        waiting: 2,
        dropped: 1,
        error: 'test-owned-storage-error',
      },
    };
    const [listed] = visibleCronJobs([job], 'Europe/Berlin');
    expect(listed.schedule_type).toBe('webhook');
    expect(listed.webhook).toMatchObject({
      url: 'https://vbot.example.com/api/hooks/job-hook',
      reach: 'internet',
      waiting: 2,
      dropped: 1,
      error: 'test-owned-storage-error',
    });
    expect(listed.webhook.last_received_at_display).toContain('18:00');
    expect(visibleCronJobs([listed])[0].webhook.url).toBe(listed.webhook.url);
    expect(visibleCronJobs([{ ...job, webhook: null }])[0].webhook).toBe(null);

    // Saving keeps the schedule and its run count, with no time and no watch.
    const form = createCronFormValues(job);
    expect(form.frequency).toBe('webhook');
    expect(buildUpdateCronPayload(form)).toEqual({
      id: 'job-hook',
      agent_id: 'main',
      name: 'Triage issues',
      prompt: 'Triage the issue',
      schedule_type: 'webhook',
      session_id: null,
      session_rule: 'new',
      notification_policy: 'all',
      delivery: { kind: 'none' },
      watch: null,
      repeat: 5,
    });

    const draft = createCronFormValues();
    draft.agent_id = 'main';
    draft.prompt = 'Triage the issue';
    draft.watch_kind = 'url';
    draft.watch_target = 'https://example.com/releases';
    updateCronSchedule(draft, { frequency: 'webhook' });
    expect(buildCreateCronPayload(draft)).toEqual({
      agent_id: 'main',
      prompt: 'Triage the issue',
      schedule_type: 'webhook',
      notification_policy: 'all',
      delivery: { kind: 'app' },
    });
  });

  it('keeps an email job on its Channel and filters and lists its mails', () => {
    const job = {
      id: 'job-mail',
      agent_id: 'main',
      name: 'Answer invoices',
      prompt: 'Answer the mail',
      schedule_type: 'email',
      remaining_runs: null,
      status: 'active',
      next_fire_at: null,
      email: {
        channel_id: 'mail-main',
        senders: ['ann@example.com', '@partner.org'],
        subject: 'Invoice',
        last_received_at: '2026-07-18T16:00:00+00:00',
        waiting: 2,
        dropped: 1,
      },
    };
    const [listed] = visibleCronJobs([job], 'Europe/Berlin');
    expect(listed.email).toMatchObject({
      channel_id: 'mail-main',
      senders: ['ann@example.com', '@partner.org'],
      subject: 'Invoice',
      waiting: 2,
      dropped: 1,
    });
    expect(listed.email.last_received_at_display).toContain('18:00');
    expect(visibleCronJobs([listed])[0].email.senders).toEqual(
      listed.email.senders,
    );
    expect(visibleCronJobs([{ ...job, email: null }])[0].email).toBe(null);

    // The senders are edited as one text; saving sends them as a list.
    const form = createCronFormValues(job);
    expect(form.frequency).toBe('email');
    expect(form.email_senders).toBe('ann@example.com, @partner.org');
    const baseline = JSON.parse(cronFormFingerprint(form));
    form.name = 'Invoices';
    expect(buildUpdateCronPayload(form, baseline)).toEqual({
      id: job.id,
      name: 'Invoices',
    });
    form.name = job.name;
    form.email_senders = 'ann@example.com;  bob@example.com';
    form.email_subject = '  ';
    expect(buildUpdateCronPayload(form, baseline)).toEqual({
      id: job.id,
      trigger_base: {
        email: {
          channel_id: 'mail-main',
          senders: ['ann@example.com', '@partner.org'],
          subject: 'Invoice',
        },
      },
      email: {
        channel_id: 'mail-main',
        senders: ['ann@example.com', 'bob@example.com'],
      },
    });

    const draft = createCronFormValues();
    draft.agent_id = 'main';
    draft.prompt = 'Answer the mail';
    updateCronSchedule(draft, { frequency: 'email' });
    draft.email_channel_id = 'mail-main';
    expect(buildCreateCronPayload(draft)).toEqual({
      agent_id: 'main',
      prompt: 'Answer the mail',
      schedule_type: 'email',
      notification_policy: 'all',
      delivery: { kind: 'app' },
      email: { channel_id: 'mail-main' },
    });
    // Leaving the email schedule sends no email trigger.
    updateCronSchedule(draft, { frequency: 'daily' });
    expect(buildCreateCronPayload(draft)).not.toHaveProperty('email');
  });

  it('uses the prompt as a readable fallback for legacy payloads without a name', () => {
    const [job] = visibleCronJobs([
      {
        id: 'legacy-job',
        agent_id: 'main',
        prompt: 'Review weekly reports',
        schedule_type: 'cron',
        cron_expression: '0 9 * * 1',
        status: 'active',
      },
    ]);

    expect(job.name).toBe('Review weekly reports');
  });

  it('detects form edits without including server-only execution state', () => {
    const form = createCronFormValues(null, 'UTC');
    const baseline = cronFormFingerprint(form);
    form.prompt = 'Changed';
    expect(cronFormFingerprint(form)).not.toBe(baseline);
  });

  it('treats a draft differing from the saved job only by payload normalization as saved', () => {
    const job = {
      id: 'job-1',
      agent_id: 'main',
      name: 'Report',
      prompt: 'Summarize the day.',
      schedule_type: 'interval',
      interval_seconds: 3600,
      remaining_runs: 2,
      status: 'active',
    };
    const saved = cronFormFingerprint(createCronFormValues(job, 'UTC'));
    const draft = createCronFormValues(job, 'UTC');
    draft.prompt = 'Summarize the day. \n';
    draft.name = ' Report';
    draft.repeat = '02';
    expect(cronFormFingerprint(draft)).toBe(saved);

    draft.repeat = 'two';
    expect(cronFormFingerprint(draft)).not.toBe(saved);
  });

  it.each([
    ['a Project job', 'builder', 'vbot', 'builder@vbot'],
    ['an Identity job', 'researcher', null, 'researcher'],
  ])(
    'addresses %s by its full target in the form and both payloads',
    (_label, agentId, projectId, address) => {
      const job = {
        id: 'job-1',
        agent_id: agentId,
        project_id: projectId,
        target: address,
        name: 'Work',
        prompt: 'do work',
        schedule_type: 'cron',
        cron_expression: '0 9 * * *',
        status: 'active',
      };
      const form = createCronFormValues(job);

      // The full address is what the dropdown option value and the cron
      // payloads key on; the bare id alone would drop the Project.
      expect(form.agent_id).toBe(address);
      expect(buildCreateCronPayload(form)).toMatchObject({
        agent_id: address,
        name: 'Work',
      });
      expect(buildUpdateCronPayload(form)).toMatchObject({
        agent_id: address,
        name: 'Work',
      });
      // Without a target, the address is formatted from agent_id/project_id.
      const [listed] = visibleCronJobs([{ ...job, target: undefined }]);
      expect(listed.agent_id).toBe(address);
      for (const row of [job, listed]) {
        expect(renameCronJob(row, agentId, 'desk').agent_id).toBe(
          projectId ? row.agent_id : 'desk',
        );
      }
    },
  );
});

describe('cron expressions and the schedule planner', () => {
  it('describes five-field expressions in 24-hour plain text and blanks invalid input', () => {
    expect(describeCronExpression('0 9 * * 1-5')).toBe(
      'At 09:00, Monday through Friday',
    );
    expect(describeCronExpression('30 17 * * *')).toBe('At 17:30');
    for (const blank of [
      '',
      '   ',
      null,
      undefined,
      'not a cron',
      '99 99 * *',
    ]) {
      expect(describeCronExpression(blank)).toBe('');
    }
  });

  it.each([
    ['5 * * * *', { frequency: 'hourly', minute: '5' }],
    ['30 7 * * *', { frequency: 'daily', time: '07:30' }],
    ['0 9 * * 1-5', { frequency: 'weekly', weekdays: [1, 2, 3, 4, 5] }],
    ['0 9 * * 1,3,5', { frequency: 'weekly', weekdays: [1, 3, 5] }],
    ['0 18 * * 0,6', { frequency: 'weekly', weekdays: [6, 0] }],
    ['0 9 31 * *', { frequency: 'monthly', month_day: '31' }],
  ])('reads %s into the planner and builds it back', (expression, fields) => {
    const parsed = cronScheduleFields(expression);
    expect(parsed).toMatchObject(fields);
    expect(buildCronExpression(parsed)).toBe(expression);
  });

  it('normalizes equivalent weekday spellings to Monday-first days and ranges', () => {
    const parsed = cronScheduleFields('0 9 * * 7,1,2,3');
    expect(parsed.weekdays).toEqual([1, 2, 3, 0]);
    expect(buildCronExpression(parsed)).toBe('0 9 * * 0-3');

    const fullWeek = cronScheduleFields('0 9 * * 1-1');
    expect(fullWeek.weekdays).toEqual([1, 2, 3, 4, 5, 6, 0]);
    expect(buildCronExpression({ ...fullWeek, time: '10:00' })).toBe(
      '0 10 * * 0-6',
    );
  });

  it.each([
    '*/15 * * * *',
    '0 9 1 1 *',
    '0 9 1 * 1',
    '0 8-17 * * *',
    '0 9 * * MON',
    'not a cron',
  ])('keeps %s as a custom expression', (expression) => {
    expect(cronScheduleFields(expression).frequency).toBe('custom');
  });

  it('builds no expression while planner fields are incomplete', () => {
    const base = cronScheduleFields('0 9 * * *');
    expect(buildCronExpression({ ...base, time: '' })).toBe('');
    expect(
      buildCronExpression({ ...base, frequency: 'weekly', weekdays: [] }),
    ).toBe('');
    expect(
      buildCronExpression({ ...base, frequency: 'monthly', month_day: '32' }),
    ).toBe('');
    expect(
      buildCronExpression({ ...base, frequency: 'hourly', minute: '60' }),
    ).toBe('');
  });

  it('keeps the persisted schedule in step with planner edits', () => {
    const form = createCronFormValues();
    expect(form).toMatchObject({
      frequency: 'daily',
      schedule_type: 'cron',
      cron_expression: '0 9 * * *',
    });

    updateCronSchedule(form, { frequency: 'weekly', time: '07:30' });
    expect(form.cron_expression).toBe('30 7 * * 1-5');

    // A one-time schedule gets its fixed repeat limit and gives it back.
    updateCronSchedule(form, { frequency: 'once' });
    expect(form).toMatchObject({ schedule_type: 'once', repeat: '1' });
    updateCronSchedule(form, { frequency: 'interval' });
    expect(form).toMatchObject({ schedule_type: 'interval', repeat: '' });

    // Custom keeps the last expression editable and syncs the planner fields
    // from hand edits, so switching back continues from them.
    updateCronSchedule(form, { frequency: 'custom' });
    expect(form).toMatchObject({
      schedule_type: 'cron',
      cron_expression: '30 7 * * 1-5',
    });
    updateCronSchedule(form, { cron_expression: '15 6 * * 2' });
    updateCronSchedule(form, { frequency: 'weekly' });
    expect(form.cron_expression).toBe('15 6 * * 2');
  });
});

it('keeps Automations in name order across Run activity changes', () => {
  const jobs = [
    { id: 'first', name: 'Watch', last_completed_at: '2026-10-24T10:00:00Z' },
    { id: 'second', name: 'Findings' },
  ];
  expect(visibleCronJobs(jobs).map((job) => job.id)).toEqual([
    'second',
    'first',
  ]);
});
