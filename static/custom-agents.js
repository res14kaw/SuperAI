const DIALOG_TITLE = 'Create Custom Agent';

export function createCustomAgentBuilder({ api, byId, button, element, field, formWithAction, openDialog,
  getSelectedAgent, selectAgent }) {
  function formFor(agent, tools, save) {
    const name = element('input', { value: agent?.name || '', required: true, maxLength: 60, type: 'text' });
    const instructions = element('textarea', { value: agent?.instructions || '', required: true, maxLength: 6000, rows: 6 });
    const keywordList = element('textarea', { value: agent?.keywords.join(', ') || '', required: true, maxLength: 640, rows: 2 });
    const enabled = element('input', { type: 'checkbox', checked: agent?.enabled ?? true });
    const choices = tools.map(({ id, label }) => {
      const input = element('input', { type: 'checkbox', value: id, checked: agent?.tools.includes(id) ?? false });
      return { input, row: element('label', { className: 'hub-toggle' }, input, label) };
    });
    const fields = [field('Agent Name', name), field('Instructions / Persona', instructions),
      field('Profile keywords', keywordList, 'Saved profile metadata. Separate up to 12 keywords with commas.'),
      element('fieldset', { className: 'custom-agent-tools' }, element('legend', { textContent: 'Allowed Tools' }),
        ...choices.map(({ row }) => row)),
      element('label', { className: 'hub-toggle' }, enabled, 'Enable this agent')];
    return formWithAction(fields, agent ? 'Save changes' : 'Create agent', async () => {
      const keywords = [...new Map(keywordList.value.split(/[,\n]/).map((item) => item.trim()).filter(Boolean)
        .map((item) => [item.toLowerCase(), item])).values()];
      if (!keywords.length) throw new Error('Enter at least one profile keyword.');
      if (keywords.length > 12 || keywords.some((item) => item.length > 50)) throw new Error('Use up to 12 keywords of 50 characters each.');
      const body = { name: name.value.trim(), instructions: instructions.value.trim(), keywords,
        tools: choices.filter(({ input }) => input.checked).map(({ input }) => input.value), enabled: enabled.checked };
      if (!body.name || !body.instructions) throw new Error('Enter a name and instructions.');
      await save(body);
    });
  }

  function render(agents, tools, editing, feedback = '') {
    const entries = element('ul', { className: 'custom-agent-list' });
    for (const agent of agents) {
      const choose = button(`Edit ${agent.name}`, 'button custom-agent-entry');
      choose.setAttribute('aria-label', `Edit ${agent.name}`);
      choose.setAttribute('aria-pressed', String(agent.id === editing?.id));
      choose.replaceChildren(element('strong', { textContent: agent.name }),
        ...(agent.starter ? [element('small', { textContent: 'Starter' })] : []),
        ...(!agent.enabled ? [element('small', { textContent: 'Disabled' })] : []));
      choose.addEventListener('click', () => render(agents, tools, agent));
      entries.append(element('li', {}, choose));
    }
    const create = button('New agent');
    create.addEventListener('click', () => render(agents, tools, null));
    const list = element('aside', { className: 'custom-agent-index' }, element('h3', { textContent: 'Your agents' }), create, entries);
    const form = formFor(editing, tools, async (body) => {
      const route = editing ? `/custom-agents/${encodeURIComponent(editing.id)}` : '/custom-agents';
      const controls = list.querySelectorAll('button');
      for (const control of controls) control.disabled = true;
      try {
        const saved = await api(route, { method: editing ? 'PATCH' : 'POST', body });
        if (!form.isConnected || !byId('dialog').open) return;
        const next = editing ? agents.map((agent) => agent.id === saved.id ? saved : agent) : [...agents, saved];
        if (getSelectedAgent()?.id === saved.id) selectAgent(saved.enabled ? saved : null);
        render(next, tools, saved, `Saved ${saved.name}.`);
      } finally {
        for (const control of controls) control.disabled = false;
      }
    });
    const body = element('section', { className: 'custom-agent-form' },
      element('h3', { textContent: editing ? editing.name : 'New agent' }),
      element('p', { className: 'dialog-note', textContent: 'Select an enabled agent to use it for your next chat message.' }));
    if (editing?.enabled) {
      const selected = getSelectedAgent()?.id === editing.id;
      const use = button(selected ? 'Cancel next use' : 'Use for next message', 'button');
      use.addEventListener('click', () => {
        selectAgent(selected ? null : editing);
        byId('dialog').close();
        byId('message').focus();
      });
      body.append(element('div', { className: 'form-actions' }, use));
    }
    if (feedback) body.append(element('p', { className: 'hub-feedback', role: 'status', textContent: feedback }));
    body.append(form);
    openDialog(DIALOG_TITLE, [element('div', { className: 'custom-agent-layout' }, list, body)], 'custom-agent-dialog');
  }

  async function open() {
    const loading = element('p', { className: 'hub-loading', role: 'status', textContent: 'Loading custom agents…' });
    openDialog(DIALOG_TITLE, [loading], 'custom-agent-dialog');
    try {
      const [agents, tools] = await Promise.all([api('/custom-agents'), api('/custom-agents/tools')]);
      if (!loading.isConnected || !byId('dialog').open) return;
      render(agents, tools, null);
    } catch (error) {
      loading.className = 'hub-loading dialog-error';
      loading.setAttribute('role', 'alert');
      loading.textContent = error.message;
    }
  }

  return { open };
}
