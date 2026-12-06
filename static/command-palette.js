export function openCommandPalette({ commands, openDialog, byId, element, button, report }) {
  const query = element('input', { type: 'search', placeholder: 'Search commands and models' });
  query.setAttribute('aria-label', 'Search commands and models');
  const results = element('ul', { className: 'command-results' });
  const status = element('p', { className: 'command-status', role: 'status' });
  let selection = -1;
  let options = [];
  function select(index) {
    selection = Math.max(0, Math.min(index, options.length - 1));
    options.forEach((control, position) => control.classList.toggle('selected', position === selection));
    options[selection]?.scrollIntoView({ block: 'nearest' });
  }
  function filter() {
    const terms = query.value.trim().toLowerCase().split(/\s+/);
    const matches = commands.filter(([name, hint]) => terms.every((term) => `${name} ${hint}`.toLowerCase().includes(term)));
    options = matches.map(([name, hint, run]) => {
      const control = button(name, 'command-option');
      control.append(element('small', { textContent: hint }));
      control.addEventListener('click', () => {
        byId('dialog').close();
        Promise.resolve().then(run).catch(report);
      });
      return control;
    });
    results.replaceChildren(...options.map((control) => element('li', {}, control)));
    status.textContent = matches.length ? '' : 'No matching commands.';
    select(0);
  }
  query.addEventListener('input', filter);
  query.addEventListener('keydown', (event) => {
    if (['ArrowUp', 'ArrowDown', 'Enter'].includes(event.key) && options.length) {
      event.preventDefault();
      if (event.key === 'Enter') options[selection]?.click();
      else select(selection + (event.key === 'ArrowDown' ? 1 : -1));
    }
  });
  openDialog('Command Palette', [query, results, status], 'command-palette-dialog');
  filter();
  query.focus();
}
