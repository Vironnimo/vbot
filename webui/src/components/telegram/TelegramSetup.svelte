<script>
  import { untrack } from 'svelte';
  import {
    agentDisplayName,
    agentDisplayOrder,
    isChatAgent,
  } from '$lib/agentPlacement.js';
  import { t } from '$lib/i18n.js';
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';
  import Dropdown from '../Dropdown.svelte';
  import FormField from '../ui/FormField.svelte';
  import Modal from '../ui/Modal.svelte';
  import SegmentedControl from '../ui/SegmentedControl.svelte';
  import TextField from '../ui/TextField.svelte';
  import TelegramLink from './TelegramLink.svelte';
  import { createTelegramSetup } from './setup.svelte.js';

  // Each opening owns one request. A Chat request can be dismissed and
  // resumed, while a new Settings draft ends when its dialog closes.
  let {
    setupId = '',
    mode = 'connect',
    channelId = '',
    refreshToken = 0,
    onClose,
    onDone,
  } = $props();
  const id = $props.id();
  const setup = createTelegramSetup({
    ...untrack(() => ({ setupId, mode, channelId })),
    getRefreshToken: () => refreshToken,
    onClose: () => onClose(),
    onDone: (current) => onDone(current),
  });
  let current = $derived(setup.snapshot);
  let phase = $derived(current?.phase);
  let purpose = $derived(current?.mode || mode);
  let connecting = $derived(purpose === 'connect');
  let bot = $derived(
    botLabel(current?.bot) || current?.channel_id || channelId,
  );
  let contact = $derived(current?.contact);
  let contactName = $derived(
    contact?.name ||
      (contact?.username && '@' + contact.username) ||
      contact?.chat_id,
  );
  let title = $derived(
    phase === 'rotate' || purpose === 'rotate'
      ? t('telegram.setup.rotate')
      : purpose === 'invite'
        ? t('telegram.setup.invite')
        : purpose === 'group'
          ? t('telegram.setup.group')
          : phase === 'pair'
            ? t('telegram.setup.withBot', { bot })
            : t('telegram.setup.connect'),
  );

  let token = $state('');
  // A second operator window can also move this draft past token entry.
  $effect(() => {
    if (phase !== 'token') token = '';
  });
  let creating = $state(false);
  let managerId = $state('');
  let name = $state('');
  let username = $state('');
  let managerOptions = $derived(
    (current?.managers || []).map((item) => ({
      value: item.id,
      label: botLabel(item),
    })),
  );
  let manager = $derived(
    current?.managers?.find((item) => item.id === managerId) ||
      (managerOptions.length === 1 ? current.managers[0] : null),
  );
  let canCreate = $derived(connecting && managerOptions.length > 0);
  let managed = $derived(canCreate && creating);
  let missing = $derived(
    !managed
      ? token.trim()
        ? ''
        : t('telegram.setup.needToken')
      : !manager
        ? t('telegram.setup.needsManager')
        : !name.trim()
          ? t('telegram.setup.needName')
          : !/^[a-z0-9_]{2,29}bot$/i.test(normalizedUsername())
            ? t('telegram.setup.usernameHint')
            : '',
  );

  let changedAgent = $state('');
  let editingAgent = $state(false);
  let agents = $derived(current?.agents || []);
  let agentOptions = $derived(
    agentDisplayOrder(agents).map((agent) => ({
      value: agent.id,
      label: agentDisplayName(agent, agents),
    })),
  );
  let chatAgents = $derived(agents.filter(isChatAgent));
  let agentId = $derived(
    changedAgent ||
      current?.agent_id ||
      (chatAgents.length === 1 ? chatAgents[0].id : ''),
  );
  let agent = $derived(agentOptions.find(({ value }) => value === agentId));

  function botLabel(item) {
    return item?.username ? '@' + item.username : item?.name;
  }
  function changeRoute(route) {
    creating = route === 'create';
    token = '';
    if (creating && !username) {
      name = agent?.label?.slice(0, 64) || 'vBot';
      const suffix = crypto.getRandomValues(new Uint32Array(1))[0].toString(36);
      username = 'vbot_' + suffix + '_bot';
    }
  }
  function normalizedUsername() {
    return username.trim().replace(/^@/, '');
  }
  function submitToken(event) {
    event.preventDefault();
    event.stopPropagation();
    if (setup.busy || phase !== 'token' || managed || missing) return;
    void setup.step('token', { token: token.trim() });
    token = '';
  }
  function createBot() {
    if (setup.busy || phase !== 'token' || !managed || missing) return;
    void setup.step('manage', {
      manager_id: manager.id,
      name: name.trim(),
      username: normalizedUsername(),
      ...(!manager.can_manage_bots ? { enable_management: true } : {}),
    });
  }
  function confirmSetup() {
    if (setup.busy || setup.error || !current?.confirmation) return;
    const assigning = connecting && phase === 'confirm';
    if (assigning && !agent) return;
    void setup.step('confirm', {
      confirmation: current.confirmation,
      ...(assigning ? { agent_id: agent.value } : {}),
    });
  }
  function reset() {
    if (connecting && phase === 'confirm') {
      void setup.step('relink', { confirmation: current.confirmation });
      return;
    }
    token = '';
    changedAgent = '';
    editingAgent = false;
    void setup.step('reset');
  }
