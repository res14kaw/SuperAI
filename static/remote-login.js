const form = document.getElementById('phone-login');
const password = document.getElementById('phone-password');
const status = document.getElementById('phone-login-status');
const submit = form.querySelector('button');

form.addEventListener('submit', async (event) => {
  event.preventDefault();
  if (submit.disabled) return;
  submit.disabled = true;
  status.textContent = '';
  try {
    const response = await fetch('/remote-login', {
      method: 'POST',
      credentials: 'same-origin',
      cache: 'no-store',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ password: password.value }),
    });
    if (response.ok) {
      password.value = '';
      window.location.replace('/');
      return;
    }
    const payload = await response.json().catch(() => null);
    status.textContent = payload?.detail || 'SuperAI could not sign in. Try again.';
  } catch {
    status.textContent = 'SuperAI could not be reached. Check Tailscale and try again.';
  } finally {
    submit.disabled = false;
  }
});
