// @vitest-environment jsdom
import { describe, expect, it, vi, afterEach } from 'vitest';
import {
  button,
  calls,
  choose,
  createFactoryBridge,
  withAssignment,
  fill,
  render,
  settle,
  t,
} from './FactoryPage.support.js';

describe('FactoryPage', () => {
  afterEach(() => vi.unstubAllGlobals());
  it('keeps the first Leader draft mounted between Factory bootstrap and Chat acceptance', async () => {
    const { bridge, state, operation } = createFactoryBridge({
      established: false,
    });
    const binding = state.conversation;
    state.conversation = {
      draft_target: JSON.stringify({ project_id: 'project-b' }),
      profile_available: true,
    };
    await render(bridge, '/project/project-b');
    const draft = bridge.mountSession.mock.calls[0][6];
    expect(draft).toMatchObject({
      writable: true,
      draftTarget: state.conversation.draft_target,
    });
    expect(calls(operation, 'factory.create')).toHaveLength(0);
    state.factories.push({
      id: 'fac-one',
      project_id: 'project-b',
      state: 'active',
    });
    state.conversation = binding;
    bridge.invalidate({ resource: 'factories' });
    bridge.invalidate({ resource: 'topics' });
    await settle();
    expect(bridge.mountSession).toHaveBeenCalledTimes(1);
    await draft.onResolved({
      topic_id: binding.topic.id,
      ...binding.session_binding,
    });
    await settle();
    expect(bridge.mountSession.mock.calls.at(-1)[6]).toMatchObject({
      generationId: 'generation-1',
      writable: true,
    });
  });
  it('only binds a new assignment on first send and retains the draft across refreshes', async () => {
    const { bridge, operation } = withAssignment();
    await render(bridge, '/factory/fac-one');
    button(t('factory.assignment.new')).click();
    await settle();
    const binding = bridge.mountSession.mock.calls.at(-1)[6];
    expect(JSON.parse(binding.draftTarget)).toEqual({
      project_id: 'project-a',
      new_assignment: true,
    });
    expect(binding.draftKey).toBeTruthy();
    bridge.invalidate({ resource: 'assignments' });
    await settle();
    expect(bridge.mountSession.mock.calls.at(-1)[6]).toBe(binding);
    expect(calls(operation, 'assignment.create')).toHaveLength(0);
    await binding.onResolved({ assignment_id: 'a' });
    await settle();
    expect(bridge.replaceRoute).toHaveBeenCalledWith('/assignment/a');
    expect(bridge.mountSession.mock.calls.at(-1)[6]).toMatchObject({
      writable: true,
      generationId: 'gen-1',
    });
  });

  it('lets a Leader without a Session accept an input before capacity becomes available', async () => {
    const { bridge, detail } = withAssignment();
    const leader = detail.participants[0];
    leader.session = null;
    await render(bridge, '/assignment/a');
    const draft = bridge.mountSession.mock.calls[0][6];
    expect(JSON.parse(draft.draftTarget)).toEqual({
      project_id: 'project-a',
      assignment_id: 'a',
    });
    leader.session = leader.sessions[0];
    bridge.invalidate({ resource: 'assignments' });
    await settle();
    expect(bridge.mountSession).toHaveBeenCalledTimes(1);
    await draft.onResolved({ assignment_id: 'a' });
    await settle();
    expect(bridge.mountSession.mock.calls.at(-1)[6]).toMatchObject({
      writable: true,
      generationId: 'gen-1',
    });
  });

  it('routes decisions, Permissions and blocked reviews separately and retries one exact response', async () => {
    const { bridge, operation, respond, dashboard } = withAssignment();
    dashboard.decisions.push({
      ...dashboard.decisions[0],
      id: 'optional',
      required: false,
    });
    await render(bridge, '/factory/fac-one');
    const attention = document.querySelector(
      '[aria-label="' + t('factory.dashboard.needsAttention') + '"]',
    );
    expect(attention.querySelector('.factory-count').textContent.trim()).toBe(
      '4',
    );
    button(t('factory.run.openInChat')).click();
    expect(bridge.openSession).toHaveBeenCalledWith({
      agent_id: 'planner',
      session_id: 's1',
      project_id: 'project-a',
    });
    button(t('factory.review.resume')).click();
    await settle();
    expect(calls(operation, 'review.resume')[0][1]).toEqual({
      job_run_id: 'jrun-done',
    });
    button(t('factory.decision.review'), attention).click();
    await settle();
    expect(bridge.pushRoute).toHaveBeenCalledWith('/assignment/a/decision/d');
    expect(document.body.textContent).toContain('Recorded a855d9a');
    button(t('factory.result.preview')).click();
    expect(bridge.openExternalUrl).toHaveBeenCalledWith(
      'https://demo.test/compact',
    );
    expect(
      [...document.querySelectorAll('button')].filter(
        (item) => item.textContent.trim() === t('factory.result.preview'),
      ),
    ).toHaveLength(1);
    const choice = t('factory.decision.chooseOption', { title: 'Large' });
    respond.mockRejectedValueOnce(new Error('timeout'));
    button(choice).click();
    await settle();
    bridge.invalidate();
    await settle();
    expect(respond).toHaveBeenCalledTimes(1);
    button(choice).click();
    await settle();
    expect(respond.mock.calls[0][0]).toEqual({
      assignment_id: 'a',
      decision_id: 'd',
      action: 'choose',
      option_id: '2',
      result_revision: 1,
      brief_revision: 1,
      request_id: expect.any(String),
    });
    expect(respond.mock.calls[1]).toEqual(respond.mock.calls[0]);
    expect(button(choice)).toBeUndefined();
  });

  it('shows no result version on a question about the brief alone', async () => {
    const { bridge, detail } = withAssignment();
    detail.results = [];
    detail.assignment.result_revision = 0;
    detail.decisions[0].result_revision = 0;
    detail.decisions[0].options[0].revision = 1;
    await render(bridge, '/assignment/a/decision/d');
    expect(
      document.querySelector('.options article').textContent,
    ).not.toContain(t('factory.result.version', { revision: 1 }));
  });

  it('shows reviewed refs as a manual handoff and keeps other options selectable', async () => {
    const { bridge, detail, respond } = withAssignment();
    const merge = {
      repository: 'demo',
      source_ref: 'refs/heads/prototype',
      source_sha: '1'.repeat(40),
      target_ref: 'refs/heads/main',
      target_sha: '2'.repeat(40),
    };
    Object.assign(detail.decisions[0].options[0], merge);
    await render(bridge, '/assignment/a/decision/d');
    const handoff = document.querySelector('.options article');
    for (const value of Object.values(merge)) {
      expect(handoff.textContent).toContain(value);
    }
    expect(
      button(t('factory.decision.chooseOption', { title: 'Compact' })),
    ).toBeUndefined();
    expect(
      button(t('factory.decision.chooseOption', { title: 'Large' })),
    ).toBeDefined();
    expect(button(t('factory.result.request'))).toBeDefined();
    expect(respond).not.toHaveBeenCalled();
  });

  it('keeps targeted feedback on the viewed revision while a new result arrives', async () => {
    const { bridge, detail, respond } = withAssignment();
    await render(bridge, '/assignment/a/decision/d');
    button(t('factory.result.request')).click();
    await settle();
    await choose('factory-feedback-option', 'Compact');
    fill('factory-feedback', 'Increase the spacing');
    detail.decisions[0].state = 'superseded';
    detail.results.unshift({
      revision: 2,
      brief_revision: 1,
      outcome: 'Second draft',
      options: [],
    });
    detail.assignment.result_revision = 2;
    bridge.invalidate({ resource: 'assignments' });
    await settle();
    expect(document.getElementById('factory-feedback').value).toBe(
      'Increase the spacing',
    );
    expect(button(t('factory.result.showLatest'))).toBeDefined();
    button(t('factory.result.send')).click();
    await settle();
    expect(respond.mock.calls[0][0]).toEqual({
      assignment_id: 'a',
      decision_id: 'd',
      action: 'request_changes',
      option_id: '1',
      feedback: 'Increase the spacing',
      result_revision: 1,
      brief_revision: 1,
      request_id: expect.any(String),
    });
  });

  it('opens the Board source Session read-only, returns to the Leader and scopes lifecycle controls', async () => {
    const { bridge, operation } = withAssignment();
    await render(bridge, '/assignment/a');
    expect(calls(operation, 'board.get')).toHaveLength(0);
    const board = document.querySelector('details.board');
    board.open = true;
    board.dispatchEvent(new Event('toggle'));
    await settle();
    expect(board.textContent).toContain('Verified build 921d8d2');
    expect(board.textContent).toContain('demo/actual');
    button(t('factory.chat.openSession'), board).click();
    await settle();
    expect(bridge.pushRoute).toHaveBeenCalledWith(
      '/assignment/a/participant/p2',
    );
    expect(bridge.mountSession.mock.calls.at(-1)[6]).toMatchObject({
      generationId: 'gen-2',
      writable: false,
    });
    button(t('factory.assignment.back')).click();
    await settle();
    expect(bridge.mountSession.mock.calls.at(-1)[6]).toMatchObject({
      generationId: 'gen-1',
      writable: true,
    });
    button(t('factory.assignment.pause')).click();
    await settle();
    expect(calls(operation, 'assignment.pause')[0][1]).toEqual({
      assignment_id: 'a',
      revision: 4,
    });
    expect(bridge.mountSession.mock.calls.at(-1)[6]).toMatchObject({
      generationId: 'gen-1',
      writable: false,
    });
    button(t('factory.assignment.stop')).click();
    await settle();
    expect(calls(operation, 'assignment.stop')).toHaveLength(0);
    button(
      t('factory.assignment.stop'),
      document.querySelector('[role="dialog"]'),
    ).click();
    await settle();
    expect(calls(operation, 'assignment.stop')[0][1]).toEqual({
      assignment_id: 'a',
      revision: 4,
    });
  });

  it('keeps the review outcome and follow-up assignment available after a Job leaves the dashboard', async () => {
    const { bridge, state, dashboard } = withAssignment();
    dashboard.reviews = [];
    state.reviews['jrun-done'] = {
      job_run_id: 'jrun-done',
      state: 'resolved',
      disposition: 'Confirmed on build 728',
      transferred_to: 'a',
    };
    await render(bridge, '/job-run/jrun-done');
    expect(document.body.textContent).toContain('Confirmed on build 728');
    expect(button(t('factory.review.resume'))).toBeUndefined();
    button(t('factory.assignment.open')).click();
    await settle();
    expect(bridge.pushRoute).toHaveBeenCalledWith('/assignment/a');
  });

  it('prevents a draft for one Job question from answering the next one', async () => {
    const { bridge, state, operation } = createFactoryBridge();
    await render(bridge, '/job-run/jrun-attn');
    fill('job-run-reply', 'Reply to the first question');
    bridge.invalidate();
    await settle();
    expect(document.getElementById('job-run-reply').value).toBe(
      'Reply to the first question',
    );
    state.runs[0].attempt++;
    state.runs[0].question = 'Second question';
    bridge.invalidate({ resource: 'job_runs' });
    await settle();
    expect(document.getElementById('job-run-reply').value).toBe('');
    expect(calls(operation, 'job_run.reply')).toHaveLength(0);
  });

  it('keeps restored Job controls inert until the server confirms the current turn', async () => {
    const { bridge, state, operation } = createFactoryBridge();
    const route = '/job-run/jrun-attn';
    const cached = {
      route,
      factory: state.factories[0],
      selectedRun: structuredClone(state.runs[0]),
      drafts: { 'job:jrun-attn:1': { text: 'Answer on the old turn' } },
    };
    const current = Promise.withResolvers();
    const fallback = operation.getMockImplementation();
    operation.mockImplementation((name, args) =>
      name === 'job_run.get' ? current.promise : fallback(name, args),
    );
    bridge.viewMemory = { read: () => cached, write: vi.fn() };
    await render(bridge, route);
    const send = button(t('factory.run.sendReply'));
    expect(send.closest('.factory-content').inert).toBe(true);
    send.click();
    await settle();
    expect(calls(operation, 'job_run.reply')).toHaveLength(0);
    current.resolve({
      run: { ...state.runs[0], state: 'done', question: '', attempt: 2 },
    });
    await settle();
    expect(button(t('factory.run.sendReply'))).toBeUndefined();
    expect(calls(operation, 'job_run.reply')).toHaveLength(0);
  });

  it('sets up a new Factory for a Project without one', async () => {
    vi.stubGlobal('crypto', {});
    const { bridge, operation } = createFactoryBridge({ established: false });
    bridge.readModelFavorites.mockResolvedValue({ models: ['demo/reviewer'] });
    bridge.viewMemory = {
      read: () => ({ route: '/project/project-b', catalog: { projects: [] } }),
      write: vi.fn(),
    };
    await render(bridge, '/project/project-b');

    expect(document.body.textContent).toContain(t('factory.noFactory'));
    button(t('factory.setup.button')).click();
    await settle();

    // Closing the dialog directly releases the open Leader picker's catalog.
    document.getElementById('factory-setup-leader').click();
    await settle();
    const fallback = operation.getMockImplementation();
    operation.mockImplementationOnce(async (name, args) => {
      const result = await fallback(name, args);
      result.catalog.projects[1].name = 'Renamed project';
      return result;
    });
    bridge.invalidate({ resource: 'agents' });
    await settle();
    const project = document.getElementById('factory-project');
    expect(project.textContent).toContain('Project B');
    button(
      t('common.cancel'),
      document.querySelector('[role="dialog"]'),
    ).click();
    await settle();
    expect(project.textContent).toContain('Renamed project');

    button(t('factory.setup.button')).click();
    await settle();
    fill('factory-setup-leader-name', 'Atlas');
    document.getElementById('factory-setup-model').click();
    await settle();
    const options = document.querySelectorAll('[role="option"]');
    expect(options[0].textContent).toContain('demo/reviewer');
    document.querySelector('.searchable-dropdown__favorite').click();
    await settle();
    expect(bridge.setModelFavorite).toHaveBeenCalledWith(
      'demo/reviewer',
      false,
    );
    expect(options[1].textContent).toContain('demo/worker');
    options[1].click();
    await settle();
    fill('factory-setup-remit', 'Ship project B');
    button(
      t('factory.setup.button'),
      document.querySelector('[role="dialog"]'),
    ).click();
    await settle();

    expect(calls(operation, 'factory.create')[0][1]).toMatchObject({
      project_id: 'project-b',
      leader_name: 'Atlas',
      request_id: expect.any(String),
      leader_model: 'demo/worker',
      remit: 'Ship project B',
    });
    expect(document.body.textContent).toContain('Beta Factory');
  });

  it('renders Overview with Leader Chat, Needs Attention reply, Running cancel, Upcoming, and Recent runs', async () => {
    const { bridge, operation } = createFactoryBridge();
    await render(bridge, '/factory/fac-one');

    // The host owns the composer and direct Chat controls for the bound generation.
    const chatSection = document.querySelector('.chat');
    expect(button(t('factory.chat.editAgent'), chatSection)).toBeUndefined();
    expect(button(t('factory.chat.new'), chatSection)).toBeDefined();
    expect(bridge.mountSession).toHaveBeenCalledWith(
      expect.anything(),
      'native.top-1',
      'mem-leader',
      expect.any(Function),
      'compact',
      null,
      expect.objectContaining({ writable: true, generationId: 'generation-1' }),
    );
    expect(calls(operation, 'conversation.send')).toHaveLength(0);

    // Dashboard sections (Recent Job Runs only lists finished runs)
    expect(document.body.textContent).toContain(
      'Should I proceed with migration?',
    );
    expect(document.body.textContent).toContain('All 42 checks passed.');
    expect(document.body.textContent).toContain('0 9 * * 1-5');
    const recentPanel = document.querySelector(
      `[aria-label="${t('factory.dashboard.recent')}"]`,
    );
    expect(recentPanel?.textContent).toContain('All 42 checks passed.');
    expect(recentPanel?.textContent).not.toContain('Release Notes');

    // Inline reply on needs_attention run
    fill('reply-jrun-attn', 'Yes, proceed');
    button(t('factory.dashboard.reply')).click();
    await settle();
    expect(calls(operation, 'job_run.reply')[0][1]).toEqual({
      run_id: 'jrun-attn',
      text: 'Yes, proceed',
      attempt: 1,
      request_id: expect.any(String),
    });

    // Cancel on running run
    const runningPanel = document.querySelector(
      `[aria-label="${t('factory.dashboard.running')}"]`,
    );
    const activeRow = [
      ...runningPanel.querySelectorAll('.factory-dash-item'),
    ].find((node) => node.textContent.includes('Release Notes'));
    button(t('factory.dashboard.cancel'), activeRow).click();
    await settle();
    expect(calls(operation, 'job_run.cancel')[0][1]).toEqual({
      run_id: 'jrun-active',
    });
  });

  it('manages Jobs, triggers one-click runs, creates Jobs with triggers, and reveals webhook secrets', async () => {
    const { bridge, operation, state } = createFactoryBridge();
    document.documentElement.lang = '';
    await render(bridge, '/factory/fac-one/jobs');

    expect(document.documentElement.lang).toBe(bridge.context.locale);
    expect(document.body.textContent).toContain('Nightly Check');
    expect(document.body.textContent).toContain(t('factory.jobs.automatic'));
    expect(document.body.textContent).toContain('Release Notes');
    expect(document.body.textContent).toContain(t('factory.jobs.onDemand'));
    expect(document.body.textContent).toContain(
      t('factory.jobs.leaderDefault'),
    );

    // One-click Trigger button
    const firstJobCard = document.querySelector('[data-job-id="fjob-auto"]');
    button(t('factory.jobs.triggerNow'), firstJobCard).click();
    await settle();
    expect(calls(operation, 'job.trigger')[0][1]).toEqual({
      job_id: 'fjob-auto',
    });
    expect(document.body.textContent).toContain(t('factory.jobs.triggered'));

    // Create a new Job with a webhook trigger
    button(t('factory.jobs.new')).click();
    await settle();
    fill('job-name', 'PR Triage');
    fill('job-prompt', 'Triage incoming PR');
    fill('job-description', 'Runs on webhook');
    const activate = () => button(t('factory.jobs.activateLeader'));
    expect(activate().getAttribute('aria-checked')).toBe('false');
    activate().click();
    button(t('factory.jobs.addWebhook')).click();
    await settle();
    button(t('factory.jobs.save')).click();
    await settle();

    expect(calls(operation, 'job.create')[0][1]).toMatchObject({
      factory_id: 'fac-one',
      name: 'PR Triage',
      prompt: 'Triage incoming PR',
      description: 'Runs on webhook',
      agent_member_id: '',
      enabled: true,
      activate_leader: true,
    });

    // Edit newly created Job to reveal & rotate webhook secret
    const createdCard = [
      ...document.querySelectorAll('.factory-job-card'),
    ].find((node) => node.textContent.includes('PR Triage'));
    button(t('factory.jobs.edit'), createdCard).click();
    await settle();
    expect(document.querySelector('[data-webhook-url]')?.textContent).toContain(
      '/hooks/',
    );
    expect(activate().getAttribute('aria-checked')).toBe('true');
    activate().click();

    // Host status can change while the Job revision and local edit stay put.
    const created = state.jobs.at(-1);
    const hook = created.triggers[0];
    hook.webhook_url = 'https://vbot.test/hooks/replaced';
    hook.last_fire = '2026-11-27T09:00:00Z';
    bridge.invalidate({ resource: 'jobs' });
    await settle();
    expect(document.querySelector('[data-webhook-url]').textContent).toBe(
      hook.webhook_url,
    );
    expect(
      document.querySelector('[data-trigger-status]').textContent.trim(),
    ).not.toBe('');
    expect(activate().getAttribute('aria-checked')).toBe('false');
    button(t('factory.trigger.showSecret')).click();
    await settle();
    expect(calls(operation, 'job.secret')[0][1]).toMatchObject({
      factory_id: 'fac-one',
    });
    expect(
      document.querySelector('[data-webhook-secret]')?.textContent,
    ).toContain('secret-');
    button(t('factory.jobs.save')).click();
    await settle();
    expect(calls(operation, 'job.update')[0][1]).toEqual({
      job_id: created.id,
      expected_revision: 1,
      activate_leader: false,
    });
  });

  it('rebases open Job edits after invalidation and a racing save without reverting other changes', async () => {
    const { bridge, state, operation } = createFactoryBridge();
    const job = state.jobs[0];
    await render(bridge, '/factory/fac-one/jobs');
    button(
      t('factory.jobs.edit'),
      document.querySelector('[data-job-id="fjob-auto"]'),
    ).click();
    await settle();
    const prompt = fill('job-prompt', 'Local instructions');
    const name = fill('job-name', 'Local name');
    const schedule = fill('factory-trigger-trg-cron-schedule', '0 10 * * 1-5');
    Object.assign(job, { revision: 2, name: 'Remote name' });
    job.triggers[0].next_fire = '2026-11-27T09:00:00Z';
    bridge.invalidate({ resource: 'jobs' });
    await settle();
    expect(name.value).toBe('Remote name');
    expect(
      document.querySelector('[role="dialog"] [role="status"]'),
    ).not.toBeNull();
    expect(prompt.value).toBe('Local instructions');
    expect(schedule.value).toBe('0 10 * * 1-5');

    // A second writer wins between reading revision 2 and saving it.
    Object.assign(job, { revision: 3, enabled: false });
    button(t('factory.jobs.save')).click();
    await settle();
    expect(calls(operation, 'job.update')[0][1].expected_revision).toBe(2);
    expect(document.getElementById('job-prompt')).toBe(prompt);
    expect(prompt.value).toBe('Local instructions');
    button(t('factory.jobs.save')).click();
    await settle();
    expect(calls(operation, 'job.update')[1][1]).toEqual({
      job_id: job.id,
      expected_revision: 3,
      prompt: 'Local instructions',
      triggers: [
        {
          id: 'trg-cron',
          type: 'schedule',
          title: 'Weekday morning',
          schedule: '0 10 * * 1-5',
          enabled: true,
        },
      ],
    });
    expect(job).toMatchObject({
      name: 'Remote name',
      enabled: false,
      prompt: 'Local instructions',
    });
    expect(document.getElementById('job-prompt')).toBeNull();
  });

  it('keeps later input during a Job save and never turns a deleted Job into a create', async () => {
    const { bridge, state, operation } = createFactoryBridge();
    await render(bridge, '/factory/fac-one/jobs');
    button(
      t('factory.jobs.edit'),
      document.querySelector('[data-job-id="fjob-auto"]'),
    ).click();
    await settle();
    fill('job-prompt', 'Submitted');
    button(t('factory.jobs.save')).click();
    const prompt = fill('job-prompt', 'Later input');
    await settle();
    expect(state.jobs[0].prompt).toBe('Submitted');
    expect(document.getElementById('job-prompt')).toBe(prompt);
    expect(prompt.value).toBe('Later input');
    state.jobs.shift();
    bridge.invalidate({ resource: 'jobs' });
    await settle();
    expect(button(t('factory.jobs.save')).disabled).toBe(true);
    expect(calls(operation, 'job.update')).toHaveLength(1);
    expect(calls(operation, 'job.create')).toHaveLength(0);
  });

  it('renders Job Run detail with SessionEmbed, Open in Chat, reply, and cancel', async () => {
    const { bridge, operation } = createFactoryBridge();
    await render(bridge, '/job-run/jrun-attn');

    expect(document.body.textContent).toContain('Nightly Check');
    expect(document.body.textContent).toContain(
      'Should I proceed with migration?',
    );
    expect(bridge.mountSession).toHaveBeenCalled();

    button(t('factory.run.openInChat')).click();
    expect(bridge.openSession).toHaveBeenCalledWith({
      agent_id: 'builder',
      project_id: 'project-a',
      session_id: 'sess-attn',
    });

    fill('job-run-reply', 'Proceed now');
    button(t('factory.run.sendReply')).click();
    await settle();
    expect(calls(operation, 'job_run.reply')[0][1]).toEqual({
      run_id: 'jrun-attn',
      text: 'Proceed now',
      attempt: 1,
      request_id: expect.any(String),
    });
  });

  it('manages Team members and Factory Settings', async () => {
    const { bridge, operation } = createFactoryBridge();
    await render(bridge, '/factory/fac-one/team');

    expect(document.body.textContent).toContain('Planner');
    expect(document.body.textContent).toContain('Builder');
    expect(document.body.textContent).toContain('Coordinate work');

    // Member role & instructions editor omits redundant raw tool/skill boundary fields
    button(t('factory.team.editMembership')).click();
    await settle();
    expect(document.getElementById('member-role-mem-leader')).not.toBeNull();
    expect(
      document.getElementById('member-instructions-mem-leader'),
    ).not.toBeNull();
    expect(
      document.getElementById('member-allowed-skills-mem-leader'),
    ).toBeNull();
    expect(
      document.getElementById('member-allowed-tools-mem-leader'),
    ).toBeNull();
    expect(
      document.getElementById('member-denied-tools-mem-leader'),
    ).toBeNull();

    button(t('factory.team.addMember')).click();
    await settle();
    await choose('member-existing-agent', 'Reviewer');
    fill('member-role', 'Code Reviewer');
    button(
      t('factory.team.addMember'),
      document.querySelector('[role="dialog"]'),
    ).click();
    await settle();

    expect(calls(operation, 'member.add')[0][1]).toMatchObject({
      factory_id: 'fac-one',
      agent_id: 'reviewer',
      role: 'Code Reviewer',
    });
    expect(calls(operation, 'member.create')).toHaveLength(0);

    // Create a new Agent specialist
    button(t('factory.team.addMember')).click();
    await settle();
    document
      .querySelector(
        `[role="dialog"] [aria-label="${t('factory.team.newAgent')}"]`,
      )
      .click();
    await settle();
    fill('member-new-name', 'Tester');
    await choose('member-new-model', 'demo/worker');
    fill('member-role', 'QA');
    button(
      t('factory.team.addMember'),
      document.querySelector('[role="dialog"]'),
    ).click();
    await settle();

    expect(calls(operation, 'member.create')[0][1]).toMatchObject({
      factory_id: 'fac-one',
      name: 'Tester',
      model: 'demo/worker',
      role: 'QA',
      request_id: expect.any(String),
    });
    expect(document.body.textContent).toContain('Tester');

    // Settings tab & Archive (requires confirmation)
    button(t('factory.tabs.settings')).click();
    await settle();
    expect(document.getElementById('factory-settings-name')?.value).toBe(
      'Alpha Factory',
    );
    button(t('factory.settings.archive')).click();
    await settle();
    expect(calls(operation, 'factory.archive')).toHaveLength(0);
    button(
      t('factory.settings.archive'),
      document.querySelector('[role="dialog"]'),
    ).click();
    await settle();
    expect(calls(operation, 'factory.archive')[0][1]).toMatchObject({
      id: 'fac-one',
    });
    await bridge.pushRoute('/project/project-a');
    await settle();
    expect(button(t('factory.setup.button'))).toBeUndefined();
    button(t('factory.restore')).click();
    await settle();
    expect(calls(operation, 'factory.restore')[0][1].id).toBe('fac-one');
    expect(button(t('factory.resumeTeam'))).toBeDefined();
  });

  it('reloads target data when navigating from Overview to a Job Run detail route', async () => {
    const { bridge, operation } = createFactoryBridge();
    await render(bridge, '/factory/fac-one');

    expect(calls(operation, 'job_run.get')).toHaveLength(0);

    button(t('factory.dashboard.inspect')).click();
    await settle();

    expect(calls(operation, 'job_run.get')).toHaveLength(1);
    expect(calls(operation, 'job_run.get')[0][1]).toEqual({
      run_id: 'jrun-attn',
    });
    expect(document.body.textContent).toContain(
      'Should I proceed with migration?',
    );
  });

  it('waits to mount SessionEmbed on queued Job Runs until session_address is set', async () => {
    const { bridge, state } = createFactoryBridge();
    state.runs.push({
      id: 'jrun-queued',
      factory_id: 'fac-one',
      job_id: 'fjob-manual',
      job_name: 'Release Notes',
      member_id: 'mem-leader',
      state: 'queued',
      origin: 'manual',
      group_id: 'fjob.jrun-queued',
      participant_id: 'worker',
      prompt: 'Draft release notes',
      input_note: '',
      question: '',
      reason: '',
      summary: '',
      session_address: null,
      revision: 1,
      created_at: '2026-11-25T09:10:00Z',
      updated_at: '2026-11-25T09:10:00Z',
      finished_at: null,
    });

    await render(bridge, '/job-run/jrun-queued');

    expect(bridge.mountSession).not.toHaveBeenCalled();
    expect(document.body.textContent).toContain(
      t('factory.run.sessionPending'),
    );

    const run = state.runs.find((item) => item.id === 'jrun-queued');
    run.state = 'running';
    run.session_address = {
      agent_id: 'planner',
      project_id: 'project-a',
      session_id: 'sess-queued',
    };
    bridge.invalidate({ resource: 'job_runs' });
    await settle();

    expect(bridge.mountSession).toHaveBeenCalled();
  });

  it('strips Markdown noise while preserving identifiers in Recent Job Runs previews', async () => {
    const { bridge, state } = createFactoryBridge();
    const recent = state.runs.find((item) => item.id === 'jrun-done');
    recent.summary =
      '## Review: `get_for_session` **Verdict: approved** — see [details](https://example.com).';

    await render(bridge, '/factory/fac-one');

    const recentPanel = document.querySelector(
      `[aria-label="${t('factory.dashboard.recent')}"]`,
    );
    const details = [
      ...(recentPanel?.querySelectorAll('.factory-dash-detail') ?? []),
    ];
    const detail = details.find((node) =>
      node.textContent?.includes('get_for_session'),
    );
    expect(detail?.textContent?.trim()).toBe(
      'Review: get_for_session Verdict: approved — see details.',
    );
    expect(detail?.classList.contains('factory-dash-detail--clamped')).toBe(
      true,
    );
  });
});
