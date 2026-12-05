import { clearArtifactPreview, previewArtifact } from './artifacts.js';

const browserKinds = new Set(['html', 'css', 'js', 'svg', 'mmd']);
const languageLabels = { html: 'HTML', css: 'CSS', js: 'JavaScript', svg: 'SVG', mmd: 'Mermaid', py: 'Python', bat: 'Batch' };
const extensionAliases = { htm: 'html', mermaid: 'mmd', cmd: 'bat', mjs: 'js', cjs: 'js' };

function fileRoute(path) {
  return `/workspace/file?path=${encodeURIComponent(path)}`;
}

function workspaceArtifact(path, code, runnable) {
  const normalized = path.replaceAll('\\', '/');
  const extension = effectiveExtension(normalized);
  return { key: `workspace:${normalized}`, path: normalized, name: normalized.split('/').at(-1),
    label: languageLabels[extension] || 'Text file', extension, code, runnable: runnable ?? ['py', 'bat'].includes(extension) };
}

function effectiveExtension(path) {
  const suffix = path.split('.').at(-1).toLowerCase();
  return extensionAliases[suffix] || suffix;
}

function outputFor(result) {
  return [result?.exit_code != null ? `Exit code ${result.exit_code}` : '', result?.stdout, result?.stderr, result?.message, result?.error].filter(Boolean).join('\n');
}

