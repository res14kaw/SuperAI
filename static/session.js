export function requireSession(response, data) {
  if (response.status !== 403 || data?.code !== 'session_required' && data?.detail?.code !== 'session_required') return;
  const dialog = document.getElementById('dialog');
  if (dialog?.open) dialog.close();
  document.getElementById('app').hidden = true;
  document.getElementById('session-locked').hidden = false;
  document.getElementById('session-locked-title').focus();
  const error = new Error('Open SuperAI from the desktop launcher.');
  error.name = 'SessionRequired';
  throw error;
}
