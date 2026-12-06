const modes = {
  tiktok: 'Photo to TikTok', nature: 'YouTube Nature', photo: 'Photo Editor',
  redesign: 'AI Redesign', data: 'Live Data'
};

export function createStudio({ api, byId, button, element, field, formWithAction, openDialog, openMedia, renderMarkdown, report }) {
  let currentJob = '';
  let watchTimer = 0;

  function choice(options, value) {
    const select = element('select', {}, ...Object.entries(options).map(([key, text]) => new Option(text, key)));
    select.value = value;
    return select;
  }

  function number(value, min, max, step = 1) {
    return element('input', { type: 'number', min, max, step, value, required: true });
  }

  function poll(id, status) {
    clearTimeout(watchTimer);
    currentJob = id;
    watchTimer = setTimeout(async () => {
      try {
        const job = await api('/studio/jobs/' + id);
        if (job.id !== currentJob) return;
        status.textContent = job.status;
        if (job.state === 'running') {
          poll(id, status);
          return;
        }
        currentJob = '';
        if (job.state === 'done') {
          if (status.isConnected && byId('dialog').open) byId('dialog').close();
          openMedia(job);
        } else if (!status.isConnected) {
          report(new Error(job.status));
        }
      } catch (error) {
        currentJob = '';
        if (status.isConnected) status.textContent = error.message;
        else report(error);
      }
    }, 1100);
  }

  function listRecent(target) {
    api('/studio/jobs').then(({ jobs }) => {
      for (const job of jobs) {
        const action = button(job.state === 'running' ? 'View progress' : 'Open');
        const name = job.details?.title || job.title || modes[job.kind];
        action.addEventListener('click', () => {
          if (job.state === 'running') {
            const status = element('p', { role: 'status', textContent: job.status });
            openDialog(name, [status]);
            poll(job.id, status);
          } else {
            byId('dialog').close();
            openMedia(job);
          }
        });
        target.append(element('li', {}, element('span', { textContent: name }), action));
      }
      target.hidden = jobs.length === 0;
    }).catch((error) => { target.hidden = true; report(error); });
  }

  function dataForm(initialKind, initialQuery) {
    const kinds = { weather: 'Weather', stocks: 'Stocks and movers', clock: 'World clock' };
    const kind = choice(kinds, Object.hasOwn(kinds, initialKind) ? initialKind : 'weather');
    const output = element('div', { className: 'markdown studio-data', 'aria-live': 'polite' });
    const placeholders = { weather: 'Use the saved location', stocks: 'Example: NVDA and AAPL', clock: 'Optional time conversion' };
    const query = element('input', { maxLength: 400, value: initialQuery || '', placeholder: placeholders[kind.value] });
    kind.addEventListener('change', () => {
      query.value = '';
      query.placeholder = placeholders[kind.value];
      output.replaceChildren();
    });
    const form = formWithAction([field('Lookup', kind), field('Query', query)], 'Look up', async () => {
      const selected = kind.value;
      output.textContent = 'Checking…';
      const params = new URLSearchParams({ query: query.value });
      const data = await api('/studio/data/' + selected + '?' + params);
      if (selected === kind.value) renderMarkdown(output, data.content);
    });
    return [form, output];
  }

  function mediaForm(kind, initialFiles, brief) {
    const image = kind === 'photo' || kind === 'redesign';
    const upload = element('input', { type: 'file', accept: 'image/jpeg,image/png,image/webp', multiple: kind === 'tiktok' });
    let photos = kind === 'tiktok' ? initialFiles.slice(0, 5) : initialFiles.slice(0, 1);
    const selected = element('small', { textContent: photos.map((item) => item.name).join(', ') });
    upload.addEventListener('change', () => {
      photos = Array.from(upload.files || []);
      selected.textContent = photos.map((item) => item.name).join(', ');
    });
    const title = element('input', { maxLength: 100, value: kind === 'nature' ? brief.slice(0, 100) : '' });
    const script = element('textarea', { rows: 3, maxLength: 750, value: kind === 'redesign' ? brief.slice(0, 750) : '' });
    const duration = number(kind === 'nature' ? 30 : 12, 10, kind === 'nature' ? 300 : 20);
    const style = choice({ rain: 'Rain', ocean: 'Ocean', forest: 'Forest' }, 'rain');
    const aspect = choice({ '9:16': 'TikTok / Reels (9:16)', '16:9': 'YouTube (16:9)', '1:1': 'Square (1:1)' }, kind === 'redesign' ? '16:9' : '9:16');
    const watermark = element('input', { maxLength: 80 });
    const brightness = number(1, .2, 2, .05);
    const contrast = number(1, .2, 2, .05);
    const vibrance = number(1, 0, 2, .05);
    const blur = number(0, 0, 40);
    const cloudVision = element('input', { type: 'checkbox', required: kind === 'redesign' });
    const cloudVoice = element('input', { type: 'checkbox' });
    const status = element('p', { role: 'status', className: 'studio-status' });
    const inputs = [];
    if (kind !== 'nature') inputs.push(field(kind === 'tiktok' ? 'Photos (1–5)' : 'Photo', upload), selected);
    if (!image) inputs.push(field('Video title', title), element('div', { className: 'settings-row' },
      field('Duration (seconds)', duration), field('Soundscape', style)));
    if (image) inputs.push(field('Aspect ratio', aspect));
    if (kind === 'tiktok' || kind === 'redesign') {
      inputs.push(field(kind === 'redesign' ? 'Redesign brief' : 'Narration script (optional)', script),
        element('label', { className: 'hub-toggle' }, cloudVision,
          kind === 'redesign'
            ? 'Send a resized photo to configured Gemini or OpenRouter, then send the design prompt to Hugging Face FLUX.'
            : 'Send resized photos without metadata to configured Gemini or OpenRouter for the storyboard.'));
    }
    if (kind === 'tiktok') inputs.push(element('label', { className: 'hub-toggle' }, cloudVoice, 'Send narration text to Microsoft Edge online voices.'));
    if (kind === 'photo') inputs.push(element('div', { className: 'settings-row' }, field('Brightness', brightness),
      field('Contrast', contrast), field('Vibrance', vibrance), field('Background blur', blur)), field('Text watermark', watermark));
    const form = formWithAction(inputs, image ? 'Create image' : 'Render video', async () => {
      if (kind !== 'nature' && !photos.length) throw new Error('Choose a photo first.');
      const settings = { kind, title: title.value, script: script.value, duration: Number(duration.value), style: style.value,
        aspect: aspect.value, brightness: Number(brightness.value), contrast: Number(contrast.value), vibrance: Number(vibrance.value),
        blur: Number(blur.value), watermark: watermark.value, cloud_vision: cloudVision.checked, cloud_voice: cloudVoice.checked };
      const data = new FormData();
      data.append('settings', JSON.stringify(settings));
      if (kind !== 'nature') for (const photo of photos) data.append('photo', photo);
      const job = await api('/studio/jobs', { method: 'POST', body: data });
      status.textContent = job.status;
      poll(job.id, status);
    });
    return [form, status];
  }

  function open(kind = 'tiktok', options = {}) {
    if (!Object.hasOwn(modes, kind)) kind = 'tiktok';
    const { files = [], brief = '' } = options;
    const mode = choice(modes, kind);
    mode.addEventListener('change', () => open(mode.value, options));
    const recent = element('ul', { className: 'dialog-list studio-recent', 'aria-label': 'Recent Studio projects', hidden: true });
    openDialog('Studio', [field('Studio tool', mode), ...(kind === 'data' ? dataForm(options.dataKind, options.query) : mediaForm(kind, files, brief)), recent], 'studio-dialog');
    listRecent(recent);
  }

  async function reviewUpload(job, panel) {
    const payload = await api('/connections');
    const accounts = (payload.connections || payload).filter((item) => item.kind === 'youtube' && item.enabled);
    if (!accounts.length) throw new Error('Add a YouTube Upload connection in Connections & Extensions.');
    const account = choice(Object.fromEntries(accounts.map((item) => [item.id, item.label])), accounts[0].id);
    const form = formWithAction([field('YouTube connection', account)], 'Review upload', async () => {
      const path = '/studio/jobs/' + job.id + '/youtube';
      const item = await api(path + '/preview', { method: 'POST', body: { connection_id: account.value } });
      const approve = button('Approve & Upload to YouTube', 'button primary');
      const deny = button('Deny');
      const status = element('p', { role: 'status' });
      deny.addEventListener('click', async () => {
        approve.disabled = deny.disabled = true;
        try {
          await api(path, { method: 'POST', body: { approval: item.approval, allow: false } });
          showResult(job);
        } catch (error) {
          status.textContent = error.message;
        }
      });
      approve.addEventListener('click', async () => {
        approve.disabled = deny.disabled = true;
        status.textContent = 'Uploading to YouTube…';
        try {
          const result = await api(path, { method: 'POST', body: { approval: item.approval, allow: true } });
          if (/^https:\/\/youtu\.be\/[\w-]{11}$/.test(result.url)) {
            status.replaceChildren(element('a', { href: result.url, target: '_blank', rel: 'noopener noreferrer', textContent: 'Open private YouTube video' }));
          } else status.textContent = 'YouTube accepted the private upload.';
        } catch (error) {
          const retry = button('Review again');
          retry.addEventListener('click', () => reviewUpload(job, panel).catch(report));
          status.replaceChildren(element('p', { textContent: error.message }), retry);
        }
      });
      panel.replaceChildren(element('section', { className: 'approval-card' },
        element('h3', { textContent: 'Review private YouTube upload' }),
        element('p', { textContent: item.title }),
        element('p', { textContent: item.description }),
        element('p', { textContent: item.tags.join(' · ') }),
        element('p', { textContent: item.account + ' · ' + item.visibility }),
        element('p', { textContent: 'YouTube uses the channel authorized by this connection’s OAuth token.' }),
        element('small', { textContent: item.url }),
        element('div', { className: 'form-actions' }, deny, approve), status));
    });
    panel.replaceChildren(form);
  }

  function showResult(job) {
    const details = job.details || {};
    const panel = element('div', { className: 'studio-result' });
    const video = ['tiktok', 'nature'].includes(job.kind);
    const status = element('div', { role: 'status' });
    if (details.description) panel.append(element('p', { textContent: details.description }));
    if (details.tags?.length) panel.append(element('p', { textContent: details.tags.join(' · ') }));
    if (job.storyboard) panel.append(element('p', { textContent: job.storyboard }));
    if (details.quality) {
      const summary = element('details', {}, element('summary', { textContent: 'Render audit' }),
        element('pre', { textContent: JSON.stringify(details.quality, null, 2) }));
      panel.append(summary);
    }
    const browse = button('Back to Studio');
    browse.addEventListener('click', () => open(job.kind));
    const actions = element('div', { className: 'form-actions' }, browse);
    if (video) {
      const upload = button('Upload to YouTube');
      upload.addEventListener('click', () => reviewUpload(job, status).catch((error) => { status.textContent = error.message; }));
      actions.append(upload);
    }
    openDialog(details.title || job.title || modes[job.kind], [panel, actions, status], 'studio-dialog');
    openMedia(job);
  }

  return { open, showResult };
}
