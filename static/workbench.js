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
  const { api, fetchApi, button, byId, element, field, formWithAction, getArtifacts, getMode, getThread,
    icon, notice, openDialog, report, resumeThread, formatSize, stop } = deps;
  let open = false;
  let selected = '';
  let tab = 'preview';
  let viewer;
  let viewerDesign;
  let openingViewer;
  const viewerPanel = byId('workbench-3d');
  function syncViewer() {
    const visible = open && tab === '3d';
    viewerPanel.hidden = !visible;
    if (!visible) {
      if (viewer) {
        viewerDesign = viewer.design;
        viewer.dispose();
      }
      viewer = null;
      viewerPanel.replaceChildren();
      return;
    }
    if (viewer || openingViewer) return;
    const loading = element('p', { role: 'status', textContent: 'Opening 3D viewer...' });
    viewerPanel.replaceChildren(loading);
    openingViewer = import('./workbench-3d.js').then(({ mountHouseViewer }) => {
      if (open && tab === '3d') viewer = mountHouseViewer(viewerPanel, viewerDesign);
    }).catch(() => {
      if (loading.isConnected) loading.textContent = 'The 3D viewer could not start. Check WebGL support in this window.';
    }).finally(() => { openingViewer = null; });
  }
  let renderSerial = 0;
  let files = [];
  let filesLoaded = false;
  let pendingFiles;
  let fileError = '';
  let busy = false;
  let aiderBusy = false;
  let saving = false;
  let checkpointBusy = false;
  let terminal = '';
  let currentFile = null;
  let lastFileRequest = 0;
  let reviewedEdit = null;
  let toolDiff = null;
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
      syncViewer();
      ++renderSerial;
      clearArtifactPreview(byId('artifact-view'));
      byId('workbench-media').querySelector('video')?.pause();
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
      const nextCode = currentArtifact().code;
      const text = current.firstChild;
      if (text instanceof Text) {
        // Streamed code grows in place, except for the newline removed when a fence closes.
        if (text.length > nextCode.length) text.deleteData(nextCode.length, text.length - nextCode.length);
        else if (text.length < nextCode.length) text.appendData(nextCode.slice(text.length));
      } else current.textContent = nextCode;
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
    byId('terminal-actions').replaceChildren();
    byId('terminal-actions').hidden = true;
    reviewedEdit = null;
    toolDiff = null;
    streamedArtifacts = [];
    beforeStreaming = null;
    followStreaming = false;
    ++lastFileRequest;
    drafts.clear();
    byId('workbench-aider').replaceChildren();
    setOpen(false);
  }

  function renderEditor(target, artifact) {
    const editor = element('textarea', { className: 'code-editor', value: artifact.code, wrap: 'off', spellcheck: false });
    editor.setAttribute('aria-label', `Edit ${artifact.name}`);
    editor.setAttribute('autocomplete', 'off');
    editor.setAttribute('autocapitalize', 'off');
    const savedCode = artifact.baseCode.replace(/\r\n?/g, '\n');
    editor.addEventListener('input', () => {
      if (editor.value === savedCode) drafts.delete(artifact.key);
      else drafts.set(artifact.key, editor.value);
    });
    const shell = element('div', { className: 'workbench-editor' }, editor);
    addSelectionEditor(shell, editor, artifact, savedCode);
    target.replaceChildren(shell);
  }

  function addSelectionEditor(shell, editor, artifact, savedCode) {
    const trigger = button('Edit Selection with SuperAI', 'button selection-trigger');
    const panel = element('section', { className: 'selection-panel', hidden: true });
    panel.setAttribute('aria-label', 'Edit Selection with SuperAI');
    let applying = false;
    const hasSelection = () => editor.selectionEnd > editor.selectionStart;
    const updateTrigger = () => { trigger.hidden = !hasSelection() || !panel.hidden; };
    const isCurrent = ({ content, start, end }) => editor.isConnected && selected === artifact.key &&
      editor.value === content && editor.selectionStart === start && editor.selectionEnd === end;
    const requireCurrent = (snapshot) => {
      if (!isCurrent(snapshot)) throw new Error('The editor or selection changed. Revert this preview and select the text again.');
    };
    const closePanel = () => {
      panel.replaceChildren();
      panel.hidden = true;
      editor.focus({ preventScroll: true });
      updateTrigger();
    };
    shell.append(trigger, panel);
    updateTrigger();
    for (const event of ['select', 'selectionchange', 'keyup', 'pointerup', 'input']) editor.addEventListener(event, updateTrigger);
    shell.addEventListener('keydown', (event) => {
      if (event.key !== 'Escape' || panel.hidden || applying || event.isComposing) return;
      event.preventDefault();
      event.stopPropagation();
      closePanel();
    });

    function review(snapshot, path, result) {
      const { content, start, end } = snapshot;
      const { id, original, replacement, diff } = result;
      if (typeof replacement !== 'string' || typeof diff !== 'string' || original !== content.slice(start, end) ||
          result.content !== content.slice(0, start) + replacement + content.slice(end) || (path && typeof id !== 'string')) {
        throw new Error('The rewrite did not match the selected text.');
      }
      const changes = element('pre', { className: 'diff-code selection-diff', tabIndex: 0 });
      changes.setAttribute('aria-label', 'Selection diff');
      renderDiffLines(diff, changes);
      const accept = button('Accept', 'button primary');
      const revert = button('Revert');
      accept.disabled = original === replacement;
      const error = element('p', { className: 'dialog-error', role: 'alert' });
      accept.addEventListener('click', async () => {
        if (applying) return;
        try {
          requireCurrent(snapshot);
          applying = accept.disabled = revert.disabled = editor.readOnly = true;
          error.textContent = '';
          if (path) {
            const saved = await api('/workspace/selection/apply', { method: 'POST', body: { id } });
            if (saved?.path !== path || typeof saved.content !== 'string' || saved.content.replace(/\r\n?/g, '\n') !== result.content) {
              throw new Error('The saved rewrite could not be verified. Reopen the file to check its contents.');
            }
            filesLoaded = false;
            const refreshed = await readFile({ path, runnable: artifact.runnable }).catch((failure) => {
              report(failure);
              return null;
            });
            if (!refreshed) {
              if (editor.isConnected) closePanel();
              return;
            }
            if (currentFile?.key === artifact.key && currentFile.code === artifact.baseCode) {
              currentFile = refreshed;
            }
            if (editor.isConnected) {
              selectTab('source');
              const activeEditor = byId('artifact-view').querySelector('.code-editor');
              activeEditor?.focus({ preventScroll: true });
              if (activeEditor?.value === result.content) activeEditor.setSelectionRange(start, start + replacement.length);
            }
            notice(`Updated ${artifact.name}.`);
          } else {
            editor.setRangeText(replacement, start, end, 'select');
            editor.dispatchEvent(new Event('input', { bubbles: true }));
            closePanel();
          }
        } catch (failure) {
          error.textContent = failure.message;
        } finally {
          applying = accept.disabled = revert.disabled = editor.readOnly = false;
        }
      });
      revert.addEventListener('click', closePanel);
      panel.replaceChildren(element('p', { className: 'selection-heading', textContent: 'Review rewrite' }),
        ...(original === replacement ? [element('p', { textContent: 'No changes proposed.' })] : [changes]),
        element('p', { className: 'dialog-note', textContent: path ? `Accept saves this change to ${path}.` : 'Accept applies this change to your draft.' }),
        error, element('div', { className: 'form-actions' }, accept, revert));
      revert.focus();
    }

    trigger.addEventListener('click', () => {
      if (!hasSelection()) return;
      const snapshot = { content: editor.value, start: editor.selectionStart, end: editor.selectionEnd };
      const path = snapshot.content === savedCode ? artifact.path : undefined;
      const instructions = element('textarea', { rows: 3, required: true, maxLength: 2000, placeholder: 'Describe how to rewrite the selection' });
      const form = formWithAction([field('Selection instructions', instructions)], 'Preview rewrite', async () => {
        requireCurrent(snapshot);
        const request = instructions.value.trim();
        if (!request) throw new Error('Enter instructions for the rewrite.');
        const result = await api('/workspace/selection/preview', { method: 'POST', body: { ...snapshot, path, instructions: request } });
        if (!form.isConnected) return;
        requireCurrent(snapshot);
        review(snapshot, path, result);
      });
      const cancel = button('Cancel');
      cancel.addEventListener('click', closePanel);
      form.querySelector('.form-actions').append(cancel);
      panel.replaceChildren(form);
      panel.hidden = false;
      updateTrigger();
      instructions.focus();
    });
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

  async function openToolView({ view, path, diff, limited, design }) {
    if (!['file', 'files', 'diff', '3d', 'terminal'].includes(view)) return;
    if (path != null && (typeof path !== 'string' || !path || path.length > 512)) return;
    if (view === 'file' && !path) return;
    const preview = view === 'diff' && typeof diff === 'string' ? { path, diff, limited: Boolean(limited) } : null;
    const request = ++lastFileRequest;
    followStreaming = false;
    if (path && !preview && (view === 'file' || view === 'diff')) {
      const serial = renderSerial;
      const loaded = await readFile({ path });
      if (request !== lastFileRequest || serial !== renderSerial) return;
      currentFile = loaded;
      selected = loaded.key;
    }
    if (view === 'files') {
      filesLoaded = false;
      fileError = '';
    }
    if (view === '3d' && design) {
      if (viewer) viewer.dispose();
      viewer = null;
      viewerDesign = { width: design.width, depth: design.depth, floors: design.floors, obj: null };
    }
    toolDiff = preview;
    wholeWorkspaceDiff = view === 'diff' && !path;
    tab = view === 'file' ? 'source' : view;
    setOpen(true);
  }

  function renderDiffLines(diff, body = byId('workspace-diff-code')) {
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

  function reviewAider(result, repair) {
    const panel = byId('workbench-aider');
    const differences = result.files.map(({ path, diff }) => {
      const code = element('pre', { className: 'diff-code aider-review-diff', ariaLabel: `Diff for ${path}`, tabIndex: 0 });
      renderDiffLines(diff, code);
      return element('section', { className: 'aider-review-file' }, element('strong', { textContent: path }), code);
    });
    const back = button('New preview');
    back.addEventListener('click', () => openAider().catch(report));
    const apply = formWithAction([], 'Apply reviewed changes', async () => {
      const changedDraft = result.files.some(({ path }) => drafts.has(`workspace:${path}`));
      if (changedDraft) throw new Error('Save or discard the open drafts before applying this review.');
      await api('/workspace/aider/apply', { method: 'POST', body: JSON.stringify({ id: result.id }) });
      const message = `Applied Aider changes to ${result.files.length} ${result.files.length === 1 ? 'file' : 'files'}.`;
      if (apply.isConnected) {
        const rerun = button('Run repaired file');
        rerun.hidden = !repair || !result.files.some(({ path }) => path === repair.path);
        rerun.addEventListener('click', async () => {
          rerun.disabled = true;
          try {
            const file = await readFile({ path: repair.path, runnable: true });
            if (!rerun.isConnected || !open || tab !== 'aider' || busy) return;
            currentFile = file;
            selected = file.key;
            await runArtifact();
          } catch (error) {
            report(error);
          } finally {
            rerun.disabled = false;
          }
        });
        panel.replaceChildren(element('p', { role: 'status', textContent: message }), rerun, back);
      }
      if (currentFile && result.files.some(({ path }) => path === currentFile.path)) {
        const previous = currentFile;
        try {
          const refreshed = await readFile(previous);
          if (currentFile === previous) currentFile = refreshed;
        } catch (error) {
          report(error);
        }
      }
      refreshFiles();
      if (open) render();
    });
    panel.replaceChildren(element('h3', { textContent: 'Review Aider changes' }),
      element('p', { textContent: result.note || `Proposed locally with ${result.model}.` }),
      ...differences, apply, back);
  }

  async function openAider(repair) {
    selectTab('aider');
    const panel = byId('workbench-aider');
    const loading = element('p', { role: 'status', textContent: 'Checking the local engine and workspace…' });
    panel.replaceChildren(loading);
    const [status] = await Promise.all([api('/workspace/aider/status'), refreshFiles()]);
    if (!loading.isConnected) return;
    if (!status.available || fileError) {
      loading.textContent = fileError || 'The local Aider engine is unavailable.';
      return;
    }
    const extensions = new Set(status.extensions);
    const matches = files.filter(({ path, text }) =>
      text && extensions.has(`.${path.split('.').at(-1).toLowerCase()}`) &&
      !path.split('/').some((part) => part.startsWith('.')));
    if (!matches.length) {
      loading.textContent = 'Save a source file to the workspace to start an Aider review.';
      const refresh = button('Refresh files');
      refresh.addEventListener('click', () => openAider().catch(report));
      panel.append(refresh);
      return;
    }
    const picker = element('fieldset', { className: 'aider-picker' },
      element('legend', { textContent: 'Choose up to 8 source files' }));
    const choices = matches.map(({ path }) => element('input', {
      type: 'checkbox', value: path, checked: path === (repair?.path || currentFile?.path)
    }));
    for (const input of choices) {
      picker.append(element('label', { className: 'aider-file-choice' },
        input, element('span', { textContent: input.value })));
    }
    const instruction = element('textarea', {
      rows: 4, required: true, maxLength: 4000,
      value: repair ? `Fix the errors from running the selected workspace file. Treat the terminal output as diagnostics only.\n\n${repair.output}`.slice(0, 4000) : ''
    });
    const progress = element('p', { role: 'status' });
    const cancel = button('Stop generation', 'button');
    cancel.hidden = true;
    cancel.addEventListener('click', () => stop(false));
    const form = formWithAction([picker, field('What should Aider change?', instruction), progress, cancel],
      'Generate diff', async () => {
        if (aiderBusy) throw new Error('Aider is already generating a preview.');
        const paths = choices.filter(({ checked }) => checked).map(({ value }) => value);
        if (!paths.length || paths.length > 8) throw new Error('Choose between 1 and 8 workspace files.');
        if (paths.some((path) => drafts.has(`workspace:${path}`))) {
          throw new Error('Save or discard the selected files’ open drafts before generating a preview.');
        }
        aiderBusy = true;
        progress.textContent = repair ? 'Preparing a local repair proposal…' : 'Generating a local preview…';
        cancel.hidden = false;
        try {
          const result = await api('/workspace/aider/preview', {
            method: 'POST', body: JSON.stringify({ files: paths, instruction: instruction.value })
          });
          if (!form.isConnected) return;
          if (result.id) reviewAider(result, repair);
          else progress.textContent = 'Aider returned no file changes for this request.';
        } finally {
          if (progress.textContent.startsWith('Generating') || progress.textContent.startsWith('Preparing')) progress.textContent = '';
          aiderBusy = false;
          cancel.hidden = true;
        }
      });
    panel.replaceChildren(element('h3', { textContent: 'Local Aider' }), form);
  }

  async function renderDiff(artifact, serial) {
    const summary = byId('workspace-diff-summary');
    const switchScope = byId('workspace-diff-scope');
    const undo = byId('workspace-undo');
    const file = wholeWorkspaceDiff ? null : artifact?.path;
    const draft = file && artifact.dirty;
    reviewedEdit = null;
    undo.disabled = true;
    if (toolDiff) {
      const title = toolDiff.path ? `Proposed changes · ${toolDiff.path}` : 'Proposed changes';
      const detail = toolDiff.limited ? 'The change is too large or includes binary data.' : !toolDiff.diff ? 'There are no text differences.' : '';
      summary.textContent = [title, detail].filter(Boolean).join(' · ');
      switchScope.hidden = false;
      switchScope.textContent = 'Saved workspace edits';
      renderDiffLines(toolDiff.diff);
      return;
    }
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
    syncViewer();
    byId('workbench-files').hidden = tab !== 'files';
    byId('workbench-diff').hidden = tab !== 'diff';
    byId('workbench-aider').hidden = tab !== 'aider';
    const media = byId('workbench-media');
    media.hidden = tab !== 'media';
    if (media.hidden) media.querySelector('video')?.pause();
    byId('workspace-aider').setAttribute('aria-pressed', String(tab === 'aider'));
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

  function noteTool(event, revealFiles = true) {
    const action = String(event.action || '');
    const output = event.result;
    if (/^(?:run|execute)(?:_|$)/i.test(action) || typeof output?.stdout === 'string' || typeof output?.stderr === 'string') {
      pushOutput(event.path || action || 'Workspace command', typeof output === 'string' ? output : outputFor(output));
    }
    if (/^(?:write|delete|edit)(?:_|$)/i.test(action) && event.path && !output?.error) {
      filesLoaded = false;
      fileError = '';
      if (revealFiles) {
        if (!open) tab = 'files';
        if (!open || tab === 'files') setOpen(true);
      }
    }
  }

  async function executeArtifact(artifact, approve) {
    if (busy || artifact.streaming) return;
    busy = true;
    const actions = byId('terminal-actions');
    actions.hidden = true;
    actions.replaceChildren();
    selectTab('terminal');
    pushOutput(`Running ${artifact.path || artifact.name} and checking for errors`);
    try {
      const existing = artifact.path && !artifact.dirty;
      const body = existing ? { path: artifact.path, approve, expected_content: artifact.code } : {
        code: artifact.code, language: artifact.extension === 'py' ? 'python' : 'batch', approve,
        ...(artifact.path ? { path: artifact.path, expected_content: artifact.baseCode } : {})
      };
      const result = await api(existing ? '/workspace/execute' : '/workspace/run', { method: 'POST', body });
      const execution = result.result || result;
      const output = outputFor(execution);
      pushOutput(result.path || artifact.name, output || 'Finished.');
      const repairPath = result.path || artifact.path;
      if (repairPath && execution.exit_code !== 0 && execution.exit_code != null && !execution.cancelled) {
        const repair = button('Review repair with Aider');
        repair.addEventListener('click', () => openAider({ path: repairPath, output }).catch(report));
        actions.replaceChildren(repair);
        actions.hidden = false;
      }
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

  function openMedia(job, details) {
    if (!/^\/api\/studio\/jobs\/[a-f0-9]{32}\/media$/.test(job.output)) return;
    const label = job.details?.title || job.title || (job.kind === 'photo' ? 'Edited photo' : 'Studio project');
    const video = job.kind === 'tiktok' || job.kind === 'nature';
    const display = video
      ? element('video', { controls: true, playsInline: true, preload: 'metadata', src: job.output, 'aria-label': label })
      : element('img', { src: job.output, alt: label });
    const options = button('Project details');
    options.addEventListener('click', details);
    const download = element('a', { className: 'button', href: job.output + '?download=true', download: '', textContent: 'Download' });
    byId('workbench-media').replaceChildren(element('h3', { textContent: label }), display,
      element('div', { className: 'form-actions' }, options, download));
    tab = 'media';
    setOpen(true);
  }

  async function checkpointAction(action) {
    if (checkpointBusy) return;
    checkpointBusy = true;
    const controls = ['workspace-checkpoint-save', 'workspace-checkpoint-resume'].map(byId);
    controls.forEach((control) => { if (control) control.disabled = true; });
    try {
      await action();
    } finally {
      checkpointBusy = false;
      controls.forEach((control) => { if (control) control.disabled = false; });
    }
  }

  async function saveCheckpoint() {
    const thread = getThread();
    const artifact = currentArtifact();
    if (artifact?.streaming || saving) throw new Error('Finish the current edit before saving a checkpoint.');
    if (artifact?.path?.split('/').at(-1).toLowerCase() === 'project_state.md' && artifact.dirty) {
      await saveFile(artifact, artifact.path);
    }
    const serial = renderSerial;
    const saved = await api('/workspace/checkpoints', {
      method: 'POST', body: { thread_id: thread?.id ?? null, active_file: artifact?.path ?? null }
    });
    filesLoaded = false;
    if (open && serial === renderSerial && getThread()?.id === thread?.id
        && (!artifact?.dirty || artifact?.path === saved.path)) {
      currentFile = workspaceArtifact(saved.path, saved.content, false);
      selected = currentFile.key;
      selectTab('source');
    }
    notice('Project checkpoint saved: ' + saved.path);
  }

  async function useCheckpoint(checkpoint) {
    const resumed = await api('/workspace/checkpoints/resume', { method: 'POST', body: { path: checkpoint.path } });
    await resumeThread(resumed.thread_id);
    notice('Project resumed in a private local chat.');
  }

  async function resumeCheckpoint() {
    const checkpoints = await api('/workspace/checkpoints');
    if (!checkpoints.length) throw new Error('Save a Workbench checkpoint first.');
    const projectId = getThread()?.project_id;
    if (projectId != null) {
      const active = checkpoints.filter(({ project_id }) => project_id === projectId);
      if (active.length === 1) return useCheckpoint(active[0]);
    } else {
      const activeFile = currentArtifact()?.path?.toLowerCase();
      const matching = activeFile && checkpoints
        .filter(({ path }) => path.includes('/') && activeFile.startsWith(path.slice(0, path.lastIndexOf('/') + 1).toLowerCase()))
        .sort((first, second) => second.path.length - first.path.length);
      if (matching?.length) return useCheckpoint(matching[0]);
      if (checkpoints.length === 1) return useCheckpoint(checkpoints[0]);
    }
    const choices = element('select', {}, ...checkpoints.map((item) => new Option(item.title + ' · ' + item.path, item.path)));
    const form = formWithAction([field('Project checkpoint', choices)], 'Resume in new chat', async () => {
      await checkpointAction(async () => {
        const checkpoint = checkpoints.find(({ path }) => path === choices.value);
        if (checkpoint) await useCheckpoint(checkpoint);
        byId('dialog').close();
      });
    });
    openDialog('Resume Project', [form]);
  }

  function bind() {
    byId('workspace-checkpoint-save')?.addEventListener('click', () => checkpointAction(saveCheckpoint).catch(report));
    byId('workspace-checkpoint-resume')?.addEventListener('click', () => checkpointAction(resumeCheckpoint).catch(report));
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
      toolDiff = null;
      wholeWorkspaceDiff = false;
      selectTab(toggle.dataset.workbenchTab);
    });
    byId('workspace-diff-scope').addEventListener('click', () => {
      wholeWorkspaceDiff = Boolean(toolDiff) || !wholeWorkspaceDiff;
      toolDiff = null;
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
    byId('workspace-aider').addEventListener('click', () => {
      if (byId('workbench-aider').childElementCount) selectTab('aider');
      else openAider().catch(report);
    });
  }

  return {
    bind, reset, openArtifact, openMedia, openToolView, noteTool, updateStreamingArtifacts, clearStreamingArtifacts,
    open3D: () => { tab = '3d'; setOpen(true); },
    isRunning: () => busy || aiderBusy,
    noteStop: (count) => pushOutput(`Stopped ${count} workspace ${count === 1 ? 'process' : 'processes'}.`)
  };
}
