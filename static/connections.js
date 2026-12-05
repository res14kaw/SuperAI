const HUB_TITLE = 'Connections & Extensions';
const groups = [
  ['email', 'Email accounts', 'mail', ['email']],
  ['github', 'GitHub', 'branch', ['github']],
  ['calendar', 'Calendar & reminders', 'calendar', ['calendar']],
  ['messaging', 'Messaging webhooks', 'chat', ['discord', 'slack', 'telegram']],
  ['cloud', 'AI Cloud Compute & Free GPUs', 'cloud', ['cloud']],
  ['custom', 'Custom API', 'connections', ['custom']]
];
const kindNames = { email: 'Email', github: 'GitHub', calendar: 'Calendar', discord: 'Discord', slack: 'Slack', telegram: 'Telegram Bot', custom: 'Custom REST API', cloud: 'Cloud inference' };
const emailProviders = { gmail: 'Gmail', outlook: 'Outlook / Hotmail', yahoo: 'Yahoo', custom: 'Custom IMAP / SMTP' };
const calendarProviders = { local: 'Local reminders', ics: 'Local ICS file or public ICS feed', google: 'Google Calendar ICS URL', caldav: 'CalDAV' };
const defaultPresets = {
  gmail: { imap_host: 'imap.gmail.com', imap_port: 993, smtp_host: 'smtp.gmail.com', smtp_port: 587, smtp_security: 'starttls' },
  outlook: { imap_host: 'outlook.office365.com', imap_port: 993, smtp_host: 'smtp-mail.outlook.com', smtp_port: 587, smtp_security: 'starttls' },
  yahoo: { imap_host: 'imap.mail.yahoo.com', imap_port: 993, smtp_host: 'smtp.mail.yahoo.com', smtp_port: 465, smtp_security: 'tls' }
};
const cloudProviders = {
  groq: 'Groq Cloud', gemini: 'Google AI Studio / Gemini', openrouter: 'OpenRouter',
  cloudflare: 'Cloudflare Workers AI', custom: 'Custom OpenAI-Compatible Endpoint'
};

function route(id) {
  return `/connections/${encodeURIComponent(id)}`;
}

