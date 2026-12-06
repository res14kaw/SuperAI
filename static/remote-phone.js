export function createRemotePhoneSettings({ api, element, button, field }) {
  const section = element('section', { className: 'phone-settings' });
  if (window.location.protocol !== 'http:' || !['127.0.0.1', 'localhost'].includes(window.location.hostname)) {
    section.hidden = true;
    return section;
  }

  const toggle = button('Off');
  toggle.setAttribute('role', 'switch');
  toggle.setAttribute('aria-labelledby', 'phone-settings-title');
  toggle.setAttribute('aria-checked', 'false');
  const title = element('h3', { id: 'phone-settings-title', textContent: 'Remote Phone Access (Tailscale)' });
  const status = element('p', { role: 'status', textContent: 'Checking Tailscale…' });
  const error = element('p', { className: 'dialog-error', role: 'alert' });
  const password = element('input', {
    type: 'password', autocomplete: 'new-password', minLength: 8, maxLength: 128, required: true,
  });
  const save = button('Save phone password');
  save.type = 'submit';
  const form = element('form', { className: 'dialog-form', method: 'post' },
    field('Remote Access PIN / Password', password, 'Use at least 8 digits or characters.'),
    element('div', { className: 'form-actions' }, save));
  const link = element('a', { target: '_blank', rel: 'noopener noreferrer' });
  const qr = element('img', { alt: 'QR code for the private SuperAI address', width: 160, height: 160 });
  const address = element('div', { className: 'phone-address', hidden: true }, link, qr);
  section.append(element('div', { className: 'phone-settings-header' }, title, toggle), status, form, address, error);

  let state;
  let busy = true;
  function render() {
    toggle.disabled = busy || !state || !state.enabled && !(state.configured && state.ready);
    save.disabled = busy;
    password.disabled = busy;
    if (!state) return;
    toggle.textContent = state.enabled ? 'On' : 'Off';
    toggle.setAttribute('aria-checked', String(state.enabled));
    status.textContent = state.detail || (state.active
      ? 'Open the address below on a phone signed in to Tailscale.'
      : state.configured ? 'Phone password saved. Turn on remote access when ready.' : 'Set a phone password to enable remote access.');
    const url = state.active && typeof state.url === 'string' && /^https:\/\/(?:[a-z0-9-]+\.){2}ts\.net\/$/.test(state.url)
      ? state.url : '';
    address.hidden = !url;
    if (url && link.getAttribute('href') !== url) {
      link.href = url;
      link.textContent = url;
      qr.src = '/api/remote-phone/qr';
    } else if (!url) {
      link.removeAttribute('href');
      link.textContent = '';
      qr.removeAttribute('src');
    }
  }

  async function load(changes) {
    busy = true;
    error.textContent = '';
    render();
    try {
      state = await api('/remote-phone', changes ? { method: 'PATCH', body: changes } : undefined);
      if (changes?.password) password.value = '';
    } catch (reason) {
      if (reason.name !== 'SessionRequired') {
        error.textContent = reason.message;
        if (changes) {
          try {
            state = await api('/remote-phone');
          } catch {
            state = null;
          }
        }
      }
    } finally {
      busy = false;
      render();
    }
  }

  toggle.addEventListener('click', () => void load({ enabled: !state.enabled }));
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    if (!busy) void load({ password: password.value });
  });
  void load();
  return section;
}
