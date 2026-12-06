export function createUpgradeScout({ api, byId, button, element, openDialog, refreshModel }) {
  async function open() {
    const content = element('div', { className: 'upgrade-results', role: 'status', textContent: 'Checking upgrade catalogs…' });
    openDialog('AI Upgrade Scout', [content]);
    let result;
    try {
      result = await api('/upgrade-scout/scan');
    } catch (error) {
      content.textContent = error.message;
      return;
    }
    if (!content.isConnected || !byId('dialog').open) return;
    content.removeAttribute('role');
    content.replaceChildren();
    if (result.unavailable.length) {
      content.append(element('p', { className: 'hint', textContent: `Unavailable sources: ${result.unavailable.join(', ')}.` }));
    }
    if (!result.cards.length) content.append(element('p', { textContent: 'No upgrade recommendations are available.' }));
    for (const card of result.cards) {
      const heading = element('strong', { textContent: card.title });
      const detail = element('small', { textContent: `${card.source} · ${card.detail}` });
      const row = element('article', { className: 'upgrade-card' }, heading, detail);
      if (card.url) {
        const url = new URL(card.url);
        if (url.protocol === 'https:' && ['github.com', 'openrouter.ai'].includes(url.hostname)) {
          row.append(element('a', { href: url.href, target: '_blank', rel: 'noopener noreferrer', textContent: 'View details ↗' }));
        }
      }
      if (card.id) {
        const apply = button('Apply Upgrade', 'button primary');
        row.append(apply);
        apply.addEventListener('click', () => confirm(card));
      }
      content.append(row);
    }
    const rescan = button('Scan again', 'button');
    rescan.addEventListener('click', open);
    content.append(rescan);
  }

  function confirm(card) {
    const action = button('Set local fallback', 'button primary');
    const back = button('Back to Scout', 'button');
    const status = element('p', { role: 'status' });
    back.addEventListener('click', open);
    action.addEventListener('click', async () => {
      action.disabled = true;
      status.textContent = 'Saving a backup and checking the local model…';
      try {
        const result = await api('/upgrade-scout/apply', {
          method: 'POST', body: JSON.stringify({ id: card.id })
        });
        refreshModel(result.model);
        status.textContent = `Set ${result.model} as the local fallback. ${result.checks.join('. ')}. Backup saved as ${result.backup}.`;
      } catch (error) {
        status.textContent = error.message;
      }
    });
    openDialog('Apply Upgrade', [
      element('p', { textContent: `Set ${card.title} as the default local model for SuperAI.` }),
      status, element('div', { className: 'form-actions' }, back, action)
    ]);
  }

  return { open };
}
