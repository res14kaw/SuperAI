export function requireSession(response, data) {
  const code = data?.code ?? data?.detail?.code;
  if (response.status !== 403) return;
  if (code === 'remote_session_required') {
    window.location.replace('/remote-login');
    const error = new Error('Sign in again with your SuperAI phone password.');
    error.name = 'SessionRequired';
    throw error;
  }
  if (code !== 'session_required') return;
  const dialog = document.getElementById('dialog');
  if (dialog?.open) dialog.close();
  document.getElementById('app').hidden = true;
  document.getElementById('session-locked').hidden = false;
  document.getElementById('session-locked-title').focus();
  const error = new Error('Open SuperAI from the desktop launcher.');
  error.name = 'SessionRequired';
  throw error;
}
