() => {
  const lab = (e) => {
    const al = e.getAttribute('aria-label'); if (al && !generic(al)) return al;
    if (e.id) { const l = document.querySelector(`label[for="${CSS.escape(e.id)}"]`); if (l && l.innerText.trim() && !generic(l.innerText)) return l.innerText; }
    if (e.type !== 'radio' && e.getAttribute('role') !== 'radio') {
      let cursor = e;
      for (let i = 0; i < 8 && cursor; i++, cursor = cursor.parentElement) {
        for (let sibling = cursor.previousElementSibling; sibling; sibling = sibling.previousElementSibling) {
          const question = norm(sibling.innerText || '').match(/[^.!?]{4,220}\?/);
          if (question && !generic(question[0])) return norm(question[0]);
        }
      }
    }
    const cl = e.closest('label'); if (cl && cl.innerText.trim() && !generic(cl.innerText)) return cl.innerText;
    let n = e.closest('div,fieldset');
    // Prefer real labels and skip placeholder-only labels. Some XING wizard
    // controls expose `Please select` as their accessible label even though
    // the actual question is rendered immediately above the control.
    for (let i = 0; i < 5 && n; i++) {
      const labels = n.querySelectorAll('label,legend,.text,[class*=application-label]');
      for (const lb of labels) {
        const text = norm(lb.innerText || lb.textContent || '');
        if (text && !generic(text)) return text;
      }
      n = n.parentElement;
    }
    // Custom wizards often place the question in a sibling immediately before
    // a button or hidden input, with no label/ARIA relationship at all.
    let cursor = e;
    for (let i = 0; i < 8 && cursor; i++, cursor = cursor.parentElement) {
      for (let sibling = cursor.previousElementSibling; sibling; sibling = sibling.previousElementSibling) {
        const text = norm(sibling.innerText || '');
        const question = text.match(/[^.!?]{4,220}\?/);
        if (question && !generic(question[0]) && !/please enter|please select|bitte wählen|bitte waehlen/i.test(question[0])) {
          return norm(question[0]);
        }
      }
    }
    // Recover short question-style labels from a single-control form group.
    // Keep the fallback bounded so surrounding form sections are not mistaken
    // for the current field's prompt.
    n = e.parentElement;
    for (let i = 0; i < 7 && n; i++, n = n.parentElement) {
      const controls = [...n.querySelectorAll('input,select,textarea,[role="combobox"],[aria-haspopup="listbox"]')];
      const outerControls = controls.filter((control) =>
        !controls.some((other) => other !== control && other.contains(control))
      );
      if (outerControls.length > 1) continue;
      const text = norm(n.innerText || '');
      const question = text.match(/[^.!?]{4,220}\?/);
      if (question && !generic(question[0])) return norm(question[0]);
    }
    const fallback = e.placeholder || e.name || '';
    return generic(fallback) ? '' : fallback;
  };
  const norm = (t) => (t || '').replace(/\s+/g, ' ').trim().slice(0, 300);
  const generic = (s) => /^(?:please\s+select|select(?:\s+an?\s+option)?|choose(?:\s+an?\s+option)?|bitte\s+(?:auswählen|waehlen)|wählen|waehlen|--+)\.?$/i.test(norm(s));
  const questionLab = (e) => {
    const fieldset = e.closest('fieldset,[role="group"]');
    const legend = fieldset && fieldset.querySelector('legend');
    if (legend && norm(legend.innerText)) return norm(legend.innerText);
    let cursor = e.closest('label') || e;
    for (let depth = 0; depth < 8 && cursor; depth++, cursor = cursor.parentElement) {
      for (let sibling = cursor.previousElementSibling; sibling; sibling = sibling.previousElementSibling) {
        const question = norm(sibling.innerText || '').match(/[^.!?]{4,220}\?/);
        if (question && !generic(question[0])) return norm(question[0]);
      }
      const group = cursor.closest('fieldset,[role="group"]') || cursor;
      const controls = group.querySelectorAll('input[type="radio"],[role="radio"]');
      if (controls.length >= 2 && controls.length <= 8) {
        const questions = norm(group.innerText || '').match(/[^.!?]{4,220}\?/g) || [];
        if (questions.length === 1 && !generic(questions[0])) return norm(questions[0]);
      }
    }
    return '';
  };
  const vis = (e) => { const r = e.getBoundingClientRect(); return r.width > 1 && r.height > 1; };
  const req = (e, L) => {
    if (e.required || e.getAttribute('aria-required') === 'true' || /[*✱]/.test(L)
        || e.getAttribute('aria-invalid') === 'true') return true;
    // Some ATS widgets validate required checkboxes only after the first
    // submit and show an inline error without setting the native required bit.
    const errorRx = /this field is required|this is a required field|dieses feld ist erforderlich|dies ist ein pflichtfeld|pflichtfeld|please (?:select|choose|complete)|bitte (?:wählen|waehlen|auswählen|auswaehlen)/i;
    let n = e;
    for (let i = 0; i < 12 && n; i++, n = n.parentElement) {
      const text = (n.innerText || '').replace(/\s+/g, ' ').trim();
      if (text.length < 1200 && errorRx.test(text)) return true;
      if (n.matches && n.matches('form, body')) break;
    }
    return false;
  };
  window.__aa = window.__aa || 0;
  const out = [], radios = {};
  for (const e of document.querySelectorAll('input, textarea, select')) {
    const tag = e.tagName.toLowerCase(), typ = (e.type || 'text').toLowerCase();
    if (['hidden', 'submit', 'button', 'search'].includes(typ)) continue;
    if (typ !== 'file' && !vis(e)) continue;
    let L = norm(lab(e));
    if (typ === 'file') {
      let n = e.closest('div,section,fieldset'), sec = L;
      const docLabel = /resume|cv|cover|certificate|transcript|academic record|diploma|residence permit|proof of identity|identity document|government.?issued id|\bid\b|passport/i;
      const additionalLabel = /additional attachments|other attachments|weitere anhänge|sonstige anhänge/i;
      if (!additionalLabel.test(sec)) {
        const directLabel = sec;
        let nearestDocumentLabel = '';
        sec = '';
        for (let i = 0; i < 8 && n; i++, n = n.parentElement) {
          const t = norm(n.innerText || '');
          if (additionalLabel.test(t)) { sec = t; break; }
          if (!nearestDocumentLabel && docLabel.test(t)) nearestDocumentLabel = t;
        }
        // A nearby résumé preview must not relabel a generic attachment input
        // as the CV upload field. Prefer the closest explicit control label
        // when no dedicated document field was found.
        sec = sec || nearestDocumentLabel || directLabel;
      }
      e.dataset.aa = ++window.__aa;
      out.push({ aa: window.__aa, kind: 'file', label: norm(sec) || 'resume', required: req(e, L), name: e.name || '', options: [] });
      continue;
    }
    if (typ === 'radio') {
      e.dataset.aa = ++window.__aa;
      (radios[e.name] = radios[e.name] || { kind: 'radio-group', label: '', required: false, name: e.name, options: [], aa: window.__aa })
        .options.push([L, window.__aa]);
      const fs = e.closest('fieldset,[role="group"]'); const gl = fs && fs.querySelector('legend');
      radios[e.name].label = radios[e.name].label || norm(gl ? gl.innerText : '') || questionLab(e);
      radios[e.name].required = radios[e.name].required || req(e, L);
      continue;
    }
    e.dataset.aa = ++window.__aa;
    const f = { aa: window.__aa, kind: tag === 'select' ? 'select' : tag === 'textarea' ? 'textarea'
      : ({ checkbox: 'checkbox', email: 'email', tel: 'tel' }[typ] || 'text'),
      label: L, required: req(e, L), name: e.name || '', options: [] };
    if (tag === 'select') f.options = [...e.options].map(o => [o.text.trim(), o.value])
      .filter(([t]) => t && !/^(--|select|please)/i.test(t));
    out.push(f);
  }
  for (const e of document.querySelectorAll('[role="combobox"], [aria-haspopup="listbox"], button, [role="button"]')) {
    if (e.matches('input,select,textarea') || e.querySelector('input,select,textarea') || !vis(e) || e.dataset.aa) continue;
    const L = norm(lab(e));
    const controlText = norm(e.innerText || e.getAttribute('aria-label') || '');
    const isPlaceholderButton = e.matches('button,[role="button"]') && generic(controlText);
    if (e.matches('button,[role="button"]') && !e.matches('[aria-haspopup="listbox"]') && !isPlaceholderButton) continue;
    if (!L && !isPlaceholderButton && !e.matches('[role="combobox"],[aria-haspopup="listbox"]')) continue;
    e.dataset.aa = ++window.__aa;
    out.push({ aa: window.__aa, kind: 'select', label: L || e.getAttribute('name') || '',
      required: req(e, L), name: e.getAttribute('name') || '', options: [] });
  }
  return out.concat(Object.values(radios));
}