export function createWorkbench(deps) {
  const { api, fetchApi, button, byId, element, field, formWithAction, getArtifacts, getMode, icon, notice, openDialog, report, formatSize } = deps;
  let open = false;
  let selected = '';
  let tab = 'preview';
  let renderSerial = 0;
  let files = [];
  let filesLoaded = false;
  let pendingFiles;
  let fileError = '';
  let busy = false;
  let saving = false;
  let terminal = '';
  let currentFile = null;
  let lastFileRequest = 0;
  let reviewedEdit = null;
  let wholeWorkspaceDiff = false;
  let streamedArtifacts = [];
  let beforeStreaming = null;
  let followStreaming = false;
  const drafts = new Map();

  function currentArtifact() {
    const artifacts = [...getArtifacts(), ...streamedArtifacts];
    const item = currentFile?.key === selected ? currentFile : artifacts.find(({ key }) => key === selected) || artifacts.at(-1);
    if (!item) return null;
    if (item.streaming) return item;
    const revised = drafts.get(item.key);
    return { ...item, code: revised ?? item.code, baseCode: item.code, dirty: revised != null && revised !== item.code };
  }

  function selectTab(next, execute = false, approvedPreview) {
    tab = next;
    render(execute, approvedPreview);
  }

  function setOpen(value) {
    open = value;
    byId('workspace').hidden = !open;
    byId('workspace-toggle').setAttribute('aria-expanded', String(open));
    if (open) render();
    else {
      ++renderSerial;
      clearArtifactPreview(byId('artifact-view'));
    }
  }

  function openArtifact(key) {
    followStreaming = false;
    selected = key;
    const artifact = currentArtifact();
    tab = artifact && !artifact.streaming && browserKinds.has(artifact.extension) ? 'preview' : 'source';
    setOpen(true);
  }

  function updateStreamingArtifacts(artifacts) {
    if (!artifacts.length) return;
    const previous = streamedArtifacts;
    streamedArtifacts = artifacts.map((artifact) => ({ ...artifact, streaming: true }));
    if (!previous.length) {
      beforeStreaming = { selected, tab, open };
      followStreaming = true;
      selected = streamedArtifacts.at(-1).key;
      tab = 'source';
      setOpen(true);
      return;
    }
    if (!open || !['source', 'preview'].includes(tab)) return;
    if (!streamedArtifacts.some(({ key }) => key === selected)) return;
    const current = byId('streaming-code');
    const sameChoices = previous.length === streamedArtifacts.length && previous.every(({ key, name }, i) =>
      key === streamedArtifacts[i].key && name === streamedArtifacts[i].name);
    if (current && sameChoices) {
      const atEnd = current.scrollHeight - current.scrollTop - current.clientHeight < 24;
      current.textContent = currentArtifact().code;
      if (atEnd) current.scrollTop = current.scrollHeight;
    } else {
      if (followStreaming) selected = streamedArtifacts.at(-1).key;
      render();
    }
  }

  function clearStreamingArtifacts() {
    const wasStreaming = streamedArtifacts.some(({ key }) => key === selected);
    streamedArtifacts = [];
    followStreaming = false;
    if (wasStreaming && beforeStreaming) {
      selected = beforeStreaming.selected;
      tab = beforeStreaming.tab;
      if (open) setOpen(beforeStreaming.open);
    } else if (open && beforeStreaming) render();
    beforeStreaming = null;
  }

  function reset() {
    selected = '';
    tab = 'preview';
    currentFile = null;
    terminal = '';
    reviewedEdit = null;
    streamedArtifacts = [];
    beforeStreaming = null;
    followStreaming = false;
    ++lastFileRequest;
    drafts.clear();
    setOpen(false);
  }

  function renderEditor(target, artifact) {
    const editor = element('textarea', { className: 'code-editor', value: artifact.code, wrap: 'off', spellcheck: false });
    editor.setAttribute('aria-label', `Edit ${artifact.name}`);
    editor.setAttribute('autocomplete', 'off');
    editor.setAttribute('autocapitalize', 'off');
    editor.addEventListener('input', () => {
      if (editor.value === artifact.baseCode) drafts.delete(artifact.key);
      else drafts.set(artifact.key, editor.value);
    });
    target.replaceChildren(editor);
  }

  function renderStreamingCode(target, artifact) {
    const code = element('pre', { id: 'streaming-code', className: 'streaming-code', textContent: artifact.code, tabIndex: 0 });
    code.setAttribute('aria-label', `Streaming ${artifact.name}`);
    target.replaceChildren(element('section', { className: 'streaming-artifact' },
      element('p', { className: 'streaming-artifact-label', textContent: 'Streaming code', role: 'status' }), code));
  }

  async function readFile(file) {
    const payload = await api(fileRoute(file.path));
    return workspaceArtifact(file.path, payload.content, file.runnable);
  }

  async function openFile(file) {
    if (!file.text) return;
    const request = ++lastFileRequest;
    const view = renderSerial;
    const loaded = await readFile(file);
    if (!open || tab !== 'files' || request !== lastFileRequest || view !== renderSerial) return;
    currentFile = loaded;
    selected = currentFile.key;
    selectTab('source');
  }

  function renderDiffLines(diff) {
    const body = byId('workspace-diff-code');
    const lines = diff.split(/\r?\n/);
    if (lines.at(-1) === '') lines.pop();
    body.replaceChildren(...lines.map((line, index) => {
      let className = 'diff-context';
      if (index < 2 || line.startsWith('@@')) className = 'diff-header';
      else if (line.startsWith('+')) className = 'diff-added';
      else if (line.startsWith('-')) className = 'diff-removed';
      return element('span', { className, textContent: `${line}\n` });
    }));
    body.hidden = !lines.length;
  }

  async function renderDiff(artifact, serial) {
    const summary = byId('workspace-diff-summary');
    const switchScope = byId('workspace-diff-scope');
    const undo = byId('workspace-undo');
    const file = wholeWorkspaceDiff ? null : artifact?.path;
    const draft = file && artifact.dirty;
    reviewedEdit = null;
    undo.disabled = true;
    renderDiffLines('');
    switchScope.hidden = !artifact?.path;
    switchScope.textContent = wholeWorkspaceDiff ? 'Selected file' : 'Latest workspace edit';
    summary.textContent = 'Loading changes…';
    try {
      const result = draft
        ? await api('/workspace/diff', { method: 'POST', body: { path: file, content: artifact.code } })
        : await api(`/workspace/diff${file ? `?path=${encodeURIComponent(file)}` : ''}`);
      if (serial !== renderSerial) return;
      if (!result) {
        summary.textContent = file ? `No saved edit to review for ${file}.` : 'No workspace edit to review.';
        return;
      }
      const operation = { create: 'Created', write: 'Edited', delete: 'Deleted' }[result.operation] || 'Saved edit';
      const title = draft ? `Unsaved changes · ${file}` : `${operation} · ${result.path}`;
      const difference = result.limited ? 'The change is too large or includes binary data.' : !result.diff ? 'There are no text differences.' : '';
      const pendingDraft = !draft && drafts.has(`workspace:${result.path}`);
      const unavailable = pendingDraft ? 'Save the draft before undoing this file.' : result.reason;
      summary.textContent = [title, difference, unavailable].filter(Boolean).join(' · ');
      renderDiffLines(result.diff || '');
      if (!draft && result.can_undo && !pendingDraft) {
        reviewedEdit = result;
        undo.disabled = false;
      }
    } catch (error) {
      if (serial === renderSerial) summary.textContent = error.message;
    }
  }

  function undoEdit() {
    const edit = reviewedEdit;
    if (!edit || tab !== 'diff') return;
    const request = renderSerial;
    const question = edit.operation === 'create'
      ? `Remove “${edit.path}”, which was created by the last edit?`
      : `Restore “${edit.path}” to its contents before the last edit?`;
    const confirm = button('Undo edit', 'button danger');
    confirm.addEventListener('click', async () => {
      confirm.disabled = true;
      byId('dialog').close();
      byId('workspace-undo').disabled = true;
      try {
        const result = await api('/workspace/undo', { method: 'POST', body: { path: edit.path, edit_id: edit.edit_id } });
        filesLoaded = false;
        notice(`Undid the last edit to ${result.path}.`);
        if (request !== renderSerial) return;
        if (result.exists && typeof result.content === 'string') {
          currentFile = workspaceArtifact(result.path, result.content);
          selected = currentFile.key;
          selectTab('source');
        } else {
          if (currentFile?.path === result.path) {
            selected = '';
            currentFile = null;
          }
          selectTab('files');
        }
      } catch (error) {
        report(error);
        if (request === renderSerial) render();
      }
    });
    openDialog('Undo last edit', [element('p', { textContent: question }), confirm]);
  }

  async function withLinkedAssets(artifact) {
    if (!artifact.path || artifact.extension !== 'html') return artifact;
    const folder = artifact.path.replaceAll('\\', '/').split('/').slice(0, -1).map(encodeURIComponent).join('/');
    const base = new URL(`https://workspace.invalid/${folder ? `${folder}/` : ''}`);
    const markup = new DOMParser().parseFromString(artifact.code, 'text/html');
    const assets = await Promise.all([...markup.querySelectorAll('link[rel="stylesheet"][href], script[src]')].slice(0, 16).map(async (node) => {
      try {
        const link = node.getAttribute(node.tagName === 'LINK' ? 'href' : 'src');
        if (!link || /^(?:[a-z][a-z0-9+.-]*:|\/|\\)/i.test(link)) return null;
        const resolved = new URL(link, base);
        if (resolved.origin !== base.origin) return null;
        const path = decodeURIComponent(resolved.pathname.slice(1));
        const extension = effectiveExtension(path);
        const kind = node.tagName === 'LINK' ? 'css' : 'js';
        if (extension !== kind) return null;
        const { content } = await api(fileRoute(path));
        node.remove();
        return { kind, content };
      } catch {
        return null;
      }
    }));
    if (assets.some(Boolean)) return {
      ...artifact, code: `<!doctype html>${markup.documentElement.outerHTML}`,
      css: assets.filter((asset) => asset?.kind === 'css').map(({ content }) => content).join('\n'),
      js: assets.filter((asset) => asset?.kind === 'js').map(({ content }) => content).join('\n')
    };
    return artifact;
  }

  function render(execute = false, approvedPreview) {
    if (!open) return;
    const serial = ++renderSerial;
    const artifact = currentArtifact();
    const artifactTab = tab === 'source' || tab === 'preview';
    const displayable = artifact && artifactTab;
    const total = getArtifacts().length;
    byId('artifact-count').textContent = total ? `${total} ${total === 1 ? 'artifact' : 'artifacts'}` : '';
    byId('artifact-toolbar').hidden = !displayable;
    byId('workspace-empty').hidden = !artifactTab || Boolean(artifact);
    byId('workbench-terminal').hidden = tab !== 'terminal';
    byId('workbench-files').hidden = tab !== 'files';
    byId('workbench-diff').hidden = tab !== 'diff';
    const target = byId('artifact-view');
    target.hidden = !displayable;
    clearArtifactPreview(target);
    for (const toggle of document.querySelectorAll('[data-workbench-tab]')) toggle.setAttribute('aria-pressed', String(toggle.dataset.workbenchTab === tab));
    if (tab === 'files') {
      paintFiles();
      if (!filesLoaded && !fileError) refreshFiles();
    }
    if (tab === 'terminal') byId('run-output').textContent = terminal || 'Workspace command output appears here.';
    if (tab === 'diff') renderDiff(artifact, serial);
    if (!displayable) return;
    selected = artifact.key;
    const select = byId('artifact-select');
    const choices = [...getArtifacts(), ...(currentFile ? [currentFile] : []), ...streamedArtifacts];
    select.replaceChildren(...choices.map(({ name, label, key }) => new Option(`${name} · ${label}`, key)));
    select.value = artifact.key;
    byId('artifact-save').disabled = saving || Boolean(artifact.streaming);
    byId('artifact-copy').disabled = Boolean(artifact.streaming);
    byId('artifact-download').disabled = Boolean(artifact.streaming);
    byId('artifact-run').disabled = Boolean(artifact.streaming) || busy || !browserKinds.has(artifact.extension) && !artifact.runnable && !['py', 'bat'].includes(artifact.extension);
    if (artifact.streaming) {
      renderStreamingCode(target, artifact);
    } else if (tab === 'source') {
      renderEditor(target, artifact);
    } else if (browserKinds.has(artifact.extension) || ['py', 'bat'].includes(artifact.extension)) {
      Promise.resolve(approvedPreview || withLinkedAssets(artifact)).then((prepared) => {
        if (serial === renderSerial) previewArtifact(target, prepared, execute);
      }).catch(report);
    } else {
      target.replaceChildren(element('p', { className: 'artifact-message', textContent: 'Open this file in the Code Editor.' }));
    }
  }

  function paintFiles() {
    const total = files.length;
    byId('workspace-file-count').textContent = fileError || (!filesLoaded ? 'Loading workspace files…' : `${total} ${total === 1 ? 'file' : 'files'}`);
    byId('workspace-refresh').disabled = Boolean(pendingFiles);
    const list = byId('workspace-files-list');
    list.replaceChildren();
    for (const file of files) {
      const heading = element('span', { textContent: file.path, className: 'workspace-file-path', title: file.path });
      const size = element('small', { textContent: formatSize(file.size) });
      const children = [icon('file'), element('span', { className: 'entry-content' }, heading, size)];
      if (file.text) {
        const openButton = button(`Open ${file.path}`, 'workspace-file-link');
        openButton.setAttribute('aria-label', `Open ${file.path}`);
        openButton.replaceChildren(...children);
        openButton.addEventListener('click', () => openFile(file).catch(report));
        list.append(element('li', {}, openButton));
      } else list.append(element('li', {}, ...children));
    }
    if (!files.length && filesLoaded) list.append(element('li', { textContent: 'Workspace files appear here when you create or save them.' }));
  }

  function refreshFiles() {
    if (pendingFiles) return pendingFiles;
    fileError = '';
    pendingFiles = api('/workspace/files').then((result) => {
      files = Array.isArray(result) ? result : result.files || [];
      filesLoaded = true;
    }).catch((error) => { fileError = error.message; }).finally(() => {
      pendingFiles = null;
      if (open && tab === 'files') paintFiles();
    });
    if (open && tab === 'files') paintFiles();
    return pendingFiles;
  }

  function pushOutput(label, text = '') {
    terminal = `${terminal ? `${terminal}\n\n` : ''}${label}${text ? `\n${text.trimEnd()}` : ''}`.slice(-80000);
    if (open && tab === 'terminal') {
      const output = byId('run-output');
      output.textContent = terminal;
      output.scrollTop = output.scrollHeight;
    }
  }

  function noteTool(event) {
    const action = String(event.action || '');
    const output = event.result;
    if (/^(?:run|execute)(?:_|$)/i.test(action) || typeof output?.stdout === 'string' || typeof output?.stderr === 'string') {
      pushOutput(event.path || action || 'Workspace command', typeof output === 'string' ? output : outputFor(output));
    }
    if (/^(?:write|delete|edit)(?:_|$)/i.test(action) && event.path && !output?.error) {
      filesLoaded = false;
      fileError = '';
      if (!open) tab = 'files';
      if (!open || tab === 'files') setOpen(true);
    }
  }

  async function executeArtifact(artifact, approve) {
    if (busy || artifact.streaming) return;
    busy = true;
    selectTab('terminal');
    pushOutput(`Running ${artifact.path || artifact.name}`);
    try {
      const existing = artifact.path && !artifact.dirty;
      const body = existing ? { path: artifact.path, approve, expected_content: artifact.code } : {
        code: artifact.code, language: artifact.extension === 'py' ? 'python' : 'batch', approve,
        ...(artifact.path ? { path: artifact.path, expected_content: artifact.baseCode } : {})
      };
      const result = await api(existing ? '/workspace/execute' : '/workspace/run', { method: 'POST', body });
      pushOutput(result.path || artifact.name, outputFor(result.result || result) || 'Finished.');
      if (currentFile?.key === artifact.key && artifact.dirty && !result.cancelled) {
        currentFile = { ...currentFile, code: artifact.code };
        if (drafts.get(artifact.key) === artifact.code) drafts.delete(artifact.key);
      }
      filesLoaded = false;
    } catch (error) {
      pushOutput('Run failed', error.message);
    } finally {
      busy = false;
      if (open && (tab === 'source' || tab === 'preview')) byId('artifact-run').disabled = Boolean(currentArtifact()?.streaming);
    }
  }

  async function runArtifact() {
    const artifact = currentArtifact();
    if (!artifact || artifact.streaming || busy) return;
    const sandbox = artifact.runnable || ['py', 'bat'].includes(artifact.extension);
    if (!sandbox && !browserKinds.has(artifact.extension)) return;
    const execute = (approved, prepared) => sandbox ? executeArtifact(artifact, approved) : selectTab('preview', true, prepared);
    const browserScript = ['html', 'js'].includes(artifact.extension);
    if (getMode() === 'autonomous' || !sandbox && !browserScript) return execute(false);
    const prepared = browserScript ? await withLinkedAssets(artifact) : artifact;
    const run = button(sandbox ? 'Run in sandbox' : 'Run interactive preview', 'button primary');
    run.addEventListener('click', () => {
      byId('dialog').close();
      execute(true, prepared);
    });
    const location = sandbox ? 'the workspace sandbox' : 'the isolated preview';
    const action = sandbox && artifact.path && artifact.dirty ? 'Save and run' : 'Run';
    openDialog(sandbox ? 'Approve script execution' : 'Approve browser code', [
      element('p', { textContent: `${action} ${artifact.name} in ${location}?` }),
      element('pre', { className: 'source-code', textContent: [prepared.code, prepared.js].filter(Boolean).join('\n\n') }), run
    ]);
  }

  async function saveFile(artifact, path) {
    const view = renderSerial;
    saving = true;
    byId('artifact-save').disabled = true;
    try {
      const body = { content: artifact.code, ...(artifact.path ? { expected_content: artifact.baseCode } : {}) };
      const result = await api(fileRoute(path), { method: 'PUT', body });
      const saved = result?.path || path;
      const pendingDraft = drafts.get(artifact.key);
      if (pendingDraft === artifact.code) drafts.delete(artifact.key);
      filesLoaded = false;
      notice(`Saved ${saved}.`);
      if (selected !== artifact.key) return;
      currentFile = workspaceArtifact(saved, artifact.code);
      if (pendingDraft != null && pendingDraft !== artifact.code) {
        drafts.delete(artifact.key);
        drafts.set(currentFile.key, pendingDraft);
      }
      selected = currentFile.key;
      if (view === renderSerial) selectTab('source');
      else render();
    } finally {
      saving = false;
      byId('artifact-save').disabled = Boolean(currentArtifact()?.streaming);
    }
  }

  function saveArtifact() {
    const artifact = currentArtifact();
    if (!artifact || artifact.streaming || saving) return;
    if (artifact.path) {
      saveFile(artifact, artifact.path).catch(report);
      return;
    }
    const initial = `artifacts/${crypto.randomUUID().slice(0, 8)}-${artifact.name}`;
    const path = element('input', { type: 'text', value: initial, required: true, maxLength: 220, spellcheck: false });
    const form = formWithAction([field('Workspace path', path)], 'Save file', async () => {
      await saveFile(artifact, path.value.trim());
      byId('dialog').close();
    });
    openDialog('Save artifact to workspace', [form]);
  }

  function startDownload(blob, name) {
    const url = URL.createObjectURL(blob);
    const link = element('a', { href: url, download: name });
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 2000);
  }

  async function exportZip() {
    const control = byId('workspace-export');
    control.disabled = true;
    try {
      const response = await fetchApi('/workspace/export', { method: 'POST', body: {} });
      startDownload(await response.blob(), 'superai-workspace.zip');
      notice('Workspace exported.');
    } catch (error) {
      report(error);
    } finally {
      control.disabled = false;
    }
  }

  function bind() {
    byId('workspace-toggle').addEventListener('click', () => setOpen(!open));
    byId('workspace-close').addEventListener('click', () => setOpen(false));
    byId('workspace-expand').addEventListener('click', (event) => {
      const expanded = byId('workspace').classList.toggle('wide');
      const label = expanded ? 'Shrink workbench' : 'Expand workbench';
      event.currentTarget.setAttribute('aria-pressed', String(expanded));
      event.currentTarget.setAttribute('aria-label', label);
      event.currentTarget.title = label;
    });
    byId('artifact-select').addEventListener('change', (event) => {
      followStreaming = false;
      selected = event.target.value;
      render();
    });
    for (const toggle of document.querySelectorAll('[data-workbench-tab]')) toggle.addEventListener('click', () => {
      wholeWorkspaceDiff = false;
      selectTab(toggle.dataset.workbenchTab);
    });
    byId('workspace-diff-scope').addEventListener('click', () => {
      wholeWorkspaceDiff = !wholeWorkspaceDiff;
      render();
    });
    byId('workspace-undo').addEventListener('click', undoEdit);
    byId('artifact-copy').addEventListener('click', () => {
      const artifact = currentArtifact();
      if (artifact && !artifact.streaming) navigator.clipboard.writeText(artifact.code).then(() => notice('Artifact copied.')).catch(report);
    });
    byId('artifact-download').addEventListener('click', () => {
      const artifact = currentArtifact();
      if (artifact && !artifact.streaming) startDownload(new Blob([artifact.code], { type: 'text/plain;charset=utf-8' }), artifact.name);
    });
    byId('artifact-save').addEventListener('click', saveArtifact);
    byId('artifact-run').addEventListener('click', () => runArtifact().catch(report));
    byId('workspace-refresh').addEventListener('click', refreshFiles);
    byId('workspace-export').addEventListener('click', exportZip);
  }

  return {
    bind, reset, openArtifact, noteTool, updateStreamingArtifacts, clearStreamingArtifacts,
    isRunning: () => busy,
    noteStop: (count) => pushOutput(`Stopped ${count} workspace ${count === 1 ? 'process' : 'processes'}.`)
  };
}