</script>

{#snippet managerFields()}
  {#if managerOptions.length > 1}
    <FormField controlId={id + '-manager'} label={t('telegram.setup.manager')}>
      {#snippet children(field)}
        <Dropdown
          id={field.controlId}
          ariaLabelledby={field.labelId}
          value={managerId}
          options={managerOptions}
          placeholder={t('telegram.setup.managerHint')}
          onValueChange={(value) => (managerId = value)}
          disabled={setup.busy}
        />
      {/snippet}
    </FormField>
  {/if}
  <FormField controlId={id + '-name'} label={t('telegram.setup.name')}>
    {#snippet children(field)}
      <TextField
        id={field.controlId}
        variant="modal"
        value={name}
        maxlength="64"
        required
        onInput={(value) => (name = value)}
        disabled={setup.busy}
      />
    {/snippet}
  </FormField>
  <FormField
    controlId={id + '-username'}
    label={t('telegram.setup.username')}
    help={t('telegram.setup.usernameHint')}
  >
    {#snippet children(field)}
      <TextField
        id={field.controlId}
        variant="modal"
        value={username}
        required
        autocomplete="off"
        spellcheck="false"
        autocapitalize="off"
        aria-describedby={field.describedBy}
        onInput={(value) => (username = value)}
        disabled={setup.busy}
      />
    {/snippet}
  </FormField>
  {#if manager}
    <Banner variant={manager.can_manage_bots ? 'info' : 'warn'}>
      <span>
        {#if !manager.can_manage_bots}
          {t('telegram.setup.permission', { manager: botLabel(manager) })}
        {/if}
        {t('telegram.setup.management', { manager: botLabel(manager) })}
      </span>
    </Banner>
  {/if}
{/snippet}

{#snippet tokenField()}
  {#if connecting}
    <TelegramLink botFather link="https://t.me/BotFather">
      <span>{t('telegram.setup.newBot')} {t('telegram.setup.ownBot')}</span>
    </TelegramLink>
  {:else}
    <p>{t('telegram.setup.rotateTip', { bot })}</p>
  {/if}
  <FormField
    controlId={id + '-token'}
    label={t('telegram.setup.botToken')}
    help={t('telegram.setup.secure')}
  >
    {#snippet children(field)}
      <TextField
        id={field.controlId}
        variant="modal"
        value={token}
        type="password"
        code
        autocomplete="off"
        placeholder={t('telegram.setup.tokenPlaceholder')}
        aria-describedby={field.describedBy}
        disabled={setup.busy}
        required
        onInput={(value) => (token = value)}
      />
    {/snippet}
  </FormField>
{/snippet}

{#snippet agentField()}
  {#if !agentOptions.length}
    <Banner variant="error">{t('telegram.setup.noAgents')}</Banner>
  {:else if editingAgent || !agent}
    <FormField
      controlId={id + '-agent'}
      label={t('telegram.setup.agent')}
      help={!agent && agentId ? t('telegram.setup.missingAgent') : ''}
    >
      {#snippet children(field)}
        <Dropdown
          id={field.controlId}
          ariaLabelledby={field.labelId}
          ariaDescribedby={field.describedBy}
          placeholder={t('telegram.setup.chooseAgent')}
          value={agent?.value || ''}
          options={agentOptions}
          onValueChange={(value) => (changedAgent = value)}
          disabled={setup.busy}
        />
      {/snippet}
    </FormField>
  {:else}
    <div class="agent-choice">
      <span>{t('telegram.setup.agent')}</span>
      <strong>{agent.label}</strong>
      {#if agentOptions.length > 1}
        <Button
          variant="tertiary"
          onClick={() => (editingAgent = true)}
          disabled={setup.busy}
        >
          {t('telegram.setup.change')}
        </Button>
      {/if}
    </div>
  {/if}
{/snippet}

{#snippet confirmation()}
  <p>
    {connecting
      ? t('telegram.setup.checkAccount')
      : purpose === 'invite'
        ? t('telegram.setup.checkPerson', { bot })
        : t('telegram.setup.checkGroup')}
  </p>
  <dl>
    <dt>{t('telegram.setup.bot')}</dt>
    <dd>{bot}</dd>
    <dt>
      {purpose === 'group'
        ? t('telegram.setup.groupName')
        : t('telegram.setup.account')}
    </dt>
    <dd>
      <bdi>{contactName}</bdi>
      {#if contact?.name}
        <span
          >{contact.username ? '@' + contact.username : contact.chat_id}</span
        >
      {/if}
    </dd>
    {#if !connecting && agent}<dt>{t('telegram.setup.agent')}</dt>
      <dd>{agent.label}</dd>{/if}
  </dl>
  {#if connecting}
    {@render agentField()}
  {:else if purpose === 'invite'}
    <Banner variant="warn">{t('telegram.setup.tools')}</Banner>
  {:else}
    <p>{t('telegram.setup.groupTools')}</p>
  {/if}
{/snippet}

<Modal {title} onClose={() => setup.close()} closeDisabled={setup.busy}>
  {#snippet body()}
    <div class="modal-body telegram-setup">
      {#if !current}
        {#if !setup.error}<p role="status">{t('common.loading')}</p>{/if}
      {:else if phase === 'token'}
        {#if canCreate}
          <SegmentedControl
            fill
            ariaLabel={t('telegram.setup.route')}
            value={managed ? 'create' : 'token'}
            onChange={changeRoute}
            options={[
              { value: 'token', label: t('telegram.setup.existing') },
              { value: 'create', label: t('telegram.setup.create') },
            ]}
            disabled={setup.busy}
          />
        {/if}
        {#if managed}
          <!-- Enabling bot management requires the explicit button below.
               Enter in a name field must not grant permissions. -->
          {@render managerFields()}
        {:else}
          <form id={id + '-entry'} onsubmit={submitToken} autocomplete="off">
            {@render tokenField()}
          </form>
        {/if}
      {:else if setup.waiting}
        {#if current.link && !setup.error}
          <TelegramLink
            link={current.link}
            invite={purpose === 'invite'}
            expiresAt={current.expires_at}
          >
            <span>
              {phase === 'managed'
                ? t('telegram.setup.managedLink')
                : connecting
                  ? t('telegram.setup.privateLink')
                  : purpose === 'group'
                    ? t('telegram.setup.groupLink', { bot })
                    : t('telegram.setup.inviteLink')}
            </span>
            {#if connecting && phase === 'pair'}<strong
                >{t('telegram.setup.privateWarning')}</strong
              >{/if}
          </TelegramLink>
        {/if}
        {#if !setup.error}
          <p role="status" class="waiting">{t('telegram.setup.pending')}</p>
        {/if}
      {:else if phase === 'confirm'}
        {@render confirmation()}
      {:else if phase === 'rotate'}
        <p>{t('telegram.setup.checkRotate', { bot })}</p>
      {:else if phase === 'done'}
        <Banner variant="success" role="status">
          {current.result === 'already_connected'
            ? t('telegram.setup.already', { bot })
            : current.result === 'rotated'
              ? t('telegram.setup.rotated', { bot })
              : current.result === 'allowed'
                ? t('telegram.setup.allowed', { bot, contact: contactName })
                : t('telegram.setup.connected', { bot })}
        </Banner>
      {:else if phase === 'expired' || phase === 'cancelled'}
        <Banner variant="neutral" role="status">
          {phase === 'expired'
            ? t('telegram.setup.expired')
            : t('telegram.setup.cancelled')}
        </Banner>
      {:else if !current.error}
        <Banner variant="error" role="alert"
          >{t('telegram.setup.failed')}</Banner
        >
      {/if}
      {#if setup.error || current?.error}
        <Banner variant={phase === 'done' ? 'warn' : 'error'} role="alert">
          <span>{setup.error || current.error}</span>
          {#if setup.error}
            <Button disabled={setup.busy} onClick={setup.retry}>
              {current || setupId ? t('common.refresh') : t('common.retry')}
            </Button>
          {/if}
        </Banner>
      {/if}
    </div>
  {/snippet}
  {#snippet footer()}
    {#if setup.terminal}
      <Button variant="primary" onClick={() => setup.close()}
        >{t('common.close')}</Button
      >
    {:else}
      {#if setup.waiting || phase === 'confirm' || phase === 'rotate'}
        <div class="modal-footer__start">
          <Button variant="tertiary" disabled={setup.busy} onClick={reset}>
            {phase === 'confirm'
              ? t('telegram.setup.resetContact')
              : connecting || purpose === 'rotate'
                ? t('common.back')
                : t('telegram.setup.resetLink')}
          </Button>
        </div>
      {/if}
      <Button disabled={setup.busy} onClick={() => setup.close(true)}
        >{t('common.cancel')}</Button
      >
      {#if phase === 'token'}
        <Button
          variant="primary"
          type={managed ? 'button' : 'submit'}
          form={managed ? undefined : id + '-entry'}
          onClick={managed ? createBot : undefined}
          disabled={Boolean(missing)}
          loading={setup.busy}
          disabledReason={missing}
        >
          {!managed
            ? t('telegram.setup.checkToken')
            : manager && !manager.can_manage_bots
              ? t('telegram.setup.allow')
              : t('telegram.setup.prepare')}
        </Button>
      {:else if phase === 'confirm' || phase === 'rotate'}
        <Button
          variant="primary"
          disabled={!current.confirmation ||
            Boolean(setup.error) ||
            (phase === 'confirm' && connecting && !agent)}
          disabledReason={phase === 'confirm' && connecting && !agent
            ? t('telegram.setup.needAgent')
            : ''}
          loading={setup.busy}
          onClick={confirmSetup}
        >
          {phase === 'rotate'
            ? t('telegram.setup.confirmRotate')
            : connecting
              ? t('telegram.setup.confirm')
              : purpose === 'invite'
                ? t('telegram.setup.confirmPerson')
                : t('telegram.setup.confirmGroup')}
        </Button>
      {/if}
    {/if}
  {/snippet}
</Modal>

<style>
  .telegram-setup {
    overflow-wrap: anywhere;
  }
  form {
    display: contents;
  }
  .waiting {
    color: var(--text-lo);
    font-size: var(--fs-body-sm);
  }
  dl {
    display: grid;
    grid-template-columns: auto minmax(0, 1fr);
    gap: var(--space-sm) var(--space-md);
    margin: 0;
    padding: var(--space-md);
    background: var(--field-surface);
    border-radius: var(--r-md);
  }
  dd {
    margin: 0;
    color: var(--text-hi);
    font-weight: 500;
  }
  dd span {
    display: block;
    color: var(--text-lo);
    font-weight: 400;
  }
  .agent-choice {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-sm);
  }
  .agent-choice strong {
    margin-right: auto;
  }
</style>
