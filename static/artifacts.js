const languages = {
  html: ['HTML', 'html'], htm: ['HTML', 'html'], css: ['CSS', 'css'], js: ['JavaScript', 'js'], javascript: ['JavaScript', 'js'],
  svg: ['SVG', 'svg'], mermaid: ['Mermaid', 'mmd'], mmd: ['Mermaid', 'mmd'], python: ['Python', 'py'], py: ['Python', 'py'],
  batch: ['Batch', 'bat'], bat: ['Batch', 'bat'], cmd: ['Batch', 'bat']
};
const previewJobs = new WeakMap();

function detectLanguage(code) {
  const head = code.trimStart().slice(0, 160);
  if (/^<svg[\s>]/i.test(head)) return 'svg';
  if (/^<(?:!doctype\s+html\b|html[\s>]|head[\s>]|body[\s>])/i.test(head)) return 'html';
  if (/^(?:(?:flowchart|graph)\s+(?:TB|TD|BT|LR|RL)\b|sequenceDiagram\b|classDiagram\b|stateDiagram\b|erDiagram\b)/.test(head)) return 'mermaid';
  if (/^(?:#![^\r\n]*\bpython[\d.]*\b|from\s+[\w.]+\s+import\b|def\s+\w+\s*\([^)]*\)\s*:)/.test(head)) return 'python';
  return '';
}

function completeCodeBlock(raw) {
  const opening = /^ {0,3}(`{3,}|~{3,})[^\n]*(?:\n|$)/.exec(raw);
  if (!opening) return true;
  const lastLine = raw.slice(opening[0].length).trimEnd().split('\n').at(-1);
  const closing = /^ {0,3}(`{3,}|~{3,})[ \t]*$/.exec(lastLine || '');
  return Boolean(closing && closing[1][0] === opening[1][0] && closing[1].length >= opening[1].length);
}

export function describeArtifact(info, code, messageKey, position) {
  const [hint, filename] = info.trim().split(/\s+/);
  const language = hint.toLowerCase() || detectLanguage(code);
  if (!Object.hasOwn(languages, language)) return null;
  const [label, extension] = languages[language];
  const provided = filename?.split(/[\\/]/).at(-1);
  const name = provided && /^[\w.-]+$/.test(provided) && provided.toLowerCase().endsWith(`.${extension}`)
    ? provided : `artifact-${position + 1}.${extension}`;
  return { key: `${messageKey}-${position}`, label, extension, name, code };
}

export function analyzeArtifacts(content, messageKey) {
  const source = content.replace(/\r\n?/g, '\n');
  if (!window.marked || !/^(?: {0,3}(?:`{3,}|~{3,})| {4}|\t)/m.test(source)) return { artifacts: [], text: source };
  const artifacts = [];
  const narrative = [];
  let tokenEnd = 0;
  let narrativeEnd = 0;
  let index = 0;
  for (const block of window.marked.lexer(source)) {
    const start = source.indexOf(block.raw, tokenEnd);
    if (start >= 0) tokenEnd = start + block.raw.length;
    if (block.type !== 'code') continue;
    const artifact = describeArtifact(block.lang || '', block.text, messageKey, index++);
    if (!artifact || !completeCodeBlock(block.raw)) continue;
    if (start >= 0) {
      narrative.push(source.slice(narrativeEnd, start));
      narrativeEnd = tokenEnd;
    }
    artifacts.push(artifact);
  }
  narrative.push(source.slice(narrativeEnd));
  const css = artifacts.filter(({ extension }) => extension === 'css');
  const js = artifacts.filter(({ extension }) => extension === 'js');
  for (const artifact of artifacts) {
    if (artifact.extension === 'html') {
      artifact.css = css.map(({ code }) => code).join('\n');
      artifact.js = js.map(({ code }) => code).join('\n');
    }
  }
  return { artifacts, text: narrative.join('') };
}

function browserDocument(artifact, execute) {
  const { extension, code } = artifact;
  const html = extension === 'html' ? code : '<main id="root"><h1>Preview</h1><p>SuperAI artifact</p><button type="button">Button</button></main>';
  const css = extension === 'css' ? code : artifact.css || '';
  const js = execute ? (extension === 'js' ? code : artifact.js || '') : '';
  const viewport = '<meta name="viewport" content="width=device-width, initial-scale=1">';
  const csp = '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; script-src \'unsafe-inline\'; style-src \'unsafe-inline\'; img-src data: blob:; media-src data: blob:; connect-src \'none\'; frame-src \'none\'; object-src \'none\'; base-uri \'none\'; form-action \'none\'">';
  const styles = `<style>${css.replace(/<\/style/gi, '<\\/style')}</style>`;
  const script = js ? `<script>${js.replace(/<\/script/gi, '<\\/script')}</script>` : '';
  const peerConnectionGuard = execute ? '<script>for (const name of ["RTCPeerConnection", "webkitRTCPeerConnection"]) Object.defineProperty(window, name, { value: undefined, writable: false, configurable: false });</script>' : '';
  return `<!doctype html>${csp}${viewport}${peerConnectionGuard}${styles}${html}${script}`;
}

export function clearArtifactPreview(target) {
  previewJobs.get(target)?.();
  target.replaceChildren();
}

export function previewArtifact(target, artifact, execute = false) {
  clearArtifactPreview(target);
  const { extension, code } = artifact;
  if (extension === 'py' || extension === 'bat') {
    const message = document.createElement('div');
    message.className = 'artifact-message';
    const title = document.createElement('strong');
    title.textContent = `${artifact.label} script`;
    const detail = document.createElement('p');
    detail.textContent = 'Run the script to see its console output.';
    message.append(title, detail);
    target.replaceChildren(message);
    return;
  }
  if (extension === 'js' && !execute) {
    const message = document.createElement('div');
    message.className = 'artifact-message';
    message.textContent = 'Run JavaScript to start the interactive preview.';
    target.replaceChildren(message);
    return;
  }
  const iframe = document.createElement('iframe');
  iframe.title = `${artifact.label} artifact preview`;
  iframe.setAttribute('sandbox', 'allow-scripts');
  iframe.inert = true;
  iframe.referrerPolicy = 'no-referrer';
  iframe.src = '/static/preview.html';
  iframe.dataset.previewState = 'loading';
  const status = document.createElement('p');
  status.className = 'preview-status';
  status.setAttribute('role', 'status');
  status.textContent = 'Loading preview…';
  const id = crypto.randomUUID();
  const kind = extension === 'mmd' ? 'mermaid' : extension === 'svg' ? 'svg' : 'html';
  const content = kind === 'html' ? browserDocument(artifact, execute) : code;
  const listener = new AbortController();
  let sent = false;

  function dispose() {
    clearTimeout(timeout);
    listener.abort();
    previewJobs.delete(target);
  }

  function fail(message) {
    dispose();
    iframe.remove();
    status.textContent = message || 'The artifact could not be rendered.';
  }

  const timeout = setTimeout(() => fail('Preview loading timed out.'), 15000);
  previewJobs.set(target, dispose);
  window.addEventListener('message', (event) => {
    if (event.source !== iframe.contentWindow || event.origin !== 'null') return;
    const reply = event.data;
    if (!sent && reply?.type === 'superai-preview-bootstrap') {
      sent = true;
      event.source.postMessage({ type: 'superai-preview-render', id, kind, content, execute }, '*');
      return;
    }
    if (reply?.type !== 'superai-preview-result' || reply.id !== id) return;
    if (reply.status === 'ready') {
      dispose();
      iframe.dataset.previewState = 'ready';
      iframe.inert = false;
      status.remove();
    } else if (reply.status === 'error') fail(String(reply.message || '').slice(0, 2000));
  }, { signal: listener.signal });
  target.replaceChildren(iframe, status);
}

