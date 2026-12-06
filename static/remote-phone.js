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
  const retry = button('Check Tailscale again');
  const dnsSettings = element('a', { href: 'https://console.tailscale.com/admin/dns', target: '_blank',
    rel: 'noopener noreferrer', textContent: 'Open Tailscale DNS settings' });
  const httpsSetup = element('div', { className: 'form-actions', hidden: true }, dnsSettings, retry);
  const error = element('p', { className: 'dialog-error', role: 'alert' });
  const password = element('input', {
    type: 'password', autocomplete: 'new-password', minLength: 8, maxLength: 128, required: true,
  });
  const save = button('Save phone password');
  save.type = 'submit';
  const form = element('form', { className: 'dialog-form', method: 'post' },
    field('Remote Access PIN / Password', password, 'Use at least 8 digits or characters.'),
    element('div', { className: 'form-actions' }, save));
  const keepAwake = element('input', { type: 'checkbox' });
  const awake = element('label', { className: 'checkbox-field' }, keepAwake,
    element('span', { textContent: 'Keep laptop awake while phone connected' }));
  const awakeNote = element('p', { className: 'dialog-note', textContent: 'Applies on AC power while a signed-in phone has SuperAI open.' });
  const link = element('a', { target: '_blank', rel: 'noopener noreferrer' });
  const qr = element('img', { alt: 'iPhone Setup QR Code', width: 160, height: 160 });
  const instructions = element('ol', { className: 'phone-install-steps' },
    element('li', { textContent: 'Scan the QR code with iPhone Camera while connected to Tailscale.' }),
    element('li', { textContent: 'Open the link in Safari and sign in with your remote PIN or password.' }),
    element('li', { textContent: 'Tap Share, then Add to Home Screen. Turn on Open as Web App and tap Add.' }));
  const address = element('div', { className: 'phone-address', hidden: true },
    element('h4', { textContent: 'iPhone Setup QR Code' }), qr, link, instructions);
  section.append(element('div', { className: 'phone-settings-header' }, title, toggle), status, httpsSetup, form,
    awake, awakeNote, address, error);

  let state;
  let busy = true;
  function render() {
    toggle.disabled = busy || !state || !state.enabled && !(state.configured && state.ready && state.https_ready !== false);
    retry.disabled = busy;
    save.disabled = busy;
    password.disabled = busy;
    keepAwake.disabled = busy || !state?.awake_supported;
    keepAwake.checked = state?.keep_awake === true;
    if (!state) return;
    httpsSetup.hidden = state.https_ready !== false;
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
  retry.addEventListener('click', () => void load());
  keepAwake.addEventListener('change', () => void load({ keep_awake: keepAwake.checked }));
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    if (!busy) void load({ password: password.value });
  });
  void load();
  return section;
}