export function createConnectionsHub(deps) {
  const { api, byId, button, element, field, icon, openDialog, formWithAction } = deps;
  let connections = [];
  let catalog = {};
  let groupId = groups[0][0];
  let selectedKind = groupId;
  let editing = null;
  let revision = 0;
  let viewRequest = 0;

  function updateBadge() {
    const count = connections.filter((connection) => connection.enabled).length;
    const badge = byId('extension-badge');
    badge.hidden = !count;
    byId('extension-badge-label').textContent = `${count} active ${count === 1 ? 'extension' : 'extensions'}`;
    badge.setAttribute('aria-label', `Open ${count} active ${count === 1 ? 'extension' : 'extensions'}`);
  }

  async function refresh() {
    const request = ++revision;
    const payload = await api('/connections');
    if (request !== revision) return;
    connections = payload.connections || [];
    catalog = payload.catalog || {};
    updateBadge();
  }

  function isOpen() {
    return byId('dialog').open && byId('dialog-title').textContent === HUB_TITLE;
  }

  function handleUpdate(error, action) {
    return async () => {
      try {
        error.textContent = '';
        await action();
      } catch (failure) {
        error.textContent = failure.message;
      }
    };
  }

  function labelFor(connection) {
    return connection.label || kindNames[connection.kind];
  }

  function renderEntry(connection) {
    const name = labelFor(connection);
    const status = connection.status === 'connected' ? 'Connected' : 'Untested';
    const statusBadge = element('span', { className: `hub-status ${status.toLowerCase()}`, textContent: status });
    const entry = element('div', { className: 'hub-entry-text' }, element('strong', { textContent: name }), statusBadge);
    const cloud = connection.kind === 'cloud' ? connection.config : null;
    const details = cloud ? [cloudProviders[cloud.provider], cloud.model, `Priority ${cloud.priority}`] : [connection.endpoint_hint || kindNames[connection.kind]];
    const hint = element('small', { textContent: [...details, connection.test_note].filter(Boolean).join(' · ') });
    const edit = button('Edit');
    const test = button(cloud ? 'Test Connection' : 'Test');
    const remove = button(`Remove ${name}`, 'icon-button', 'trash');
    const toggle = element('input', { type: 'checkbox', checked: connection.enabled });
    toggle.setAttribute('aria-label', `Enable ${name}`);
    const error = element('div', { className: 'dialog-error', role: 'alert' });
    const update = async () => {
      await refresh();
      if (isOpen()) render();
    };
    edit.addEventListener('click', () => {
      selectedKind = connection.kind;
      editing = connection;
      render();
    });
    test.addEventListener('click', handleUpdate(error, async () => {
      test.disabled = true;
      try {
        const result = await api(`${route(connection.id)}/test`, { method: 'POST' });
        await refresh();
        if (isOpen()) render(result?.status === 'connected' ? `${name} is connected.` : `Saved ${name}. Live verification is unavailable for this connection.`);
      } finally {
        test.disabled = false;
      }
    }));
    toggle.addEventListener('change', handleUpdate(error, async () => {
      toggle.disabled = true;
      const enabled = toggle.checked;
      try {
        await api(route(connection.id), { method: 'PATCH', body: { enabled } });
        await update();
      } catch (failure) {
        toggle.checked = !enabled;
        throw failure;
      } finally {
        toggle.disabled = false;
      }
    }));
    const controls = element('div', { className: 'form-actions' }, edit, test, element('label', { className: 'hub-toggle' }, toggle, 'Enabled'), remove);
    remove.addEventListener('click', () => {
      const confirm = button('Remove connection', 'button danger');
      const cancel = button('Cancel');
      controls.replaceChildren(confirm, cancel);
      cancel.addEventListener('click', () => render());
      confirm.addEventListener('click', handleUpdate(error, async () => {
        confirm.disabled = true;
        try {
          await api(route(connection.id), { method: 'DELETE' });
          if (editing?.id === connection.id) editing = null;
          await update();
        } finally {
          confirm.disabled = false;
        }
      }));
    });
    return element('li', { className: 'hub-entry' }, entry, hint, controls, error);
  }

  function select(values, value) {
    const node = element('select', {}, ...Object.entries(values).map(([id, label]) => new Option(label, id)));
    if (Object.hasOwn(values, value)) node.value = value;
    return node;
  }

  function renderForm(kinds) {
    const kind = selectedKind;
    const stored = editing?.config || {};
    const name = element('input', { type: 'text', maxLength: 100, value: editing?.label || '', placeholder: kindNames[kind] });
    const formFields = [];
    const dynamic = element('div', { className: 'hub-form-fields' });
    let fields = new Map();
    let currentProvider = null;
    const omitWhenBlank = new Set(['token', 'password', 'url', 'api_key', 'endpoint']);
    const initiallyEnabled = editing?.enabled ?? true;
    const enabled = element('input', { type: 'checkbox', checked: initiallyEnabled });
    let freePlan;

    function input(key, label, properties = {}, help) {
      const blankOnEdit = omitWhenBlank.has(key);
      const value = blankOnEdit ? '' : (properties.value ?? stored[key] ?? '');
      const node = element('input', { spellcheck: false, autocomplete: 'off', ...properties, value });
      fields.set(key, node);
      return field(label, node, help);
    }

    function choice(key, label, values, value, disabled = false) {
      const node = select(values, value ?? stored[key]);
      node.disabled = disabled;
      fields.set(key, node);
      return field(label, node);
    }

    function secret(key, label, optional = false) {
      const sameProvider = currentProvider === null || currentProvider === stored.provider;
      const saved = Boolean(editing?.has_secret && sameProvider);
      return input(key, label, { type: 'password', required: !optional && !saved, autocomplete: 'new-password', placeholder: saved ? 'Credential saved' : '' }, saved ? 'Leave blank to keep the saved credential for the same destination.' : undefined);
    }

    function url(label, placeholder, required = true) {
      return input('url', label, { type: 'password', required: required && !(editing?.endpoint_hint && (currentProvider === null || currentProvider === stored.provider)), autocomplete: 'new-password', placeholder: editing?.endpoint_hint || placeholder });
    }

    if (kinds.length > 1) {
      const kindPick = select(Object.fromEntries(kinds.map((id) => [id, kindNames[id]])), kind);
      kindPick.disabled = Boolean(editing);
      kindPick.addEventListener('change', () => { selectedKind = kindPick.value; render(); });
      formFields.push(field('Messaging service', kindPick));
    }
    formFields.push(field('Connection name', name));

    if (kind === 'email' || kind === 'calendar') {
      const providerValues = kind === 'email' ? emailProviders : calendarProviders;
      const provider = select(providerValues, stored.provider);
      formFields.push(field(kind === 'email' ? 'Email provider' : 'Calendar source', provider));
      const renderProvider = () => {
        const address = fields.get('address')?.value ?? stored.address ?? '';
        currentProvider = provider.value;
        fields = new Map([['provider', provider]]);
        if (kind === 'email') {
          const presets = catalog.email_presets || defaultPresets;
          const preset = presets[currentProvider] || defaultPresets[currentProvider] || {};
          const values = currentProvider === stored.provider ? { ...preset, ...stored } : preset;
          const outlook = currentProvider === 'outlook';
          const usePreset = currentProvider !== 'custom';
          dynamic.replaceChildren(
            input('address', 'Email address', { type: 'email', required: true, value: address }),
            secret('password', outlook ? 'Outlook OAuth access token' : 'App password'),
            ...(outlook ? [element('p', { className: 'dialog-note', textContent: 'Outlook uses an OAuth access token for IMAP and SMTP.' })] : []),
            element('div', { className: 'settings-row' }, input('imap_host', 'IMAP host', { type: 'text', required: true, readOnly: usePreset, value: values.imap_host || '' }), input('imap_port', 'IMAP port', { type: 'number', min: 1, max: 65535, required: true, readOnly: usePreset, value: values.imap_port || 993 })),
            element('div', { className: 'settings-row' }, input('smtp_host', 'SMTP host', { type: 'text', required: true, readOnly: usePreset, value: values.smtp_host || '' }), input('smtp_port', 'SMTP port', { type: 'number', min: 1, max: 65535, required: true, readOnly: usePreset, value: values.smtp_port || 587 })),
            choice('smtp_security', 'SMTP encryption', { starttls: 'STARTTLS', tls: 'TLS' }, values.smtp_security || 'starttls', usePreset)
          );
        } else if (currentProvider === 'local') {
          dynamic.replaceChildren(element('p', { textContent: 'Reminders are saved to SuperAI’s local schedule.' }));
        } else if (currentProvider === 'ics') {
          dynamic.replaceChildren(url('ICS feed URL', 'https://calendar.example.org/events.ics', false), input('path', 'Workspace ICS path', { type: 'text', placeholder: 'calendar.ics' }, 'Enter a workspace path or an HTTPS feed URL.'));
        } else if (currentProvider === 'caldav') {
          dynamic.replaceChildren(url('CalDAV URL', 'https://calendar.example.org/dav/'), input('username', 'Calendar username', { type: 'text' }), secret('password', 'Calendar app password', true));
        } else {
          dynamic.replaceChildren(url('Google Calendar ICS URL', 'Paste your calendar’s HTTPS iCal address'));
        }
      };
      provider.addEventListener('change', renderProvider);
      renderProvider();
    } else if (kind === 'cloud') {
      const provider = select(cloudProviders, stored.provider);
      formFields.push(field('Cloud provider', provider));
      freePlan = element('input', { type: 'checkbox', required: true, checked: editing?.config?.free_plan_confirmed === true });
      const renderProvider = () => {
        currentProvider = provider.value;
        fields = new Map([['provider', provider]]);
        const info = catalog.cloud_presets?.[currentProvider] || {};
        const sameProvider = stored.provider === currentProvider;
        if (!sameProvider) freePlan.checked = false;
        const modelRow = input('model', 'Model ID', { type: 'text', maxLength: 180, required: true, value: (sameProvider ? stored.model : '') || info.default_model || '' });
        const choiceBox = Array.isArray(info.models) && info.models.length ? select({ '': 'Choose a model', ...Object.fromEntries(info.models.map((model) => [model, model])) }, '') : null;
        if (choiceBox) choiceBox.addEventListener('change', () => { if (choiceBox.value) fields.get('model').value = choiceBox.value; });
        dynamic.replaceChildren(
          ...(info.note ? [element('p', { className: 'dialog-note', textContent: info.note })] : []),
          secret('api_key', 'Cloud API key'),
          ...(currentProvider === 'cloudflare' ? [input('account_id', 'Cloudflare account ID', { type: 'text', required: true, value: sameProvider ? stored.account_id : '' })] : []),
          ...(currentProvider === 'custom' ? [input('endpoint', 'OpenAI-compatible base URL', { type: 'password', required: !sameProvider || !editing?.endpoint_hint, autocomplete: 'new-password', placeholder: sameProvider ? editing?.endpoint_hint : 'https://api.example.com/v1' }, sameProvider && editing?.endpoint_hint ? 'Leave blank to keep the saved endpoint.' : undefined)] : []),
          ...(choiceBox ? [field('Model preset', choiceBox)] : []),
          modelRow,
          input('priority', 'Provider priority', { type: 'number', min: 1, max: 100, required: true, value: stored.priority ?? 10 }, 'Lower numbers are tried first.'),
          element('label', { className: 'hub-toggle' }, freePlan, 'I verified this account and model are eligible for the provider’s free tier.')
        );
      };
      provider.addEventListener('change', renderProvider);
      renderProvider();
    } else if (kind === 'github') {
      dynamic.replaceChildren(secret('token', 'GitHub personal access token'), element('p', { className: 'dialog-note', textContent: 'Scope the token to the repositories and actions you want SuperAI to access.' }));
    } else if (kind === 'discord' || kind === 'slack') {
      dynamic.replaceChildren(url('Webhook URL', 'Paste your HTTPS incoming webhook URL'), element('p', { className: 'dialog-note', textContent: 'The agent asks for approval before sending a notification.' }));
    } else if (kind === 'telegram') {
      dynamic.replaceChildren(secret('token', 'Telegram bot token'), input('chat_id', 'Chat ID', { type: 'text', required: true, placeholder: 'Telegram chat identifier' }));
    } else {
      dynamic.replaceChildren(url('Endpoint URL', 'https://api.example.org/v1/items'), choice('method', 'HTTP method', { GET: 'GET', HEAD: 'HEAD', POST: 'POST', PUT: 'PUT', PATCH: 'PATCH', DELETE: 'DELETE' }), secret('api_key', 'API key', true),
        element('div', { className: 'settings-row' }, input('auth_header', 'Auth header', { type: 'text', value: stored.auth_header ?? 'Authorization' }), input('auth_prefix', 'Auth prefix', { type: 'text', value: stored.auth_prefix ?? 'Bearer' }, 'Leave blank for a raw API key.')));
    }
    formFields.push(dynamic, element('label', { className: 'hub-toggle' }, enabled, kind === 'cloud' ? 'Use this provider for cloud inference' : 'Enable for agents'));
    const form = formWithAction(formFields, editing ? 'Save changes' : 'Test & Connect', async () => {
      const config = {};
      for (const [key, node] of fields) {
        const value = node.value.trim();
        if (!value && (omitWhenBlank.has(key) || key === 'path' || key === 'username')) continue;
        config[key] = node.type === 'number' ? Number(value) : value;
      }
      if (freePlan) config.free_plan_confirmed = freePlan.checked;
      const item = { label: name.value.trim() || (kind === 'cloud' ? cloudProviders[config.provider] : kindNames[kind]), config, enabled: enabled.checked };
      const result = editing
        ? await api(route(editing.id), { method: 'PATCH', body: item })
        : await api('/connections', { method: 'POST', body: { ...item, kind } });
      editing = null;
      await refresh();
      if (isOpen()) render(result?.status === 'connected' ? `${item.label} is connected.` : `${item.label} saved.`);
    });
    if (editing) {
      const cancel = button('Cancel edit');
      cancel.addEventListener('click', () => { editing = null; render(); });
      form.querySelector('.form-actions').append(cancel);
    }
    return form;
  }

  function render(message = '') {
    const [, label, , kinds] = groups.find(([id]) => id === groupId);
    const navigation = element('nav', { className: 'hub-nav' });
    navigation.setAttribute('aria-label', 'Extension types');
    for (const [id, title, symbol, options] of groups) {
      const item = button(title, 'hub-tab');
      item.prepend(icon(symbol));
      item.setAttribute('aria-pressed', String(id === groupId));
      item.addEventListener('click', () => {
        groupId = id;
        selectedKind = options[0];
        editing = null;
        render();
      });
      navigation.append(item);
    }
    const entries = connections.filter((connection) => kinds.includes(connection.kind));
    if (groupId === 'cloud') entries.sort((left, right) => (left.config.priority ?? 10) - (right.config.priority ?? 10));
    const list = element('ul', { className: 'hub-entries' }, ...entries.map(renderEntry));
    const body = element('section', { className: 'hub-body' }, element('h3', { textContent: label }));
    if (message) body.append(element('p', { className: 'hub-feedback', textContent: message, role: 'status' }));
    if (list.childElementCount) body.append(list);
    body.append(element('h4', { textContent: editing ? `Edit ${labelFor(editing)}` : 'Add connection' }), renderForm(kinds));
    openDialog(HUB_TITLE, [element('div', { className: 'hub-layout' }, navigation, body)], 'hub-dialog');
  }

  async function open() {
    const request = ++viewRequest;
    editing = null;
    openDialog(HUB_TITLE, [element('p', { className: 'hub-loading', textContent: 'Loading connections…' })], 'hub-dialog');
    try {
      await refresh();
      if (request === viewRequest && isOpen()) render();
    } catch (error) {
      if (request === viewRequest && isOpen()) openDialog(HUB_TITLE, [element('p', { className: 'dialog-error', textContent: error.message })], 'hub-dialog');
    }
  }

  return { open, refresh };
}
