([wantLabel, wantKind]) => {
  const lab = (e) => {
    const al = e.getAttribute('aria-label'); if (al) return al;
    if (e.id) { const l = document.querySelector(`label[for="${CSS.escape(e.id)}"]`); if (l && l.innerText.trim()) return l.innerText; }
    const cl = e.closest('label'); if (cl && cl.innerText.trim()) return cl.innerText;
    let n = e.closest('div,fieldset');
    for (let i = 0; i < 3 && n; i++) { const lb = n.querySelector('label,legend,.text,[class*=application-label]'); if (lb && lb.innerText.trim()) return lb.innerText; n = n.parentElement; }
    return e.placeholder || e.name || '';
  };
  const norm = (t) => (t || '').replace(/\s+/g, ' ').trim().slice(0, 300);
  const visible = (e) => {
    const r = e.getBoundingClientRect(), s = getComputedStyle(e);
    return r.width > 1 && r.height > 1 && s.display !== 'none' && s.visibility !== 'hidden';
  };
  for (const e of document.querySelectorAll('input, textarea, select, [role="combobox"], [aria-haspopup="listbox"], button, [role="button"]')) {
    const tag = e.tagName.toLowerCase(), typ = (e.type || 'text').toLowerCase();
    const controlText = norm(e.innerText || e.getAttribute('aria-label') || '');
    const placeholderButton = e.matches('button,[role="button"]') && /^(?:please\s+select|select(?:\s+an?\s+option)?|choose(?:\s+an?\s+option)?|bitte\s+(?:auswählen|waehlen)|wählen|waehlen|--+)\.?$/i.test(controlText);
    const customSelect = e.matches('[role="combobox"], [aria-haspopup="listbox"]') || placeholderButton;
    if (e.matches('button,[role="button"]') && !customSelect) continue;
    const kind = typ === 'file' ? 'file' : tag === 'select' || customSelect ? 'select' : tag === 'textarea' ? 'textarea'
      : ({ checkbox: 'checkbox', email: 'email', tel: 'tel', radio: 'radio' }[typ] || 'text');
    if (kind !== wantKind && !(wantKind === 'radio-group' && kind === 'radio')) continue;
    if (!visible(e)) continue;
    let L = norm(lab(e));
    if ((!L || /^(?:please\s+select|select|choose|bitte\s+(?:auswählen|waehlen))\.?$/i.test(L)) && placeholderButton) {
      let cursor = e;
      for (let depth = 0; depth < 8 && cursor && !L; depth++, cursor = cursor.parentElement) {
        for (let sibling = cursor.previousElementSibling; sibling; sibling = sibling.previousElementSibling) {
          const question = norm(sibling.innerText || '').match(/[^.!?]{4,220}\?/);
          if (question) { L = norm(question[0]); break; }
        }
      }
    }
    if (wantKind === 'file') {
      let n = e.closest('div,section,fieldset');
      for (let i = 0; i < 4 && n; i++) { const t = (n.innerText || '').slice(0, 120); if (/resume|cv|cover/i.test(t)) { L = norm(t); break; } n = n.parentElement; }
    }
    if (L === wantLabel || (wantKind === 'file' && (L.startsWith(wantLabel.slice(0, 20)) || wantLabel.startsWith(L.slice(0, 20))))) {
      window.__aa = (window.__aa || 0) + 1; e.dataset.aa = String(window.__aa); return window.__aa;
    }
  }
  return null;
}
