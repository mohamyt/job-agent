"""Bridge the shared sheet applier to the vendored ApplyPilot form engine.

Eligibility, scheduling, notifications, and Google Sheets state remain owned by
the Job Agent. ApplyPilot is used only after the outer applier selected a row.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import os
import re
import secrets
import sys
import string
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from job_applier.identity_guard import application_identity_mismatch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TOOLS_DIR = PROJECT_ROOT / "job_applier" / "vendor" / "applypilot" / "tools"
logger = logging.getLogger("job_applier.applypilot")
_TERMS_APPROVAL_USED_URLS: set[str] = set()


def _terms_approval_key(url: str) -> str:
    """Normalize a listing URL for a one-run, job-specific terms approval."""
    return str(url or "").strip().split("#", 1)[0].rstrip("/").casefold()


def _explicit_employer_application_url(page) -> tuple[str, str] | None:
    """Return an observed href only when a visible anchor has an exact apply label."""
    label_pattern = re.compile(
        r"^\s*(?:jetzt bewerben|zum bewerbungsformular|online bewerben|zur bewerbung)\s*$",
        re.I,
    )
    try:
        anchors = page.locator("a[href]")
        count = min(anchors.count(), 120)
    except Exception:
        return None
    for index in range(count):
        try:
            anchor = anchors.nth(index)
            if not anchor.is_visible(timeout=250):
                continue
            labels = [re.sub(r"\s+", " ", str(value or "")).strip() for value in (
                anchor.inner_text(timeout=250),
                anchor.get_attribute("aria-label"),
                anchor.get_attribute("title"),
            )]
            label = next((value for value in labels if label_pattern.fullmatch(value)), "")
            href = str(anchor.get_attribute("href") or "").strip()
            if label and href and not href.startswith(("#", "javascript:")):
                target = urljoin(str(page.url or ""), href)
                if target and target != str(page.url or ""):
                    return target, label
        except Exception:
            continue
    return None


def _terms_agreement_checkbox_labels(page) -> list[tuple[object, str]]:
    """Find visible checkboxes whose own label explicitly accepts terms."""
    found: list[tuple[object, str]] = []
    seen = set()
    selector = 'input[type="checkbox"], [role="checkbox"]'
    controls = page.locator(selector)
    for index in range(min(controls.count(), 40)):
        control = controls.nth(index)
        try:
            label = control.evaluate("""el => {
              const values = [];
              if (el.labels) values.push(...Array.from(el.labels).map(x => x.innerText || x.textContent || ''));
              const aria = el.getAttribute('aria-label');
              if (aria) values.push(aria);
              const labelledBy = (el.getAttribute('aria-labelledby') || '').split(/\\s+/).filter(Boolean);
              for (const id of labelledBy) {
                const node = document.getElementById(id);
                if (node) values.push(node.innerText || node.textContent || '');
              }
              let node = el.closest('label') || el.parentElement;
              for (let depth = 0; node && depth < 4; node = node.parentElement, depth++) {
                values.push(node.innerText || node.textContent || '');
              }
              const text = values.join(' ').replace(/\\s+/g, ' ').trim();
              const visibleNode = el.closest('label') || el.parentElement || el;
              const rect = visibleNode.getBoundingClientRect();
              const style = getComputedStyle(visibleNode);
              return {text, visible: rect.width > 0 && rect.height > 0 && style.display !== 'none' && style.visibility !== 'hidden'};
            }""")
        except Exception:
            continue
        visible = bool(label.get("visible", True)) if isinstance(label, dict) else True
        normalized = re.sub(r"\s+", " ", str(label.get("text", "") if isinstance(label, dict) else label or "")).strip()
        if not visible:
            continue
        identity = (str(getattr(control, "_selector", "")), normalized.casefold())
        if not normalized or identity in seen:
            continue
        seen.add(identity)
        if re.search(
            r"\bterms(?: of (?:use|service))?(?: and conditions)?\b|nutzungsbedingungen|"
            r"allgemeine geschäftsbedingungen|\bagb\b",
            normalized,
            re.I,
        ) and re.search(r"agree|accept|consent|zustimm|stimme|gelesen", normalized, re.I):
            found.append((control, normalized))
    return found


def _terms_agreement_copy_present(page) -> bool:
    try:
        body = page.locator("body").inner_text(timeout=700)
    except Exception:
        return False
    terms = bool(re.search(
        r"\bterms(?: of (?:use|service))?(?: and conditions)?\b|nutzungsbedingungen|"
        r"allgemeine geschäftsbedingungen|\bagb\b",
        body,
        re.I,
    ))
    agreement = bool(re.search(
        r"agree|accept|consent|zustimm|stimme.{0,80}zu|gelesen.{0,100}(?:zu|agree)",
        body,
        re.I,
    ))
    required = bool(re.search(
        r"must.{0,80}(?:agree|accept)|required to.{0,40}(?:agree|accept)|"
        r"müssen.{0,100}(?:zustimmen|zugestimmt)|um.{0,100}fortfahren.{0,100}zugestimmt",
        body,
        re.I,
    ))
    return terms and agreement and (required or bool(re.search(r"checkbox|kontrollkästchen", body, re.I)))


def _authorized_terms_urls() -> set[str]:
    raw = str(os.getenv("JOB_AGENT_TERMS_APPROVED_URLS", "") or "")
    return {_terms_approval_key(value) for value in re.split(r"[\r\n;]+", raw) if value.strip()}


def _wait_for_stepstone_page_transition(page, before_url: str, before_text: str, timeout_ms: int = 30000) -> bool:
    """Wait until a StepStone guest click produces a real page, not its loading spinner."""
    try:
        page.wait_for_function(
            """({beforeUrl, beforeText}) => {
              if (document.readyState === 'loading' || !document.body) return false;
              const text = (document.body.innerText || '').replace(/\\s+/g, ' ').trim();
              if (text.length < 100) return false;
              const changedUrl = location.href !== beforeUrl;
              const changedBody = text !== beforeText && text.length >= 100;
              return changedUrl || changedBody;
            }""",
            arg={
                "beforeUrl": str(before_url or ""),
                "beforeText": re.sub(r"\s+", " ", str(before_text or "")).strip()[:12000],
            },
            timeout=timeout_ms,
        )
        return True
    except Exception:
        return False


def _resume_stepstone_application_after_login(page, cfg, engine, db_module, job, state) -> bool:
    """Reopen the selected StepStone application CTA after a saved-account login.

    StepStone returns an authenticated user to the vacancy page after its
    email-first gate. The first "Ich bin interessiert" click only opens that
    gate, so the application must be resumed once after login.
    """
    host = (urlsplit(str(getattr(page, "url", "") or "")).hostname or "").casefold()
    if not (host == "stepstone.de" or host.endswith(".stepstone.de")):
        return False
    if not state.get("login_attempted") or state.get("stepstone_post_login_cta_clicked"):
        return False
    expected = job or {}
    title = str(expected.get("title") or "").strip()
    company = str(expected.get("company") or "").strip()
    try:
        body = page.locator("body").inner_text(timeout=900)
    except Exception:
        return False
    # Never click a stale listing CTA while already on the application form.
    if re.search(r"du bewirbst dich auf|application form|bewerbungsformular|schritt\s*\d+\s*von\s*\d+", body, re.I):
        return False
    if not title or not company or not _xing_context_matches_job(body, title, company):
        return False
    interest = re.compile(r"^\s*ich bin interessiert\s*$", re.I)
    action = None
    for role in ("button", "link"):
        try:
            candidate = page.get_by_role(role, name=interest).first
            if candidate.count() and candidate.is_visible(timeout=350):
                action = candidate
                break
        except Exception:
            continue
    if action is None:
        return False
    state["stepstone_post_login_cta_clicked"] = True
    _save_application_checkpoint(page, expected, "stepstone_post_login_cta_before")
    pages_before = list(page.context.pages)
    try:
        action.click(timeout=5000)
        page.wait_for_timeout(1000)
        new_pages = [candidate for candidate in page.context.pages if candidate not in pages_before]
        if new_pages:
            popup = new_pages[-1]
            try:
                popup.wait_for_load_state("domcontentloaded", timeout=8000)
            except Exception:
                pass
            target = str(popup.url or "")
            if target and target != str(page.url or ""):
                page.goto(target, wait_until="domcontentloaded", timeout=20000)
            try:
                popup.close()
            except Exception:
                pass
        if re.search(r"wir brauchen deine e-?mail-adresse|logge dich ein oder registriere dich", page.locator("body").inner_text(timeout=900), re.I):
            advanced = _stepstone_email_gate(page, cfg or {}, state)
            if advanced:
                state.pop("login_attempted", None)
                _local_account_login(engine, db_module, cfg or {}, page, expected, state)
        try:
            page.wait_for_load_state("networkidle", timeout=12000)
        except Exception:
            pass
        try:
            page.wait_for_function(
                """() => {
                  const body = document.body;
                  if (!body || document.readyState === 'loading') return false;
                  const text = (body.innerText || '').replace(/\s+/g, ' ').trim();
                  if (/captcha|verify you are human|menschliche verifizierung/i.test(text)) return true;
                  const controls = [...document.querySelectorAll('input:not([type="hidden"]), textarea, select, [contenteditable="true"]')]
                    .filter(el => el.getClientRects().length > 0);
                  const applicationContext = /bewerbung|application|schritt\s*\d+\s*von|lebenslauf|resume|upload|datei/i.test(text);
                  const loading = body.querySelectorAll('[class*="skeleton" i], [class*="loading" i], [aria-busy="true"]').length > 0;
                  return !loading && text.length > 120 && applicationContext && controls.length > 0;
                }""",
                timeout=35000,
            )
            logger.info("StepStone application UI or verification screen finished loading after the selected-job CTA")
        except Exception:
            logger.warning("StepStone application UI did not finish loading within 35 seconds after the selected-job CTA")

        # A logged-in StepStone user can land on a verified hand-off page that
        # contains the CV and an explicit "Jetzt bewerben" employer link. This
        # is still part of the selected listing, so follow that exact CTA and
        # inspect the employer form instead of treating the bridge as a form.
        try:
            bridge_body = page.locator("body").inner_text(timeout=900)
            if (
                re.search(r"du musst dich direkt bewerben", bridge_body, re.I)
                and _xing_context_matches_job(bridge_body, title, company)
            ):
                apply_cta = None
                exact_apply = re.compile(r"^\s*jetzt bewerben\s*$", re.I)
                for role in ("link", "button"):
                    try:
                        candidate = page.get_by_role(role, name=exact_apply).first
                        if candidate.count() and candidate.is_visible(timeout=350):
                            apply_cta = candidate
                            break
                    except Exception:
                        continue
                if apply_cta is not None:
                    _save_application_checkpoint(page, expected, "stepstone_bridge_apply_before")
                    before_url = str(page.url or "")
                    before_text = bridge_body
                    bridge_pages = list(page.context.pages)
                    apply_cta.click(timeout=8000)
                    page.wait_for_timeout(1200)
                    opened = [candidate for candidate in page.context.pages if candidate not in bridge_pages]
                    if opened:
                        target_page = opened[-1]
                        try:
                            target_page.wait_for_load_state("domcontentloaded", timeout=12000)
                        except Exception:
                            pass
                        target_url = str(target_page.url or "")
                        if target_url and target_url != before_url:
                            page.goto(target_url, wait_until="domcontentloaded", timeout=25000)
                        try:
                            target_page.close()
                        except Exception:
                            pass
                    _wait_for_stepstone_page_transition(page, before_url, before_text, timeout_ms=30000)
                    try:
                        page.wait_for_load_state("networkidle", timeout=10000)
                    except Exception:
                        pass
                    try:
                        page.wait_for_function(
                            """() => {
                              const body = document.body;
                              if (!body || document.readyState === 'loading') return false;
                              const text = (body.innerText || '').replace(/\\s+/g, ' ').trim();
                              if (/captcha|verify you are human|menschliche verifizierung/i.test(text)) return true;
                              const controls = [...document.querySelectorAll('input:not([type="hidden"]), textarea, select, [contenteditable="true"]')]
                                .filter(el => el.getClientRects().length > 0);
                              const application = /application|bewerbung|resume|lebenslauf|upload|datei|submit|absenden/i.test(text);
                              const loading = body.querySelectorAll('[class*="skeleton" i], [class*="loading" i], [aria-busy="true"]').length > 0;
                              return !loading && text.length > 120 && application && controls.length > 0;
                            }""",
                            timeout=35000,
                        )
                        logger.info("Employer application form or verification screen loaded from the StepStone bridge")
                    except Exception:
                        logger.warning("Employer application form did not finish loading after the StepStone bridge CTA")
                    _save_application_checkpoint(page, expected, "stepstone_bridge_apply_after")
                    logger.info("Followed the explicit StepStone bridge apply CTA for the verified selected job")
        except Exception as exc:
            logger.info("Could not follow the verified StepStone bridge apply CTA (%s)", type(exc).__name__)
        _save_application_checkpoint(page, expected, "stepstone_post_login_cta_after")
        logger.info("Resumed the selected StepStone application CTA after saved-account login")
        return True
    except Exception as exc:
        logger.info("Could not resume StepStone application after login (%s)", type(exc).__name__)
        return False


def _advance_stepstone_terms_page(page, job: dict, state: dict) -> bool:
    """Move from StepStone's accepted-terms intro to its first form step."""
    if not (state.get("terms_agreement_accepted") or state.get("terms_agreement_already_checked")):
        return False
    if not state.get("guest_path_followed"):
        return False
    try:
        body = page.locator("body").inner_text(timeout=700)
    except Exception:
        return False
    if not re.search(r"schritt\s*1\s*von\s*\d+|\bstartseite\b", body, re.I):
        return False

    next_label = re.compile(r"^(?:nächste|naechste|weiter|next)$", re.I)
    action = None
    for getter in (
        lambda: page.get_by_role("button", name=next_label),
        lambda: page.get_by_text(next_label),
    ):
        try:
            action = _first_visible_match(getter(), limit=6)
        except Exception:
            action = None
        if action:
            break
    if not action:
        return False
    try:
        before_url = str(page.url or "")
        before_text = body
        action.click(timeout=5000, force=True)
        try:
            page.wait_for_timeout(200)
        except Exception:
            pass
        if not _wait_for_stepstone_page_transition(page, before_url, before_text, timeout_ms=15000):
            logger.warning("StepStone terms were accepted, but the first form step did not load for %s", job.get("title", "job"))
            _save_application_checkpoint(page, job, "stepstone_terms_next_timeout")
            return False
        state["stepstone_terms_step_advanced"] = True
        logger.info("Advanced from StepStone's accepted-terms page to the first form step")
        _save_application_checkpoint(page, job, "stepstone_terms_next_after")
        return True
    except Exception as exc:
        logger.warning("Could not advance from StepStone's accepted-terms page (%s)", type(exc).__name__)
        return False


def _accept_job_specific_terms(page, job: dict, state: dict) -> bool:
    """Accept only an explicitly authorized terms checkbox for the exact listing URL."""
    labels = _terms_agreement_checkbox_labels(page)
    terms_copy = _terms_agreement_copy_present(page)
    if not labels and not terms_copy:
        return False
    control, label = labels[0] if labels else (None, "")
    try:
        checked = bool(control and control.is_checked())
    except Exception:
        try:
            checked = str(control.get_attribute("aria-checked") or "").casefold() == "true"
        except Exception:
            checked = False
    if checked:
        state["terms_agreement_already_checked"] = True
        state["terms_agreement_accepted"] = True
        return True
    approved = _authorized_terms_urls()
    original_url = str((job or {}).get("_job_agent_original_url") or "").strip()
    listing_url = str((job or {}).get("url") or "").strip()
    approved_key = next(
        (key for value in (original_url, listing_url) if (key := _terms_approval_key(value)) in approved),
        "",
    )
    if not approved_key or approved_key in _TERMS_APPROVAL_USED_URLS:
        return False
    try:
        if control is not None:
            control.check(timeout=3000)
        else:
            raise RuntimeError("Terms checkbox is not directly exposed")
    except Exception:
        try:
            if control is not None:
                control.click(timeout=3000)
            else:
                text_locator = page.get_by_text(
                    re.compile(r"(?:Nutzungsbedingungen|terms of (?:use|service)).{0,120}(?:stimme|agree|accept)", re.I)
                )
                if not text_locator.count() or not text_locator.first.is_visible(timeout=300):
                    return False
                text_locator.first.click(timeout=3000)
        except Exception:
            return False
    if control is None:
        try:
            page.wait_for_timeout(150)
            checked_boxes = page.locator('input[type="checkbox"]:checked, [role="checkbox"][aria-checked="true"]')
            if checked_boxes.count() < 1:
                return False
        except Exception:
            return False
    _TERMS_APPROVAL_USED_URLS.add(approved_key)
    state["terms_agreement_accepted"] = True
    logger.info("Accepted the job-specific terms checkbox under the user's authorization: %s", label[:180])
    return True

_COVER_LETTER_LABEL = re.compile(
    r"cover\s+letter|motivation\s+letter|letter\s+of\s+motivation|"
    r"anschreiben|motivationsschreiben|bewerbungsschreiben",
    re.I,
)
_FAILED_LOGIN_HOSTS: set[str] = set()

_CURSOR_MARKER_SCRIPT = r"""(() => {
  const install = () => {
    if (document.getElementById('job-agent-cursor')) return;
    const marker = document.createElement('div');
    marker.id = 'job-agent-cursor';
    marker.style.cssText = 'position:fixed;left:-100px;top:-100px;width:34px;height:34px;'
      + 'border:5px solid #00e5ff;border-radius:50%;background:rgba(255,255,0,.18);'
      + 'box-shadow:0 0 0 3px #111,0 0 14px 5px rgba(0,229,255,.8);'
      + 'z-index:2147483647;pointer-events:none;transform:translate(-50%,-50%);';
    document.documentElement.appendChild(marker);
    const style = document.createElement('style');
    style.textContent = 'html, body, * { cursor: auto !important; }';
    document.documentElement.appendChild(style);
    const place = (x, y) => {
      marker.style.left = x + 'px';
      marker.style.top = y + 'px';
    };
    document.addEventListener('mousemove', event => place(event.clientX, event.clientY), true);
    document.addEventListener('pointermove', event => place(event.clientX, event.clientY), true);
    document.addEventListener('focusin', event => {
      const rect = event.target && event.target.getBoundingClientRect
        ? event.target.getBoundingClientRect() : null;
      if (rect && rect.width && rect.height) place(rect.left + rect.width / 2, rect.top + rect.height / 2);
    }, true);
  };
  if (document.documentElement) install();
  else document.addEventListener('DOMContentLoaded', install, {once:true});
})();"""


def _install_cursor_marker(page) -> None:
    """Show a high-contrast marker for Playwright mouse movement in headed mode."""
    try:
        page.add_init_script(_CURSOR_MARKER_SCRIPT)
        page.evaluate(_CURSOR_MARKER_SCRIPT)
    except Exception as exc:
        logger.debug("Could not install visible cursor marker (%s)", type(exc).__name__)


def _save_application_checkpoint(page, job: dict | None, stage: str) -> Path | None:
    """Keep a local screenshot at meaningful application-form transitions."""
    try:
        screenshot_dir = PROJECT_ROOT / "screenshots" / "agent_apply" / "checkpoints"
        screenshot_dir.mkdir(parents=True, exist_ok=True)
        job_key = str((job or {}).get("id") or (job or {}).get("url") or "application")
        job_hash = hashlib.sha256(job_key.encode("utf-8", errors="ignore")).hexdigest()[:10]
        stage_key = re.sub(r"[^a-z0-9]+", "_", str(stage).casefold()).strip("_")[:36] or "step"
        stamp = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S_%f")
        output = screenshot_dir / f"{stamp}_{job_hash}_{stage_key}.png"
        page.screenshot(path=str(output), full_page=True, timeout=10000)
        logger.info("Application checkpoint saved: stage=%s file=%s", stage_key, output.name)
        return output
    except Exception as exc:
        logger.debug("Could not save application checkpoint (%s)", type(exc).__name__)
        return None


def _kempten_labeled_control(page, pattern: str):
    # The Kempten web component exposes its full question in aria-label but
    # does not associate that text through a <label for=...> relationship.
    # Kempten's custom select host can have a zero-sized host box even while
    # its shadow-DOM control is visible. Match the host's accessible label
    # first; checking only Playwright visibility on the host misses it.
    try:
        controls = page.locator(
            "bw-simple-select, bw-select, [role=combobox], [aria-haspopup='listbox']"
        )
        for index in range(min(controls.count(), 100)):
            candidate = controls.nth(index)
            identity = " ".join(
                str(candidate.get_attribute(name) or "")
                for name in ("aria-label", "aria-labelledby", "name", "id", "title")
            )
            try:
                referenced_label = candidate.evaluate("""el => {
                  const ids=(el.getAttribute('aria-labelledby')||'').split(/\\s+/).filter(Boolean);
                  return ids.map(id => document.getElementById(id)?.innerText || '').join(' ');
                }""")
                identity += " " + str(referenced_label or "")
            except Exception:
                pass
            if not re.search(pattern, identity, re.I):
                continue
            # The Kempten component's host and shadow-tree visibility are
            # inconsistently reported by Chromium. Its accessible label is
            # unique on the active wizard step, so return the matching host;
            # the value audit below remains the gate before advancing.
            return candidate
    except Exception:
        pass
    if re.search(r"Anrede|Freistaat Bayern|SGB IX|Ausschreibung erfahren", pattern, re.I):
        try:
            diagnostics = page.locator(
                "bw-simple-select, bw-select, [role=combobox], [aria-haspopup=listbox]"
            ).evaluate_all("""els => els.slice(0,80).map(e => ({
              tag:e.tagName.toLowerCase(), role:e.getAttribute('role')||'',
              label:e.getAttribute('aria-label')||'', labelledby:e.getAttribute('aria-labelledby')||'',
              text:(e.innerText||e.textContent||'').replace(/\\s+/g,' ').trim().slice(0,90),
              cls:typeof e.className==='string'?e.className.slice(0,80):''
            }))""")
            logger.info("Kempten custom control discovery for %s: %s", pattern, diagnostics)
        except Exception:
            pass
    try:
        controls = page.locator("bw-simple-select, [role=combobox]")
        for index in range(min(controls.count(), 80)):
            candidate = controls.nth(index)
            if not candidate.is_visible(timeout=250):
                continue
            identity = " ".join(
                str(candidate.get_attribute(name) or "")
                for name in ("aria-label", "name", "id", "title")
            )
            if re.search(pattern, identity, re.I):
                return candidate
    except Exception:
        pass
    try:
        locator = page.get_by_label(re.compile(pattern, re.I))
        for index in range(min(locator.count(), 5)):
            candidate = locator.nth(index)
            if candidate.is_visible(timeout=300):
                return candidate
    except Exception:
        pass
    # Some portal fields have visible text labels immediately before a native
    # select but no <label> element and a wrapper containing multiple controls.
    # Resolve the first matching following control as a narrow fallback.
    try:
        labels = page.get_by_text(re.compile(pattern, re.I))
        for label_index in range(min(labels.count(), 8)):
            label = labels.nth(label_index)
            if not label.is_visible(timeout=250):
                continue
            for relation in (
                "xpath=following::select[1]",
                'xpath=following::*[@role="combobox"][1]',
                'xpath=following::*[@aria-haspopup="listbox"][1]',
                "xpath=following::bw-simple-select[1]",
                'xpath=following::*[contains(concat(" ",normalize-space(@class)," ")," select__control ")][1]',
                "xpath=following::input[1]",
            ):
                try:
                    candidate = label.locator(relation)
                    if candidate.count() and candidate.is_visible(timeout=250):
                        return candidate
                except Exception:
                    continue
    except Exception:
        pass
    # Kempten sometimes renders visual labels as plain elements without
    # for/id or aria-label associations. Find the uniquely-contained control
    # inside the smallest visible field group whose text matches.
    selector = (
        'input:not([type="hidden"]):not([type="file"]), textarea, select, '
        '[role="combobox"], [aria-haspopup="listbox"], .select__control, bw-simple-select'
    )
    try:
        controls = page.locator(selector)
        for index in range(min(controls.count(), 160)):
            candidate = controls.nth(index)
            if not candidate.is_visible(timeout=250):
                continue
            matches_group = candidate.evaluate(
                """(el, args) => {
                  const [source, selector] = args;
                  const re = new RegExp(source, 'i');
                  for (let p = el.parentElement, depth = 0; p && depth < 8; p = p.parentElement, depth++) {
                    const fields = [...p.querySelectorAll(selector)].filter(x => {
                      const r = x.getBoundingClientRect();
                      return r.width > 0 && r.height > 0;
                    });
                    const radioGroup = el.matches('input[type="radio"]') &&
                      [...p.querySelectorAll('input[type="radio"]')].filter(x => {
                        const r=x.getBoundingClientRect(); return r.width>0 && r.height>0;
                      }).length >= 2;
                    if (!radioGroup && (fields.length !== 1 || fields[0] !== el)) continue;
                    const text = (p.innerText || '').replace(/\s+/g, ' ').trim();
                    if (text.length < 260 && re.test(text)) return true;
                  }
                  return false;
                }""",
                [pattern, selector],
            )
            if matches_group:
                return candidate
    except Exception:
        pass
    return None


def _kempten_select_answer(page, control, candidates: list[str], question_pattern: str = "") -> bool:
    if control is None:
        return False
    try:
        tag = str(control.evaluate("e => e.tagName.toLowerCase()"))
        before_selected = _kempten_control_value(control).casefold()

        def verify_choice(label: str) -> bool:
            after_selected = _kempten_control_value(control).casefold()
            if "ausschreibung erfahren" in question_pattern.casefold():
                before_count = re.search(r"(\d+)\s*/\s*26\s+ausgewählt", before_selected)
                after_count = re.search(r"(\d+)\s*/\s*26\s+ausgewählt", after_selected)
                verified = bool(
                    (after_count and int(after_count.group(1)) > 0 and
                     (not before_count or int(after_count.group(1)) > int(before_count.group(1))))
                    or label.casefold() in after_selected
                )
            else:
                verified = label.casefold() in after_selected
            logger.info(
                "Kempten choice selection %s=%s after=%s",
                question_pattern, "verified" if verified else "unverified",
                re.sub(r"\s+", " ", after_selected)[:100],
            )
            return verified

        # Kempten renders its actual form controls as bw-simple-select. A
        # nested native select is a stale backing model, so select through the
        # visible custom dropdown and verify the displayed value instead.
        embedded_selects = control.locator("select") if tag not in ("bw-simple-select", "bw-select") else None
        if embedded_selects is not None:
            for select_index in range(min(embedded_selects.count(), 4)):
                embedded = embedded_selects.nth(select_index)
                for candidate_text in candidates:
                    options = embedded.locator("option")
                    for option_index in range(options.count()):
                        option = options.nth(option_index)
                        label = re.sub(r"\s+", " ", option.inner_text().strip())
                        if label.casefold() == candidate_text.casefold() or label.casefold().startswith(candidate_text.casefold() + " "):
                            embedded.select_option(value=option.get_attribute("value"))
                            return True
        try:
            markup = str(control.evaluate("e => e.outerHTML.slice(0, 700)"))
            selected_text = ""
            if tag in ("bw-simple-select", "bw-select"):
                selected_text = str(control.locator(".selected").first.inner_text(timeout=300) or "")
            logger.info(
                "Kempten choice field %s control=%s nested_native_selects=%d selected_text=%s markup=%s",
                question_pattern, tag,
                embedded_selects.count() if embedded_selects is not None else 0,
                re.sub(r"\s+", " ", selected_text)[:100],
                re.sub(r"\s+", " ", markup),
            )
        except Exception:
            pass
        if tag == "input" and str(control.get_attribute("type") or "").casefold() == "radio":
            group = control.locator(
                'xpath=ancestor::*[count(.//input[@type="radio"]) >= 2][1]'
            )
            radios = group.locator('input[type="radio"]')
            for index in range(min(radios.count(), 12)):
                radio = radios.nth(index)
                label = radio.evaluate("""e => {
                  const own=[...(e.labels||[])].map(x=>x.innerText||x.textContent||'').join(' ').trim();
                  return own || (e.parentElement?.innerText || e.parentElement?.textContent || '').trim();
                }""")
                label = re.sub(r"\s+", " ", str(label or "")).strip()
                if any(label.casefold() == text.casefold() or label.casefold().startswith(text.casefold() + " ") for text in candidates):
                    if not radio.is_checked():
                        try:
                            radio.check(timeout=2000, force=True)
                        except Exception:
                            radio.click(timeout=2000, force=True)
                    return radio.is_checked()
            return False
        if tag == "select":
            options = control.locator("option")
            for candidate_text in candidates:
                for index in range(options.count()):
                    option = options.nth(index)
                    label = re.sub(r"\s+", " ", option.inner_text().strip())
                    normalized = label.casefold()
                    wanted = candidate_text.casefold()
                    if normalized == wanted or normalized.startswith(wanted + " ") or wanted in normalized:
                        value = option.get_attribute("value")
                        if control.input_value(timeout=500) != value:
                            control.select_option(value=value)
                        return True
            return False
        current = re.sub(r"\s+", " ", control.inner_text(timeout=500).strip()).casefold()
        if any(current == text.casefold() or current.startswith(text.casefold() + " ") for text in candidates):
            return True
        if tag == "bw-simple-select" and "ausschreibung erfahren" not in question_pattern.casefold():
            # Kempten keeps a real native select beside its custom view. The
            # nested Playwright locator does not pierce this web component,
            # while a page-level select locator does. Use the matching native
            # control when available, then require the custom selected label
            # to reflect the change.
            try:
                native_selects = page.locator("select")
                for native_index in range(min(native_selects.count(), 100)):
                    native = native_selects.nth(native_index)
                    identity = " ".join(str(native.get_attribute(name) or "") for name in (
                        "aria-label", "aria-labelledby", "name", "id",
                    ))
                    if not re.search(question_pattern, identity, re.I):
                        continue
                    options = native.locator("option")
                    for candidate_text in candidates:
                        for option_index in range(options.count()):
                            option = options.nth(option_index)
                            label = re.sub(r"\s+", " ", option.inner_text(timeout=300) or "").strip()
                            if label.casefold() != candidate_text.casefold():
                                continue
                            value = option.get_attribute("value")
                            try:
                                native.select_option(value=value, timeout=2000)
                            except Exception:
                                # The portal visually renders this dropdown
                                # from a hidden native select. Playwright
                                # refuses select_option on hidden controls,
                                # so update the native value and emit the same
                                # bubbling events the component listens for.
                                native.evaluate(
                                    """(el, nextValue) => {
                                        el.value = nextValue;
                                        el.dispatchEvent(new Event('input', {bubbles: true}));
                                        el.dispatchEvent(new Event('change', {bubbles: true}));
                                    }""",
                                    value,
                                    timeout=2000,
                                )
                            page.wait_for_timeout(150)
                            if verify_choice(candidate_text):
                                return True
                            logger.info(
                                "Kempten native select did not update its visible custom value: %s",
                                question_pattern,
                            )
            except Exception as exc:
                logger.info(
                    "Kempten page-level native select fallback failed for %s (%s)",
                    question_pattern, type(exc).__name__,
                )
        click_target = control
        if tag == "bw-simple-select":
            # Use the component's explicit toggle first. Some Kempten fields
            # respond to the nested button but ignore clicks on the selected
            # text container.
            for selector in (
                '.toggle[role="button"]', '[role="button"][aria-label*="Auswahl öffnen"]',
                '[aria-haspopup="listbox"]', '.selected', '[role="button"]',
            ):
                try:
                    inner = control.locator(selector).first
                    if inner.count():
                        click_target = inner
                        break
                except Exception:
                    continue
        try:
            click_target.scroll_into_view_if_needed(timeout=2500)
            page.wait_for_timeout(100)
        except Exception:
            pass
        try:
            click_target.click(timeout=2000)
        except Exception as first_click_error:
            if tag != "bw-simple-select":
                logger.info(
                    "Kempten choice click failed for %s (%s)",
                    question_pattern, type(first_click_error).__name__,
                )
                return False
            try:
                click_target.click(timeout=2000, force=True)
                logger.info("Kempten custom dropdown required a force click: %s", question_pattern)
            except Exception as force_error:
                logger.info(
                    "Kempten custom dropdown could not be opened for %s (%s)",
                    question_pattern, type(force_error).__name__,
                )
                return False
        page.wait_for_timeout(200)
        try:
            menu_text = page.locator(
                '[role="option"], [role="listbox"], .select__option, '
                '[class*="option"], [class*="Option"], [class*="menu"], [class*="Menu"]'
            ).evaluate_all("""els => els.filter(e => {
                const r=e.getBoundingClientRect(), s=getComputedStyle(e);
                return r.width>0 && r.height>0 && s.display!=='none' && s.visibility!=='hidden';
              }).map(e => (e.innerText||e.textContent||'').replace(/\\s+/g,' ').trim())
              .filter(Boolean).filter((v,i,a)=>a.indexOf(v)===i).slice(0,40)""")
            if menu_text:
                logger.info("Kempten open-choice options for %s: %s", question_pattern, " | ".join(map(str, menu_text)))
        except Exception:
            pass
        for candidate_text in candidates:
            exact = re.compile(rf"^\s*{re.escape(candidate_text)}(?:\s*[(:,-].*)?\s*$", re.I)
            for selector in ("bw-option", "[role=option]", "[role=menuitem]", "[class*='option']", "[class*='Option']", ".dropdown-item", "li"):
                options = page.locator(selector)
                for index in range(min(options.count(), 40)):
                    option = options.nth(index)
                    if option.is_visible(timeout=200) and exact.search(option.inner_text(timeout=300) or ""):
                        option.click(timeout=2500)
                        page.wait_for_timeout(150)
                        return verify_choice(candidate_text)
            if "ausschreibung erfahren" in question_pattern.casefold():
                semantic = page.locator(".select__option, bw-option, [role=option], [role=menuitem], [class*='option'], [class*='Option'], .dropdown-item, li")
                for index in range(min(semantic.count(), 50)):
                    option = semantic.nth(index)
                    text = re.sub(r"\s+", " ", option.inner_text(timeout=300) or "").strip()
                    if not text or not option.is_visible(timeout=200):
                        continue
                    if re.search(r"stepstone\.de|online|internet|jobbörse|jobportal|stellenanzeige", text, re.I):
                        option.click(timeout=2500)
                        logger.info("Selected the matching Kempten online job-source option")
                        page.wait_for_timeout(150)
                        return verify_choice(candidate_text)
            option = page.get_by_text(exact)
            for index in range(min(option.count(), 8)):
                candidate = option.nth(index)
                if candidate.is_visible(timeout=200):
                    candidate.click(timeout=2500)
                    page.wait_for_timeout(150)
                    return verify_choice(candidate_text)
        if tag == "bw-simple-select":
            if re.search(r"Freistaat Bayern", question_pattern, re.I) and any(
                candidate.casefold() in {"nein", "no"} for candidate in candidates
            ):
                # This portal's Bavaria employment control exposes the
                # options in a hidden native select but does not open its
                # custom menu on pointer clicks. Its focusable selected view
                # supports native select type-ahead; verify the rendered value
                # before allowing the required-field audit to pass.
                try:
                    selected_view = control.locator(".selected").first
                    selected_view.press("n", timeout=1000)
                    selected_view.press("Enter", timeout=1000)
                    page.wait_for_timeout(150)
                    if verify_choice("Nein"):
                        logger.info("Kempten Bavaria employment answer selected by keyboard and verified")
                        return True
                except Exception as exc:
                    logger.info(
                        "Kempten Bavaria employment keyboard selection failed (%s)",
                        type(exc).__name__,
                    )
            try:
                tail = str(control.evaluate("e => e.outerHTML.slice(-1600)"))
                logger.info(
                    "Kempten custom choice had no matching visible option for %s; tail=%s",
                    question_pattern, re.sub(r"\s+", " ", tail),
                )
            except Exception:
                pass
    except Exception:
        return False
    return False


def _kempten_control_value(control) -> str:
    if control is None:
        return ""
    try:
        tag = str(control.evaluate("e => e.tagName.toLowerCase()"))
        if tag == "select":
            return str(control.locator("option:checked").inner_text(timeout=300) or "").strip()
        if tag in ("input", "textarea"):
            return str(control.input_value(timeout=300) or "").strip()
        if tag in ("bw-simple-select", "bw-select"):
            selected = control.locator(".selected").first
            if selected.count():
                return re.sub(r"\s+", " ", selected.inner_text(timeout=300) or "").strip()
        return re.sub(r"\s+", " ", control.inner_text(timeout=300) or "").strip()
    except Exception:
        return ""


def _kempten_manual_required_issues(page, cfg: dict) -> list[str]:
    """Audit Kempten's custom controls that the generic HTML required check misses."""
    try:
        body = page.locator("body").inner_text(timeout=500)
    except Exception:
        return ["Kempten form could not be audited"]
    if not re.search(r"schritt\s*2\s*von\s*3", body, re.I):
        return []
    candidate_profile = cfg.get("profile") or {}
    expected = [
        (r"Anrede", (str(candidate_profile.get("salutation") or ""),), "Anrede"),
        (r"Straße|Strasse", (str((cfg.get("profile") or {}).get("street") or ""),), "Straße"),
        (r"Hausnummer", (str((cfg.get("profile") or {}).get("house_number") or ""),), "Hausnummer"),
        (r"Postleitzahl|\bPLZ\b", (str((cfg.get("profile") or {}).get("postal_code") or ""),), "Postleitzahl"),
        (r"Wohnort", (str((cfg.get("profile") or {}).get("city") or ""),), "Wohnort"),
        (r"Einschlägiger Bildungsabschluss|Höchster Studienabschluss", (str(candidate_profile.get("degree") or ""),), "Bildungsabschluss"),
        (r"Wo haben Sie von unserer Ausschreibung erfahren", ("stepstone", "online", "internet", "jobbörse", "jobportal", "stellenanzeige"), "Empfehlungsquelle"),
    ]
    for key, pattern, label in (
        ("previous_bavaria_state_employment", r"Waren Sie bereits beim Freistaat Bayern beschäftigt", "Beschäftigung beim Freistaat Bayern"),
        ("disability_status_sgb_ix", r"Schwerbehinderung bzw. eine Gleichstellung gemäß SGB IX", "SGB IX"),
    ):
        if candidate_profile.get(key) not in (None, ""):
            expected.append((pattern, (str(candidate_profile[key]),), label))
    issues = []
    for pattern, values, label in expected:
        control = _kempten_labeled_control(page, pattern)
        actual = _kempten_control_value(control).casefold()
        logger.info("Kempten required control audit: %s=%s", label, "filled" if actual else "empty")
        accepted = any(value.casefold() in actual for value in values if value)
        if label == "Empfehlungsquelle":
            # The portal summarizes this multi-select as "N / 26 ausgewählt"
            # instead of displaying selected labels in the collapsed field.
            accepted = accepted or bool(re.search(r"[1-9]\d*\s*/\s*26\s+ausgewählt", actual))
        if not actual or not accepted:
            issues.append(label)
    return issues


def _kempten_upload_cv(page, cv_path: str | Path | None) -> bool:
    if not cv_path or not Path(cv_path).is_file():
        logger.info("Kempten required CV upload source is unavailable")
        return False
    try:
        body = page.locator("body").inner_text(timeout=500)
        if not re.search(r"schritt\s*3\s*von\s*3", body, re.I):
            return False
        files = page.locator('input[type="file"]')
        for index in range(min(files.count(), 20)):
            field = files.nth(index)
            identity = " ".join(str(field.get_attribute(name) or "") for name in (
                "name", "id", "aria-label", "aria-labelledby", "data-ui",
            ))
            nearby = field.evaluate("""e => {
                for (let p=e.parentElement, n=0; p && n<8; p=p.parentElement, n++) {
                    const text=(p.innerText || '').replace(/\\s+/g,' ').trim();
                    if (text && text.length < 500 && /bewerbungsdokumente|lebenslauf|upload/i.test(text)) return text;
                }
                return '';
            }""")
            identity = f"{identity} {nearby}".casefold()
            if not re.search(r"bewerbungsdokumente|lebenslauf|\bcv\b|resume", identity, re.I):
                continue
            path = str(Path(cv_path).resolve())
            names = field.evaluate("e => Array.from(e.files || []).map(f => f.name)")
            if Path(path).name.casefold() in {str(name).casefold() for name in names}:
                return True
            field.set_input_files(path, timeout=5000)
            names = field.evaluate("e => Array.from(e.files || []).map(f => f.name)")
            if Path(path).name.casefold() in {str(name).casefold() for name in names}:
                logger.info("Attached the confirmed CV to Kempten's required application-documents field")
                return True
        logger.info("Kempten required application-documents file control was not found or did not accept the CV")
    except Exception as exc:
        logger.info("Kempten required CV upload failed (%s)", type(exc).__name__)
    return False


def _kempten_cv_is_attached(page, cv_path: str | Path | None) -> bool:
    if not cv_path:
        return False
    filename = Path(cv_path).name.casefold()
    try:
        files = page.locator('input[type="file"]')
        for index in range(min(files.count(), 20)):
            names = files.nth(index).evaluate("e => Array.from(e.files || []).map(f => f.name)")
            if filename in {str(name).casefold() for name in names}:
                return True
        body = page.locator("body").inner_text(timeout=500).casefold()
        return filename in body
    except Exception:
        return False


def _fill_kempten_confirmed_fields(page, cfg: dict, cv_path: str | Path | None = None) -> int:
    """Fill Kempten's required address and education controls via visible labels.

    Its portal exposes German labels that are not consistently associated with
    the controls in a way the generic field mapper can resolve. Keep this
    adapter narrow to the Kempten application host and confirmed profile facts.
    """
    host = (urlsplit(getattr(page, "url", "") or "").hostname or "").casefold()
    if host != "stellen.hs-kempten.de":
        return 0
    profile = cfg.get("profile") or {}
    try:
        body = page.locator("body").inner_text(timeout=500)
    except Exception:
        body = ""
    address_fields = (
        (r"Straße|Strasse", profile.get("street")),
        (r"Hausnummer", profile.get("house_number")),
        (r"Postleitzahl|\bPLZ\b", profile.get("postal_code") or profile.get("zip_code")),
        (r"Wohnort", profile.get("city")),
    )
    changed = 0

    labeled_control = lambda pattern: _kempten_labeled_control(page, pattern)

    for pattern, value in address_fields:
        value = str(value or "").strip()
        if not value:
            continue
        control = labeled_control(pattern)
        if control is None:
            logger.info("Kempten required field label was not connected to a control: %s", pattern)
            continue
        try:
            if control.input_value(timeout=500).strip() == value:
                continue
            control.fill(value, timeout=2500)
            control.evaluate("e => e.blur()")
            if control.input_value(timeout=500).strip() == value:
                changed += 1
        except Exception as exc:
            logger.info("Could not fill a confirmed Kempten address field (%s)", type(exc).__name__)

    # Select values in Kempten's native or custom dropdown controls.
    choice_fields = [
        (r"Wo haben Sie von unserer Ausschreibung erfahren", ("stepstone.de", "StepStone", "Online", "Internet", "Jobbörse", "Jobportal", "Stellenanzeige")),
    ]
    for key, pattern in (
        ("previous_bavaria_state_employment", r"Waren Sie bereits beim Freistaat Bayern beschäftigt"),
        ("disability_status_sgb_ix", r"Schwerbehinderung bzw. eine Gleichstellung gemäß SGB IX"),
    ):
        if profile.get(key) not in (None, ""):
            answer = str(profile[key]).strip()
            translated = "Ja" if answer.casefold() in {"yes", "true", "1"} else "Nein"
            choice_fields.append((pattern, (answer, translated)))
    choice_fields = tuple(choice_fields)
    if profile.get("salutation"):
        choice_fields = ((r"Anrede", (str(profile["salutation"]),)),) + choice_fields
    for pattern, choices in choice_fields:
        control = labeled_control(pattern)
        if control is not None and _kempten_select_answer(page, control, list(choices), pattern):
            changed += 1

    degree = str(profile.get("degree") or "").strip()
    if degree:
        control = labeled_control(r"(?:Einschlägiger Bildungsabschluss|Höchster Studienabschluss)")
        if control is not None:
            try:
                tag = str(control.evaluate("e => e.tagName.toLowerCase()"))
                if tag == "select":
                    # The question asks for the highest completed degree. Pick a
                    # Master's option only when the portal explicitly offers it.
                    options = control.locator("option")
                    candidates = []
                    for index in range(options.count()):
                        option = options.nth(index)
                        label = re.sub(r"\s+", " ", option.inner_text().strip())
                        if re.search(r"master|m\.?sc\.?", label, re.I):
                            candidates.append(option.get_attribute("value"))
                    if len(candidates) == 1:
                        current = control.input_value(timeout=500)
                        if current != candidates[0]:
                            control.select_option(value=candidates[0])
                            changed += 1
                elif tag in ("input", "textarea"):
                    if control.input_value(timeout=500).strip() != degree:
                        control.fill(degree, timeout=2500)
                        control.evaluate("e => e.blur()")
                        if control.input_value(timeout=500).strip() == degree:
                            changed += 1
            except Exception as exc:
                logger.info("Could not fill the confirmed Kempten degree field (%s)", type(exc).__name__)
    if cv_path and re.search(r"schritt\s*3\s*von\s*3", body, re.I):
        if _kempten_upload_cv(page, cv_path):
            changed += 1
    if changed:
        logger.info("Filled %d confirmed Kempten address/education/salutation field(s)", changed)
    return changed


def _fill_bavaria_prior_employment_answer(page, confirmed_answer=None) -> int:
    """Set Bavaria prior-employment checkbox only from an explicit profile answer."""
    if confirmed_answer in (None, ""):
        try:
            confirmed = json.loads((PROJECT_ROOT / "user_confirmed_profile.json").read_text(encoding="utf-8"))
            confirmed_answer = confirmed.get("previous_bavaria_state_employment")
        except (OSError, ValueError):
            return 0
    answer = str(confirmed_answer).strip().casefold()
    if answer not in {"yes", "no", "ja", "nein", "true", "false", "1", "0"}:
        return 0
    should_be_checked = answer in {"yes", "ja", "true", "1"}
    try:
        controls = page.locator('input[type="checkbox"]')
        for index in range(min(controls.count(), 60)):
            control = controls.nth(index)
            try:
                identity = control.evaluate("""el => {
                  const texts = [...(el.labels || [])].map(x => x.innerText || x.textContent || '');
                  const labelledBy = (el.getAttribute('aria-labelledby') || '').split(/\\s+/).filter(Boolean);
                  for (const id of labelledBy) {
                    const node = document.getElementById(id);
                    if (node) texts.push(node.innerText || node.textContent || '');
                  }
                  if (el.getAttribute('aria-label')) texts.push(el.getAttribute('aria-label'));
                  let parent = el.closest('label') || el.parentElement;
                  for (let depth = 0; parent && depth < 3; parent = parent.parentElement, depth++)
                    texts.push(parent.innerText || parent.textContent || '');
                  return texts.join(' ').replace(/\\s+/g, ' ').trim();
                }""")
                identity = re.sub(r"\s+", " ", str(identity or "")).strip()
            except Exception:
                continue
            if not re.search(
                    r"(?:ich\s+)?war\s+oder\s+bin\s+bereits\s+beim\s+freistaat\s+bayern\s+beschäftigt",
                    identity,
                    re.I,
            ):
                continue
            try:
                if control.is_checked() != should_be_checked:
                    control.set_checked(should_be_checked, timeout=2000)
                    if control.is_checked() != should_be_checked:
                        logger.warning("Could not enforce the confirmed Bavaria prior-employment checkbox state")
                        return -1
                    logger.info("Applied the confirmed Bavaria prior-employment answer")
                    return 1
                return 0
            except Exception as exc:
                logger.info("Could not verify Bavaria prior-employment checkbox (%s)", type(exc).__name__)
                return -1
        return 0
    except Exception as exc:
        logger.info("Could not inspect Bavaria prior-employment checkbox (%s)", type(exc).__name__)
        return 0


def _fill_rheinmetall_confirmed_fields(page, cfg: dict) -> int:
    """Fill Rheinmetall's split contact fields from confirmed profile facts."""
    host = (urlsplit(getattr(page, "url", "") or "").hostname or "").casefold()
    if not host.endswith("rheinmetall.com"):
        return 0
    profile = cfg.get("profile") or {}
    changed = 0

    def labeled(pattern):
        try:
            control = page.get_by_label(re.compile(pattern, re.I))
            if control.count() and control.first.is_visible(timeout=250):
                return control.first
        except Exception:
            pass
        return None

    def choose(pattern, values):
        nonlocal changed
        control = labeled(pattern)
        if control is None:
            return
        try:
            tag = str(control.evaluate("e => e.tagName.toLowerCase()"))
            if tag == "select":
                options = control.locator("option")
                for index in range(options.count()):
                    option = options.nth(index)
                    label = re.sub(r"\s+", " ", option.inner_text(timeout=300)).strip()
                    value = str(option.get_attribute("value") or "")
                    if any(re.search(candidate, label, re.I) for candidate in values):
                        current = str(control.input_value(timeout=300) or "")
                        if current != value:
                            control.select_option(value=value, timeout=1500)
                            changed += 1
                        return
            elif str(control.get_attribute("role") or "").casefold() == "combobox":
                control.click(timeout=1000)
                for candidate in values:
                    try:
                        option = page.get_by_role("option", name=re.compile(candidate, re.I)).first
                        if option.count() and option.is_visible(timeout=300):
                            option.click(timeout=1500)
                            changed += 1
                            return
                    except Exception:
                        continue
        except Exception as exc:
            logger.debug("Could not select a confirmed Rheinmetall answer (%s)", type(exc).__name__)

    # The portal splits the German phone prefix from the number.
    phone = str(profile.get("phone") or "").strip()
    if phone:
        phone_input = None
        for selector in ("input[type='tel']", "input[name*='phone' i]", "input[name*='telefon' i]"):
            try:
                candidates = page.locator(selector)
                for index in range(min(candidates.count(), 4)):
                    candidate = candidates.nth(index)
                    if candidate.is_visible(timeout=250):
                        phone_input = candidate
                        break
            except Exception:
                continue
            if phone_input is not None:
                break
        if phone_input is None:
            phone_input = labeled(r"Telefon(?:nummer)?")
        if phone_input is not None:
            digits = re.sub(r"\D", "", phone)
            if digits.startswith("49"):
                digits = digits[2:]
            try:
                current = str(phone_input.input_value(timeout=300) or "").strip()
                if current != digits:
                    phone_input.fill(digits, timeout=1500)
                    phone_input.evaluate("e => e.blur()")
                    if str(phone_input.input_value(timeout=300) or "").strip() == digits:
                        changed += 1
            except Exception:
                pass
    choose(r"Ländercode|country code|Vorwahl", (r"\+49\b", r"Germany.*49"))

    street = str(profile.get("street") or "").strip()
    house_number = str(profile.get("house_number") or "").strip()
    if street:
        address = " ".join(value for value in (street, house_number) if value).strip()
        street_field = labeled(r"Straße\s*/\s*Hausnummer|Straße und Hausnummer|Street")
        if street_field is not None:
            try:
                current = str(street_field.input_value(timeout=300) or "").strip()
                if current != address:
                    street_field.fill(address, timeout=1500)
                    street_field.evaluate("e => e.blur()")
                    if str(street_field.input_value(timeout=300) or "").strip() == address:
                        changed += 1
            except Exception:
                pass

    choose(r"Region", (r"Bayern", r"Bavaria"))
    choose(r"Wie sind Sie auf diese Stelle aufmerksam geworden", (r"Internet", r"Online", r"Karriereseite"))

    # The required survey follow-up is optional contact consent. The user has
    # authorized declining optional consent, so select No when offered.
    try:
        radios = page.locator("input[type='radio']")
        for index in range(min(radios.count(), 30)):
            radio = radios.nth(index)
            try:
                label_text = radio.evaluate("""e => {
                    const labels = e.labels ? [...e.labels].map(x => x.innerText || x.textContent || '') : [];
                    const wrapper = e.closest('fieldset,[role=group],.form-group,.field') || e.parentElement?.parentElement;
                    return [...labels, wrapper?.innerText || ''].join(' ');
                }""")
                if not re.search(r"Feedbackumfrage|feedback survey|Recruitingprozess", str(label_text), re.I):
                    continue
                option_text = radio.evaluate("""e => {
                    const labels = e.labels ? [...e.labels].map(x => x.innerText || x.textContent || '') : [];
                    return [...labels, e.value || ''].join(' ');
                }""")
                if re.search(r"\bnein\b|\bno\b", str(option_text), re.I):
                    if not radio.is_checked():
                        radio.check(timeout=1200)
                        changed += 1
                    break
            except Exception:
                continue
    except Exception:
        pass

    if changed:
        logger.info("Filled %d confirmed Rheinmetall contact/preference field(s)", changed)
    return changed


def _advance_kempten_review_steps(page, job: dict | None, required_issues, cfg: dict, cv_path=None) -> bool:
    """Advance Kempten's contact/attachments wizard only after required fields pass."""
    host = (urlsplit(getattr(page, "url", "") or "").hostname or "").casefold()
    if host != "stellen.hs-kempten.de" or required_issues:
        return False
    try:
        before_text = page.locator("body").inner_text(timeout=800)
    except Exception:
        return False
    if re.search(r"schritt\s*2\s*von\s*3", before_text, re.I):
        manual_issues = _kempten_manual_required_issues(page, cfg)
        if manual_issues:
            logger.info("Kempten contact fields still need values: %s", ", ".join(manual_issues))
            return False
        next_label = re.compile(r"nächste|naechste|weiter|next", re.I)
        stage = "contact"
    elif re.search(r"schritt\s*3\s*von\s*3", before_text, re.I):
        if not _kempten_cv_is_attached(page, cv_path):
            logger.info("Kempten attachments step is blocked until the required CV file is visibly attached")
            return False
        next_label = re.compile(r"kontrollieren\s+und\s+abschicken|bewerbung\s+prüfen|bewerbung\s+ueberprüfen", re.I)
        stage = "attachments"
    else:
        return False
    action = None
    for role in ("button", "link"):
        try:
            candidates = page.get_by_role(role, name=next_label)
            for index in range(min(candidates.count(), 6)):
                candidate = candidates.nth(index)
                if candidate.is_visible(timeout=300) and candidate.is_enabled(timeout=300):
                    action = candidate
                    break
        except Exception:
            continue
        if action is not None:
            break
    if action is None:
        try:
            candidates = page.get_by_text(next_label)
            for index in range(min(candidates.count(), 8)):
                candidate = candidates.nth(index)
                if candidate.is_visible(timeout=300) and candidate.is_enabled(timeout=300):
                    action = candidate
                    break
        except Exception:
            pass
    if action is None:
        logger.info("Kempten %s page has no visible enabled next-step control", stage)
        return False
    try:
        before_url = str(page.url or "")
        action.click(timeout=5000)
        page.wait_for_function(
            """({url, text}) => {
              if (!document.body || document.readyState === 'loading') return false;
              const now = (document.body.innerText || '').replace(/\\s+/g, ' ').trim();
              return location.href !== url || (now.length > 80 && now !== text);
            }""",
            arg={"url": before_url, "text": re.sub(r"\s+", " ", before_text).strip()[:12000]},
            timeout=15000,
        )
        after_text = page.locator("body").inner_text(timeout=1000)
        if stage == "contact" and not re.search(r"schritt\s*3\s*von\s*3", after_text, re.I):
            return False
        _save_application_checkpoint(page, job, f"kempten_{stage}_advanced")
        logger.info("Advanced Kempten application from %s after required-field validation", stage)
        return True
    except Exception as exc:
        logger.info("Kempten %s step did not advance (%s)", stage, type(exc).__name__)
        return False


def _xing_context_tokens(value: str) -> set[str]:
    normalized = unicodedata.normalize("NFKD", str(value or "").replace("\u00ad", ""))
    normalized = "".join(char for char in normalized if not unicodedata.combining(char))
    return {
        token for token in re.findall(r"[a-z0-9]+", normalized.casefold())
        if len(token) >= 3 or token == "ai"
    } - {"gmbh", "mbh", "group", "company", "the", "and", "all", "genders"}


def _xing_context_matches_job(context: str, expected_title: str, expected_company: str) -> bool:
    observed = _xing_context_tokens(context)
    company = _xing_context_tokens(expected_company)
    title = _xing_context_tokens(expected_title)
    if not company or not title or not (company & observed):
        return False
    required_title_matches = max(2, (len(title) * 3 + 4) // 5)
    return len(title & observed) >= min(required_title_matches, len(title))


def _xing_employer_apply_url(page, expected_title: str = "", expected_company: str = "") -> str:
    """Find the employer link inside the XING card for the selected listing."""
    host = (urlsplit(getattr(page, "url", "") or "").hostname or "").casefold()
    if host != "xing.com" and not host.endswith(".xing.com"):
        return ""
    label = re.compile(
        r"visit (?:the )?(?:employer|company) website|"
        r"employer website|website des arbeitgebers|"
        r"zur (?:unternehmens|arbeitgeber)[- ]website|"
        r"(?:unternehmens|arbeitgeber)website besuchen",
        re.I,
    )
    try:
        for role in ("link", "button"):
            links = page.get_by_role(role, name=label)
            for index in range(min(links.count(), 8)):
                link = links.nth(index)
                href = (link.get_attribute("href") or "").strip()
                target = urljoin(page.url, href)
                parsed = urlsplit(target)
                target_host = (parsed.hostname or "").casefold()
                if parsed.scheme == "https" and target_host and not (
                    target_host == "xing.com" or target_host.endswith(".xing.com")
                ):
                    if expected_title or expected_company:
                        try:
                            contexts = link.evaluate("""el => {
                              const contexts = [];
                              const isEmployerCta = node => /visit (?:the )?(?:employer|company) website|employer website|website des arbeitgebers|zur (?:unternehmens|arbeitgeber)[- ]website|(?:unternehmens|arbeitgeber)website besuchen/i.test((node.innerText || node.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim());
                              for (let node = el, depth = 0; node && depth < 10; node = node.parentElement, depth++) {
                                const text = (node.innerText || node.textContent || '').replace(/\\s+/g, ' ').trim();
                                const ctas = Array.from(node.querySelectorAll('a,button,[role="link"],[role="button"]'))
                                  .filter(isEmployerCta);
                                if (isEmployerCta(node)) ctas.push(node);
                                const targets = [...new Set(ctas.map(item => item.href || item.getAttribute('href') || '').filter(Boolean))];
                                if (text && text.length <= 5000) contexts.push({text, targets, ctaCount: ctas.length});
                              }
                              return contexts;
                            }""")
                        except Exception:
                            contexts = []
                        if not any(
                            isinstance(context, dict)
                            and (
                                len(context.get("targets") or []) == 1
                                or (len(context.get("targets") or []) == 0 and 1 <= context.get("ctaCount", 0) <= 2)
                            )
                            and _xing_context_matches_job(str(context.get("text") or ""), expected_title, expected_company)
                            for context in contexts or ()
                        ):
                            continue
                    return target
    except Exception as exc:
        logger.debug("Could not inspect the XING employer link (%s)", type(exc).__name__)
    return ""


def _follow_service_bund_official_job_link(page) -> bool:
    """Follow the institution's official job page from service.bund.de listings."""
    host = (urlsplit(str(getattr(page, "url", "") or "")).hostname or "").casefold()
    if host != "service.bund.de" and not host.endswith(".service.bund.de"):
        return False
    label = re.compile(
        r"stellenangebot.*html[- ]seite|"
        r"zum\s+(?:stellenangebot|arbeitgeber)|"
        r"zur\s+(?:bewerbung|ausschreibung)|"
        r"(?:online\s+)?bewerben",
        re.I,
    )
    try:
        links = page.get_by_role("link", name=label)
        for index in range(min(links.count(), 8)):
            link = links.nth(index)
            href = (link.get_attribute("href") or "").strip()
            target = urljoin(str(page.url or ""), href)
            parsed = urlsplit(target)
            target_host = (parsed.hostname or "").casefold()
            if parsed.scheme not in {"http", "https"} or not target_host or target == page.url:
                continue
            if target_host == "service.bund.de" or target_host.endswith(".service.bund.de"):
                continue
            page.goto(target, wait_until="domcontentloaded", timeout=20000)
            page.wait_for_timeout(1200)
            _install_cursor_marker(page)
            logger.info(
                "Followed service.bund.de's official employer page (host=%s, path=%s)",
                (urlsplit(str(page.url or "")).hostname or "").casefold(),
                urlsplit(str(page.url or "")).path,
            )
            return True
        # Some service.bund templates render the link as an unlabelled icon or
        # nested text whose accessible name omits the visible description.
        href = page.evaluate("""() => {
          const norm = value => (value || '').replace(/\\s+/g, ' ').trim().toLowerCase();
          const link = [...document.querySelectorAll('a[href]')].find(a => {
            const text = norm(a.innerText || a.textContent);
            return text.includes('stellenangebot') && text.includes('html-seite');
          });
          return link ? link.href : '';
        }""")
        if href:
            parsed = urlsplit(str(href))
            target_host = (parsed.hostname or "").casefold()
            if parsed.scheme in {"http", "https"} and target_host and not (
                target_host == "service.bund.de" or target_host.endswith(".service.bund.de")
            ):
                page.goto(str(href), wait_until="domcontentloaded", timeout=20000)
                page.wait_for_timeout(1200)
                _install_cursor_marker(page)
                logger.info(
                    "Followed service.bund.de's official employer page (host=%s, path=%s)",
                    (urlsplit(str(page.url or "")).hostname or "").casefold(),
                    urlsplit(str(page.url or "")).path,
                )
                return True
        logger.info("No official application link was exposed on the service.bund.de posting")
    except Exception as exc:
        logger.info("Could not follow the official service.bund.de job link (%s)", type(exc).__name__)
    return False


def _confirmed_education_values() -> tuple[str, str, str, str]:
    """Return the latest completed education entry confirmed in the local profile."""
    try:
        confirmed = json.loads((PROJECT_ROOT / "user_confirmed_profile.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "", "", "", ""
    entries = confirmed.get("education_completion") or []
    completed = [
        entry for entry in entries
        if isinstance(entry, dict) and str(entry.get("status") or "").casefold() == "completed"
    ]
    if not completed:
        return "", "", "", ""
    completed.sort(key=lambda entry: str(entry.get("completion_date") or ""), reverse=True)
    latest = completed[0]
    return (
        str(latest.get("degree") or "").strip(),
        str(latest.get("institution") or "").strip(),
        str(latest.get("start_date") or latest.get("start") or "").strip(),
        str(latest.get("completion_date") or latest.get("end_date") or "").strip(),
    )


def _education_month_year(value: str) -> tuple[str, str]:
    """Parse an explicitly confirmed education date for XING month/year controls."""
    months = {
        "january": "January", "januar": "January", "february": "February", "februar": "February",
        "march": "March", "märz": "March", "maerz": "March", "april": "April", "may": "May",
        "mai": "May", "june": "June", "juni": "June", "july": "July", "juli": "July",
        "august": "August", "september": "September", "october": "October", "oktober": "October",
        "november": "November", "december": "December", "dezember": "December",
    }
    text = str(value or "").strip().casefold()
    month_names = "|".join(re.escape(name) for name in months)
    match = re.search(rf"\b({month_names})\.?\s+((?:19|20)\d{{2}})\b", text)
    if match:
        return months[match.group(1)], match.group(2)
    match = re.search(r"\b((?:19|20)\d{2})[-/.](0?[1-9]|1[0-2])(?:[-/.]\d{1,2})?\b", text)
    if match:
        month_num = int(match.group(2))
        month = (
            "January", "February", "March", "April", "May", "June",
            "July", "August", "September", "October", "November", "December",
        )[month_num - 1]
        return month, match.group(1)
    return "", ""


def _fill_xing_studies_onboarding(page) -> int:
    """Fill XING education fields only from a completed, user-confirmed profile entry."""
    filled = 0
    degree, institution, start_date, end_date = _confirmed_education_values()
    entries = []
    if degree:
        entries.append((re.compile(r"course\s+of\s+study", re.I), degree))
    if institution:
        entries.append((re.compile(r"university", re.I), institution))
    for placeholder, value in entries:
        try:
            field = _first_visible_match(page.get_by_placeholder(placeholder), limit=3)
            if field:
                field.fill(value, timeout=3000)
                page.wait_for_timeout(500)
                if "university" in placeholder.pattern.casefold():
                    suggestion = _first_visible_match(page.get_by_text(re.compile(re.escape(institution), re.I)), limit=8)
                    if suggestion:
                        try:
                            suggestion.click(timeout=2000, force=True)
                        except Exception:
                            pass
                if field.input_value(timeout=1000).strip():
                    filled += 1
        except Exception as exc:
            logger.info("Could not fill a confirmed XING study field (%s)", type(exc).__name__)

    def choose(label: str, value: str, occurrence: int = 0) -> bool:
        # Prefer native selects when the site exposes them.
        try:
            selects = page.locator("select:visible")
            candidates = []
            for index in range(min(selects.count(), 8)):
                select = selects.nth(index)
                details = select.evaluate("""el => ({
                    label: el.getAttribute('aria-label') || el.getAttribute('name') ||
                           el.getAttribute('placeholder') || (el.parentElement && el.parentElement.innerText) || '',
                    options: [...el.options].map(o => o.label || o.textContent || '')
                })""")
                option_texts = [str(option).strip().casefold() for option in details.get("options", [])]
                if label.casefold() in str(details.get("label", "")).casefold() or value.casefold() in option_texts:
                    candidates.append(select)
            if candidates:
                candidates[min(occurrence, len(candidates) - 1)].select_option(label=value, timeout=2500)
                return True
        except Exception:
            pass
        # Custom XING dropdowns open a list of accessible options.
        try:
            controls = page.get_by_text(re.compile(rf"^\s*{re.escape(label)}\s*$", re.I))
            control = controls.nth(occurrence) if controls.count() > occurrence and controls.nth(occurrence).is_visible(timeout=300) else None
            if not control:
                controls = page.get_by_role("combobox", name=re.compile(rf"{re.escape(label)}", re.I))
                control = controls.nth(occurrence) if controls.count() > occurrence and controls.nth(occurrence).is_visible(timeout=300) else None
            if not control:
                return False
            control.click(timeout=2500, force=True)
            page.wait_for_timeout(250)
            option = _first_visible_match(
                page.get_by_role("option", name=re.compile(rf"^\s*{re.escape(value)}\s*$", re.I)), limit=8,
            )
            if not option:
                option = _first_visible_match(
                    page.get_by_text(re.compile(rf"^\s*{re.escape(value)}\s*$", re.I)), limit=8,
                )
            if option:
                option.click(timeout=2500, force=True)
                return True
        except Exception:
            pass
        return False

    for occurrence, confirmed_date in enumerate((start_date, end_date)):
        month, year = _education_month_year(confirmed_date)
        if not month or not year:
            continue
        if choose("Month", month, occurrence):
            filled += 1
        if choose("Year", year, occurrence):
            filled += 1

    try:
        end_date = _first_visible_match(
            page.get_by_role("checkbox", name=re.compile(r"add\s+end\s+date", re.I)), limit=3,
        )
        if end_date and not end_date.is_checked():
            end_date.check(timeout=2000, force=True)
            page.wait_for_timeout(250)
    except Exception:
        try:
            end_date_label = _first_visible_match(
                page.get_by_text(re.compile(r"^\s*add\s+end\s+date\s*$", re.I)), limit=3,
            )
            if end_date_label:
                end_date_label.click(timeout=2000, force=True)
                page.wait_for_timeout(250)
        except Exception:
            pass
    # Move only when the required degree, university, and start date are set.
    try:
        fields_ok = all(
            _first_visible_match(page.get_by_placeholder(placeholder), limit=3)
            and _first_visible_match(page.get_by_placeholder(placeholder), limit=3).input_value(timeout=1000).strip()
            for placeholder, _ in entries
        )
        if fields_ok:
            next_button = _first_visible_match(
                page.get_by_role("button", name=re.compile(r"^\s*(?:next|continue|weiter)\s*$", re.I)), limit=4,
            )
            if next_button and next_button.is_enabled():
                next_button.click(timeout=4000, force=True)
                page.wait_for_timeout(1000)
    except Exception as exc:
        logger.info("XING studies step did not advance after profile fill (%s)", type(exc).__name__)
    logger.info("Filled %s confirmed fields in XING's education onboarding step", filled)
    return filled


def _fill_xing_skills_onboarding(page, skills=()) -> int:
    """Add CV-listed technical skills to XING's required onboarding step."""
    try:
        body = page.locator("body").inner_text(timeout=1000)
    except Exception:
        return 0
    if not re.search(r"your skills|deine fähigkeiten|deine kompetenzen", body, re.I):
        return 0
    field = None
    try:
        field = _first_visible_match(
            page.get_by_placeholder(re.compile(r"add\s+a\s+skill", re.I)), limit=3,
        )
    except Exception:
        field = None
    if not field:
        return 0
    if isinstance(skills, str):
        skills = [item.strip() for item in skills.split(",")]
    elif isinstance(skills, dict):
        skills = [item for values in skills.values() for item in (values if isinstance(values, (list, tuple)) else [values])]
    skills = list(dict.fromkeys(str(skill).strip() for skill in skills if str(skill).strip()))
    added = 0
    for skill in skills[:4]:
        try:
            field.fill(skill, timeout=2500)
            page.wait_for_timeout(350)
            option = _first_visible_match(
                page.get_by_role("option", name=re.compile(rf"^\s*{re.escape(skill)}\s*$", re.I)),
                limit=5,
            )
            if not option:
                option = _first_visible_match(
                    page.get_by_text(re.compile(rf"^\s*{re.escape(skill)}\s*$", re.I)), limit=8,
                )
            if option:
                option.click(timeout=2500, force=True)
            else:
                field.press("Enter", timeout=1500)
            page.wait_for_timeout(350)
            try:
                field.fill("", timeout=1000)
            except Exception:
                pass
            selected = _first_visible_match(
                page.get_by_text(re.compile(rf"^\s*{re.escape(skill)}\s*$", re.I)), limit=8,
            )
            if selected:
                added += 1
        except Exception as exc:
            logger.info("Could not add CV-listed XING skill %s (%s)", skill, type(exc).__name__)
    action = _first_visible_match(
        page.get_by_role("button", name=re.compile(r"^\s*add\s+2\s+more\s*$", re.I)), limit=3,
    )
    if action:
        try:
            if action.is_enabled():
                action.click(timeout=4000, force=True)
                page.wait_for_timeout(1000)
        except Exception as exc:
            logger.info("XING skills onboarding did not continue (%s)", type(exc).__name__)
    next_button = _first_visible_match(
        page.get_by_role("button", name=re.compile(r"^\s*(?:next|continue|weiter)\s*$", re.I)), limit=3,
    )
    if next_button:
        try:
            if next_button.is_enabled():
                next_button.click(timeout=4000, force=True)
                page.wait_for_timeout(1000)
        except Exception as exc:
            logger.info("XING skills step did not advance (%s)", type(exc).__name__)
    logger.info("Added %s CV-listed skills during XING onboarding", added)
    return added


def _fill_xing_languages_onboarding(page, languages=()) -> int:
    """Set XING language levels from explicitly parsed candidate profile data."""
    try:
        body = page.locator("body").inner_text(timeout=1000)
    except Exception:
        return 0
    if not re.search(r"your languages|sprachen", body, re.I):
        return 0

    def choose_level(index: int, preferred_patterns: tuple[str, ...]) -> bool:
        try:
            selects = page.locator("select:visible")
            if selects.count() > index:
                select = selects.nth(index)
                options = select.evaluate("el => [...el.options].map(o => (o.label || o.textContent || '').trim())")
                selected = next(
                    (option for pattern in preferred_patterns for option in options
                     if re.search(pattern, str(option), re.I)),
                    None,
                )
                if selected:
                    select.select_option(label=selected, timeout=2500)
                    return True
        except Exception:
            pass
        try:
            controls = page.get_by_role("combobox")
            if controls.count() <= index:
                return False
            controls.nth(index).click(timeout=2500, force=True)
            page.wait_for_timeout(250)
            options = page.get_by_role("option")
            texts = []
            for option_index in range(min(options.count(), 40)):
                try:
                    texts.append((options.nth(option_index).inner_text(timeout=500) or "").strip())
                except Exception:
                    pass
            selected = next(
                (option for pattern in preferred_patterns for option in texts
                 if re.search(pattern, option, re.I)),
                None,
            )
            if not selected:
                return False
            option = _first_visible_match(
                page.get_by_role("option", name=re.compile(rf"^\s*{re.escape(selected)}\s*$", re.I)),
                limit=5,
            )
            if option:
                option.click(timeout=2500, force=True)
                return True
        except Exception:
            pass
        return False

    if isinstance(languages, dict):
        languages = [languages]
    if isinstance(languages, str):
        languages = []
    entries = [item for item in languages if isinstance(item, dict)]

    def level_patterns(level):
        value = str(level or "").strip()
        if not value:
            return ()
        if re.fullmatch(r"(?:A|B|C)[12]", value, re.I):
            return (rf"\b{re.escape(value)}\b",)
        if re.search(r"native|mother tongue|muttersprach", value, re.I):
            return (r"native", r"mother tongue", r"muttersprach")
        if re.search(r"beginner|basic|elementary", value, re.I):
            return (r"beginner", r"basic", r"elementary")
        if re.search(r"intermediate|conversational", value, re.I):
            return (r"intermediate", r"conversational")
        if re.search(r"advanced|fluent|professional", value, re.I):
            return (r"advanced", r"fluent", r"professional")
        return (re.escape(value),)

    added = 0
    for index, entry in enumerate(entries[:5]):
        level = entry.get("level") or entry.get("proficiency") or entry.get("cefr")
        patterns = level_patterns(level)
        if patterns and choose_level(index, patterns):
            added += 1

    next_button = _first_visible_match(
        page.get_by_role("button", name=re.compile(r"^\s*(?:next|continue|weiter)\s*$", re.I)), limit=4,
    )
    if next_button:
        try:
            if next_button.is_enabled():
                next_button.click(timeout=4000, force=True)
                page.wait_for_timeout(1000)
        except Exception as exc:
            logger.info("XING languages step did not advance (%s)", type(exc).__name__)
    logger.info("Set %s CV-grounded language levels during XING onboarding", added)
    return added


def _fill_xing_salary_fields(scope, engine) -> int:
    """Fill only XING's labeled salary field from the confirmed gross target."""
    page = scope
    if not _is_xing_application_page(page):
        return 0
    try:
        fields = scope.locator('input[type="number"], input[inputmode="numeric"]')
        count = min(fields.count(), 20)
    except Exception:
        return 0
    filled = 0
    for index in range(count):
        field = fields.nth(index)
        try:
            if not field.is_visible(timeout=300) or not field.is_enabled(timeout=300):
                continue
            label = engine.label_of(field)
            if not re.search(r"salary|compensation|pay|gehalt", str(label or ""), re.I):
                label = field.evaluate("""e => {
                  let n=e;
                  for(let i=0;i<5 && n;i++,n=n.parentElement){
                    const t=(n.innerText||'').trim();
                    if(/salary|compensation|gehalt/i.test(t)) return t.slice(0,500);
                  }
                  return '';
                }""")
            value = _salary_value_for_form(label)
            if not value or field.input_value(timeout=300).strip():
                continue
            field.fill(value, timeout=3000)
            if field.input_value(timeout=300).strip() == value:
                filled += 1
        except Exception as exc:
            logger.debug("Could not fill the confirmed XING salary field (%s)", type(exc).__name__)
    return filled


def _time_limited_visa(visa: str) -> bool:
    return bool(
        re.search(r"job.?seeker|job.?search|temporary|limited|fixed.?term|time.?limited|befrist", str(visa or ""), re.I)
        and not re.search(r"permanent|unrestricted|unbefrist", str(visa or ""), re.I)
    )


def _xing_confirmed_question_choice(label: str, options: list[str], profile: dict) -> str | None:
    """Map only the user's explicit XING application facts to offered options."""
    prompt = re.sub(r"\s+", " ", str(label or "")).strip().casefold()
    options = [str(option or "").strip() for option in options if str(option or "").strip()]
    profile = profile if isinstance(profile, dict) else {}
    if re.search(r"work authorization.{0,60}status|status.{0,60}work authorization", prompt):
        visa = str(profile.get("visa_status") or "")
        authorization = str(profile.get("work_authorization") or "")
        if _time_limited_visa(visa) and re.search(
            r"full.?time.{0,80}part.?time|part.?time.{0,80}full.?time", authorization, re.I,
        ):
            visa_options = [option for option in options if re.search(r"job.?seeker|job.?search", option, re.I)
                            and re.search(r"visa|permit|aufenthalt", option, re.I)]
            if len(visa_options) == 1:
                return visa_options[0]
            limited = [option for option in options if re.search(
                r"limited time|(?<!un)befristet\w*|temporary|fixed period|begrenzte zeit", option, re.I,
            )]
            return limited[0] if len(limited) == 1 else None
    if re.fullmatch(r"arbeitserlaubnis", prompt):
        # This portal combines work-permit duration with EU/non-EU status.
        # Without a separately confirmed citizenship value, do not choose a side.
        return None
    if re.search(r"when can you start|earliest start|available from", prompt):
        start = str(profile.get("earliest_start_date") or profile.get("notice_period") or "")
        if re.search(r"immediate|ab sofort|sofort|per sofort", start, re.I):
            immediate = [option for option in options if re.search(r"immediate|ab sofort|sofort|per sofort", option, re.I)]
            return immediate[0] if len(immediate) == 1 else None
    if re.search(r"imitation|reinforcement", prompt) and re.search(r"real robots?|robotics?", prompt):
        try:
            zero_years = float(profile.get("robot_imitation_learning_years")) == 0
        except (TypeError, ValueError):
            zero_years = False
        if zero_years:
            matches = [option for option in options if re.search(
                r"^\s*(?:no(?:ne)?(?:\s+(?:professional\s+)?experience)?|"
                r"0(?:\s+years?)?|0\s*(?:-|–|to)\s*\d+\s+years?|"
                r"(?:less than|under)\s+\d+\s+years?|\d+\s+years?\s+or\s+less|"
                r"up to\s+\d+\s+years?|keine(?:\s+berufserfahrung)?)\s*$",
                option, re.I,
            )]
            return matches[0] if len(matches) == 1 else None
    return None


def _fill_xing_confirmed_employer_questions(page, cfg: dict) -> int:
    """Fill XING's employer step from explicit facts, using its offered choices."""
    filled = 0
    profile = cfg.get("profile") or {}
    try:
        selects = page.locator("select")
        count = min(selects.count(), 40)
    except Exception:
        selects, count = None, 0
    for index in range(count):
        select = selects.nth(index)
        try:
            if not select.is_visible(timeout=150):
                continue
            label = select.evaluate("""el => {
              const ids=(el.getAttribute('aria-labelledby')||'').split(/\\s+/).filter(Boolean);
              const labelled=ids.map(id=>document.getElementById(id)?.innerText||'').join(' ').trim();
              if(labelled) return labelled;
              const direct=[...(el.labels||[])].map(n=>n.innerText||'').join(' ').trim();
              if(direct) return direct;
              let n=el.parentElement;
              for(let i=0;i<6&&n;i++,n=n.parentElement){
                const l=n.querySelector('label,[id*="question-label"],legend');
                if(l && (l.innerText||'').trim()) return (l.innerText||'').trim();
              }
              return '';
            }""") or ""
            if not label:
                continue
            options = [str(value).strip() for value in select.locator("option").all_inner_texts()]
            choice = _xing_confirmed_question_choice(label, options, profile)
            if not choice:
                continue
            current = str(select.locator("option:checked").inner_text(timeout=300) or "").strip()
            if current == choice:
                continue
            select.select_option(label=choice, timeout=1500)
            selected = str(select.locator("option:checked").inner_text(timeout=500) or "").strip()
            if selected == choice:
                filled += 1
                logger.info("Selected confirmed XING response for %r", label[:100])
        except Exception as exc:
            logger.debug("Could not apply confirmed XING response (%s)", type(exc).__name__)
    relocation = str(profile.get("relocation_preference") or "")
    employment_type = str(profile.get("job_employment_type") or "")
    if relocation and re.search(r"willing|open|relocat", relocation, re.I) and re.search(
        r"full.?time|vollzeit", employment_type, re.I,
    ):
        try:
            radios = page.locator('input[type="radio"], [role="radio"]')
            radio_count = min(radios.count(), 60)
        except Exception:
            radios, radio_count = None, 0
        for index in range(radio_count):
            radio = radios.nth(index)
            try:
                details = radio.evaluate("""el => {
                  const norm=s=>(s||'').replace(/\\s+/g,' ').trim();
                  const option=(el.labels && [...el.labels].map(x=>norm(x.innerText||x.textContent)).join(' '))
                    || norm(el.getAttribute('aria-label')) || norm(el.innerText||el.textContent);
                  let group=el.closest('fieldset,[role="radiogroup"]');
                  for(let p=el.parentElement, i=0; !group && p && i<8; p=p.parentElement,i++) {
                    if(p.querySelectorAll('input[type="radio"],[role="radio"]').length > 1) group=p;
                  }
                  const legend=group && group.querySelector('legend,[data-testid*="question" i],h1,h2,h3,label');
                  return {option, question:norm(legend && (legend.innerText||legend.textContent)),
                    groupText:norm(group && (group.innerText||group.textContent)),
                    checked:el.checked===true || el.getAttribute('aria-checked')==='true'};
                }""") or {}
                question = str(details.get("question") or "")
                group_text = str(details.get("groupText") or "")
                option = str(details.get("option") or "")
                if not re.search(r"relocat|move to|willing to move", question + " " + group_text, re.I):
                    continue
                if not re.fullmatch(r"\s*(?:yes|ja)\s*", option, re.I):
                    continue
                if not details.get("checked"):
                    label = radio.locator("xpath=ancestor::label[1]")
                    if label.count() and label.is_visible(timeout=250):
                        label.click(timeout=1500, force=True)
                    else:
                        radio.click(timeout=1500, force=True)
                try:
                    radio.evaluate("""el => {
                      el.dispatchEvent(new Event('input',{bubbles:true}));
                      el.dispatchEvent(new Event('change',{bubbles:true}));
                    }""")
                except Exception:
                    pass
                checked = bool(radio.evaluate(
                    "el => el.checked===true || el.getAttribute('aria-checked')==='true'",
                ))
                if checked:
                    filled += 1
                    logger.info("Selected confirmed relocation response for XING question %r", question[:100])
                    break
            except Exception as exc:
                logger.debug("Could not apply confirmed XING relocation response (%s)", type(exc).__name__)
    return filled


def _indeed_login_wall(page) -> bool:
    parsed = urlsplit(getattr(page, "url", "") or "")
    host = (parsed.hostname or "").casefold()
    return host == "secure.indeed.com" and "/auth" in parsed.path.casefold()


def _retryable_empty_form(reason: str) -> bool:
    return bool(re.search(
        r"only\s+0\s+field(?:s|\(s\))?\s+filled|no\s+submit\s+button\s+found",
        str(reason or ""), re.I,
    ))


def _human_verification_required(page) -> bool:
    """Detect visible CAPTCHA and human-verification challenges without solving them."""
    text_rx = re.compile(
        r"\b(?:hcaptcha|recaptcha|turnstile|friendlycaptcha|funcaptcha)\b|"
        r"(?:\bcaptcha\b.{0,40}\b(?:verification|challenge|required|solve|complete|enter|check|code)\b)|"
        r"(?:\b(?:verify|complete|solve|enter|check)\b.{0,40}\bcaptcha\b)|"
        r"verify (?:that )?(?:you are|you're) human|human verification|robot check|"
        r"unusual traffic|security check|additional verification required|"
        r"checking your browser|verifying (?:that )?(?:you are|you're) human|"
        r"prove you are a person|automated requests|complete the security check|"
        r"verify your identity|identity verification|security verification|"
        r"confirm (?:that )?you are not a robot|confirm you're not a robot|"
        r"sicherheitsabfrage|sicherheitsprüfung|anti-roboter-verifizierung|"
        r"dargestellten zeichen|dargestellte zeichen",
        re.I,
    )
    linkedin_text_rx = re.compile(
        r"\b(?:hcaptcha|recaptcha|turnstile|friendlycaptcha|funcaptcha)\b|"
        r"(?:\bcaptcha\b.{0,40}\b(?:verification|challenge|required|solve|complete|enter|check|code)\b)|"
        r"(?:\b(?:verify|complete|solve|enter|check)\b.{0,40}\bcaptcha\b)|"
        r"verify (?:that )?(?:you are|you're) human|human verification|robot check|"
        r"unusual traffic|security verification|verify your identity|"
        r"additional verification required|checking your browser|automated requests|"
        r"confirm (?:that )?you are not a robot|confirm you're not a robot|"
        r"sicherheitsabfrage|sicherheitsprüfung|anti-roboter-verifizierung|"
        r"dargestellten zeichen|dargestellte zeichen",
        re.I,
    )
    scopes = [page]
    try:
        scopes.extend(getattr(page, "frames", []) or [])
    except Exception:
        pass
    seen = set()
    main_frame = getattr(page, "main_frame", None)
    challenge_selectors = (
        'iframe[src*="captcha" i]:visible, iframe[src*="recaptcha" i]:visible, '
        'iframe[src*="hcaptcha" i]:visible, iframe[src*="turnstile" i]:visible, '
        'iframe[src*="challenges.cloudflare.com" i]:visible, '
        'iframe[src*="captcha-delivery.com" i]:visible, iframe[src*="datadome" i]:visible, '
        'iframe[src*="arkoselabs" i]:visible, .g-recaptcha:visible, .h-captcha:visible, '
        '.frc-captcha:visible, [data-sitekey]:visible, [id*="captcha" i]:visible, '
        'input[name*="captcha" i]:visible'
    )
    host = (urlsplit(getattr(page, "url", "") or "").hostname or "").casefold()
    is_linkedin = host == "linkedin.com" or host.endswith(".linkedin.com")
    if not is_linkedin:
        # Generic challenge class names collide with ordinary LinkedIn dialogs
        # such as its "Save this application?" prompt. Keep the broad markers
        # for other sites, while LinkedIn relies on explicit challenge text,
        # CAPTCHA selectors, and its known checkpoint route.
        challenge_selectors += ', [class*="challenge" i]:visible, [id*="challenge" i]:visible'
    # Some interstitials expose only a title or URL before their challenge
    # iframe has finished loading. Check known challenge markers without
    # treating every page served through Cloudflare as a CAPTCHA.
    try:
        title = str(page.title() or "")
        current_url = str(getattr(page, "url", "") or "")
        if re.search(r"just a moment|attention required|additional verification", title, re.I):
            return True
        if is_linkedin and re.search(r"/(?:checkpoint|challenge)(?:/|$)", urlsplit(current_url).path, re.I):
            return True
        if re.search(r"/cdn-cgi/challenge-platform/|captcha-delivery\.com|datadome", current_url, re.I):
            return True
    except Exception:
        pass
    for scope in scopes:
        if id(scope) in seen:
            continue
        seen.add(id(scope))
        if scope is not page and scope is not main_frame:
            # CAPTCHA provider iframes often keep the word "reCAPTCHA" in
            # hidden frame text even when no challenge is shown. Only trust
            # frame text when its iframe is visibly rendered. Explicit visible
            # CAPTCHA selectors remain checked below.
            frame_element_method = getattr(scope, "frame_element", None)
            if callable(frame_element_method):
                try:
                    frame_element = frame_element_method(timeout=300)
                    if not frame_element.is_visible(timeout=300):
                        continue
                except Exception:
                    continue
        try:
            body = scope.locator("body").inner_text(timeout=700)
            body = body or ""
            # LMU's form leaves a visible status message reading
            # "Sicherheitsprüfung abgeschlossen" after its security check has
            # passed. Treat only unfinished verification messages as a gate.
            # Keep the positive markers intact so an actual CAPTCHA or pending
            # human check still blocks submission.
            body = re.sub(
                r"\b(?:sicherheitsprüfung|sicherheitsabfrage|security\s+(?:check|verification)|"
                r"human\s+verification)\s+(?:successfully\s+|erfolgreich\s+)?"
                r"(?:completed|complete|passed|abgeschlossen|bestanden)\b|"
                r"\b(?:completed|passed|abgeschlossen|bestanden)\s+"
                r"(?:security\s+(?:check|verification)|sicherheitsprüfung|sicherheitsabfrage)\b",
                " ", body, flags=re.I,
            )
            marker = (linkedin_text_rx if is_linkedin else text_rx).search(body)
            if marker:
                logger.info(
                    "Human-verification text detected on %s (marker=%r)",
                    host or "unknown host", marker.group(0),
                )
                return True
        except Exception:
            pass
        try:
            challenge = scope.locator(challenge_selectors)
            for index in range(min(challenge.count(), 8)):
                try:
                    if challenge.nth(index).is_visible(timeout=300):
                        return True
                except Exception:
                    try:
                        box = challenge.nth(index).bounding_box(timeout=300)
                        if box and box.get("width", 0) > 10 and box.get("height", 0) > 10:
                            return True
                    except Exception:
                        continue
        except Exception:
            pass
    return False


def _replace_template_cover_letter(scope, cover_text: str) -> int:
    """Overwrite or clear cover-letter textareas restored by an ATS account profile."""
    changed = 0
    expected = cover_text or ""

    def replace(field) -> bool:
        try:
            if not field.is_visible(timeout=250):
                return False
            if field.input_value(timeout=500) != expected:
                field.fill(expected, timeout=2500)
            logger.info(
                "Replaced a restored cover-letter field %s",
                "with the approved local template" if expected else "by clearing stale saved text",
            )
            return True
        except Exception:
            return False

    # Prefer the browser's accessibility association, then the visible label's
    # following textarea. Softgarden's account form uses a plain label and its
    # saved profile text, which may not expose usable textarea attributes.
    try:
        labelled = scope.get_by_label(_COVER_LETTER_LABEL)
        for index in range(min(labelled.count(), 5)):
            if replace(labelled.nth(index)):
                changed += 1
    except Exception:
        pass
    if changed:
        return changed
    try:
        label_nodes = scope.get_by_text(_COVER_LETTER_LABEL, exact=True)
        for index in range(min(label_nodes.count(), 8)):
            try:
                field = label_nodes.nth(index).locator("xpath=following::textarea[1]")
                if field.count() and replace(field):
                    changed += 1
            except Exception:
                continue
    except Exception:
        pass
    if changed:
        return changed

    try:
        fields = scope.locator("textarea")
        count = fields.count()
    except Exception:
        return changed
    label_script = r"""e => {
      const parts = [];
      for (const label of (e.labels || [])) parts.push(label.innerText || label.textContent || '');
      for (const id of (e.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean)) {
        const label = document.getElementById(id);
        if (label) parts.push(label.innerText || label.textContent || '');
      }
      for (const attr of ['aria-label', 'placeholder', 'name', 'id', 'title']) parts.push(e.getAttribute(attr) || '');
      let node = e;
      for (let depth = 0; depth < 4 && node && node.parentElement; depth++, node = node.parentElement) {
        const parent = node.parentElement;
        const siblings = [...parent.children];
        const preceding = siblings.slice(0, siblings.indexOf(node)).slice(-3);
        for (const sibling of preceding) if (!sibling.contains(e)) parts.push(sibling.innerText || sibling.textContent || '');
        for (const label of parent.querySelectorAll(':scope > label, :scope > legend')) {
          if (!label.contains(e)) parts.push(label.innerText || label.textContent || '');
        }
        const context = (parent.innerText || parent.textContent || '').replace(/\s+/g, ' ').trim();
        if (context.length <= 2600) parts.push(context);
        if (parts.some(part => /cover\s+letter|motivation\s+letter|letter\s+of\s+motivation|anschreiben|motivationsschreiben|bewerbungsschreiben/i.test(part))) break;
      }
      return parts.join(' ').replace(/\s+/g, ' ').trim().slice(0, 1200);
    }"""
    for index in range(count):
        try:
            field = fields.nth(index)
            if not field.is_visible(timeout=250):
                continue
            label = str(field.evaluate(label_script) or "")
            if not _COVER_LETTER_LABEL.search(label):
                continue
            changed += int(replace(field))
        except Exception as exc:
            logger.warning("Could not replace a restored cover-letter textarea (%s)", type(exc).__name__)
    return changed


def _is_xing_application_page(page) -> bool:
    """Recognize XING's embedded apply wizard even when its URL stays on the listing."""
    host = (urlsplit(getattr(page, "url", "") or "").hostname or "").casefold()
    if host != "xing.com" and not host.endswith(".xing.com"):
        return False
    path = urlsplit(getattr(page, "url", "") or "").path.casefold()
    if any(route in path for route in (
        "/jobs/apply", "/jobs/custom-apply", "/jobs/external-apply",
    )):
        return True
    try:
        body = page.locator("body").inner_text(timeout=700)
    except Exception:
        return False
    has_step = bool(re.search(
        r"\b(?:step\s+\d+\s+of\s+\d+|schritt\s+\d+\s+von\s+\d+)\b", body, re.I,
    ))
    has_wizard_heading = bool(re.search(
        r"your application for the role|your application|add your documents|"
        r"how can .{1,80} contact you|could you tell us a bit more about yourself|"
        r"ihre bewerbung|dokumente hinzufügen|wie kann .{1,80} sie kontaktieren",
        body,
        re.I,
    ))
    return has_step and has_wizard_heading


def _saved_login_return_url(host: str, current_job_url: str, login_origin_url: str) -> str:
    """Return XING to the selected job after its account login redirect."""
    normalized_host = str(host or "").casefold().removeprefix("www.")
    job_url = str(current_job_url or "")
    if normalized_host == "xing.com":
        try:
            parsed = urlsplit(job_url)
            job_host = (parsed.hostname or "").casefold().removeprefix("www.")
            if parsed.scheme in {"http", "https"} and job_host == "xing.com" and parsed.path.startswith("/jobs/"):
                return job_url
        except (TypeError, ValueError):
            pass
    return str(login_origin_url or "")


def _xing_phone_config(page, cfg: dict) -> dict:
    """Remove the German dial code when XING already selected +49 separately."""
    if not _is_xing_application_page(page):
        return cfg
    try:
        body = page.locator("body").inner_text(timeout=700)
    except Exception:
        return cfg
    if not re.search(r"Germany\s*\(\+49\)|Deutschland\s*\(\+49\)", body, re.I):
        return cfg
    profile = cfg.get("profile") or {}
    phone = str(profile.get("phone") or "").strip()
    if not re.match(r"^\+49(?:\s|[-(])", phone):
        return cfg
    local = re.sub(r"\D", "", re.sub(r"^\s*\+49", "", phone, flags=re.I))
    if local.startswith("0"):
        local = local[1:]
    if not local:
        return cfg
    copied = dict(cfg)
    copied_profile = dict(profile)
    copied_profile["phone"] = local
    copied["profile"] = copied_profile
    return copied


def _fill_xing_confirmed_local_phone(page, cfg: dict) -> int:
    """Replace XING's invalid international-prefixed autofill with the saved local number."""
    cfg = _xing_phone_config(page, cfg)
    profile = cfg.get("profile") or {}
    expected = str(profile.get("phone") or "").strip()
    expected_digits = re.sub(r"\D", "", expected)
    if not expected_digits:
        return 0
    local_digits = expected_digits
    if local_digits.startswith("0049"):
        local_digits = local_digits[4:]
    elif local_digits.startswith("49"):
        local_digits = local_digits[2:]
    if local_digits.startswith("0"):
        local_digits = local_digits[1:]
    if not local_digits:
        return 0
    try:
        body = page.locator("body").inner_text(timeout=700)
    except Exception:
        return 0
    if not re.search(r"Germany\s*\(\+49\)|Deutschland\s*\(\+49\)", body, re.I):
        return 0
    try:
        fields = page.locator(
            'input[type="tel"], input[name*="phone" i], input[id*="phone" i], '
            'input[autocomplete*="tel" i], input[placeholder*="phone" i], '
            'input[placeholder*="telefon" i], input[aria-label*="phone" i], '
            'input[aria-label*="telefon" i]'
        )
        for index in range(min(fields.count(), 8)):
            field = fields.nth(index)
            if not field.is_visible(timeout=300):
                continue
            try:
                current = str(field.input_value(timeout=500) or "").strip()
            except Exception:
                current = ""
            if re.sub(r"\D", "", current) == local_digits:
                return 0
            # The dial code is already selected separately, so a prefilled +49 or
            # national trunk prefix is the specific invalid pattern to correct.
            if current and not re.match(r"^\s*(?:\+49|0)", current):
                continue
            field.fill(local_digits, timeout=2500)
            try:
                field.press("Tab", timeout=1000)
            except Exception:
                pass
            try:
                after = str(field.input_value(timeout=500) or "")
                maximum = field.get_attribute("maxlength")
                after_digits = re.sub(r"\D", "", after)
                logger.info(
                    "Checked XING phone normalization (expected_digits=%d, maxlength=%s, resulting_digits=%d, exact_local=%s)",
                    len(local_digits), maximum or "unset", len(after_digits),
                    after_digits == local_digits,
                )
                validation = page.locator("body").inner_text(timeout=700)
                if len(after_digits) < len(local_digits) or re.search(
                    r"(?:check|valid|enter).{0,35}(?:phone|number)|(?:phone|number).{0,35}(?:invalid|again|required)",
                    validation, re.I,
                ):
                    _save_application_checkpoint(page, None, "xing_phone_validation_after_fill")
            except Exception:
                pass
            logger.info("Replaced XING's invalid prefilled phone with the confirmed local-format number")
            return 1
    except Exception as exc:
        logger.info("Could not correct XING's prefilled phone (%s)", type(exc).__name__)
    return 0


def _fill_xing_residence_country(page, cfg: dict) -> int:
    """Select the confirmed residence country on XING's custom application wizard.

    XING renders this question as a custom dropdown whose accessible label is not
    consistently associated with its control. The generic answer mapper therefore
    left the required selector empty. Keep this handler narrowly scoped to the
    explicit residence question and the confirmed country in the local profile.
    """
    if not _is_xing_application_page(page):
        return 0
    country = str((cfg.get("profile") or {}).get("country") or "").strip()
    if not country:
        return 0
    question = re.compile(
        r"^(?:which|what) country do you live in\??$|^country where you live$", re.I,
    )
    try:
        body = page.locator("body").inner_text(timeout=900)
    except Exception:
        return 0
    if not any(question.fullmatch(" ".join(line.split())) for line in body.splitlines()):
        return 0

    # Prefer a directly label-associated control, which also works for native
    # selects. Never use this answer for nationality or work-authorization fields.
    label = page.get_by_label(question)
    try:
        for index in range(min(label.count(), 4)):
            control = label.nth(index)
            if not control.is_visible(timeout=250):
                continue
            try:
                control.select_option(label=country, timeout=1200)
                return 1
            except Exception:
                pass
            try:
                control.click(timeout=1200)
                break
            except Exception:
                continue
    except Exception:
        pass

    # Accessible comboboxes are the next safest route.
    try:
        controls = page.get_by_role("combobox", name=question)
        for index in range(min(controls.count(), 4)):
            control = controls.nth(index)
            if not control.is_visible(timeout=250):
                continue
            try:
                control.select_option(label=country, timeout=1200)
                return 1
            except Exception:
                control.click(timeout=1200)
                break
    except Exception:
        pass

    # XING's current wizard presents a visible "Please select" button. Only use
    # it when it is the sole such control on a page showing the exact question.
    try:
        placeholders = page.get_by_role("button", name=re.compile(r"^please select$", re.I))
        if placeholders.count() == 1 and placeholders.is_visible(timeout=250):
            trigger = placeholders
        else:
            # Some XING builds expose the custom select as a generic element
            # instead of a button/combobox in the accessibility tree.
            placeholders = page.get_by_text(re.compile(r"^please select$", re.I), exact=True)
            if placeholders.count() != 1 or not placeholders.is_visible(timeout=250):
                return 0
            trigger = placeholders
        trigger.click(timeout=1200)
        aliases = {country.casefold()}
        if country.casefold() == "germany":
            aliases.add("deutschland")
        options = page.get_by_role(
            "option", name=re.compile(r"^(?:" + "|".join(re.escape(x) for x in aliases) + r")$", re.I),
        )
        if options.count() == 1 and options.is_visible(timeout=400):
            options.click(timeout=1500)
            return 1
        # Some XING builds expose menu items as buttons instead of option roles.
        choices = page.get_by_role(
            "button", name=re.compile(r"^(?:" + "|".join(re.escape(x) for x in aliases) + r")$", re.I),
        )
        if choices.count() == 1 and choices.is_visible(timeout=400):
            choices.click(timeout=1500)
            return 1
    except Exception as exc:
        logger.debug("Could not select XING residence country (%s)", type(exc).__name__)
    return 0


def _xing_step_has_validation_blocker(body_text: str) -> bool:
    """Detect explicit XING validation errors without matching field hints.

    XING's country dropdown always displays the helper text "Please select"
    above the selected value. Treating that phrase as a blocking error stopped
    the wizard even when Germany was already selected and Continue was ready.
    """
    return bool(re.search(
        r"you can only upload|please (?:enter|upload)\b|please select (?:an? option|a value)\b|"
        r"\b(?:is|are) required\b|\brequired field\b|"
        r"bitte (?:geben sie|wählen sie|laden sie).{0,80}erforderlich|"
        r"\berforderlich\b|\bungültig\b|\binvalid\b",
        str(body_text or ""), re.I,
    ))


def _first_visible_match(locator, *, limit: int = 12):
    """Return a visible match even when a hidden duplicate appears first."""
    try:
        count = min(locator.count(), limit)
    except Exception:
        return None
    for index in range(count):
        try:
            # Prefer nth when available. Lightweight wrappers may expose only
            # `.first`, while others expose only count()/nth().
            nth = getattr(locator, "nth", None)
            candidate = nth(index) if callable(nth) else locator.first
            if candidate.is_visible(timeout=500):
                return candidate
        except Exception:
            continue
    return None


def _complete_xing_document_picker(page, file_path, document_label: str) -> bool:
    """Choose the exact saved CV/letter in XING's document picker dialog."""
    try:
        expected = "CV" if re.search(r"\b(?:cv|lebenslauf)\b", document_label, re.I) else "cover letter"
        picker_heading = page.get_by_role(
            "heading", name=re.compile(rf"^select your {expected}$", re.I),
        ).last
        if not picker_heading.count() or not picker_heading.is_visible(timeout=500):
            return False
        dialog = page.get_by_role("dialog").last
        if not dialog.count() or not dialog.is_visible(timeout=500):
            return False

        filename = Path(file_path).name
        # XING's saved-document picker renders uploaded names in uppercase on
        # some profiles (for example, a custom-named resume file). Keep the match
        # exact apart from case so we select the confirmed file instead of
        # retrying an upload that the account already has.
        saved_file = dialog.get_by_text(
            re.compile(r"^\s*" + re.escape(filename) + r"\s*$", re.I),
        ).last
        add_button = dialog.get_by_role("button", name=re.compile(r"^add document$", re.I)).last
        if not add_button.count() or not add_button.is_visible(timeout=500):
            return False
        if saved_file.count():
            if not add_button.is_enabled():
                saved_file.click(timeout=3000)
        else:
            # Some XING profiles have no saved cover letter. Use the explicit
            # upload control instead of guessing a different document.
            upload_button = dialog.get_by_role(
                "button", name=re.compile(r"^upload file$", re.I),
            ).last
            if not upload_button.count() or not upload_button.is_visible(timeout=500):
                return False
            with page.expect_file_chooser(timeout=5000) as chooser:
                upload_button.click(timeout=3000)
            chooser.value.set_files(str(file_path), timeout=5000)
            page.wait_for_timeout(700)
        if not add_button.is_enabled():
            return False
        add_button.click(timeout=5000)
        page.wait_for_timeout(700)
        return True
    except Exception as exc:
        logger.debug("Could not confirm XING document picker (%s)", type(exc).__name__)
        return False


def _upload_xing_application_documents(page, cv_path, cover_path) -> int:
    """Upload the CV and tailored letter from XING's explicit document slots."""
    if not _is_xing_application_page(page):
        return 0
    uploaded = 0
    # Match only dedicated document headings. XING's helper text says a CV
    # may be followed by a cover letter, but it is not itself a cover-letter
    # upload slot; a loose text match used to attach the letter to Upload CV.
    fields = (
        (r"^\s*(?:Your CV|Lebenslauf)\s*$", cv_path),
        (r"^\s*(?:Your cover letter|Anschreiben)\s*$", cover_path),
    )
    for label, file_path in fields:
        if not file_path or not Path(file_path).is_file():
            continue
        try:
            heading = page.get_by_text(re.compile(label, re.I)).first
            if not heading.count():
                logger.info("XING document slot heading was not found: %s", label)
                continue
            add_button = heading.locator(
                "xpath=following::button[contains(translate(normalize-space(.), "
                "'ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÜ', 'abcdefghijklmnopqrstuvwxyzäöü'), "
                "'add new document')][1]"
            )
            if not add_button.count() or not add_button.is_visible(timeout=500):
                logger.info("XING document slot has no visible add control: %s", label)
                continue
            try:
                with page.expect_file_chooser(timeout=2500) as chooser:
                    add_button.click(timeout=2500)
                chooser.value.set_files(str(file_path), timeout=5000)
                uploaded += 1
                page.wait_for_timeout(700)
                logger.info("Uploaded confirmed XING document to %s slot", "CV" if "cv" in label.casefold() else "cover letter")
            except Exception:
                # XING can open an in-page picker with saved documents instead
                # of a native file chooser. Select only the exact file supplied
                # by this application run, then confirm the picker.
                if _complete_xing_document_picker(page, file_path, label):
                    uploaded += 1
                    logger.info("Selected confirmed document in XING's saved-document picker")
                else:
                    # Some UI versions reveal a hidden input. The surrounding
                    # CV/cover-letter heading must identify the slot before we
                    # use it, so a generic upload control is never guessed.
                    file_inputs = page.locator("input[type=file]")
                    input_count = min(file_inputs.count(), 8)
                    target_index = None
                    expected_heading = "your cv" if "cv" in label.casefold() else "your cover letter"
                    for input_index in range(input_count):
                        candidate = file_inputs.nth(input_index)
                        try:
                            associated = candidate.evaluate("""el => {
                              const norm=s=>(s||'').replace(/\\s+/g,' ').trim().toLowerCase();
                              for(let p=el.parentElement, i=0; p && i<8; p=p.parentElement, i++) {
                                const text=norm(p.innerText || p.textContent);
                                if(text.length < 1600 && text.includes('add new document')) return text;
                              }
                              return '';
                            }""") or ""
                            if expected_heading in str(associated).casefold():
                                target_index = input_index
                                break
                        except Exception:
                            continue
                    if target_index is None and input_count == 1:
                        target_index = 0
                    if target_index is not None:
                        try:
                            target_input = file_inputs.nth(target_index)
                            target_input.set_input_files(str(file_path), timeout=5000)
                            page.wait_for_timeout(700)
                            attached = target_input.evaluate(
                                "el => Array.from(el.files || []).some(f => f.name.toLowerCase() === "
                                + json.dumps(Path(file_path).name.casefold()) + ")"
                            )
                            if attached:
                                uploaded += 1
                                logger.info("Uploaded confirmed XING document through its labeled file input")
                            else:
                                logger.warning("XING file input did not retain the selected document")
                        except Exception as exc:
                            logger.info("Labeled XING file input could not be used (%s)", type(exc).__name__)
                    else:
                        logger.info("No uniquely labeled XING file input found for %s", label)
        except Exception as exc:
            logger.debug("Could not fill XING document slot (%s)", type(exc).__name__)
    return uploaded


def _salary_value_for_form(label: str) -> str:
    """Translate the confirmed EUR gross monthly target to the asked period."""
    normalized = str(label or "").casefold()
    if not re.search(r"salary|compensation|pay|gehalt", normalized):
        return ""
    if re.search(r"net(?:to)?", normalized):
        return ""
    try:
        import json
        confirmed = json.loads((PROJECT_ROOT / "user_confirmed_profile.json").read_text(encoding="utf-8"))
        salary = confirmed.get("salary_expectation") or {}
        if (
            str(salary.get("currency", "")).upper() != "EUR"
            or str(salary.get("gross_or_net", "")).casefold() != "gross"
        ):
            return ""
        amount = float(salary.get("amount"))
        period = str(salary.get("period", "")).casefold()
    except (OSError, ValueError, TypeError):
        return ""
    asks_annual = bool(re.search(
        r"annual|annually|yearly|per\s+annum|per\s+year|/\s*(?:yr|year|jahr)|"
        r"pro\s+jahr|jahresgehalt|jahresvergütung|jahresverguetung|"
        r"jahresbrutto|gesamtjahresbrutto|jährlich|jaehrlich|p\.?\s*a\.?",
        normalized,
    ))
    asks_monthly = bool(re.search(
        r"monthly|per\s+month|/\s*(?:mo|month)|pro\s+monat|monatlich",
        normalized,
    ))
    if asks_annual and period in {"month", "monthly"}:
        amount *= 12
    elif asks_monthly and period in {"year", "annual", "yearly"}:
        amount /= 12
    elif asks_annual and period in {"year", "annual", "yearly"}:
        pass
    elif asks_monthly and period in {"month", "monthly"}:
        pass
    elif period not in {"month", "monthly", "year", "annual", "yearly"}:
        return ""
    return str(int(round(amount)))


def _fill_personio_requested_documents(scope, cfg: dict, cover_path) -> int:
    """Use Personio's Other slot only for documents its form explicitly requests."""
    try:
        text = scope.locator('body').inner_text(timeout=1000)
        request = re.search(r"(?:please upload|bitte laden).{0,300}", text, re.I | re.S)
        if not request:
            return 0
        instructions = request.group(0)
        requested = []
        if cover_path and re.search(r"cover letter|anschreiben|motivationsschreiben", instructions, re.I):
            path = Path(cover_path)
            requested.append(path.with_suffix('.pdf') if path.with_suffix('.pdf').is_file() else path)
        documents = cfg.get('documents') or {}
        for key, pattern in (
            ('certificate', r'certificates?|zeugnisse?|zertifikate?'),
            ('transcript', r'transcript|noten[üu]bersicht'),
        ):
            if documents.get(key) and re.search(pattern, instructions, re.I):
                requested.append(Path(documents[key]))
        requested = [p for p in requested if p.is_file()]
        if not requested:
            return 0
        # Personio often renders one non-multiple input per file, with an
        # adjacent "Add file" button. Other implementations expose a single
        # multiple input. Support both while keeping uploads inside Other.
        all_controls = scope.locator('input[type=file]')
        other_controls = []
        for index in range(min(all_controls.count(), 24)):
            control = all_controls.nth(index)
            try:
                identity = ' '.join(str(control.get_attribute(k) or '') for k in ('id', 'name', 'aria-label'))
                if re.search(r'\bother\b|\bsonstige', identity, re.I):
                    control.evaluate("el => el.setAttribute('data-codex-personio-other-file', 'true')")
                    control.evaluate("""el => {
                      for (let node = el.parentElement, depth = 0; node && depth < 8; node = node.parentElement, depth++) {
                        const text = (node.innerText || '').replace(/\\s+/g, ' ').trim();
                        if (/\\bother\\b/i.test(text) && !/\\bCV\\b/i.test(text) && /add file/i.test(text)
                            && node.querySelectorAll('input[type=file]').length <= 4) {
                          node.setAttribute('data-codex-personio-other-slot', 'true');
                          return;
                        }
                      }
                    }""")
                    other_controls.append(control)
                    continue
                marked = control.evaluate("""el => {
                  for (let node = el.parentElement, depth = 0; node && depth < 8; node = node.parentElement, depth++) {
                    const text = (node.innerText || '').replace(/\\s+/g, ' ').trim();
                    if (/\\bother\\b/i.test(text) && !/\\bCV\\b/i.test(text) && /add file/i.test(text)
                        && node.querySelectorAll('input[type=file]').length <= 4) {
                      node.setAttribute('data-codex-personio-other-slot', 'true');
                      return true;
                    }
                  }
                  return false;
                }""")
                if marked:
                    control.evaluate("el => el.setAttribute('data-codex-personio-other-file', 'true')")
                    other_controls.append(control)
            except Exception:
                continue
        pending = [p for p in requested if p.name.casefold() not in text.casefold()]
        if not pending or not other_controls:
            return 0
        if any(bool(control.evaluate('el => el.multiple')) for control in other_controls):
            control = next(control for control in other_controls if bool(control.evaluate('el => el.multiple')))
            existing = control.evaluate('el => [...(el.files||[])].map(f=>f.name.toLowerCase())')
            pending = [p for p in pending if p.name.casefold() not in existing]
            if not pending:
                return 0
            control.set_input_files([str(p) for p in pending], timeout=5000)
            names = control.evaluate('el => [...(el.files||[])].map(f=>f.name)')
            refreshed = scope.locator('body').inner_text(timeout=1000)
            return sum(p.name in names or p.name.casefold() in refreshed.casefold() for p in pending)

        uploaded = 0
        for path in pending:
            # Re-query after each upload because clicking Add file inserts a
            # fresh native input in some Personio forms.
            for _ in range(4):
                controls = scope.locator('input[type=file][data-codex-personio-other-file="true"]')
                target = None
                for index in range(min(controls.count(), 8)):
                    candidate = controls.nth(index)
                    try:
                        names = candidate.evaluate('el => [...(el.files||[])].map(f=>f.name.toLowerCase())')
                        if path.name.casefold() in names:
                            target = candidate
                            break
                        if not names:
                            target = candidate
                            break
                    except Exception:
                        continue
                if target is None:
                    section = scope.locator('[data-codex-personio-other-slot="true"]').first
                    if not section.count():
                        break
                    section.locator('input[type=file]').evaluate_all(
                        "els => els.forEach(el => el.setAttribute('data-codex-personio-other-file', 'true'))"
                    )
                    add = section.get_by_role('button', name=re.compile(r'^\s*add file\s*$', re.I)).first
                    if not add.count():
                        add = section.locator('button, [role=button]').filter(has_text=re.compile(r'^\s*add file\s*$', re.I)).first
                    if not add.count():
                        break
                    before_count = section.locator('input[type=file]').count()
                    add.click(timeout=3000)
                    try:
                        scope.wait_for_timeout(350 if before_count else 150)
                    except Exception:
                        pass
                    section.locator('input[type=file]').evaluate_all(
                        "els => els.forEach(el => el.setAttribute('data-codex-personio-other-file', 'true'))"
                    )
                    continue
                current = target.evaluate('el => [...(el.files||[])].map(f=>f.name.toLowerCase())')
                if path.name.casefold() in current:
                    uploaded += 1
                    break
                try:
                    target.set_input_files(str(path), timeout=5000)
                except Exception:
                    break
                names = target.evaluate('el => [...(el.files||[])].map(f=>f.name)')
                refreshed = scope.locator('body').inner_text(timeout=1000)
                if path.name in names or path.name.casefold() in refreshed.casefold():
                    uploaded += 1
                    break
                # No file accepted. Add a separate Other slot only when the
                # matching section itself exposes the explicit control.
                section = scope.locator('[data-codex-personio-other-slot="true"]').first
                add = section.get_by_role('button', name=re.compile(r'^\s*add file\s*$', re.I)).first
                if not add.count():
                    add = section.locator('button, [role=button]').filter(has_text=re.compile(r'^\s*add file\s*$', re.I)).first
                if not add.count():
                    break
                add.click(timeout=3000)
                try:
                    scope.wait_for_timeout(350)
                except Exception:
                    pass
        return uploaded
    except Exception as exc:
        logger.info('Personio requested-document upload did not complete (%s)', type(exc).__name__)
    return 0


def _fill_stellenpakete_confirmed_fields(page, cfg: dict, cv_path, cover_path, job: dict) -> int:
    """Fill the observed Stellenpakete application form from confirmed facts only."""
    host = (urlsplit(str(getattr(page, "url", "") or "")).hostname or "").casefold()
    if not (host == "stellenpakete.de" or host.endswith(".stellenpakete.de")):
        return 0
    profile = cfg.get("profile") or {}
    try:
        body = page.locator("body").inner_text(timeout=1000)
    except Exception:
        return 0
    expected_title = str((job or {}).get("title") or "").strip()
    expected_company = str((job or {}).get("company") or "").strip()
    if (
        not expected_title or not expected_company
        or not _xing_context_matches_job(body, expected_title, expected_company)
        or not re.search(r"bewerbungsunterlagen hochladen\s*\(pdf\)", body, re.I)
    ):
        return 0
    if isinstance(job, dict):
        job["_job_agent_stellenpakete_form_verified"] = True

    values = (
        ('input[placeholder*="Vorname" i]:visible, input[name*="first" i]:visible', profile.get("first_name")),
        ('input[placeholder*="Nachname" i]:visible, input[name*="last" i]:visible', profile.get("last_name")),
        ('input[placeholder*="E-Mail" i]:visible, input[type="email"]:visible', profile.get("email")),
        ('input[placeholder*="Telefonnummer" i]:visible, input[type="tel"]:visible', profile.get("phone")),
    )
    changed = 0
    for selector, raw_value in values:
        value = str(raw_value or "").strip()
        if not value:
            continue
        try:
            controls = page.locator(selector)
            for index in range(min(controls.count(), 4)):
                control = controls.nth(index)
                if not control.is_visible(timeout=250):
                    continue
                current = str(control.input_value(timeout=500) or "").strip()
                if current == value:
                    continue
                control.fill(value, timeout=2500)
                if str(control.input_value(timeout=500) or "").strip() == value:
                    changed += 1
        except Exception:
            continue

    salutation = str(profile.get("salutation") or "").strip()
    if salutation:
        try:
            radios = page.locator('input[type="radio"]')
            for index in range(min(radios.count(), 12)):
                radio = radios.nth(index)
                labels = radio.evaluate("el => [...(el.labels||[])].map(x => (x.innerText||x.textContent||'').trim())") or []
                if any(str(label).strip().casefold() == salutation.casefold() for label in labels):
                    if not radio.is_checked():
                        radio.check(timeout=2500, force=True)
                    if radio.is_checked():
                        changed += 1
                    break
        except Exception:
            pass

    cv_path = Path(cv_path) if cv_path else None
    if cv_path and cv_path.is_file() and _ensure_explicit_cv_upload(page, cv_path):
        changed += 1

    # The observed form offers a PDF-only multi-upload for additional files.
    # Attach the generated cover letter there when it fits the site's limits.
    cover_path = Path(cover_path) if cover_path else None
    if cover_path and cover_path.is_file() and cover_path.suffix.casefold() == ".pdf":
        try:
            size_ok = cover_path.stat().st_size <= 3 * 1024 * 1024
            combined_ok = size_ok and (not cv_path or not cv_path.is_file() or cv_path.stat().st_size + cover_path.stat().st_size <= 10 * 1024 * 1024)
            has_additional_slot = bool(re.search(r"zus.{0,20}dokumente|additional documents", body, re.I))
            uploads = page.locator('input[type="file"]')
            for index in range(min(uploads.count(), 12)):
                upload = uploads.nth(index)
                if not has_additional_slot:
                    continue
                if not bool(upload.evaluate("el => el.multiple")) or not combined_ok:
                    continue
                current_names = upload.evaluate("el => [...(el.files||[])].map(f=>f.name)") or []
                if cover_path.name in current_names:
                    break
                upload.set_input_files([str(cover_path)], timeout=5000)
                names = upload.evaluate("el => [...(el.files||[])].map(f=>f.name)") or []
                after_text = page.locator("body").inner_text(timeout=800)
                if cover_path.name in names or cover_path.name.casefold() in after_text.casefold():
                    changed += 1
                    logger.info("Attached the generated cover letter to the explicit Stellenpakete additional-documents upload")
                break
        except Exception as exc:
            logger.info("Stellenpakete additional-document upload did not complete (%s)", type(exc).__name__)

    if changed:
        logger.info("Filled %d confirmed field or document item(s) on the verified Stellenpakete job form", changed)
    return changed


def _fill_ferchau_confirmed_fields(
    page, cfg: dict, cv_path: str | Path | None = None, job: dict | None = None,
) -> int:
    """Repair FERCHAU's embedded form from explicitly confirmed contact facts."""
    host = (urlsplit(str(getattr(page, "url", "") or "")).hostname or "").casefold()
    if host != "recruiting.ferchau.com":
        return 0
    profile = cfg.get("profile") or {}
    # Use the ASCII portion of this label so the presence check survives
    # legacy source files with lossy encodings for the German sharp-s.
    required_labels = ("Hausnummer", "Postleitzahl", "Stadt", "Land")
    try:
        body = page.locator("body").inner_text(timeout=800)
    except Exception:
        return 0
    if not all(label.casefold() in body.casefold() for label in required_labels):
        return 0
    fields = page.locator('input:not([type="hidden"]):not([type="file"]), textarea, select')
    changed = 0
    for index in range(min(fields.count(), 60)):
        field = fields.nth(index)
        try:
            if not field.is_visible(timeout=150):
                continue
            meta = field.evaluate("""el => {
              const labels=[...(el.labels||[])].map(x=>x.innerText||'').join(' ');
              const bits=[labels,el.getAttribute('aria-label'),el.getAttribute('name'),el.id,
                el.getAttribute('placeholder'),el.getAttribute('autocomplete')];
              const contexts=[]; let n=el.parentElement;
              for(let i=0;i<3&&n;i++,n=n.parentElement) {
                const t=(n.innerText||'').replace(/\\s+/g,' ').trim();
                if(t && t.length<180) contexts.push(t);
              }
              return {type:(el.type||el.tagName).toLowerCase(),text:bits.filter(Boolean).join(' ').toLowerCase(),contexts};
            }""")
            identity = str(meta.get("text") or "")
            contexts = [str(item).casefold() for item in (meta.get("contexts") or [])]
            context = next((item for item in contexts if sum(bool(re.search(pattern, item)) for pattern in (
                r"e-?mail|mailadresse", r"telefon|phone|mobil", r"straße|strasse|street|hausnummer",
                r"postleitzahl|\bplz\b|zip code|postal", r"\bstadt\b|\bcity\b|wohnort", r"\bland\b|\bcountry\b",
                r"anrede|salutation|title", r"wie bist du auf uns aufmerksam|how did you hear|quelle|source",
            )) == 1), "")
            kind = str(meta.get("type") or "")
            identity = f"{identity} {context}"
            value = ""
            if kind == "email" or re.search(r"e-?mail|mailadresse", identity):
                value = str(profile.get("email") or "")
            elif kind == "tel" or re.search(r"telefon|phone|mobil", identity):
                value = re.sub(r"\s+", "", str(profile.get("phone") or ""))
            elif re.search(r"straße|strasse|street|hausnummer", identity):
                value = " ".join(filter(None, (str(profile.get("street") or ""), str(profile.get("house_number") or ""))))
            elif re.search(r"postleitzahl|\bplz\b|zip code|postal", identity):
                value = str(profile.get("postal_code") or profile.get("zip_code") or "")
            elif re.search(r"\bstadt\b|\bcity\b|wohnort", identity):
                value = str(profile.get("city") or "")
            elif re.search(r"anrede|salutation|title", identity):
                value = str(profile.get("salutation") or "")
            elif re.search(r"wie bist du auf uns aufmerksam|how did you hear|quelle|source", identity):
                # Do not type a source into FERCHAU's required custom select.
                # It accepts only a selected menu option, not free text.
                value = ""
            elif re.search(r"\bland\b|\bcountry", identity) and kind != "select-one":
                country = str(profile.get("country") or "")
                value = "Deutschland" if country.casefold() in {"germany", "deutschland"} else country
            if kind == "select-one" and value:
                try:
                    options = field.locator("option").all_inner_texts()
                    selected = next((str(o).strip() for o in options if str(o).strip().casefold() == value.casefold()), "")
                    if selected and str(field.input_value(timeout=300) or "").strip() != selected:
                        field.select_option(label=selected, timeout=1200)
                        changed += 1
                except Exception:
                    pass
                continue
            if not value:
                if kind == "select-one" and re.search(r"\bland\b|\bcountry\b", identity):
                    options = field.locator("option").all_inner_texts()
                    selected = next((str(o).strip() for o in options if re.search(r"^(?:Deutschland|Germany)$", str(o).strip(), re.I)), "")
                    if selected:
                        current = str(field.input_value(timeout=300) or "").strip()
                        if current != selected:
                            field.select_option(label=selected, timeout=1200)
                            changed += 1
                continue
            if not value:
                continue
            current = str(field.input_value(timeout=300) or "").strip()
            if current != value:
                field.fill(value, timeout=1400)
            actual = str(field.input_value(timeout=300) or "").strip()
            if actual == value and current != value:
                changed += 1
            if actual == value and re.search(
                r"anrede|salutation|\bland\b|\bcountry|wie bist du auf uns aufmerksam|how did you hear|quelle|source",
                identity,
            ):
                has_error = any(re.search(r"bitte fügen sie hier einen wert ein|please enter a value", item, re.I) for item in contexts)
                if current != value or has_error:
                    try:
                        options = page.locator(".form__selectbox-option")
                        selected = False
                        for option_index in range(min(options.count(), 30)):
                            option = options.nth(option_index)
                            option_text = re.sub(r"\s+", " ", option.inner_text(timeout=250)).strip()
                            if option_text.casefold() == value.casefold() and option.is_visible(timeout=150):
                                option.click(timeout=1000)
                                selected = True
                                break
                        if not selected:
                            field.press("ArrowDown", timeout=500)
                            field.press("Enter", timeout=500)
                    except Exception:
                        pass
        except Exception:
            continue
    # FERCHAU's three mandatory picklists use a custom dropdown. Two are not
    # represented by visible input/select controls, so handle them by their
    # exact labels and choose only confirmed values.
    country = str(profile.get("country") or "")
    country_value = "Deutschland" if country.casefold() in {"germany", "deutschland"} else country
    source_value = str(
        (job or {}).get("platform") or (job or {}).get("source")
        or profile.get("application_source") or ""
    ).strip()
    source_value = {
        "linkedin": "LinkedIn", "xing": "XING", "stepstone": "StepStone",
        "indeed": "Indeed", "glassdoor": "Glassdoor",
    }.get(source_value.casefold(), source_value)
    for label_pattern, value in (
        (r"anrede", str(profile.get("salutation") or "")),
        (r"\bland\b", country_value),
        (r"wie bist du auf uns aufmerksam geworden", source_value),
    ):
        if not value:
            continue
        try:
            container = page.locator(".cxsFieldContainer").filter(has_text=re.compile(label_pattern, re.I)).first
            if not container.count():
                continue
            before = container.inner_text(timeout=300)
            has_error = bool(re.search(r"bitte fügen sie hier einen wert ein|please enter a value", before, re.I))
            backing = container.locator("select.cxsSelectField").first
            selected_value = ""
            choice_value = value
            try:
                if backing.count():
                    selected_value = str(backing.input_value(timeout=250) or "").strip()
            except Exception:
                pass
            # FERCHAU renders Anrede as a custom dropdown backed by a hidden
            # native select. Choose the confirmed option through that select
            # first, so the visible control and its submitted value stay in sync.
            if label_pattern == r"anrede" and backing.count():
                try:
                    option_data = backing.locator("option").evaluate_all(
                        "els => els.map(el => ({label:(el.innerText||'').trim(), value:el.value}))"
                    )
                    desired = next(
                        (item for item in option_data if str(item.get("label", "")).casefold() == value.casefold()),
                        None,
                    )
                    if desired and selected_value.casefold() != str(desired.get("value", "")).casefold():
                        backing.evaluate("""(el, target) => {
                          el.value = target;
                          el.dispatchEvent(new Event('input', {bubbles:true}));
                          el.dispatchEvent(new Event('change', {bubbles:true}));
                        }""", str(desired.get("value", "")))
                        selected_value = str(backing.input_value(timeout=300) or "").strip()
                        if selected_value.casefold() == str(desired.get("value", "")).casefold():
                            changed += 1
                except Exception as exc:
                    logger.info("FERCHAU salutation dropdown could not select the confirmed value (%s)", type(exc).__name__)
            if label_pattern == r"wie bist du auf uns aufmerksam geworden":
                # Keep only the source we actually know. Options are resolved
                # after opening this specific dropdown, never from unrelated
                # hidden menus elsewhere on the form.
                choice_value = source_value
                logger.info("FERCHAU referral mapping started (confirmed_source=%r, container=%s, backing_selects=%d)",
                            choice_value, before[:180], backing.count())
            # These FERCHAU custom dropdowns keep a backing native select.
            # Use that select's exact option label/value when available. The
            # previous input + ArrowDown fallback could select the first
            # country (Austria) while leaving the required referral field blank.
            if label_pattern == r"\bland\b" and backing.count():
                try:
                    option_data = backing.locator("option").evaluate_all(
                        "els => els.map(el => ({label:(el.innerText||'').trim(), value:el.value}))"
                    )
                    wanted_option = next(
                        (item for item in option_data
                         if str(item.get("label", "")).strip().casefold() == choice_value.casefold()),
                        None,
                    )
                    if wanted_option is None and label_pattern == r"\bland\b":
                        wanted_option = next(
                            (item for item in option_data
                             if re.fullmatch(r"(?:Deutschland|Germany)", str(item.get("label", "")).strip(), re.I)),
                            None,
                        )
                    if wanted_option is None and label_pattern == r"wie bist du auf uns aufmerksam geworden":
                        online_category = re.compile(
                            r"^(?:online|internet|jobbörse|jobportal|stellenanzeige|social media)$", re.I,
                        )
                        wanted_option = next(
                            (item for item in option_data
                             if online_category.fullmatch(str(item.get("label", "")).strip())),
                            None,
                        )
                    if wanted_option:
                        wanted_label = str(wanted_option.get("label", "")).strip()
                        wanted_value = str(wanted_option.get("value", ""))
                        selected_label = str(backing.evaluate(
                            "el => el.selectedOptions[0]?.textContent || ''"
                        ) or "").strip()
                        if selected_label.casefold() != wanted_label.casefold():
                            try:
                                backing.select_option(value=wanted_value, timeout=1500)
                            except Exception:
                                # The native backing select is intentionally
                                # hidden by FERCHAU's custom widget. Set its
                                # exact value and emit the same events the
                                # widget listens for.
                                backing.evaluate("""(el, target) => {
                                  el.value = target;
                                  el.dispatchEvent(new Event('input', {bubbles:true}));
                                  el.dispatchEvent(new Event('change', {bubbles:true}));
                                }""", wanted_value)
                            selected_label = str(backing.evaluate(
                                "el => el.selectedOptions[0]?.textContent || ''"
                            ) or "").strip()
                        if selected_label.casefold() == wanted_label.casefold():
                            if label_pattern == r"\bland\b":
                                changed += 1
                                logger.info("Selected confirmed FERCHAU country value: %s", wanted_label)
                                continue
                        else:
                            logger.warning("FERCHAU country dropdown did not retain selected value %s", wanted_label)
                except Exception as exc:
                    logger.info("FERCHAU dropdown option mapping failed (%s)", type(exc).__name__)
            needs_selection = has_error or (
                bool(backing.count()) and selected_value.casefold() != choice_value.casefold()
            ) or choice_value.casefold() not in before.casefold()
            if label_pattern == r"wie bist du auf uns aufmerksam geworden":
                # Text in an input or a hidden option is not a committed
                # custom-select value. Reopen the menu on every fill pass
                # until a visible option click clears the validation error.
                needs_selection = True
            visible_inputs = container.locator('input:not([type="hidden"]):not([type="file"])')
            input_field = None
            for input_index in range(min(visible_inputs.count(), 3)):
                candidate = visible_inputs.nth(input_index)
                if candidate.is_visible(timeout=150):
                    input_field = candidate
                    break
            if label_pattern == r"wie bist du auf uns aufmerksam geworden":
                logger.info("FERCHAU referral control state (input=%s, options=%d, menu_needed=%s)",
                            input_field is not None,
                            page.locator(".form__selectbox-option, [role=option]").count(),
                            needs_selection)
            if input_field is not None and label_pattern not in {
                r"\bland\b", r"wie bist du auf uns aufmerksam geworden",
            }:
                current = str(input_field.input_value(timeout=300) or "").strip()
                if current != choice_value:
                    input_field.fill(choice_value, timeout=1400)
                if current != choice_value or needs_selection:
                    try:
                        input_field.press("ArrowDown", timeout=500)
                        input_field.press("Enter", timeout=500)
                    except Exception:
                        pass
            elif input_field is not None and label_pattern == r"wie bist du auf uns aufmerksam geworden":
                # Focus the actual visible custom dropdown. Clicking a hidden
                # backing select leaves FERCHAU's required-field validator in
                # its unselected state even when the native value changed.
                if needs_selection:
                    input_field.click(timeout=1000)
                    page.wait_for_timeout(200)
            else:
                picker = container.locator(".form__selectbox, [role=combobox], .cxsSelectField").first
                if picker.count() and picker.is_visible(timeout=150) and needs_selection:
                    picker.click(timeout=1000)
            if needs_selection:
                selected = False
                desired_labels = [choice_value] if choice_value else []
                if label_pattern == r"wie bist du auf uns aufmerksam geworden":
                    desired_labels.extend(("Online", "Internet", "Jobbörse", "Jobportal", "Stellenanzeige", "Social Media"))
                option_scopes = [container]
                try:
                    option_scopes.extend([page, *(frame for frame in page.frames if frame != page.main_frame)])
                except Exception:
                    option_scopes.append(page)
                option_selector = ".form__selectbox-option, [role=option]"
                for scope in option_scopes:
                    for desired_label in desired_labels:
                        exact = re.compile(r"^\s*" + re.escape(desired_label) + r"\s*$", re.I)
                        candidates = scope.locator(option_selector).filter(has_text=exact)
                        for option_index in range(min(candidates.count(), 12)):
                            option = candidates.nth(option_index)
                            try:
                                option_text = re.sub(r"\s+", " ", option.inner_text(timeout=300)).strip()
                                if option_text.casefold() != desired_label.casefold() or not option.is_visible(timeout=150):
                                    continue
                                option.click(timeout=1000)
                                selected = True
                                choice_value = option_text
                                break
                            except Exception:
                                continue
                        if selected:
                            break
                    if selected:
                        break
                if selected:
                    try:
                        page.wait_for_timeout(150)
                        final_context = container.inner_text(timeout=500)
                        unresolved = bool(re.search(
                            r"bitte.{0,100}einen wert ein|please enter a value|pflichtfeld",
                            final_context, re.I,
                        ))
                    except Exception:
                        unresolved = False
                    if unresolved:
                        logger.warning("FERCHAU custom dropdown choice remained invalid after selecting %s", choice_value)
                    else:
                        changed += 1
                        if label_pattern == r"wie bist du auf uns aufmerksam geworden":
                            logger.info("Committed FERCHAU referral source choice: %s", choice_value)
                        else:
                            logger.info("Committed FERCHAU %s choice: %s", label_pattern, choice_value)
                elif label_pattern == r"wie bist du auf uns aufmerksam geworden":
                    logger.warning("FERCHAU referral dropdown exposed no exact or online option for confirmed source %s",
                                   source_value)
        except Exception:
            continue
    if cv_path and Path(cv_path).is_file():
        uploaded_any = False
        uploaded_required = False
        upload_scopes = [page]
        try:
            upload_scopes.extend(frame for frame in page.frames if frame != page.main_frame)
        except Exception:
            pass
        file_control_count = 0
        for scope in upload_scopes:
            try:
                uploads = scope.locator('input[type="file"]')
                file_control_count += min(uploads.count(), 8)
                for index in range(min(uploads.count(), 8)):
                    field = uploads.nth(index)
                    context = str(field.evaluate("""el => {
                        const labels=[...(el.labels||[])].map(x=>x.innerText||'').join(' ');
                        return [labels, el.getAttribute('name'), el.id, el.getAttribute('aria-label'),
                          el.getAttribute('accept'), el.parentElement?.innerText||''].filter(Boolean).join(' ');
                    }""") or "")
                    if re.search(r"lebenslauf|resume|\bcv\b", context, re.I):
                        required_attachment = bool(re.search(r"cv\s*hochladen|application\s+cv", context, re.I)) and not bool(
                            re.search(r"jetzt\s+cv", context, re.I)
                        )
                        has_file = bool(field.evaluate("el=>el.files?.length"))
                        if has_file:
                            uploaded_any = True
                            uploaded_required = uploaded_required or required_attachment
                        else:
                            field.set_input_files(str(cv_path), timeout=4000)
                            if field.evaluate("el=>el.files?.length"):
                                changed += 1
                                uploaded_any = True
                                uploaded_required = uploaded_required or required_attachment
            except Exception as exc:
                logger.debug("FERCHAU file input scan failed in one document scope (%s)", type(exc).__name__)

        def attach_from_visible_control(pattern: re.Pattern[str], *, required: bool) -> bool:
            """Use the page's actual file chooser when the upload input is created on click."""
            controls = []
            for scope in upload_scopes:
                for getter in (
                    lambda scope=scope: scope.get_by_role("button", name=pattern),
                    lambda scope=scope: scope.get_by_text(pattern),
                    lambda scope=scope: scope.locator("button, [role=button], label, a").filter(has_text=pattern),
                ):
                    try:
                        locator = getter()
                        controls.extend(locator.nth(i) for i in range(min(locator.count(), 6)))
                    except Exception:
                        continue
            for control in controls:
                try:
                    if not control.is_visible(timeout=250):
                        continue
                    with page.expect_file_chooser(timeout=2500) as chooser_info:
                        control.click(timeout=1200, force=True)
                    chooser_info.value.set_files(str(cv_path), timeout=4000)
                    return True
                except Exception as exc:
                    logger.debug("FERCHAU visible CV upload control did not open a file chooser (%s)", type(exc).__name__)
            return False
        # FERCHAU has one CV input for parsing and a second required attachment.
        # Upload to every CV-labelled input instead of stopping at the first.
        if not uploaded_any:
            if attach_from_visible_control(re.compile(r"Jetzt CV hier hochladen", re.I), required=False):
                changed += 1
                uploaded_any = True
        if not uploaded_required:
            if attach_from_visible_control(re.compile(r"CV\s+hochladen", re.I), required=True):
                changed += 1
                uploaded_required = True
        logger.info(
            "FERCHAU CV upload check (file_controls=%d, any_uploaded=%s, required_attachment=%s)",
            file_control_count, uploaded_any, uploaded_required,
        )
    if changed:
        logger.info("Repaired %d FERCHAU contact and CV field(s) from confirmed profile data", changed)
    return changed


def _fill_personio_confirmed_fields(scope, cfg: dict, cv_path: Path) -> int:
    """Fill common Personio fields whose labels are not exposed to the generic mapper."""
    profile = cfg.get("profile") or {}
    values = {
        'input[placeholder*="Vorname" i]:visible': str(profile.get("first_name") or ""),
        'input[placeholder*="Nachname" i]:visible': str(profile.get("last_name") or ""),
        'input[placeholder*="E-Mail" i]:visible, input[placeholder*="email" i]:visible, input[type="email"]:visible': str(profile.get("email") or ""),
        'input[placeholder*="Telefon" i]:visible, input[type="tel"]:visible': str(profile.get("phone") or ""),
        'input[placeholder*="Verfügbar ab" i]:visible, input[placeholder*="available" i]:visible': (
            "Ab sofort" if re.search(r"immediate|ab sofort", str(profile.get("notice_period") or ""), re.I)
            else str(profile.get("notice_period") or "")
        ),
    }
    filled = 0
    for selector, value in values.items():
        if not value:
            continue
        try:
            controls = scope.locator(selector)
            for index in range(min(controls.count(), 4)):
                control = controls.nth(index)
                if not control.is_visible(timeout=250):
                    continue
                current = str(control.input_value(timeout=500) or "").strip()
                if current:
                    continue
                control.fill(value, timeout=2500)
                if str(control.input_value(timeout=500) or "").strip():
                    filled += 1
        except Exception:
            continue

    # The generic label is silent about the period, so preserve the user's
    # confirmed monthly gross amount explicitly instead of guessing annual pay.
    try:
        salaries = scope.locator(
            'input[placeholder*="Gehaltsvorstellung" i]:visible, '
            'input[placeholder*="salary expectation" i]:visible, '
            'input[placeholder*="expected salary" i]:visible'
        )
        monthly_amount = _salary_value_for_form("Gehaltsvorstellung")
        for index in range(min(salaries.count(), 3)):
            control = salaries.nth(index)
            if not monthly_amount or str(control.input_value(timeout=500) or "").strip():
                continue
            value = monthly_amount if str(control.get_attribute("type") or "").casefold() == "number" else f"{monthly_amount} EUR brutto pro Monat"
            control.fill(value, timeout=2500)
            if str(control.input_value(timeout=500) or "").strip():
                filled += 1
    except Exception:
        pass

    # Use only an explicit affirmative option for a matching confirmed
                # work-authorization question; do not attach the residence permit here.
    confirmed_authorization = str(profile.get("work_authorization") or "")
    if re.search(r"authoriz|work|arbeitserlaubnis|beschäftigung", confirmed_authorization, re.I):
        try:
            selects = scope.locator("select:visible")
            for index in range(min(selects.count(), 8)):
                select = selects.nth(index)
                context_text = ""
                try:
                    context_text = select.evaluate("el => { let n=el; const texts=[]; for(let i=0;i<8&&n;i++,n=n.parentElement){ const t=(n.innerText||'').replace(/\\s+/g,' ').trim(); if(/arbeitserlaubnis|work permit|authorization to work/i.test(t)) return t; if(t.length<1000) texts.push(t); } return texts.join(' '); }")
                except Exception:
                    pass
                if not re.search(r"arbeitserlaubnis|work permit|authorization to work|berechtigt.*arbeit", str(context_text), re.I):
                    continue
                options = select.locator("option")
                option_texts = options.all_inner_texts()
                affirmative = next((
                    str(option).strip() for option in option_texts
                    if re.match(r"^\s*(?:yes|ja)(?:\b|\s|$)", str(option), re.I)
                ), "")
                if affirmative:
                    select.select_option(label=affirmative, timeout=2500)
                    filled += 1
                    break
        except Exception:
            pass

    # On the observed Personio layout the first upload control is the required
    # CV slot. Leave all optional uploads, including the residence permit, alone.
    try:
        # Personio clears the native input after accepting a file. Its visible
        # attachment chip is the persistent receipt, so do not append the CV
        # again on each required-field repair pass.
        visible_text = scope.locator('body').inner_text(timeout=1000)
        if Path(cv_path).name.casefold() in visible_text.casefold():
            return filled
        uploads = scope.locator('input[type="file"]')
        for index in range(min(uploads.count(), 6)):
            control = uploads.nth(index)
            label = ""
            try:
                label = control.evaluate("el => { let n=el; for(let i=0;i<8&&n;i++,n=n.parentElement){ const t=(n.innerText||'').replace(/\\s+/g,' ').trim(); if(t.length<300) return t; } return ''; }")
            except Exception:
                pass
            if index > 0 and not re.search(r"lebenslauf|resume|curriculum vitae|\bcv\b", str(label), re.I):
                continue
            try:
                already = control.evaluate("el => [...(el.files||[])].length>0")
            except Exception:
                already = False
            if already:
                break
            control.set_input_files(str(cv_path), timeout=5000)
            try:
                already = control.evaluate("el => [...(el.files||[])].length>0")
            except Exception:
                already = False
            if already:
                filled += 1
                break
    except Exception:
        pass
    return filled


def _save_usercentrics_essential_cookies_only(page) -> bool:
    """Disable optional Usercentrics categories and save without accepting all."""
    scopes = [page]
    try:
        scopes.extend(frame for frame in page.frames if frame != page.main_frame)
    except Exception:
        pass
    for scope in scopes:
        try:
            body = scope.locator("body").inner_text(timeout=700)
        except Exception:
            continue
        preference_title = re.compile(
            r"respektieren ihre privatsphäre|privacy preferences|cookie-einstellungen", re.I,
        )
        has_preference_title = bool(preference_title.search(body))
        if not has_preference_title:
            try:
                has_preference_title = scope.get_by_text(preference_title).count() > 0
            except Exception:
                has_preference_title = False
        if not has_preference_title:
            continue
        try:
            toggles = scope.locator(
                '[role="switch"], [role="checkbox"], input[type="checkbox"]:visible, '
                'button[aria-checked], button[aria-pressed]'
            )
            optional_seen = False
            for index in range(min(toggles.count(), 20)):
                toggle = toggles.nth(index)
                try:
                    details = toggle.evaluate("""el => {
                      const label = el.getAttribute('aria-label') || el.getAttribute('title') || '';
                      let context = label;
                      for (let n = el, i = 0; n && i < 5; n = n.parentElement, i++) {
                        const text = (n.innerText || '').replace(/\\s+/g, ' ').trim();
                        if (text.length <= 100 && text) { context += ' ' + text; break; }
                      }
                      const aria = el.getAttribute('aria-checked');
                      const pressed = el.getAttribute('aria-pressed');
                      const state = aria === null ? pressed : aria;
                      return {context, checked: state === null ? !!el.checked : state === 'true'};
                    }""")
                    context = str((details or {}).get("context") or "")
                    if re.search(r"essenziell|essential|necessary|required", context, re.I):
                        continue
                    if not re.search(r"marketing|funktionell|functional|statistik|analytics|performance", context, re.I):
                        continue
                    optional_seen = True
                    if details.get("checked"):
                        toggle.click(timeout=1200)
                except Exception:
                    continue
            # Usercentrics can render category names as siblings of their
            # switch, leaving no accessible label on the control itself.
            # Resolve each optional category from its visible label and only
            # click when the associated switch explicitly reports enabled.
            for category in ("Marketing", "Funktionell", "Functional", "Statistik", "Analytics", "Performance"):
                try:
                    label = scope.get_by_text(re.compile(r"^\s*" + re.escape(category) + r"\s*$", re.I)).first
                    if not label.count():
                        continue
                    state = label.evaluate("""el => {
                      const selector = '[role="switch"], [role="checkbox"], input[type="checkbox"], button[aria-checked], button[aria-pressed]';
                      for (let n = el, i = 0; n && i < 5; n = n.parentElement, i++) {
                        const text = (n.innerText || '').replace(/\\s+/g, ' ').trim();
                        if (text.length > 100) continue;
                        const controls = [...n.querySelectorAll(selector)];
                        if (controls.length !== 1) continue;
                        const control = controls[0];
                        const aria = control.getAttribute('aria-checked');
                        const pressed = control.getAttribute('aria-pressed');
                        const raw = aria === null ? pressed : aria;
                        if (raw === null && !(control instanceof HTMLInputElement)) return 'unknown';
                        const enabled = raw === null ? !!control.checked : raw === 'true';
                        if (enabled) control.click();
                        return enabled ? 'disabled' : 'off';
                      }
                      return 'unknown';
                    }""")
                    if state in {"disabled", "off"}:
                        optional_seen = True
                except Exception:
                    continue
            save_pattern = re.compile(r"^\W*einstellungen speichern\W*$", re.I)
            save = scope.get_by_role("button", name=save_pattern).or_(
                scope.get_by_role("link", name=save_pattern)
            ).first
            if optional_seen and save.count() and save.is_visible(timeout=500):
                save.click(timeout=1500)
                page.wait_for_timeout(450)
                logger.info("Saved Usercentrics preferences with optional cookie categories disabled")
                return True
        except Exception:
            continue
    return False


def _verified_employer_route(job: dict, routes_file: Path | None = None) -> str:
    """Resolve a locally reviewed employer route without changing Sheet identity."""
    from integrations.url_utils import canonical_job_url
    source = canonical_job_url(str(job.get('_job_agent_original_url') or job.get('url') or ''))
    try:
        entries = json.loads((routes_file or PROJECT_ROOT / 'data' / 'verified_application_routes.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return ''
    normalize = lambda value: re.sub(r'\s+', ' ', unicodedata.normalize('NFKC', str(value or '')).replace('\xad', '')).strip().casefold()
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict) or canonical_job_url(str(entry.get('source_url') or '')) != source:
            continue
        if normalize(entry.get('title')) != normalize(job.get('title')):
            continue
        # Ratings appended by job boards are not part of the employer name.
        company = str(job.get('company') or '').splitlines()[0]
        if normalize(entry.get('company')) != normalize(company):
            continue
        target = str(entry.get('application_url') or '')
        if urlsplit(target).scheme != 'https' or not urlsplit(target).hostname or not entry.get('evidence_url'):
            continue
        return target
    return ''


def _preserve_original_apply_url(engine) -> None:
    """Keep board parameters needed to open the form while deduping by canonical URL."""
    original = getattr(engine, "external_apply_url", None)
    if not callable(original) or getattr(engine, "_job_agent_preserve_apply_url", False):
        return

    def resolve(job):
        employer_route = _verified_employer_route(job)
        if employer_route:
            logger.info('Using reviewed employer application route (host=%s); retaining original Sheet identity', urlsplit(employer_route).hostname)
            return employer_route
        original_url = str(job.get("_job_agent_original_url") or "").strip()
        if not original_url:
            return original(job)
        routed = dict(job)
        routed["url"] = original_url
        return original(routed)

    engine.external_apply_url = resolve
    engine._job_agent_preserve_apply_url = True


_ENGINE = None
_DB = None


@dataclass
class ApplyPilotResult:
    status: str
    message: str = ""
    pending_action: bool = False
    registration_detected: bool = False
    account_domain: str = ""


def _load_engine():
    global _ENGINE, _DB
    if _ENGINE is not None:
        return _ENGINE, _DB
    if str(TOOLS_DIR) not in sys.path:
        sys.path.insert(0, str(TOOLS_DIR))
    import db as applypilot_db

    spec = importlib.util.spec_from_file_location(
        "job_agent_applypilot_engine", TOOLS_DIR / "autopilot.py"
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("Could not load the vendored ApplyPilot engine")
    engine = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = engine
    spec.loader.exec_module(engine)
    # CAPTCHA and anti-bot challenges stay with the employer's verification
    # flow. The applier will surface them as pending action instead of solving
    # or attempting to conceal automation from those controls.
    engine.try_solve_turnstile = lambda *args, **kwargs: False
    engine.try_solve_recaptcha_audio = lambda *args, **kwargs: False
    engine._solve_hcaptcha_local = lambda *args, **kwargs: False
    engine.try_solve_turnstile_or_captcha = lambda *args, **kwargs: False
    engine.wait_for_manual_submit = lambda *args, **kwargs: False
    original_submit_button = engine.submit_button
    def submit_button_with_essential_cookie_choice(page, *args, **kwargs):
        # Cookie managers can render after the initial application-page pass.
        # Recheck at the last safe point before the form engine looks for Submit.
        logger.info("Checking Usercentrics settings before the final submit-control lookup")
        _save_usercentrics_essential_cookies_only(page)
        button = original_submit_button(page, *args, **kwargs)
        if button is not None:
            return button
        return _stellenpakete_submit_button(page)
    submit_button_with_essential_cookie_choice._job_agent_cookie_preferences_wrapped = True
    engine.submit_button = submit_button_with_essential_cookie_choice
    _DB, _ENGINE = applypilot_db, engine
    return _ENGINE, _DB


def _stellenpakete_submit_button(page):
    """Find Stellenpakete's explicit final CTA, which lacks a submit type."""
    host = (urlsplit(getattr(page, "url", "") or "").hostname or "").casefold()
    if host != "stellenpakete.de" and not host.endswith(".stellenpakete.de"):
        return None
    scopes = [page]
    try:
        scopes.extend(frame for frame in (getattr(page, "frames", []) or []) if frame is not getattr(page, "main_frame", None))
    except Exception:
        pass
    for scope in scopes:
        try:
            buttons = scope.get_by_role("button", name=re.compile(r"^\s*JETZT BEWERBEN\s*$", re.I))
            for index in range(min(buttons.count(), 5)):
                button = buttons.nth(index)
                if button.is_visible(timeout=300) and button.is_enabled(timeout=300):
                    return button
        except Exception:
            continue
    return None


def _use_base_email_when_alias_is_rejected(page, cfg) -> int:
    """Use the user's base address when a form rejects the +ajob alias."""
    profile = cfg.get("profile", {}) if isinstance(cfg, dict) else {}
    fallback = str(profile.get("registration_fallback_email") or "candidate@example.com").strip()
    if not fallback:
        return 0
    scopes = [page]
    try:
        scopes.extend(frame for frame in (getattr(page, "frames", []) or []) if frame is not getattr(page, "main_frame", None))
    except Exception:
        pass
    changed = 0
    for scope in scopes:
        try:
            body = scope.locator("body").inner_text(timeout=500) or ""
        except Exception:
            body = ""
        host = (urlsplit(getattr(scope, "url", "") or getattr(page, "url", "") or "").hostname or "").casefold()
        rejected_message = bool(re.search(
            r"(?:enter|provide|please enter) a valid e-?mail|invalid e-?mail|"
            r"(?:valid|invalid).{0,60}e-?mail|e-?mail.{0,60}(?:valid|invalid)|"
            r"e-?mail.{0,60}(?:not accepted|not allowed|unsupported|must not contain|cannot contain)|"
            r"(?:not accepted|not allowed|unsupported|must not contain|cannot contain).{0,60}e-?mail|"
            r"bitte geben sie eine gültige e-?mail|ungültige e-?mail|"
            r"e-?mail.{0,60}(?:nicht akzeptiert|nicht zulässig|ungültig)",
            body, re.I,
        ))
        if not rejected_message:
            try:
                candidates = scope.locator(
                    "input[type='email'], input[name*='email' i], input[autocomplete='email']"
                )
                for index in range(min(candidates.count(), 8)):
                    candidate = candidates.nth(index)
                    current = str(candidate.input_value(timeout=250) or "").strip()
                    if "+" in current and "@" in current:
                        invalid = candidate.evaluate("""el => {
                            if (el.type === 'email' && !el.validity.valid) return true;
                            if (el.getAttribute('aria-invalid') === 'true') return true;
                            const ids = (el.getAttribute('aria-describedby') || '').split(/\\s+/).filter(Boolean);
                            const described = ids.map(id => document.getElementById(id)).filter(Boolean);
                            const nearby = el.parentElement?.querySelectorAll('[role=alert], [aria-live=assertive], .error, .invalid-feedback, .field-error');
                            return [...described, ...(nearby || [])].some(n => {
                                const t = (n.innerText || n.textContent || '').trim();
                                return t && /email|e-mail|mailadresse|adresse e-mail|ungültig|invalid|not accepted|not allowed|unsupported/i.test(t);
                            });
                        }""")
                        if invalid is True:
                            rejected_message = True
                            break
            except Exception:
                pass
        known_desy_alias_rejection = (
            "desy" in body.casefold()
            and host == "cockpit.as-mediendesign.de"
        )
        if not (rejected_message or known_desy_alias_rejection):
            continue
        # Keep the confirmed base address in the per-application profile before
        # the generic filler runs again. Otherwise its retry restores the
        # rejected alias immediately after this corrective fill.
        profile["email"] = fallback
        profile["application_email"] = fallback
        if isinstance(cfg, dict):
            cfg["application_email"] = fallback
        try:
            fields = scope.locator("input[type='email'], input[name*='email' i], input[autocomplete='email']")
            for index in range(min(fields.count(), 8)):
                field = fields.nth(index)
                if not field.is_visible(timeout=250):
                    continue
                current = str(field.input_value(timeout=250) or "").strip()
                if "+" not in current or "@" not in current:
                    continue
                field.fill(fallback, timeout=1500)
                try:
                    field.evaluate("e => e.blur()")
                except Exception:
                    pass
                if str(field.input_value(timeout=250) or "").strip().casefold() == fallback.casefold():
                    changed += 1
                    logger.info("Used the confirmed base email address after the application form rejected the +alias")
        except Exception:
            continue
    return changed


def _candidate_cfg(profile: dict, config, cv_path: Path, *, source: str = "") -> dict:
    from job_applier.documents import resolve_document_by_category, resolve_upload_document

    confirmed_path = PROJECT_ROOT / "user_confirmed_profile.json"
    try:
        import json
        confirmed = json.loads(confirmed_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        confirmed = {}

    listing_employment_type = str(profile.get("job_employment_type") or "")
    relocation_preference = (
        str(confirmed.get("relocation_preference") or "")
        if re.search(r"full.?time|full time|vollzeit", listing_employment_type, re.I)
        else ""
    )

    full_name = str(profile.get("name") or "").strip()
    parts = full_name.split()
    education = [
        item for item in (profile.get("education") or [])
        if re.search(r"\b(m\.?sc|b\.?sc|ph\.?d|bachelor|master|university|college|diploma)\b", str(item), re.I)
    ]
    first_education = education[0] if education else {}
    if not isinstance(first_education, dict):
        first_education = {"degree": str(first_education)}
    confirmed_education = confirmed.get("education_completion") or []
    confirmed_education = confirmed_education[0] if confirmed_education else {}
    if not isinstance(confirmed_education, dict):
        confirmed_education = {"degree": str(confirmed_education)}
    salary = confirmed.get("salary_expectation") or {}
    salary_text = ""
    annual_salary_text = ""
    if isinstance(salary, dict) and salary.get("amount"):
        salary_text = " ".join(str(x) for x in (
            salary.get("currency", "EUR"), salary["amount"],
            salary.get("gross_or_net", "gross"), "per",
            salary.get("period", "month"),
        ))
        if str(salary.get("period", "month")).casefold() in {"month", "monthly"}:
            try:
                annual_salary_text = str(int(float(salary["amount"]) * 12))
            except (TypeError, ValueError, OverflowError):
                annual_salary_text = ""
    skills = profile.get("skills") or {}
    if isinstance(skills, dict):
        skills_text = ", ".join(
            str(value) for values in skills.values()
            if isinstance(values, (list, tuple)) for value in values if value
        )
    else:
        skills_text = ", ".join(map(str, skills)) if isinstance(skills, list) else str(skills)
    location = str(confirmed.get("city") or profile.get("location") or "")
    linkedin_application_email = str(confirmed.get("linkedin_application_email") or "").strip()
    # The spreadsheet's platform is often LinkedIn even when Apply opens an
    # employer's own site. Keep the confirmed application mailbox on all
    # ordinary application forms. LinkedIn's Easy Apply handler uses the
    # separately confirmed LinkedIn address where the flow requires it.
    application_email = config.APPLICATION_EMAIL or "candidate+jobs@example.com"
    try:
        form_timeout = float(getattr(config, "APPLICATION_FORM_TIMEOUT_SECONDS", 1800))
    except (TypeError, ValueError):
        form_timeout = 1800.0
    form_timeout = min(1800.0, max(30.0, form_timeout))
    profile_data = {
        "full_name": full_name,
        "first_name": parts[0] if parts else "",
        "last_name": " ".join(parts[1:]) if len(parts) > 1 else "",
        "email": application_email,
        "linkedin_application_email": linkedin_application_email,
        "salutation": str(confirmed.get("salutation") or ""),
        "phone": str(profile.get("phone") or ""),
        "location": location,
        "city": str(confirmed.get("city") or location.split(",")[0].strip()),
        "country": str(confirmed.get("country") or ""),
        "date_of_birth": str(confirmed.get("date_of_birth") or ""),
        "birthplace": str(confirmed.get("birthplace") or ""),
        "place_of_birth": str(confirmed.get("birthplace") or ""),
        "gender": str(confirmed.get("gender") or ""),
        "registration_fallback_email": str(
            getattr(config, "REGISTRATION_FALLBACK_EMAIL", "") or "candidate@example.com"
        ),
        "address": str(confirmed.get("home_address") or ""),
        "street": str(confirmed.get("street") or ""),
        "house_number": str(confirmed.get("house_number") or ""),
        "zip_code": str(confirmed.get("zip_code") or ""),
        "postal_code": str(confirmed.get("zip_code") or ""),
        "job_source": str(profile.get("job_source") or ""),
        "linkedin": str(profile.get("linkedin") or ""),
        "github": str(profile.get("github") or ""),
        "school": str(first_education.get("institution") or first_education.get("school") or ""),
        "degree": str(first_education.get("degree") or confirmed_education.get("degree") or ""),
        "discipline": str(first_education.get("major") or first_education.get("degree") or confirmed_education.get("degree") or ""),
        "education_end_year": next((match.group(0) for item in (confirmed.get("education_completion") or []) for match in [re.search(r"(?:19|20)\d{2}", str(item.get("completion_date") or item.get("end_date") or "") if isinstance(item, dict) else str(item))] if match), ""),
        "graduation_year": next((match.group(0) for item in (confirmed.get("education_completion") or []) for match in [re.search(r"(?:19|20)\d{2}", str(item.get("completion_date") or item.get("end_date") or "") if isinstance(item, dict) else str(item))] if match), ""),
        "salary_expectation": salary_text,
        "annual_salary_expectation": annual_salary_text,
        "notice_period": str(confirmed.get("earliest_start_date") or "").strip(),
        "earliest_start_date": str(confirmed.get("earliest_start_date") or "").strip(),
        "skills": skills_text,
        "cv_text": str(profile.get("cv_local_text") or ""),
        "education": profile.get("education") or [],
        "experience": profile.get("experience") or [],
        "projects": profile.get("projects") or [],
        "languages": profile.get("languages") or [],
        "education_completion": confirmed.get("education_completion") or [],
        "previous_bavaria_state_employment": confirmed.get("previous_bavaria_state_employment"),
        "disability_status_sgb_ix": confirmed.get("disability_status_sgb_ix"),
        "visa_status": str(confirmed.get("visa_status") or ""),
        "robot_imitation_learning_years": confirmed.get("robot_imitation_learning_years"),
        "employment_types": confirmed.get("employment_types") or [],
        "relocation_preference": relocation_preference,
        "job_employment_type": listing_employment_type,
        "work_authorization": str(confirmed.get("work_authorization") or ""),
        "work_authorization_country": str(confirmed.get("work_authorization_country") or ""),
        "citizenship_statement": "",
    }
    # Skip facts the CV/profile did not provide. The form engine must leave them
    # blank or ask for user input rather than infer them.
    profile_data = {k: v for k, v in profile_data.items() if v not in (None, "", [], {})}

    cert = resolve_document_by_category(config.DOCUMENTS_DIR, "degree_certificate")
    transcript = resolve_document_by_category(config.DOCUMENTS_DIR, "academic_transcript")
    residence = resolve_document_by_category(config.DOCUMENTS_DIR, "residence_permit")
    phd_supporting_dir = Path(config.DOCUMENTS_DIR) / "phd_supporting"
    phd_supporting = [
        str(path.resolve())
        for path in sorted(phd_supporting_dir.glob("*.pdf"))
        if path.is_file()
        and path.name.casefold() not in {"cv.pdf", "cover letter.pdf", "residence permit.pdf"}
    ]
    phd_transcript = transcript
    if phd_transcript and str(phd_transcript.resolve()) not in phd_supporting:
        phd_supporting.append(str(phd_transcript.resolve()))
    # ApplyPilot's built-in title and sponsorship heuristics are redundant with
    # the Job Agent's sheet eligibility gate and can introduce unsupported
    # assumptions. Keep company-rate limits while avoiding a second policy gate.
    persona = {
        "name": "Candidate",
        "role_title": "Candidate",
        "cv": str(cv_path.resolve()),
        "profile": profile_data,
        "search": {
            "keywords": [], "required_title_terms": [], "excluded_title_terms": [],
            "good_terms": [], "bad_terms": [], "niche_terms": [],
        },
        "apply": {
            "answers": {
                # Keep visa/work-authorisation facts in profile_data for
                # country-aware question handling. Do not expose them as
                # generic dropdown aliases: a status menu must not map a
                # time-limited authorization to unrestricted work.
                "salary": salary_text,
                "bavaria_state_employment": str(confirmed.get("previous_bavaria_state_employment") or ""),
                "disability_status_sgb_ix": str(confirmed.get("disability_status_sgb_ix") or ""),
                "referral_source": str(profile.get("job_source") or ""),
                **({"security_clearance": str(confirmed["security_clearance"])}
                   if confirmed.get("security_clearance") is not None else {}),
            },
            "dropdown_answers": {
                **({"When can you start": str(confirmed.get("earliest_start_date") or "")}
                   if confirmed.get("earliest_start_date") else {}),
                **({"expected gross annual salary": annual_salary_text}
                   if annual_salary_text else {}),
                # A temporary work visa does not mean unrestricted work rights.
                # Let the form mapper choose a visa-specific option supported
                # by the confirmed profile, or leave the field unresolved.
                **({"What is your work authorization status for Germany":
                    "I can work here, but only for a limited time"}
                   if _time_limited_visa(str(confirmed.get("visa_status") or ""))
                   and re.search(r"full.?time.{0,80}part.?time|part.?time.{0,80}full.?time",
                                 str(confirmed.get("work_authorization") or ""), re.I) else {}),
                **({"willing to relocate": "Yes"}
                   if relocation_preference else {}),
                **({
                    "Which country do you live in": str(profile_data.get("country") or "")
                } if profile_data.get("country") else {}),
                **({
                    "What country do you live in": str(profile_data.get("country") or "")
                } if profile_data.get("country") else {}),
                **({
                    "Country where you live": str(profile_data.get("country") or "")
                } if profile_data.get("country") else {}),
                **({"Anrede": str(confirmed.get("salutation") or "")}
                   if confirmed.get("salutation") else {}),
                **({"Wo haben Sie von unserer Ausschreibung erfahren": str(profile.get("job_source") or "")}
                   if profile.get("job_source") else {}),
                **({"Waren Sie bereits beim Freistaat Bayern beschäftigt": str(confirmed.get("previous_bavaria_state_employment") or "")}
                   if confirmed.get("previous_bavaria_state_employment") else {}),
                **({"Liegt bei Ihnen eine Schwerbehinderung bzw. eine Gleichstellung gemäß SGB IX vor": str(confirmed.get("disability_status_sgb_ix") or "")}
                   if confirmed.get("disability_status_sgb_ix") else {}),
                **({"gender": str(confirmed.get("gender") or "")}
                   if confirmed.get("gender") else {}),
                **({"severe disability": str(confirmed.get("disability_status_sgb_ix") or "")}
                   if confirmed.get("disability_status_sgb_ix") else {}),
            },
            "require_sponsorship": None,
        },
    }
    return {
        "active_persona": "candidate",
        "personas": {"candidate": persona},
        "profile": profile_data,
        "search": persona["search"],
        "apply": {
            "answers": persona["apply"]["answers"],
            "dropdown_answers": persona["apply"]["dropdown_answers"], "require_sponsorship": None,
            "cover_letter_pdf": bool(config.ALTER_COVER_LETTER_BEFORE_APPLY),
            "fill_timeout_seconds": form_timeout,
            # The engine's stall watchdog must honor the same per-application
            # deadline as the form filler, or it can kill the worker at 4 minutes.
            "vacancy_timeout_seconds": form_timeout,
            "wait_on_bot_wall": False,
            "company_window_days": 90,
            "max_per_company_window": 10,
            "ashby_max_per_company_window": 10,
        },
        "browser": {"channel": "chrome" if config.BROWSER_EXECUTABLE_PATH else "", "executable_path": config.BROWSER_EXECUTABLE_PATH},
        "llm": {
            "providers": ([{
                "name": "deepseek-application-forms", "kind": "openai",
                "url": "https://api.deepseek.com/v1", "api_key": config.DEEPSEEK_API_KEY,
                "model": config.AI_MODEL, "enabled": bool(config.DEEPSEEK_API_KEY),
                "timeout_seconds": 30,
            }] if config.DEEPSEEK_API_KEY else []),
            "timeout_seconds": 30, "max_total_timeout_seconds": 90,
        },
        "email": {
            # Gmail searches and any resulting code/link stay inside the local
            # adapter. ask_llm_answers never receives mailbox contents or codes.
            # This bridge must not inherit mailbox login credentials. Forms
            # keep the application alias; new registrations use the confirmed
            # base mailbox while saved logins retain their stored address.
            "address": application_email,
            # Use the confirmed base mailbox for newly created site accounts.
            # The +ajob alias remains the preferred application contact and
            # remains available for existing account logins.
            "registration_email": str(getattr(config, "REGISTRATION_FALLBACK_EMAIL", "candidate@example.com") or "candidate@example.com").strip(),
            "app_password": "",
            "registration_fallback_email": str(getattr(config, "REGISTRATION_FALLBACK_EMAIL", "candidate@example.com") or "candidate@example.com").strip(),
            "imap_host": str(getattr(config, "EMAIL_IMAP_HOST", "imap.gmail.com") or "imap.gmail.com").strip(),
            "provider": "gmail_api",
        },
        "documents": {
            "certificate": str(cert) if cert else "",
            "transcript": str(transcript) if transcript else "",
            "residence_permit": str(residence) if residence else "",
            # The approved PhD packet is offered only to an explicitly labeled
            # multi-file supporting-documents field. CV and cover letter use
            # their dedicated slots; residence/ID material is never included.
            "phd_supporting": phd_supporting,
        },
    }


def _prepare_umantis_application_credentials(page, cfg, state: dict, job: dict) -> int:
    """Fill the combined Umantis application/account fields using the base email.

    Umantis creates the applicant profile when the application is submitted.
    The generated password stays in memory until the employer confirms that
    submission, at which point it is saved to the DPAPI-protected vault.
    """
    if not state.get("umantis_account_application"):
        return 0
    email_cfg = (cfg or {}).get("email") or {}
    email = str(
        email_cfg.get("registration_fallback_email")
        or email_cfg.get("registration_email")
        or "candidate@example.com"
    ).strip()
    if not email:
        return 0
    password = str(state.get("umantis_generated_password") or "")
    if not password:
        alphabet = string.ascii_letters + string.digits + "!@#$%_-"
        password = (
            secrets.choice(string.ascii_uppercase)
            + secrets.choice(string.ascii_lowercase)
            + secrets.choice(string.digits)
            + secrets.choice("!@#$%_-")
            + "".join(secrets.choice(alphabet) for _ in range(24))
        )
        state["umantis_generated_password"] = password
        state["umantis_registration_email"] = email

    changed = 0
    password_filled = False
    email_filled = False
    try:
        password_inputs = page.locator('input[type="password"]:visible')
        for index in range(min(password_inputs.count(), 3)):
            password_inputs.nth(index).fill(password, timeout=3000)
            changed += 1
            password_filled = True
    except Exception as exc:
        logger.info("Could not fill the Umantis application password (%s)", type(exc).__name__)

    email_inputs = page.locator('input:visible')
    try:
        for index in range(min(email_inputs.count(), 5)):
            field = email_inputs.nth(index)
            label = ""
            try:
                label = str(field.evaluate("""el => {
                  const labels = el.labels ? Array.from(el.labels).map(l => l.innerText || l.textContent || '') : [];
                  return [...labels, el.getAttribute('aria-label') || '', el.name || '', el.id || '', el.placeholder || ''].join(' ');
                }"""))
            except Exception:
                pass
            if re.search(r"e-?mail|login", label, re.I):
                field.fill(email, timeout=3000)
                changed += 1
                email_filled = True
                break
    except Exception as exc:
        logger.info("Could not fill the Umantis registration email (%s)", type(exc).__name__)

    if not password_filled or not email_filled:
        state["account_required"] = (
            "The Umantis application account fields could not be filled and verified safely."
        )
        return 0
    if changed:
        logger.info("Filled Umantis application account fields with the base registration email")
    return changed


def _local_account_login(engine, db_module, cfg, page, job, state: dict) -> None:
    """Use saved account credentials locally; never expose passwords to AI."""
    if state.get("login_attempted"):
        return
    try:
        url = page.url or ""
        host = (urlsplit(url).hostname or "").casefold()
        state["account_domain"] = host
        path = urlsplit(url).path.casefold()
        from integrations.accounts_log import get_account_for_hostname
        credentials_by_host = state.setdefault("saved_credentials_by_host", {})
        def saved_credentials():
            if host not in credentials_by_host:
                credentials_by_host[host] = get_account_for_hostname(url)
            # Keep the secret only in this per-application in-memory state. The
            # page controls are rechecked as client-rendered login routes load,
            # but the encrypted vault need not be reopened on each retry.
            return credentials_by_host[host]
        try:
            auth_form_visible = page.locator(
                'input[type="password"]:visible, input[type="email"]:visible, '
                'input[autocomplete="username"]:visible'
            ).count() > 0
        except Exception:
            auth_form_visible = False
        checked_login_hosts = state.setdefault("member_login_route_checked_hosts", set())
        if not auth_form_visible and host not in checked_login_hosts:
            existing_account_route = re.compile(
                # Some sites put the action in the same link label, e.g.
                # "Already a member? Log in". Match the whole label so it is
                # found before the page has navigated to an authentication URL.
                r"^(?:already\s+(?:(?:a|an)\s+)?(?:member|user|account)\b.*|"
                r"already\s+have\s+an\s+account|(?:existing|registered)\s+account|"
                r"(?:sign|log)\s*in|log-?in|login|anmelden|einloggen|"
                r"bereits\s+(?:mitglied|registriert)|"
                r"ich\s+bin\s+bereits\s+mitglied)(?:\s*[?!.])?$",
                re.I,
            )
            route = None
            for role in ("tab", "link", "button"):
                try:
                    route = _first_visible_match(page.get_by_role(role, name=existing_account_route), limit=8)
                except Exception:
                    route = None
                if route:
                    break
            if not route:
                try:
                    route = _first_visible_match(page.get_by_text(existing_account_route), limit=8)
                except Exception:
                    route = None
            # A few boards expose login as a terse icon link without a stable
            # accessible role. Use only explicit login/auth URLs as fallback.
            if not route:
                try:
                    login_links = page.locator(
                        'a[href*="login" i]:visible, a[href*="sign-in" i]:visible, '
                        'a[href*="anmeld" i]:visible, button[data-testid*="login" i]:visible'
                    )
                    route = _first_visible_match(login_links, limit=5)
                except Exception:
                    route = None
            if route and saved_credentials():
                checked_login_hosts.add(host)
                state["member_login_route_attempted"] = True
                _save_application_checkpoint(page, job, "saved_account_route_before")
                try:
                    before_url = str(page.url or "")
                    route_href = ""
                    try:
                        route_href = urljoin(before_url, str(route.get_attribute("href") or "").strip())
                    except Exception:
                        pass
                    pages_before = list(page.context.pages)
                    popup = None
                    clicked = False
                    try:
                        with page.expect_popup(timeout=1800) as popup_info:
                            route.click(timeout=5000)
                            clicked = True
                        popup = popup_info.value
                    except Exception:
                        if not clicked:
                            # Some job boards place a fixed banner over their
                            # header control. Try the element's own click
                            # handler before giving up on the saved login path.
                            try:
                                route.evaluate("el => el.click()")
                                clicked = True
                            except Exception:
                                route.click(timeout=2500, force=True)
                                clicked = True
                    if popup is None:
                        new_pages = [candidate for candidate in page.context.pages if candidate not in pages_before]
                        popup = new_pages[-1] if new_pages else None
                    if popup is not None:
                        try:
                            popup.wait_for_load_state("domcontentloaded", timeout=8000)
                        except Exception:
                            pass
                        popup_url = str(popup.url or "")
                        if popup_url and popup_url != before_url:
                            page.goto(popup_url, wait_until="domcontentloaded", timeout=15000)
                        try:
                            popup.close()
                        except Exception:
                            pass
                    page.wait_for_timeout(1000)
                    # Some XING header login links swallow their click in the
                    # background job shell. Follow only the link's own observed
                    # same-site URL when the click produced neither a login form
                    # nor a navigation. Never infer a credential or login URL.
                    try:
                        auth_form_visible = page.locator(
                            'input[type="password"]:visible, input[type="email"]:visible, '
                            'input[autocomplete="username"]:visible'
                        ).count() > 0
                    except Exception:
                        auth_form_visible = False
                    current_url = str(page.url or "")
                    target_parts = urlsplit(route_href)
                    target_host = (target_parts.hostname or "").casefold()
                    is_xing_family = host == "xing.com" or host.endswith(".xing.com")
                    safe_route_href = (
                        target_parts.scheme in {"http", "https"}
                        and target_host
                        and (
                            target_host == host
                            or (is_xing_family and (target_host == "xing.com" or target_host.endswith(".xing.com")))
                        )
                    )
                    if not auth_form_visible and current_url == before_url and safe_route_href:
                        logger.info("Login link click did not navigate on %s; following its observed same-site href", host)
                        page.goto(route_href, wait_until="domcontentloaded", timeout=15000)
                        page.wait_for_timeout(700)
                    # XING can redirect a guest session to its public activity
                    # page instead of displaying the login form directly. That
                    # page has its own explicit header "Log in" action (and a
                    # separate "Log in and save" action). Follow the plain
                    # login control when present so saved credentials are
                    # actually used, rather than treating /activity as a login.
                    if is_xing_family and not auth_form_visible:
                        xing_login = None
                        xing_login_label = re.compile(
                            # The public activity page has both a real header
                            # "Log in" control and a separate "Log in and save"
                            # button. The latter only saves the viewed job and
                            # leaves the browser signed out, so it must never be
                            # treated as the credential-login route.
                            r"^(?:log\s*in|sign\s*in|anmelden|einloggen)$",
                            re.I,
                        )
                        for role in ("link", "button"):
                            try:
                                xing_login = _first_visible_match(
                                    page.get_by_role(role, name=xing_login_label), limit=6,
                                )
                            except Exception:
                                xing_login = None
                            if xing_login:
                                break
                        if xing_login:
                            _save_application_checkpoint(page, job, "xing_activity_login_before")
                            xing_before_url = str(page.url or "")
                            xing_login_href = ""
                            try:
                                xing_login_href = urljoin(
                                    xing_before_url,
                                    str(xing_login.get_attribute("href") or "").strip(),
                                )
                            except Exception:
                                pass
                            try:
                                xing_login.click(timeout=5000)
                            except Exception:
                                try:
                                    xing_login.evaluate("el => el.click()")
                                except Exception:
                                    pass
                            try:
                                page.wait_for_timeout(900)
                                auth_form_visible = page.locator(
                                    'input[type="password"]:visible, input[type="email"]:visible, '
                                    'input[autocomplete="username"]:visible'
                                ).count() > 0
                            except Exception:
                                auth_form_visible = False
                            # XING's header can swallow the click on /activity.
                            # Follow only its observed same-site login href, and
                            # only when the click neither navigated nor opened
                            # the credential form.
                            if not auth_form_visible and str(page.url or "") == xing_before_url and xing_login_href:
                                parts = urlsplit(xing_login_href)
                                login_host = (parts.hostname or "").casefold()
                                if (
                                    parts.scheme in {"http", "https"}
                                    and (login_host == "xing.com" or login_host.endswith(".xing.com"))
                                ):
                                    try:
                                        page.goto(xing_login_href, wait_until="domcontentloaded", timeout=15000)
                                        page.wait_for_timeout(900)
                                        auth_form_visible = page.locator(
                                            'input[type="password"]:visible, input[type="email"]:visible, '
                                            'input[autocomplete="username"]:visible'
                                        ).count() > 0
                                    except Exception as exc:
                                        logger.info("Observed XING login href did not open (%s)", type(exc).__name__)
                            logger.info(
                                "XING activity-page login action clicked (auth form visible=%s)",
                                auth_form_visible,
                            )
                            _save_application_checkpoint(page, job, "xing_activity_login_after")
                    logger.info(
                        "Following the explicit saved-account login route on %s (path=%s)",
                        host, urlsplit(str(page.url or "")).path,
                    )
                    _save_application_checkpoint(page, job, "saved_account_route_after")
                    _local_account_login(engine, db_module, cfg, page, job, state)
                    return
                except Exception as exc:
                    logger.info("Saved-account login route did not open on %s (%s)", host, type(exc).__name__)
        if host.endswith("stepstone.de") or host.endswith("stepstone.com"):
            # StepStone's benefits dialog puts the guest option in a plain
            # text node, while a second guest link sits behind the overlay.
            # Click its delegated handler, then close the optional dialog and
            # use the underlying guest path if the modal did not advance.
            try:
                guest_modal_text = re.compile(r"^nein,\s*als gast fortfahren$", re.I)
                guest_action = _first_visible_match(page.get_by_text(guest_modal_text), limit=4)
                if guest_action:
                    _save_application_checkpoint(page, job, "stepstone_guest_modal_before")
                    try:
                        transition_url = str(page.url or "")
                        transition_text = page.locator("body").inner_text(timeout=1000)
                    except Exception:
                        transition_url, transition_text = str(page.url or ""), ""
                    try:
                        guest_action.evaluate("""el => {
                          const target = el.closest('a,button,[role="button"],[tabindex]') || el;
                          target.click();
                          target.dispatchEvent(new MouseEvent('click', {bubbles:true,cancelable:true,view:window}));
                        }""")
                    except Exception:
                        try:
                            guest_action.click(timeout=2500, force=True)
                        except Exception:
                            pass
                    try:
                        page.wait_for_timeout(300)
                    except Exception:
                        pass
                    if not _first_visible_match(page.get_by_text(guest_modal_text), limit=4):
                        settled = _wait_for_stepstone_page_transition(
                            page, transition_url, transition_text, timeout_ms=30000,
                        )
                        if not settled:
                            logger.warning(
                                "StepStone guest choice dismissed its modal, but the application page did not finish loading on %s",
                                host,
                            )
                            _save_application_checkpoint(page, job, "stepstone_guest_transition_timeout")
                            return
                        state["guest_path_followed"] = True
                        logger.info("Continued through StepStone guest dialog on %s", host)
                        _save_application_checkpoint(page, job, "stepstone_guest_modal_after")
                        return
                    try:
                        dialogs = page.get_by_role("dialog")
                        for d_index in range(min(dialogs.count(), 4)):
                            dialog = dialogs.nth(d_index)
                            if not dialog.is_visible(timeout=250):
                                continue
                            close_rx = re.compile(r"^(?:close|dismiss|schließen|schliessen)$", re.I)
                            close = _first_visible_match(dialog.get_by_role("button", name=close_rx), limit=2)
                            if close:
                                close.click(timeout=2000, force=True)
                                page.wait_for_timeout(300)
                                break
                            buttons = dialog.locator("button:visible")
                            for b_index in range(min(buttons.count(), 8)):
                                button = buttons.nth(b_index)
                                details = button.evaluate("""el => ({text:(el.innerText||'').trim(),
                                    aria:el.getAttribute('aria-label')||'', title:el.title||''})""")
                                if not any(str(details.get(k) or "").strip()
                                           for k in ("text", "aria", "title")):
                                    button.click(timeout=1500, force=True)
                                    page.wait_for_timeout(300)
                                    break
                    except Exception:
                        pass
                    # StepStone sometimes renders its sign-up upsell without
                    # dialog semantics. Close only a close control inside the
                    # ancestor containing this exact guest choice, then use the
                    # underlying guest link if it becomes visible.
                    if _first_visible_match(page.get_by_text(guest_modal_text), limit=4):
                        try:
                            # The close icon can be hidden inside an open shadow
                            # root, where page.evaluate(document.querySelectorAll)
                            # cannot see it. Anchor to the visible guest text and
                            # choose only a small button in the overlay's upper
                            # right corner (the X shown in the saved checkpoint).
                            choice = _first_visible_match(page.get_by_text(guest_modal_text), limit=4)
                            choice_box = choice.bounding_box() if choice else None
                            close_candidates = page.locator(
                                'button:visible, [role="button"]:visible, a[aria-label]:visible'
                            )
                            for close_index in range(min(close_candidates.count(), 60)):
                                candidate = close_candidates.nth(close_index)
                                box = candidate.bounding_box()
                                if not box or not choice_box:
                                    continue
                                upper_right_icon = (
                                    box["width"] <= 64 and box["height"] <= 64
                                    and box["x"] > choice_box["x"] + 180
                                    and choice_box["y"] - 420 < box["y"] < choice_box["y"] - 100
                                )
                                if not upper_right_icon:
                                    continue
                                candidate.click(timeout=1200, force=True)
                                page.wait_for_timeout(450)
                                if not _first_visible_match(page.get_by_text(guest_modal_text), limit=4):
                                    logger.info("Closed StepStone sign-up upsell using its visible close icon")
                                    break
                            if _first_visible_match(page.get_by_text(guest_modal_text), limit=4):
                                # The icon is rendered in an inaccessible site
                                # component on this StepStone modal. Its layout
                                # is centered, with the X at the upper-right;
                                # use that observed relative position only while
                                # the exact guest-upsell text is still visible.
                                viewport = page.evaluate(
                                    "() => ({width: window.innerWidth, height: window.innerHeight})"
                                )
                                page.mouse.click(
                                    round(viewport["width"] * 0.633),
                                    round(viewport["height"] * 0.111),
                                )
                                page.wait_for_timeout(400)
                                if not _first_visible_match(page.get_by_text(guest_modal_text), limit=4):
                                    logger.info("Closed StepStone sign-up upsell at its observed close-icon position")
                            closed = page.evaluate("""() => {
                              const norm = s => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                              const choice = [...document.querySelectorAll('body *')].find(el =>
                                el.children.length === 0 && norm(el.textContent) === 'nein, als gast fortfahren');
                              if (!choice) return false;
                              const visible = el => {
                                const r = el.getBoundingClientRect(), s = getComputedStyle(el);
                                return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden';
                              };
                              for (let root = choice.parentElement, depth = 0;
                                   root && root !== document.body && depth < 16;
                                   root = root.parentElement, depth++) {
                                const candidates = [...root.querySelectorAll('button,a,[role="button"],[aria-label],[title]')]
                                  .filter(visible);
                                const rootRect = root.getBoundingClientRect();
                                const close = candidates.find(el => /^(?:close|dismiss|schlie(?:ß|ss)en|×|x)$/.test(norm(
                                  [el.innerText, el.getAttribute('aria-label'), el.title].filter(Boolean).join(' ')
                                ))) || candidates.find(el => {
                                  const r = el.getBoundingClientRect();
                                  return r.width > 0 && r.height > 0 && r.width <= 64 && r.height <= 64 &&
                                    r.right >= rootRect.right - 88 && r.top <= rootRect.top + 72;
                                });
                                if (close) { close.click(); return true; }
                              }
                              return false;
                            }""")
                            if closed:
                                page.wait_for_timeout(400)
                                logger.info("Closed StepStone sign-up upsell to expose guest continuation")
                        except Exception as exc:
                            logger.debug("Could not close StepStone guest upsell (%s)", type(exc).__name__)
                    underlying_guest = re.compile(r"^weiter\s+als\s+gast$", re.I)
                    underlying_action = _first_visible_match(page.get_by_text(underlying_guest), limit=4)
                    if underlying_action:
                        _save_application_checkpoint(page, job, "stepstone_guest_link_before")
                        try:
                            underlying_action.evaluate("""el => {
                              const target = el.closest('a,button,[role="button"],[tabindex]') || el;
                              target.click();
                            }""")
                            page.wait_for_timeout(900)
                            if not _first_visible_match(page.get_by_text(underlying_guest), limit=4):
                                state["guest_path_followed"] = True
                                logger.info("Continued through StepStone guest link on %s", host)
                                _save_application_checkpoint(page, job, "stepstone_guest_link_after")
                                return
                        except Exception:
                            pass
            except Exception as exc:
                logger.debug("StepStone guest path click failed (%s)", type(exc).__name__)
        if (
            not state.get("guest_path_followed")
            and int(state.get("guest_path_click_count", 0) or 0) < 3
        ):
            guest_path = re.compile(
                r"^(?:continue as guest|proceed as guest|apply as guest|"
                r"weiter als gast|(?:nein,\s*)?als gast fortfahren|"
                r"ohne anmeldung fortfahren)$",
                re.I,
            )
            for role in ("button", "link"):
                try:
                    for _attempt in range(3 - int(state.get("guest_path_click_count", 0) or 0)):
                        guest_actions = page.get_by_role(role, name=guest_path)
                        action = _first_visible_match(guest_actions, limit=3)
                        if not action:
                            # Job boards sometimes render guest continuation as
                            # plain text inside a dialog, without button/link
                            # semantics (observed on StepStone's email gate).
                            try:
                                action = _first_visible_match(page.get_by_text(guest_path), limit=4)
                            except Exception:
                                action = None
                        if not action:
                            break
                        _save_application_checkpoint(page, job, "guest_continue_before")
                        action.click(timeout=5000)
                        state["guest_path_click_count"] = int(
                            state.get("guest_path_click_count", 0) or 0
                        ) + 1
                        try:
                            page.wait_for_timeout(700)
                        except Exception:
                            pass
                        remaining = page.get_by_role(role, name=guest_path)
                        if not _first_visible_match(remaining, limit=3):
                            try:
                                remaining_text = _first_visible_match(page.get_by_text(guest_path), limit=4)
                            except Exception:
                                remaining_text = None
                        else:
                            remaining_text = remaining
                        if not remaining_text:
                            _save_application_checkpoint(page, job, "guest_continue_after")
                            state["guest_path_followed"] = True
                            logger.info("Continued as guest on %s instead of requiring sign-in", host)
                            return
                    if state.get("guest_path_click_count", 0):
                        logger.info("Guest action remained visible on %s after clicking; treating gate as unresolved", host)
                except Exception:
                    continue
        if not state.get("email_registration_opened"):
            email_registration = re.compile(
                r"^(?:register with e-?mail|sign up with e-?mail|"
                r"registrieren mit e-?mail|mit e-?mail registrieren|per e-?mail registrieren)$",
                re.I,
            )
            for role in ("button", "link"):
                try:
                    actions = page.get_by_role(role, name=email_registration)
                    for index in range(min(actions.count(), 3)):
                        action = actions.nth(index)
                        if not action.is_visible(timeout=400):
                            continue
                        action.click(timeout=5000)
                        state["email_registration_opened"] = True
                        try:
                            page.wait_for_timeout(900)
                        except Exception:
                            pass
                        _local_account_login(engine, db_module, cfg, page, job, state)
                        return
                except Exception:
                    continue
        password_inputs = page.locator('input[type="password"]:visible')
        try:
            password_count = password_inputs.count()
        except Exception:
            password_count = 0
        # Marketing pages often advertise an account portal or a generic
        # "register" link. Treat those as a gate only after navigation reaches
        # an authentication route or a password form is present.
        auth_screen = bool(
            password_count > 0
            or state.get("email_registration_opened")
            or re.search(
                r"(?:^|/)(?:login|log-?in|sign-?in|auth|authwall|account|register|signup|create-account)(?:/|$)",
                path,
                re.I,
            )
        )
        if not auth_screen:
            return
        # Umantis application forms can create a reusable candidate account
        # as part of submitting the application. Their password field lives
        # on /Application/New/ beside the application fields, rather than on
        # a separate sign-in or registration page. Do not mistake this form
        # for an existing-account login gate; safe_fill_scope fills the
        # application and stores the generated credentials only after a
        # confirmed submission.
        umantis_application_create = bool(
            (host.endswith(".umantis.com") or host.endswith(".umantis.de"))
            and re.search(r"/vacancies/\d+/application/new(?:/|$)", path, re.I)
            and password_count == 1
        )
        if umantis_application_create:
            state["umantis_account_application"] = True
            state["registration_detected"] = True
            state["account_domain"] = host
            logger.info("Treating Umantis password field as account creation within the application form")
            return
        auth_host = host.removeprefix("www.")
        if auth_host in _FAILED_LOGIN_HOSTS:
            state["login_attempted"] = True
            state["account_required"] = (
                f"Saved credentials for {auth_host} were rejected earlier this run. "
                "Further sign-in attempts to this site were skipped."
            )
            logger.info("Skipping repeat sign-in to %s after an invalid-credentials response", auth_host)
            return
        body = page.locator("body").inner_text(timeout=700)
        # LinkedIn's /authwall route can render before its sign-in form. Do not
        # consume the one login attempt until the form controls actually exist;
        # safe_goto and fill_scope can then retry once the client-side form loads.
        email_selector = (
            'input[type="email"]:visible, input[autocomplete="username"]:visible, '
            'input[name*="email" i]:visible, input[name*="user" i]:visible, '
            'input[id*="username" i]:visible, input[name*="session_key" i]:visible'
        )
        email_inputs = page.locator(email_selector)
        try:
            email_count = email_inputs.count()
        except Exception:
            email_count = 0
        if (
            host == "jobware.de" or host.endswith(".jobware.de")
        ) and not password_count and not email_count:
            # Jobware's /account/login screen first offers "Anmelden mit
            # E-Mail". Its actual credential controls are inside the next
            # panel, so waiting for an email/password input on this screen
            # leaves saved Jobware accounts unused.
            try:
                email_login = page.get_by_role(
                    "button",
                    name=re.compile(r"(?:anmelden|login|sign in).*e[ -]?mail|e[ -]?mail.*(?:anmelden|login|sign in)", re.I),
                )
                if not email_login.count():
                    email_login = page.get_by_text(
                        re.compile(r"^(?:anmelden mit e-?mail|login with e-?mail)$", re.I)
                    )
                email_login = _first_visible_match(email_login, limit=4)
                if email_login:
                    _save_application_checkpoint(page, job, "jobware_email_login_before")
                    email_login.click(timeout=5000)
                    page.wait_for_timeout(900)
                    try:
                        password_count = password_inputs.count()
                        email_count = email_inputs.count()
                    except Exception:
                        password_count = email_count = 0
                    if password_count or email_count:
                        _save_application_checkpoint(page, job, "jobware_email_login_after")
                        _local_account_login(engine, db_module, cfg, page, job, state)
                        return
            except Exception as exc:
                logger.info("Could not open Jobware email sign-in (%s)", type(exc).__name__)
        if not password_count and not email_count:
            # LinkedIn's authwall often redirects before React mounts the
            # username/password controls. Wait for those controls directly
            # instead of marking the blank shell as a failed login attempt.
            try:
                page.wait_for_selector(
                    f'{email_selector}, input[type="password"]:visible',
                    state="visible",
                    timeout=7000,
                )
            except Exception:
                pass
            try:
                password_count = password_inputs.count()
                email_count = email_inputs.count()
            except Exception:
                password_count = email_count = 0
        if not password_count and not email_count:
            state["login_form_pending"] = True
            logger.info(
                "Sign-in controls are not visible yet for %s (path=%s); leaving auth retry open",
                host, path,
            )
            return
        state.pop("login_form_pending", None)
        try:
            new_password_field = page.locator('input[type="password"][autocomplete="new-password"]:visible').count() > 0
        except Exception:
            new_password_field = False
        login_path = bool(re.search(r"(?:^|/)(?:login|log-?in|sign-?in)(?:/|$)", path, re.I))
        stepstone_forgot_password_login = bool(
            (host == "stepstone.de" or host.endswith(".stepstone.de"))
            and password_count == 1
            and email_count >= 1
            and re.search(r"passwort vergessen|forgot (?:your )?password", body, re.I)
        )
        # The XING login screen contains a "Register now" link alongside its
        # email/password form. That link must not make an existing login form
        # look like account creation.
        is_existing_login_form = bool(
            password_count == 1
            and email_count >= 1
            and not new_password_field
            and re.search(r"welcome back|log\s*in|sign\s*in|anmelden|einloggen", body, re.I)
        )
        is_registration = bool(
            new_password_field
            or password_count > 1
            or page.locator(
                'input[name*="pwdConf" i]:visible, input[name*="passwordConfirm" i]:visible, '
                'input[name*="emailConf" i]:visible, input[name*="emailConfirm" i]:visible'
            ).count() > 0
            or re.search(r"/register(?:[/?#]|$)|/signup(?:[/?#]|$)", path, re.I)
            or (not login_path and re.search(
                r"\b(register now|register and apply|sign up now|create (?:an?\s+)?new account|"
                r"registrierung|konto erstellen|neues konto|registrieren)\b",
                body, re.I,
            ))
        ) and not stepstone_forgot_password_login and not is_existing_login_form
        if is_registration:
            state["registration_detected"] = True
        logger.info(
            "Authentication controls detected for %s (registration=%s, username=%s, password=%s)",
            host, is_registration, bool(email_count), bool(password_count),
        )
        credentials = saved_credentials()
        logger.info("Saved local account available for %s: %s", host, bool(credentials))
        if not credentials:
            state["login_attempted"] = True
            if is_registration:
                state["registration_detected"] = True
                state["account_required"] = _create_local_site_account(
                    engine, page, cfg, job or {}, state, password_inputs,
                )
            else:
                create_link = page.get_by_role(
                    "link",
                    name=re.compile(r"^(?:create (?:an? )?account|register|sign up|registrieren|konto erstellen)$", re.I),
                ).first
                create_button = page.get_by_role(
                    "button",
                    name=re.compile(r"^(?:create (?:an? )?account|register|sign up|registrieren|konto erstellen)$", re.I),
                ).first
                try:
                    action = create_link if create_link.count() and create_link.is_visible(timeout=500) else create_button
                    if action.count() and action.is_visible(timeout=500):
                        action.click(timeout=5000)
                        page.wait_for_timeout(900)
                        password_inputs = page.locator('input[type="password"]:visible')
                        state["registration_detected"] = True
                        state["account_required"] = _create_local_site_account(
                            engine, page, cfg, job or {}, state, password_inputs,
                        )
                    else:
                        state["account_required"] = "This site requires an account and no saved site credentials were found."
                except Exception as exc:
                    logger.info("Could not open the site's registration form (%s)", type(exc).__name__)
                    state["account_required"] = "This site requires an account and its registration form could not be opened."
            return
        if is_registration:
            # Never put candidate details or saved passwords into a new-account
            # form. Follow only a clear existing-member sign-in link.
            try:
                existing_login = re.compile(
                    r"already.*(?:member|linkedin)|existing (?:user|member)|sign in|log in|"
                    r"anmelden|anmeldung|einloggen",
                    re.I,
                )
                login_link = None
                login_tab_clicked = False
                # Some German job boards render the existing-account switch as
                # a tab in a registration modal (Jobware uses "Anmeldung" /
                # "Registrierung"), not as a link or button.
                for role in ("tab", "link", "button"):
                    try:
                        login_link = _first_visible_match(
                            page.get_by_role(role, name=existing_login),
                        )
                    except Exception:
                        login_link = None
                    if login_link:
                        break
                if not login_link:
                    try:
                        login_link = _first_visible_match(page.get_by_text(existing_login))
                    except Exception:
                        login_link = None
                is_stepstone = host == "stepstone.de" or host.endswith(".stepstone.de")
                is_german_account_tab_board = is_stepstone or host == "jobware.de" or host.endswith(".jobware.de")
                # StepStone and Jobware render their existing-account switch
                # as plain text in a custom tab on some application dialogs.
                # Those versions expose neither an accessible tab role nor a
                # usable broad text match, despite the visible "Anmeldung" tab.
                # Try an exact visible label, then a narrowly scoped DOM click.
                if not login_link and is_german_account_tab_board:
                    try:
                        login_link = _first_visible_match(
                            page.get_by_text(re.compile(r"^\s*Anmeldung\s*$", re.I)),
                        )
                    except Exception:
                        login_link = None
                if not login_link and is_german_account_tab_board:
                    try:
                        login_tab_clicked = bool(page.evaluate("""() => {
                          const rx = /^(?:anmeldung|anmelden|einloggen|login|log in|sign in)$/i;
                          const norm = value => (value || '').replace(/\\s+/g, ' ').trim();
                          for (const el of document.querySelectorAll(
                            '[role="tab"], button, a, [role="button"], [tabindex], div, span'
                          )) {
                            const label = norm(el.innerText || el.getAttribute('aria-label'));
                            if (!rx.test(label)) continue;
                            const rect = el.getBoundingClientRect();
                            const style = getComputedStyle(el);
                            if (!rect.width || !rect.height || style.display === 'none' ||
                                style.visibility !== 'visible') continue;
                            const target = el.closest(
                              'button, a, [role="tab"], [role="button"], [tabindex]'
                            ) || el;
                            target.click();
                            return true;
                          }
                          return false;
                        }"""))
                    except Exception as exc:
                        logger.debug("Could not activate StepStone Anmeldung tab (%s)", type(exc).__name__)
                if login_link or login_tab_clicked:
                    logger.info("Existing-account sign-in link found for %s", host)
                    _save_application_checkpoint(page, job, "account_login_tab_before")
                    if login_link:
                        href = (login_link.get_attribute("href") or "").strip()
                        if href.startswith("https://"):
                            page.goto(href, wait_until="domcontentloaded", timeout=20000)
                        else:
                            login_link.click(timeout=5000)
                    page.wait_for_timeout(1000)
                    # Jobware's Anmeldung tab first presents identity-provider
                    # choices. The email/password controls are behind a second
                    # "Anmelden mit E-Mail" action, so open that method before
                    # deciding the existing-account form is unavailable.
                    if host == "jobware.de" or host.endswith(".jobware.de"):
                        password_inputs = page.locator('input[type="password"]:visible')
                        email_inputs = page.locator(
                            'input[type="email"]:visible, input[autocomplete="username"]:visible, '
                            'input[name*="email" i]:visible, input[name*="user" i]:visible, '
                            'input[id*="username" i]:visible, input[name*="session_key" i]:visible'
                        )
                        if not password_inputs.count() or not email_inputs.count():
                            email_login = page.get_by_role(
                                "button",
                                name=re.compile(r"(?:anmelden|login|sign in).*e[ -]?mail|e[ -]?mail.*(?:anmelden|login|sign in)", re.I),
                            )
                            if not email_login.count():
                                email_login = page.get_by_text(
                                    re.compile(r"(?:anmelden|login|sign in).*e[ -]?mail|e[ -]?mail.*(?:anmelden|login|sign in)", re.I)
                                )
                            email_login = _first_visible_match(email_login)
                            if email_login:
                                _save_application_checkpoint(page, job, "account_email_login_before")
                                email_login.click(timeout=5000)
                                page.wait_for_timeout(900)
                    body = page.locator("body").inner_text(timeout=700)
                    path = urlsplit(page.url or "").path.casefold()
                    if re.search(r"register now|register and apply|sign up now|create (?:an?\s+)?new account", body, re.I) or re.search(
                        r"/register(?:[/?#]|$)|/signup(?:[/?#]|$)", path, re.I,
                    ):
                        raise RuntimeError("existing-account link stayed on registration form")
                    url = page.url or url
                    state["account_domain"] = (urlsplit(url).hostname or host).casefold()
                    logger.info(
                        "Followed existing-account sign-in link for %s (result path=%s)",
                        state["account_domain"], urlsplit(url).path,
                    )
                    _save_application_checkpoint(page, job, "account_login_tab_after")
                    password_inputs = page.locator('input[type="password"]:visible')
                    email_inputs = page.locator(
                        'input[type="email"]:visible, input[autocomplete="username"]:visible, '
                        'input[name*="email" i]:visible, input[name*="user" i]:visible, '
                        'input[id*="username" i]:visible, input[name*="session_key" i]:visible'
                    )
                    if host == "jobware.de" or host.endswith(".jobware.de"):
                        if password_inputs.count() != 1 or email_inputs.count() < 1:
                            raise RuntimeError("Jobware Anmeldung tab did not expose its existing-account login form")
                    is_registration = False
                else:
                    # StepStone accepts the confirmed base mailbox at its
                    # email-first gate, then presents a registration form whose
                    # only submit control is labeled "Bewerbung fortführen".
                    # This form can be reached after an older plus-address
                    # account was saved, so its mere presence is not evidence
                    # that the saved account matches the newly accepted email.
                    # Create and save a fresh local account only when the
                    # fallback address was explicitly selected and the page
                    # itself identifies this as registration.
                    is_stepstone = host == "stepstone.de" or host.endswith(".stepstone.de")
                    if (
                        is_stepstone
                        and state.get("registration_email")
                        and re.search(r"mit deiner registrierung stimmst du", body, re.I)
                        and password_inputs.count() == 1
                        and email_inputs.count() >= 1
                    ):
                        logger.info("Creating a StepStone account with the confirmed base registration email")
                        state["login_attempted"] = True
                        state["registration_detected"] = True
                        reason = _create_local_site_account(
                            engine, page, cfg, job or {}, state, password_inputs,
                            allow_continue_application=True,
                        )
                        if reason:
                            state["account_required"] = reason
                        else:
                            state.pop("account_required", None)
                        return
                    _save_application_checkpoint(page, job, "account_login_tab_not_found")
                    logger.info("No visible existing-account link found on %s registration page", host)
                    state["account_required"] = "This site requires an account, but the existing-account login link is unavailable."
                    return
            except Exception as exc:
                logger.info("Could not follow the existing-account sign-in link (%s)", type(exc).__name__)
                state["account_required"] = "This site requires an account, but the existing-account login page could not be reached."
                return

        email, password = credentials
        # These values are only filled into an existing login form locally.
        # They are never included in cfg, job data, prompts, logs, or AI screenshots.
        state["login_attempted"] = True
        logger.info(
            "Local sign-in form detected for %s (username control=%s, password control=%s)",
            host, bool(email_inputs.count()), bool(password_inputs.count()),
        )

        if email_inputs.count():
            email_control = email_inputs.first
            try:
                # StepStone locks the email value after its email-first gate.
                # Keep that confirmed account address and continue to the
                # editable password field instead of failing the whole login.
                if email_control.is_enabled(timeout=700) and email_control.is_editable(timeout=700):
                    email_control.fill(email, timeout=8000)
                else:
                    current_email = (email_control.input_value(timeout=700) or "").strip().casefold()
                    if current_email and current_email != email.strip().casefold():
                        raise RuntimeError("saved-account email does not match the locked login address")
            except Exception as exc:
                logger.info("Could not prepare local username control for %s (%s)", host, type(exc).__name__)
                state["account_required"] = "The site's existing-account email could not be verified automatically."
                return
        if password_inputs.count():
            password_control = password_inputs.first
            try:
                if not password_control.is_enabled(timeout=700) or not password_control.is_editable(timeout=700):
                    raise RuntimeError("password control is not editable")
                password_control.fill(password, timeout=8000)
            except Exception as exc:
                logger.info("Could not prepare local password control for %s (%s)", host, type(exc).__name__)
                state["account_required"] = "The site's saved password field could not be filled automatically."
                return
        button = page.get_by_role(
            "button",
            name=re.compile(
                r"^(?:sign in|sign in with password|log in|login|continue|einloggen|anmelden|anmelden mit passwort|weiter|"
                r"bewerbung fortführen|bewerbung fortsetzen)$", re.I,
            ),
        )
        submit_control = _first_visible_match(button)
        if not submit_control and (host == "stepstone.de" or host.endswith(".stepstone.de")):
            # StepStone sometimes renders its actual submit action ("Weiter")
            # as a non-semantic element. Do not click the separate
            # "Anmelden ohne Passwort" control: it starts a passwordless
            # email-code flow. Submit only when the saved password is present
            # and the exact observed continue control is enabled.
            try:
                password_present = bool(
                    (password_inputs.first.input_value(timeout=700) or "").strip()
                )
            except Exception:
                password_present = False
            if password_present:
                try:
                    continue_controls = page.get_by_text(
                        re.compile(r"^\s*Weiter\s*$", re.I),
                    )
                    for index in range(min(continue_controls.count(), 8)):
                        candidate = continue_controls.nth(index)
                        if candidate.is_visible(timeout=300) and candidate.is_enabled(timeout=300):
                            submit_control = candidate
                            break
                except Exception:
                    submit_control = None
        if submit_control:
            submit_control.click(timeout=5000)
            page.wait_for_timeout(1800)
            try:
                password_still_visible = page.locator('input[type="password"]:visible').count() > 0
            except Exception:
                password_still_visible = False
            logger.info("Local sign-in submitted for %s (password form remains=%s)", host, password_still_visible)
            if not password_still_visible and (host == "xing.com" or host.endswith(".xing.com")):
                # A disappearing password input does not prove XING accepted
                # the saved account. Capture the post-submit page only after
                # the password control is gone, then record whether the page
                # still exposes an explicit logged-out route. This makes the
                # repeated XING login cycle diagnosable without storing a
                # screenshot containing a password field.
                try:
                    post_login_body = page.locator("body").inner_text(timeout=700)
                    logged_out_route = bool(re.search(
                        r"\b(?:log\s*in|sign\s*in|anmelden|einloggen)\b",
                        post_login_body,
                        re.I,
                    ))
                    if not logged_out_route:
                        for role in ("button", "link"):
                            try:
                                login_cta = _first_visible_match(page.get_by_role(
                                    role,
                                    name=re.compile(r"^\s*(?:log\s*in|sign\s*in|anmelden|einloggen)\s*$", re.I),
                                ), limit=4)
                                if login_cta and login_cta.is_visible(timeout=300):
                                    logged_out_route = True
                                    break
                            except Exception:
                                continue
                    logger.info(
                        "XING sign-in result checkpoint (logged_out_route=%s, path=%s)",
                        logged_out_route, urlsplit(page.url or "").path,
                    )
                    if logged_out_route:
                        _FAILED_LOGIN_HOSTS.add(auth_host)
                        state["account_required"] = (
                            f"The saved credentials did not establish a signed-in session on {auth_host}. "
                            "No new account was created."
                        )
                    _save_application_checkpoint(page, job, "xing_account_login_after")
                except Exception as exc:
                    logger.info("Could not capture XING sign-in result (%s)", type(exc).__name__)
            if password_still_visible:
                try:
                    post_login_body = page.locator("body").inner_text(timeout=700)
                except Exception:
                    post_login_body = ""
                if re.search(
                    r"incorrect (?:username or )?password|username or password is incorrect|"
                    r"invalid (?:username|password|credentials)|falsches passwort|passwort ist falsch|"
                    r"anmeldedaten sind falsch|stimmen nicht überein|"
                    r"(?:eingegebenen )?zugangsdaten sind ungültig",
                    post_login_body,
                    re.I,
                ):
                    _FAILED_LOGIN_HOSTS.add(auth_host)
                    logger.warning("The site rejected saved credentials for %s; suppressing repeat attempts this run", auth_host)
                    # Do not create a replacement account after a saved login
                    # fails. This prevents duplicate accounts and repeat
                    # verification emails. Keep the saved credentials intact.
                    state["account_required"] = (
                        f"Saved credentials for {auth_host} were rejected. "
                        "No replacement account was created; check the saved login or verify the account."
                    )
        else:
            logger.info("No visible sign-in submit control was found for %s", host)
            state["account_required"] = "The saved login form has no usable sign-in control."
        if page.locator('input[type="password"]:visible').count() or (
            not password_inputs.count() and re.search(r"login|log-in|sign[-_ ]?in|account", urlsplit(page.url or url).path, re.I)
        ):
            state["account_required"] = "Saved credentials did not clear the sign-in form."
    except Exception as exc:
        logger.info("Local site sign-in did not complete (%s)", type(exc).__name__)
        state["account_required"] = "The site's account sign-in could not be completed automatically."


def _stepstone_email_gate(page, cfg: dict, state: dict | None = None) -> bool:
    """Advance StepStone's email-first sign-in or registration gate."""
    parsed = urlsplit(getattr(page, "url", "") or "")
    host = (parsed.hostname or "").casefold()
    if host != "stepstone.de" and not host.endswith(".stepstone.de"):
        return False
    if state is not None and state.get("stepstone_email_gate_rejected"):
        return False
    email_config = cfg.get("email") or {}
    # Prefer a known StepStone account for its email-first login gate. The
    # board checks the address before it reveals the password form, so entering
    # the stored mailbox lets the normal local credential flow take over on
    # the next step instead of falling into a registration path.
    saved_email = ""
    try:
        from integrations.accounts_log import get_account_for_hostname
        saved_account = get_account_for_hostname(page.url or "")
        if saved_account:
            saved_email = str(saved_account[0] or "").strip()
    except Exception:
        saved_email = ""
    # Use the base mailbox for every new-account registration flow. The
    # +ajob alias is reserved for application contact details and may be
    # rejected by registration forms before they reach account creation.
    email_address = saved_email or str(
        email_config.get("registration_fallback_email")
        or email_config.get("registration_email")
        or "candidate@example.com"
    ).strip()

    if not email_address:
        logger.info("StepStone email-first gate detected, but no confirmed application email is configured")
        _save_application_checkpoint(page, None, "stepstone_email_gate_missing_email")
        return False
    try:
        body = page.locator("body").inner_text(timeout=700)
        if not re.search(
            r"wir brauchen deine e-?mail-adresse|check.{0,30}ob du schon einen account|"
            r"logge dich ein oder registriere dich",
            body, re.I,
        ):
            return False
        _save_application_checkpoint(page, None, "stepstone_email_gate_before")
        email = page.locator(
            'input[type="email"]:visible, input[autocomplete="email"]:visible, '
            'input[name*="email" i]:visible'
        ).first
        if not email.count() or not email.is_visible(timeout=400):
            return False
        current_email = ""
        try:
            current_email = str(email.input_value(timeout=400) or "").strip()
        except Exception:
            pass
        last_submitted_email = str(
            (state or {}).get("stepstone_email_gate_last_submitted_email") or ""
        ).strip()
        # StepStone can show a second email gate after the guest path. The
        # first gate may have accepted the base mailbox while the next one
        # repopulates the +ajob alias from the application profile. Retry only
        # when this visible gate now contains a different value; this avoids
        # repeatedly clicking the same gate when it stays blocked.
        if (
            state is not None
            and state.get("stepstone_email_gate_attempted")
            and current_email
            and last_submitted_email
            and current_email.casefold() == last_submitted_email.casefold()
        ):
            return False
        if state is not None:
            state["stepstone_email_gate_attempted"] = True
        email.fill(email_address, timeout=3000)
        if state is not None:
            state["stepstone_email_gate_last_submitted_email"] = email_address
        continue_button = page.get_by_role(
            "button", name=re.compile(r"^(?:weiter mit e-?mail-adresse|weiter)$", re.I),
        ).first
        if not continue_button.count() or not continue_button.is_visible(timeout=400):
            return False
        continue_button.click(timeout=5000)
        page.wait_for_timeout(1200)
        after = page.locator("body").inner_text(timeout=1000)
        still_on_gate = bool(re.search(
            r"wir brauchen deine e-?mail-adresse|check.{0,30}ob du schon einen account", after, re.I,
        ))
        invalid_alias = bool(re.search(
            r"gib.{0,45}gültig.{0,35}e-?mail|(?:invalid|unacceptable).{0,35}e-?mail|"
            r"e-?mail.{0,35}(?:invalid|ungültig|unacceptable)|(?:enter|provide).{0,25}a valid e-?mail",
            after, re.I,
        ))
        fallback_email = str((cfg.get("email") or {}).get("registration_fallback_email") or "").strip()
        if still_on_gate and invalid_alias and fallback_email and fallback_email.casefold() != email_address.casefold():
            logger.info("StepStone rejected the account email alias; retrying the explicit base registration address")
            email.fill(fallback_email, timeout=3000)
            if state is not None:
                state["stepstone_email_gate_last_submitted_email"] = fallback_email
            continue_button.click(timeout=5000)
            page.wait_for_timeout(1200)
            after = page.locator("body").inner_text(timeout=1000)
            still_on_gate = bool(re.search(
                r"wir brauchen deine e-?mail-adresse|check.{0,30}ob du schon einen account", after, re.I,
            ))
            if state is not None:
                state["registration_email"] = fallback_email
                # The generic auth hook can mark its email-only probe as a
                # completed sign-in attempt before this gate advances. The
                # accepted fallback now leads to a distinct registration
                # form, so let the registration handler inspect it once.
                state.pop("login_attempted", None)
                state.pop("account_required", None)
            (cfg.setdefault("email", {}))["registration_email"] = fallback_email
        if still_on_gate:
            if state is not None:
                state["stepstone_email_gate_rejected"] = True
                state["account_required"] = (
                    "StepStone's account email gate rejected the confirmed address and did not advance after one retry."
                )
            logger.warning("StepStone email-first gate remained after the permitted account-email attempt")
            _save_application_checkpoint(page, None, "stepstone_email_gate_still_visible")
            return False
        if state is not None:
            state["registration_email"] = email_address
            state.pop("stepstone_email_gate_rejected", None)
            # Let the visible login or signup form handle the accepted email;
            # a previous probe may have left a stale account-required state.
            state.pop("login_attempted", None)
            state.pop("account_required", None)
        (cfg.setdefault("email", {}))["registration_email"] = email_address
        logger.info("StepStone email-first gate advanced")
        _save_application_checkpoint(page, None, "stepstone_email_gate_after")
        return True
    except Exception as exc:
        logger.info("StepStone email-first gate did not advance (%s)", type(exc).__name__)
        return False


def _open_linkedin_email_sign_in(page) -> bool:
    """Open LinkedIn's email/password form from its public-job sign-in modal."""
    email_sign_in = re.compile(
        r"^(?:mit e-mail einloggen|sign in with email|email sign in)$", re.I,
    )
    for role in ("button", "link"):
        try:
            action = page.get_by_role(role, name=email_sign_in).first
            if action.count() and action.is_visible(timeout=500):
                action.click(timeout=5000)
                page.wait_for_timeout(1000)
                logger.info("Opened LinkedIn email sign-in option via %s role", role)
                return True
        except Exception:
            continue
    try:
        action = page.get_by_text(email_sign_in, exact=True).first
        if action.count() and action.is_visible(timeout=500):
            action.click(timeout=5000)
            page.wait_for_timeout(1000)
            logger.info("Opened LinkedIn email sign-in option via visible text")
            return True
    except Exception:
        pass

    current_path = urlsplit(getattr(page, "url", "") or "").path.casefold()
    try:
        has_password_form = page.locator('input[type="password"]:visible').count() > 0
    except Exception:
        has_password_form = False
    if has_password_form or re.search(r"/(?:login|log-?in|sign-?in|auth|authwall|checkpoint)(?:/|$)", current_path):
        # On an authentication page, "Sign in" is the submit control. Never
        # click it here; _local_account_login must fill the saved credentials.
        return False

    sign_in = re.compile(r"^(?:einloggen|anmelden|sign in|log in)$", re.I)
    for role in ("button", "link"):
        try:
            action = page.get_by_role(role, name=sign_in).first
            if action.count() and action.is_visible(timeout=500):
                action.click(timeout=5000)
                page.wait_for_timeout(1500)
                logger.info("Opened LinkedIn sign-in modal via %s role", role)
                break
        except Exception:
            continue
    else:
        try:
            action = page.get_by_text(sign_in, exact=True).first
            if action.count() and action.is_visible(timeout=500):
                action.click(timeout=5000)
                page.wait_for_timeout(1000)
                logger.info("Opened LinkedIn sign-in modal via visible text")
        except Exception:
            pass

    for role in ("button", "link"):
        try:
            action = page.get_by_role(role, name=email_sign_in).first
            if action.count() and action.is_visible(timeout=500):
                action.click(timeout=5000)
                page.wait_for_timeout(1000)
                logger.info("Opened LinkedIn email sign-in option via %s role", role)
                return True
        except Exception:
            continue
    try:
        action = page.get_by_text(email_sign_in, exact=True).first
        if action.count() and action.is_visible(timeout=500):
            action.click(timeout=5000)
            page.wait_for_timeout(1000)
            logger.info("Opened LinkedIn email sign-in option via visible text")
            return True
    except Exception:
        pass
    return False


def _create_local_site_account(
    engine, page, cfg: dict, job: dict, state: dict, password_inputs,
    *, allow_continue_application: bool = False,
) -> str:
    """Create a detected account with confirmed local facts and save it encrypted."""
    try:
        body = page.locator("body").inner_text(timeout=1000)
    except Exception:
        body = ""
    if re.search(r"captcha|robot check|human verification|sicherheitsprüfung", body, re.I):
        return "A human verification challenge blocks account registration."

    profile = (cfg or {}).get("profile") or {}
    email_config = cfg.get("email") or {}
    # New site accounts always use the confirmed base mailbox. The +ajob alias
    # remains the candidate contact address for applications, not registration.
    email = str(
        email_config.get("registration_fallback_email")
        or email_config.get("registration_email")
        or "candidate@example.com"
    ).strip()
    registration_email = email
    first_name = str(profile.get("first_name") or "").strip()
    last_name = str(profile.get("last_name") or "").strip()
    phone = str(profile.get("phone") or "").strip()
    if not email or not password_inputs.count():
        return "Account registration needs a confirmed email and password field."

    alphabet = string.ascii_letters + string.digits + "!@#$%_-"
    password = "".join(secrets.choice(alphabet) for _ in range(28))
    password = (
        secrets.choice(string.ascii_uppercase)
        + secrets.choice(string.ascii_lowercase)
        + secrets.choice(string.digits)
        + secrets.choice("!@#$%_-")
        + password[4:]
    )
    missing: list[str] = []
    optional_consent = re.compile(
        r"talent\s*(?:pool|community|network|netzwerk)|newsletter|marketing|"
        r"job\s*(?:alert|recommendation|suggestion)|(?:future|other)\s+job\s+recommendations|"
        r"empfehlungen\s+für\s+(?:andere|weitere)|stellenangebote\s+erhalten",
        re.I,
    )
    decline_choice = re.compile(
        r"^\s*(?:no\b|nein\b|not\b|nicht\b|decline\b|disagree\b|opt\s*out\b|"
        r"keine\s+zustimmung\b|ich\s+m(?:ö|oe)chte\s+nicht\b|"
        r"m(?:ö|oe)chte\s+nicht\b|nicht\s+teilnehmen\b|nicht\s+speichern\b)",
        re.I,
    )
    controls = page.locator('input:visible, textarea:visible, select:visible')
    for index in range(min(controls.count(), 80)):
        field = controls.nth(index)
        try:
            meta = field.evaluate("""el => {
              const labels = [...document.querySelectorAll('label')]
                .filter(l => l.control === el || (el.id && l.htmlFor === el.id))
                .map(l => l.innerText || '').join(' ');
              return {type:(el.type || el.tagName || '').toLowerCase(), tag:(el.tagName || '').toLowerCase(), name:el.name || '',
                id:el.id || '', autocomplete:el.autocomplete || '', placeholder:el.placeholder || '',
                aria:el.getAttribute('aria-label') || '', label:labels,
                required:!!el.required || el.getAttribute('aria-required') === 'true',
                value:el.value || ''};
            }""")
        except Exception:
            continue
        hint = " ".join(str(meta.get(key) or "") for key in (
            "name", "id", "autocomplete", "placeholder", "aria", "label",
        )).casefold()
        kind = str(meta.get("type") or "").casefold()
        tag = str(meta.get("tag") or "").casefold()
        filled = False
        try:
            if kind == "password":
                field.fill(password)
                filled = True
            elif kind == "email" or re.search(r"e-?mail|username|user name", hint):
                field.fill(email)
                filled = True
            elif re.search(r"first.?name|given.?name|vorname", hint) and first_name:
                field.fill(first_name)
                filled = True
            elif re.search(r"last.?name|family.?name|surname|nachname", hint) and last_name:
                field.fill(last_name)
                filled = True
            elif re.search(r"phone|mobile|telefon|rufnummer", hint) and phone:
                field.fill(phone)
                filled = True
            elif tag == "select" and optional_consent.search(hint):
                # The candidate has explicitly asked us to decline optional
                # talent-pool/marketing consent. Select an explicit negative
                # option when the site requires a choice; never infer consent.
                options = field.locator("option")
                for option_index in range(min(options.count(), 40)):
                    option = options.nth(option_index)
                    option_text = (option.inner_text() or "").strip()
                    option_value = option.get_attribute("value") or ""
                    if decline_choice.search(option_text) or decline_choice.search(option_value):
                        field.select_option(value=option_value)
                        filled = True
                        break
                if not filled and meta.get("required") and not meta.get("value"):
                    missing.append("optional talent-pool or marketing consent has no safe decline option")
            elif kind == "checkbox":
                if optional_consent.search(hint):
                    # A required opt-in checkbox cannot be declined through
                    # this control, so stop before account submission.
                    if meta.get("required") and not meta.get("value"):
                        missing.append("required optional-consent checkbox cannot be accepted")
                elif meta.get("required") and re.search(
                    r"terms|conditions|privacy|datenschutz|nutzungsbedingungen", hint,
                ):
                    field.check()
                    filled = True
            elif kind in {"submit", "button", "file", "hidden"}:
                continue
        except Exception:
            if meta.get("required"):
                missing.append(str(meta.get("label") or meta.get("name") or "required field"))
            continue
        if meta.get("required") and not filled and not meta.get("value"):
            missing.append(str(meta.get("label") or meta.get("name") or "required field"))
    if missing:
        return "Account registration needs confirmed values for: " + ", ".join(missing[:5])

    create_options = (
        r"create account|create my account|register|register and apply|sign up|"
        r"registrieren|konto erstellen|account erstellen|profil erstellen"
    )
    if allow_continue_application:
        create_options += r"|bewerbung fortführen|bewerbung fortsetzen"
    create_rx = re.compile(rf"^(?:{create_options})$", re.I)
    actions = page.locator('button:visible, input[type="submit"]:visible')
    create_button = None
    for index in range(min(actions.count(), 40)):
        button = actions.nth(index)
        try:
            label = (button.inner_text() or "").strip()
            if not label:
                label = (button.get_attribute("value") or "").strip()
        except Exception:
            continue
        if create_rx.fullmatch(label):
            create_button = button
            break
    if create_button is None:
        return "Account registration needs a clear create-account control."
    try:
        create_button.click(timeout=8000)
        page.wait_for_timeout(1200)
        after = page.locator("body").inner_text(timeout=1000)
    except Exception:
        return "The account-registration form did not confirm its submission."

    verify_needed = bool(re.search(
        r"verify your email|check your inbox|confirmation email|confirm your email|"
        r"email verification|bestätigungs.?e-?mail|e-?mail bestätigen|postfach|"
        r"bestätigungscode|sicherheitscode|code wurde (?:an|per) e-?mail gesendet",
        after, re.I,
    ))
    if password_inputs.count() and re.search(
        r"register now|create an account|create account|registrieren|konto erstellen", after, re.I,
    ) and not verify_needed:
        return "The site did not confirm account creation."

    invalid_email_re = re.compile(
        r"(?:invalid|unacceptable|unsupported|not (?:a )?valid|must be valid).{0,50}e-?mail|"
        r"e-?mail.{0,50}(?:invalid|unacceptable|unsupported|must be valid)|"
        r"(?:enter|provide|use).{0,30}a valid e-?mail(?: address)?|"
        r"ungültig.{0,50}e-?mail|e-?mail.{0,50}ungültig|plus.address(?:ing)? .{0,30}(?:not supported|unsupported)",
        re.I,
    )
    native_email_invalid = False
    try:
        for index in range(min(controls.count(), 80)):
            field = controls.nth(index)
            meta = field.evaluate("el => ({type:(el.type||'').toLowerCase(), name:el.name||'', id:el.id||'', autocomplete:el.autocomplete||'', placeholder:el.placeholder||''})")
            hint = " ".join(str(meta.get(k) or "") for k in ("name", "id", "autocomplete", "placeholder")).casefold()
            if meta.get("type") == "email" or re.search(r"e-?mail|username|user name", hint):
                invalid = field.evaluate("el => el.type === 'email' && !el.validity.valid")
                native_email_invalid = native_email_invalid or (invalid if isinstance(invalid, bool) else False)
    except Exception:
        pass
    if invalid_email_re.search(after) or native_email_invalid:
        return "The site did not accept the confirmed base email address for account registration."

    try:
        from integrations.accounts_log import log_account
        log_account(
            PROJECT_ROOT / "logs" / "accounts.csv",
            str(job.get("company") or ""), str(job.get("title") or ""),
            str(job.get("_job_agent_original_url") or job.get("url") or page.url),
            registration_email, password,
        )
    except Exception:
        logger.exception("Could not save new site credentials to the encrypted vault")
        return "The site accepted account creation, but credentials could not be saved to the encrypted vault."

    state["registration_detected"] = True
    if verify_needed:
        # Complete mailbox verification locally when the page exposes a code
        # prompt or sends a confirmation link. Neither the mailbox password nor
        # the code/link is passed to an LLM.
        try:
            host = (urlsplit(page.url or "").hostname or "").casefold()
            if host == "jobware.de" or host.endswith(".jobware.de") or host.endswith(".jobware.net"):
                # Jobware hides its confirmation-code input behind a collapsed
                # second registration panel. Expand it before searching for a
                # visible code box; otherwise the fresh local Gmail code looks
                # like a link-only flow and the account remains unusable.
                confirmation_heading = re.compile(r"^Registrierung bestätigen$", re.I)
                for role in ("button", "heading"):
                    try:
                        matches = page.get_by_role(role, name=confirmation_heading)
                        heading = _first_visible_match(matches, limit=4)
                        if heading:
                            expanded = str(heading.get_attribute("aria-expanded") or "").casefold()
                            if expanded not in {"true", "1"}:
                                heading.click(timeout=2500)
                                page.wait_for_timeout(350)
                            break
                    except Exception:
                        continue
                if not engine._has_code_input(page):
                    try:
                        matches = page.get_by_text(confirmation_heading)
                        for index in range(min(matches.count(), 5)):
                            heading = matches.nth(index)
                            if not heading.is_visible(timeout=200):
                                continue
                            expanded = str(heading.get_attribute("aria-expanded") or "").casefold()
                            if expanded not in {"true", "1"}:
                                heading.click(timeout=2500)
                                page.wait_for_timeout(350)
                            if engine._has_code_input(page):
                                break
                    except Exception:
                        pass
            has_code_input = bool(engine._has_code_input(page))
            body_text = page.locator("body").inner_text(timeout=1000)
            jobware_code_flow = bool(
                host == "jobware.de" or host.endswith(".jobware.de") or host.endswith(".jobware.net")
            )
            visible_code_input = has_code_input
            if jobware_code_flow:
                try:
                    visible_code_input = page.locator(
                        "input[id*='security-input']:visible, input[id*='security_code']:visible, "
                        "input[id*='security']:visible, input[name*='verification_code']:visible, "
                        "input[name*='security_code']:visible, input[name*='security']:visible, "
                        "input[id*='code']:visible, input[name*='code']:visible, "
                        "input[aria-label*='code' i]:visible, input[maxlength='1']:visible, "
                        "input[autocomplete='one-time-code']:visible"
                    ).count() > 0
                except Exception:
                    visible_code_input = False
            code_prompt = bool(
                visible_code_input
                and (
                    engine._CODE_PROMPT_RE.search(body_text)
                    or jobware_code_flow
                )
            )
            if jobware_code_flow:
                logger.info(
                    "Jobware registration confirmation panel check: code_input=%s visible_code_input=%s code_prompt=%s",
                    has_code_input,
                    visible_code_input,
                    code_prompt,
                )
            sent_recently = datetime.now(timezone.utc) - timedelta(seconds=30)
            code_entered = False
            if code_prompt and (
                (cfg.get("email") or {}).get("app_password")
                or (cfg.get("email") or {}).get("provider") == "gmail_api"
            ):
                original_code_prompt = engine._CODE_PROMPT_RE
                if jobware_code_flow:
                    # The code input itself is the site-specific verification
                    # gate even when Jobware's accordion omits explanatory
                    # wording from the visible page text.
                    engine._CODE_PROMPT_RE = re.compile(
                        original_code_prompt.pattern + r"|registrierung bestätigen|registrierungscode",
                        original_code_prompt.flags,
                    )
                try:
                    # Confirmation mail can arrive after the first Gmail API
                    # query. Retry locally while the verification window is
                    # open instead of polling the mailbox once and abandoning
                    # a code that arrives a few seconds later.
                    for attempt in range(18):
                        code_entered = engine.try_email_code(page, cfg, job, since_dt=sent_recently)
                        if code_entered:
                            break
                        if attempt < 17:
                            page.wait_for_timeout(5000)
                finally:
                    engine._CODE_PROMPT_RE = original_code_prompt
                if code_entered:
                    if jobware_code_flow:
                        _save_application_checkpoint(page, job, "jobware_confirmation_code_entered")
                    confirm = re.compile(
                        r"^(?:verify|confirm|continue|submit|bestätigen|registrierung bestätigen|"
                        r"code bestätigen|weiter)$",
                        re.I,
                    )
                    for role in ("button", "link"):
                        try:
                            actions = page.get_by_role(role, name=confirm)
                            action = None
                            for action_index in range(min(actions.count(), 8)):
                                candidate = actions.nth(action_index)
                                if not candidate.is_visible(timeout=300):
                                    continue
                                expanded = str(candidate.get_attribute("aria-expanded") or "").casefold()
                                label = str(candidate.inner_text(timeout=300) or "").strip()
                                # The accordion heading has the same text as
                                # the confirmation step. Do not click it again
                                # after entering a code, since that collapses
                                # the actual code form instead of confirming it.
                                if expanded in {"true", "1"}:
                                    continue
                                if jobware_code_flow and not re.search(
                                    r"code|verif|bestätig|registrierung|confirm|submit|weiter|continue",
                                    label, re.I,
                                ):
                                    continue
                                action = candidate
                                break
                            if action:
                                action.click(timeout=5000)
                                page.wait_for_timeout(1200)
                                after = page.locator("body").inner_text(timeout=1000)
                                code_still_required = bool(engine._has_code_input(page))
                                if not code_still_required and not re.search(
                                    r"bestätigungscode|sicherheitscode|verification code|security code|"
                                    r"incorrect code|invalid code|falscher code|ungültig",
                                    after, re.I,
                                ):
                                    verify_needed = False
                                if jobware_code_flow:
                                    _save_application_checkpoint(page, job, "jobware_confirmation_code_result")
                                break
                        except Exception:
                            continue
            if verify_needed and (
                (cfg.get("email") or {}).get("app_password")
                or (cfg.get("email") or {}).get("provider") == "gmail_api"
            ):
                # Some boards require a one-click verification link instead
                # of a code. Open it locally only when its host belongs to the
                # site where this account was created.
                from integrations.email_reader import EmailReader
                email_cfg = cfg.get("email") or {}
                reader = EmailReader(
                    imap_host=str(email_cfg.get("imap_host") or "imap.gmail.com"),
                    email_addr=str(email_cfg.get("address") or email_cfg.get("email") or ""),
                    password=str(email_cfg.get("app_password") or ""),
                    provider=str(email_cfg.get("provider") or "imap"),
                )
                code, verification_link = reader.poll_for_code_or_link(timeout=90, interval=10)
                if code and not verification_link and not jobware_code_flow:
                    # The first scoped polling window may have ended just
                    # before the site sent its code. Re-run the site-scoped
                    # Gmail lookup once so it selects a fresh code for this
                    # company and this form, then enter it locally.
                    try:
                        code_entered = engine.try_email_code(page, cfg, job, since_dt=sent_recently)
                    except Exception:
                        code_entered = False
                    if code_entered:
                        confirm = re.compile(
                            r"^(?:verify|confirm|continue|submit|bestätigen|code bestätigen|weiter)$",
                            re.I,
                        )
                        for role in ("button", "link"):
                            try:
                                actions = page.get_by_role(role, name=confirm)
                                action = _first_visible_match(actions, limit=8)
                                if not action:
                                    continue
                                action.click(timeout=5000)
                                page.wait_for_timeout(1200)
                                after = page.locator("body").inner_text(timeout=1000)
                                if not engine._has_code_input(page) and not re.search(
                                    r"bestätigungscode|sicherheitscode|verification code|security code|"
                                    r"incorrect code|invalid code|falscher code|ungültig",
                                    after, re.I,
                                ):
                                    verify_needed = False
                                break
                            except Exception:
                                continue
                if verification_link and not code:
                    site_host = (urlsplit(page.url).hostname or "").casefold().removeprefix("www.")
                    link_host = (urlsplit(verification_link).hostname or "").casefold().removeprefix("www.")
                    same_site = bool(site_host and link_host and (
                        link_host == site_host
                        or link_host.endswith("." + site_host)
                        or site_host.endswith("." + link_host)
                    ))
                    if same_site:
                        page.goto(verification_link, wait_until="domcontentloaded", timeout=20000)
                        page.wait_for_timeout(1000)
                        after = page.locator("body").inner_text(timeout=1000)
                        if not re.search(
                            r"verify your email|check your inbox|confirmation email|confirm your email|"
                            r"email verification|bestätigungs.?e-?mail|e-?mail bestätigen|postfach|"
                            r"bestätigungscode|sicherheitscode|code wurde (?:an|per) e-?mail gesendet",
                            after, re.I,
                        ):
                            verify_needed = False
                    else:
                        logger.info(
                            "Ignored registration verification link on a different host (site=%s)",
                            site_host or "unknown",
                        )
        except Exception as exc:
            logger.info("Local account email verification did not complete (%s)", type(exc).__name__)
    if verify_needed:
        return "The site created the account and its credentials were saved locally. Email verification is required before applying."
    return ""


def _enforce_authorized_consent_choices(scope) -> int:
    """Confirm required application privacy notices and decline optional opt-ins locally."""
    try:
        return int(scope.evaluate(r"""() => {
            const optional = /interview recording|recording.{0,100}(?:interview|voluntary)|metaview|talent\s*(?:pool|community|network)|bewerberpool|marketing|newsletter|job alerts?|follow.{0,100}(?:company|page)|stay up to date|updates from|promotional|special offers|tochtergesellschaft(?:en)?|subsidiaries|affiliates|group companies|weitergabe.{0,100}(?:bewerbung|daten)|forward.{0,100}(?:application|data)|share.{0,100}(?:application|data)/i;
            const privacy = /privacy|datenschutz|bewerberdatenschutz|data protection/i;
            const affirmative = /confirm|bestätige|bestaetige|agree|stimme zu|acknowledge|accept|\byes\b|\bja\b|ja.{0,120}(?:datenschutz|privacy).{0,120}(?:gelesen|read|zur kenntnis genommen)/i;
            const privacyAffirmative = /confirm|bestätige|bestaetige|agree|acknowledge|accept|read.{0,40}understood|\byes\b|\bja\b|ja.{0,120}(?:datenschutz|privacy).{0,120}(?:gelesen|read|zur kenntnis genommen)/i;
            const negative = /\b(?:no|nein|not|nicht|decline|disagree|refuse|do not|don't|ablehnen|lehne ab)\b/i;
            const controls = el => [...(el.querySelectorAll('input[type="radio"],input[type="checkbox"],[role="radio"],[role="checkbox"]') || [])];
            const consentSelectContext = select => {
                const associated = (select.labels ? [...select.labels].map(label => label.innerText || '').join(' ') : '')
                    || select.getAttribute('aria-label')
                    || (select.getAttribute('aria-labelledby') || '').split(/\s+/).map(id => document.getElementById(id)?.innerText || '').join(' ');
                if (optional.test(associated) || (privacy.test(associated) && requiredText(associated))) return associated;
                for (let p = select.parentElement, depth = 0; p && depth < 8; p = p.parentElement, depth++) {
                    const text = (p.innerText || '').replace(/\s+/g, ' ').trim();
                    const count = p.querySelectorAll('input:not([type="hidden"]),select,textarea,[role="radio"],[role="checkbox"]').length;
                    if (count > 1 || text.length > 800) break;
                    if (optional.test(text) || (privacy.test(text) && requiredText(text))) return text;
                }
                return '';
            };
            const controlText = el => {
                const label = el.closest('label') || (el.id ? document.querySelector(`label[for="${CSS.escape(el.id)}"]`) : null);
                const labelled = (el.getAttribute('aria-labelledby') || '').split(/\s+/)
                    .map(id => document.getElementById(id)?.innerText || '').join(' ');
                const parent = el.parentElement?.innerText || '';
                return ((label && label.innerText) || labelled || el.getAttribute('aria-label') || el.value || parent).trim();
            };
            const requiredText = text => /\*|\brequired\b|\berforderlich\b|\bpflichtfeld\b/i.test(text || '');
            const checked = el => el.type === 'checkbox' || el.getAttribute('role') === 'checkbox'
                ? el.checked === true || el.getAttribute('aria-checked') === 'true'
                : el.checked === true || el.getAttribute('aria-checked') === 'true';
            const choose = (el, wanted) => {
                if (!el || checked(el) === wanted) return false;
                const label = el.closest('label') || (el.id ? document.querySelector(`label[for="${CSS.escape(el.id)}"]`) : null);
                if (label) label.click(); else el.click();
                if (checked(el) !== wanted && el.tagName === 'INPUT') {
                    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'checked')?.set;
                    if (setter) setter.call(el, wanted); else el.checked = wanted;
                    el.dispatchEvent(new Event('input', {bubbles:true}));
                    el.dispatchEvent(new Event('change', {bubbles:true}));
                }
                return checked(el) === wanted;
            };
            let changed = 0;
            const handled = new Set();
            // Make radio choices using their own group, below. A broad form
            // ancestor may contain both required privacy consent and an
            // optional talent-pool choice, so it cannot define either scope.
            const radios = [...document.querySelectorAll('input[type="radio"],[role="radio"]')];
            const groups = [];
            for (const radio of radios) {
                const name = radio.getAttribute('name');
                let group = name ? radios.filter(el => el.getAttribute('name') === name) : [];
                if (group.length < 2) {
                    let container = radio.parentElement;
                    for (let depth = 0; container && depth < 25; depth++, container = container.parentElement) {
                        const members = controls(container).filter(el => el.type === 'radio' || el.getAttribute('role') === 'radio');
                        if (members.length >= 2 && members.length <= 8) { group = members; break; }
                    }
                }
                if (!group.length) group = [radio];
                const groupKey = group.map(el => el.id || el.getAttribute('name') || controlText(el)).join('|');
                if (handled.has(groupKey)) continue;
                handled.add(groupKey);
                let container = radio.parentElement;
                let optionalContainer = null;
                let privacyContainer = null;
                for (let depth = 0; container && depth < 25; depth++, container = container.parentElement) {
                    const text = container.innerText || '';
                    const members = controls(container).filter(el => el.type === 'radio' || el.getAttribute('role') === 'radio');
                    // Keep a nearby consent choice scoped to its own radio
                    // group. A broad form ancestor can contain the salutation
                    // group plus a separate required privacy checkbox; treating
                    // that ancestor as the radio group's label blocks valid forms.
                    const scopedControlCount = controls(container).length;
                    if (!optionalContainer && optional.test(text) && group.length >= 2
                        && members.length === group.length && scopedControlCount === group.length) optionalContainer = container;
                    if (!privacyContainer && privacy.test(text) && requiredText(text)
                        && members.length === group.length && scopedControlCount === group.length) privacyContainer = container;
                    if (optionalContainer && privacyContainer) break;
                }
                if (optionalContainer) {
                    const optOut = group.find(el => negative.test(controlText(el)));
                    if (optOut && !checked(optOut) && choose(optOut, true)) changed++;
                }
                if (privacyContainer && !optionalContainer) {
                    const candidates = group.length ? group : controls(privacyContainer);
                    const confirm = candidates.find(el => privacyAffirmative.test(controlText(el)) && !negative.test(controlText(el)));
                    if (confirm && !checked(confirm) && choose(confirm, true)) changed++;
                }
            }
            for (const control of [...document.querySelectorAll('input[type="checkbox"],[role="checkbox"]')]) {
                const statement = controlText(control);
                const requiredConsentStatement = /\b(?:ich\s+(?:stimme\s+zu|willige\s+.{0,120}\s+ein)|i\s+(?:agree|consent)|ja\s*,?\s*ich\s+habe\s+.{0,160}(?:datenschutz|privacy).{0,120}(?:gelesen|read|zur\s+kenntnis\s+genommen))\b/i.test(statement);
                const explicitlyRequired = control.required === true || control.getAttribute('aria-required') === 'true';
                let requiredConsentContext = explicitlyRequired;
                for (let parent = control.parentElement, depth = 0; parent && depth < 8 && !requiredConsentContext; parent = parent.parentElement, depth++) {
                    const contextText = (parent.innerText || '').replace(/\s+/g, ' ').trim();
                    if (/(?:dieses feld ist erforderlich|\brequired\b|\bpflichtfeld\b|\bpflichtangabe\b|\*)/i.test(contextText)) {
                        requiredConsentContext = true;
                        break;
                    }
                }
                if (requiredConsentStatement && requiredConsentContext && !optional.test(statement)
                    && !checked(control) && choose(control, true)) changed++;
                // LinkedIn and similar ATS pages often put independent
                // checkboxes in one dialog. Their optional copy lives in the
                // control's accessible name, while walking upward reaches an
                // ancestor containing multiple controls and exits before the
                // optional-context check below. Handle the explicit name
                // first so a preselected Follow/marketing opt-in is cleared.
                if (checked(control) && optional.test(statement)) {
                    if (choose(control, false)) changed++;
                }
                if (checked(control)) {
                    let container = control.parentElement;
                    for (let depth = 0; container && depth < 25; depth++, container = container.parentElement) {
                        const text = container.innerText || '';
                        if (controls(container).length > 1) break;
                        if (optional.test(text)) {
                            if (choose(control, false)) changed++;
                            break;
                        }
                        if (controls(container).length > 8 && privacy.test(text)) break;
                    }
                }
                if (!privacy.test(controlText(control))) {
                    let container = control.parentElement;
                    let privacyContainer = null;
                    for (let depth = 0; container && depth < 25; depth++, container = container.parentElement) {
                        const text = container.innerText || '';
                        if (controls(container).length > 1) break;
                        if (privacy.test(text) && requiredText(text)) {
                            privacyContainer = container;
                            break;
                        }
                        if (controls(container).length > 8) break;
                    }
                    if (privacyContainer && !checked(control) && requiredText(privacyContainer.innerText || '') && choose(control, true)) changed++;
                }
            }
            for (const select of [...document.querySelectorAll('select')]) {
                const context = consentSelectContext(select);
                if (!context) continue;
                const opts = [...select.options];
                const optOut = opts.find(o => negative.test(`${o.text} ${o.value}`));
                const privacyChoice = opts.find(o => privacyAffirmative.test(`${o.text} ${o.value}`)
                    && !negative.test(`${o.text} ${o.value}`));
                const wanted = optional.test(context) ? optOut : privacyChoice;
                if (wanted && select.value !== wanted.value) {
                    select.value = wanted.value;
                    select.dispatchEvent(new Event('input', {bubbles:true}));
                    select.dispatchEvent(new Event('change', {bubbles:true}));
                    changed++;
                }
            }
            return changed;
        }""") or 0)
    except Exception:
        return 0


def _authorized_consent_issues(scope) -> list[str]:
    """Return any required privacy choice left blank or optional opt-in still selected."""
    try:
        result = scope.evaluate(r"""() => {
            const optional = /interview recording|recording.{0,100}(?:interview|voluntary)|metaview|talent\s*(?:pool|community|network)|bewerberpool|marketing|newsletter|job alerts?|follow.{0,100}(?:company|page)|stay up to date|updates from|promotional|special offers|tochtergesellschaft(?:en)?|subsidiaries|affiliates|group companies|weitergabe.{0,100}(?:bewerbung|daten)|forward.{0,100}(?:application|data)|share.{0,100}(?:application|data)/i;
            const privacy = /privacy|datenschutz|bewerberdatenschutz|data protection/i;
            const affirmative = /confirm|bestätige|bestaetige|agree|stimme zu|acknowledge|accept|\byes\b|\bja\b|ja.{0,120}(?:datenschutz|privacy).{0,120}(?:gelesen|read|zur kenntnis genommen)/i;
            const privacyAffirmative = /confirm|bestätige|bestaetige|agree|acknowledge|accept|read.{0,40}understood|\byes\b|\bja\b|ja.{0,120}(?:datenschutz|privacy).{0,120}(?:gelesen|read|zur kenntnis genommen)/i;
            const negative = /\b(?:no|nein|not|nicht|decline|disagree|refuse|do not|don't|ablehnen|lehne ab)\b/i;
            const controls = el => [...(el.querySelectorAll('input[type="radio"],input[type="checkbox"],[role="radio"],[role="checkbox"]') || [])];
            const requiredText = text => /\*|\brequired\b|\berforderlich\b|\bpflichtfeld\b/i.test(text || '');
            const consentSelectContext = select => {
                const associated = (select.labels ? [...select.labels].map(label => label.innerText || '').join(' ') : '')
                    || select.getAttribute('aria-label')
                    || (select.getAttribute('aria-labelledby') || '').split(/\s+/).map(id => document.getElementById(id)?.innerText || '').join(' ');
                if (optional.test(associated) || (privacy.test(associated) && requiredText(associated))) return associated;
                for (let p = select.parentElement, depth = 0; p && depth < 8; p = p.parentElement, depth++) {
                    const text = (p.innerText || '').replace(/\s+/g, ' ').trim();
                    const count = p.querySelectorAll('input:not([type="hidden"]),select,textarea,[role="radio"],[role="checkbox"]').length;
                    if (count > 1 || text.length > 800) break;
                    if (optional.test(text) || (privacy.test(text) && requiredText(text))) return text;
                }
                return '';
            };
            const label = el => {
                const found = el.closest('label') || (el.id ? document.querySelector(`label[for="${CSS.escape(el.id)}"]`) : null);
                const labelled = (el.getAttribute('aria-labelledby') || '').split(/\s+/).map(id => document.getElementById(id)?.innerText || '').join(' ');
                return ((found && found.innerText) || labelled || el.getAttribute('aria-label') || el.value || el.parentElement?.innerText || '').trim();
            };
            const checked = el => el.checked === true || el.getAttribute('aria-checked') === 'true';
            const visible = el => {
                if (!el) return false;
                const style = getComputedStyle(el);
                if (style.display === 'none' || style.visibility === 'hidden') return false;
                if (el.getClientRects().length) return true;
                const associated = el.closest('label') || (el.id ? document.querySelector(`label[for="${CSS.escape(el.id)}"]`) : null);
                return !!(associated && associated.getClientRects().length && getComputedStyle(associated).visibility !== 'hidden');
            };
            const issues = [];
            const radios = [...document.querySelectorAll('input[type="radio"],[role="radio"]')].filter(visible);
            const visited = new Set();
            for (const radio of radios) {
                const name = radio.getAttribute('name');
                let group = name ? radios.filter(el => el.getAttribute('name') === name) : [];
                if (group.length < 2) {
                    for (let p = radio.parentElement, depth = 0; p && depth < 25; p = p.parentElement, depth++) {
                        const members = controls(p).filter(el => el.type === 'radio' || el.getAttribute('role') === 'radio');
                        if (members.length >= 2 && members.length <= 8) { group = members; break; }
                    }
                }
                if (!group.length) group = [radio];
                const key = group.map(el => el.id || el.getAttribute('name') || label(el)).join('|');
                if (visited.has(key)) continue;
                visited.add(key);
                let optionalText = '';
                let privacyText = '';
                for (let p = radio.parentElement, depth = 0; p && depth < 25; p = p.parentElement, depth++) {
                    const current = p.innerText || '';
                    const memberCount = controls(p).filter(el => el.type === 'radio' || el.getAttribute('role') === 'radio').length;
                    const scopedControlCount = controls(p).length;
                    if (!optionalText && optional.test(current) && current.length < 2500
                        && memberCount === group.length && scopedControlCount === group.length) optionalText = current;
                    if (!privacyText && privacy.test(current) && /\*|\brequired\b|\berforderlich\b|\bpflichtfeld\b/i.test(current)
                        && current.length < 2500 && memberCount === group.length
                        && scopedControlCount === group.length) privacyText = current;
                    if (optionalText && privacyText) break;
                }
                const choices = group.map(el => ({el, label: label(el), checked: checked(el)}));
                if (optionalText && choices.some(c => c.checked && !negative.test(c.label))) {
                    issues.push('Optional talent-pool or marketing consent is still selected.');
                }
                if (privacyText && !optionalText && !choices.some(c => c.checked && privacyAffirmative.test(c.label) && !negative.test(c.label))) {
                    issues.push('Required privacy confirmation is not selected.');
                }
            }
            for (const box of document.querySelectorAll('input[type="checkbox"],[role="checkbox"]')) {
                if (!visible(box)) continue;
                const statement = label(box);
                const requiredConsentStatement = /\b(?:ich\s+(?:stimme\s+zu|willige\s+.{0,120}\s+ein)|i\s+(?:agree|consent)|ja\s*,?\s*ich\s+habe\s+.{0,160}(?:datenschutz|privacy).{0,120}(?:gelesen|read|zur\s+kenntnis\s+genommen))\b/i.test(statement);
                let requiredConsentContext = box.required === true || box.getAttribute('aria-required') === 'true';
                for (let p = box.parentElement, depth = 0; p && depth < 8 && !requiredConsentContext; p = p.parentElement, depth++) {
                    const contextText = (p.innerText || '').replace(/\s+/g, ' ').trim();
                    if (/(?:dieses feld ist erforderlich|\brequired\b|\bpflichtfeld\b|\bpflichtangabe\b|\*)/i.test(contextText)) {
                        requiredConsentContext = true;
                        break;
                    }
                }
                if (requiredConsentStatement && requiredConsentContext && !optional.test(statement) && !checked(box)) {
                    issues.push('Required privacy confirmation is not selected.');
                }
                // An independent checkbox can carry its opt-in text as an
                // accessible name even when its shared dialog has several
                // unrelated controls. Treat that explicit name as context.
                let optionalText = optional.test(statement) ? statement : '';
                let privacyText = '';
                for (let p = box.parentElement, depth = 0; p && depth < 25; p = p.parentElement, depth++) {
                    const current = p.innerText || '';
                    const memberCount = controls(p).length;
                    if (memberCount > 1) break;
                    if (!optionalText && optional.test(current) && current.length < 2500) optionalText = current;
                    if (!privacyText && privacy.test(current) && /\*|\brequired\b|\berforderlich\b|\bpflichtfeld\b/i.test(current)
                        && current.length < 2500) privacyText = current;
                    if (optionalText && privacyText) break;
                }
                if (optionalText && checked(box)) issues.push('Optional talent-pool or marketing consent is still selected.');
                if (privacyText && !checked(box)) issues.push('Required privacy confirmation is not selected.');
            }
            for (const select of [...document.querySelectorAll('select')]) {
                if (!visible(select)) continue;
                const context = consentSelectContext(select);
                if (!context) continue;
                const selected = select.selectedOptions[0];
                const answer = selected ? `${selected.text} ${selected.value}` : '';
                if (optional.test(context) && answer && !negative.test(answer)) issues.push('Optional data-sharing consent is still selected.');
                if (privacy.test(context) && /\*|\brequired\b|\berforderlich\b|\bpflichtfeld\b/i.test(context)
                    && !privacyAffirmative.test(answer)) issues.push('Required privacy confirmation is not selected.');
            }
            return [...new Set(issues)];
        }""")
        return [str(item) for item in (result or [])]
    except Exception:
        return []


def _format_confirmed_date_for_label(value: str, label: str) -> str:
    """Format a confirmed ISO/day-first date only when the form specifies a format."""
    clean = str(value or "").strip()
    if not re.search(r"tt\s*[./-]\s*mm\s*[./-]\s*j{2,4}|dd\s*[./-]\s*mm\s*[./-]\s*y{2,4}", str(label or ""), re.I):
        return clean
    day_first = re.fullmatch(r"(\d{1,2})[./-](\d{1,2})[./-](\d{4})", clean)
    year_first = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", clean)
    if day_first:
        return f"{int(day_first.group(1)):02d}.{int(day_first.group(2)):02d}.{day_first.group(3)}"
    if year_first:
        return f"{year_first.group(3)}.{year_first.group(2)}.{year_first.group(1)}"
    return clean


def _set_confirmed_contact_fields(page, profile: dict) -> tuple[int, list[str]]:
    """Correct only clearly labeled address and birthplace controls from confirmed data."""
    values = {
        "salutation": (str(profile.get("salutation") or "").strip(), r"salutation|anredetitel|\banrede\b"),
        "country": (str(profile.get("country") or "").strip(), r"\b(?:country|land)\b"),
        "street_address": (
            " ".join(x for x in (str(profile.get("street") or "").strip(),
                                  str(profile.get("house_number") or "").strip()) if x),
            r"(?:straße|strasse|street)\s*(?:und|and|&)\s*(?:hausnummer|house\s*(?:number|no\.?|nr\.?))",
        ),
        "street": (str(profile.get("street") or "").strip(), r"street|straße|strasse|address line 1"),
        "house_number": (str(profile.get("house_number") or "").strip(), r"house\s*(?:number|no\.?|nr\.?)|hausnummer"),
        "zip_code": (str(profile.get("zip_code") or profile.get("postal_code") or "").strip(), r"postal|postleitzahl|\bplz\b|zip code"),
        "city": (str(profile.get("city") or "").strip(), r"\b(?:city|town|ort|wohnort)\b"),
        "birthplace": (str(profile.get("birthplace") or profile.get("place_of_birth") or "").strip(), r"birthplace|place of birth|geburtsort"),
        "date_of_birth": (str(profile.get("date_of_birth") or "").strip(), r"date of birth|birth date|geburtsdatum"),
    }
    changed, unresolved = 0, []
    try:
        controls = page.locator("input:not([type=hidden]), textarea, select")
        for index in range(min(controls.count(), 100)):
            control = controls.nth(index)
            try:
                meta = str(control.evaluate(r"""el => {
                  const bits = [el.name, el.id, el.getAttribute('aria-label'), el.placeholder,
                    ...(el.labels || []).map(x => x.innerText || x.textContent || '')];
                  const refs=(el.getAttribute('aria-labelledby')||'').split(/\s+/).filter(Boolean);
                  bits.push(...refs.map(id=>document.getElementById(id)?.innerText||''));
                  let p=el.parentElement;
                  for(let i=0;p && i<8;i++,p=p.parentElement){
                    const t=(p.innerText||'').replace(/\s+/g,' ').trim();
                    if(p.querySelectorAll('input:not([type=hidden]),textarea,select').length===1 && t.length<700){bits.push(t);break;}
                  }
                  return bits.filter(Boolean).join(' ').replace(/\s+/g,' ').trim();
                }""") or "")
                norm = re.sub(r"\s+", " ", meta).strip().casefold()
                if not norm:
                    continue
                for key, (value, pattern) in values.items():
                    if not value or not re.search(pattern, norm, re.I):
                        continue
                    if key == "date_of_birth":
                        value = _format_confirmed_date_for_label(value, meta)
                    combined_address = re.search(
                        r"(?:straße|strasse|street)\s*(?:und|and|&)\s*(?:hausnummer|house\s*(?:number|no\.?|nr\.?))",
                        norm, re.I,
                    )
                    if key in {"street", "house_number"} and combined_address:
                        continue
                    if key == "city" and re.search(r"birth|geburt", norm, re.I):
                        continue
                    current = str(control.input_value(timeout=500) or "").strip()
                    if current == value:
                        break
                    if control.get_attribute("type") == "file":
                        break
                    if control.evaluate("el => el.tagName.toLowerCase() === 'select'"):
                        options = control.locator("option")
                        match = None
                        accepted_labels = {value.casefold()}
                        if key == "country" and value.casefold() in {"germany", "deutschland"}:
                            accepted_labels.update({"germany", "deutschland"})
                        for oi in range(min(options.count(), 100)):
                            option = options.nth(oi)
                            if str(option.inner_text(timeout=300) or "").strip().casefold() in accepted_labels:
                                match = option.get_attribute("value")
                                break
                        if match is None:
                            unresolved.append(key)
                            break
                        control.select_option(match, timeout=1200)
                    else:
                        control.fill(value, timeout=1200)
                    try:
                        control.evaluate("el => el.blur()")
                    except Exception:
                        pass
                    try:
                        page.wait_for_timeout(150)
                    except Exception:
                        pass
                    verified = str(control.input_value(timeout=500) or "").strip()
                    if verified != value:
                        unresolved.append(key)
                    else:
                        changed += 1
                    break
            except Exception:
                continue
    except Exception:
        pass
    return changed, list(dict.fromkeys(unresolved))


def _confirmed_contact_answer(label: str, profile: dict) -> tuple[str, str] | None:
    """Map a clearly named personal-data form field to confirmed profile data."""
    text = re.sub(r"\s+", " ", str(label or "")).strip().casefold()
    if not text:
        return None
    values = (
        ("date_of_birth", r"date of birth|birth date|geburtsdatum", profile.get("date_of_birth")),
        ("birthplace", r"birthplace|place of birth|geburtsort", profile.get("birthplace") or profile.get("place_of_birth")),
        ("street_address", r"straße\s*(?:und\s*hausnummer)?|strasse\s*(?:and\s*house\s*number)?|street\s*(?:and\s*house\s*(?:number|no\.?))?|address line\s*1", " ".join(
            part for part in (str(profile.get("street") or "").strip(), str(profile.get("house_number") or "").strip()) if part
        )),
        ("zip_code", r"\b(?:plz|postleitzahl|postal\s*code|zip\s*code)\b", profile.get("zip_code") or profile.get("postal_code")),
        ("city", r"^(?:city|town|ort|wohnort)(?:\b|\s*\*)", profile.get("city")),
        ("country", r"^(?:country|land)(?:\b|\s*\*)", profile.get("country")),
        ("salutation", r"salutation|anredetitel|\banrede\b", profile.get("salutation")),
    )
    for key, pattern, value in values:
        clean_value = str(value or "").strip()
        if clean_value and re.search(pattern, text, re.I):
            if key == "date_of_birth":
                clean_value = _format_confirmed_date_for_label(clean_value, label)
            return key, clean_value
    return None


def _ensure_explicit_cv_upload(page, cv_path: str | Path | None) -> bool:
    """Attach the CV to a clearly labeled resume field and verify the chosen file."""
    if not cv_path or not Path(cv_path).is_file():
        return False
    expected_name = Path(cv_path).name.casefold()
    # A filename elsewhere on the page is not proof the CV occupies the CV
    # slot. Some portals list every attachment together, so checking the page
    # body here can mistake a CV attached as a cover letter for a valid CV.
    try:
        scopes = [page, *list(getattr(page, "frames", []) or [])]
    except Exception:
        scopes = [page]
    for scope in scopes:
        try:
            uploads = scope.locator('input[type="file"]')
            for index in range(min(uploads.count(), 20)):
                field = uploads.nth(index)
                identity = field.evaluate(r"""el => {
                    const attrs = ['name','id','aria-label','aria-labelledby','data-ui','accept']
                      .map(k => el.getAttribute(k) || '').join(' ');
                    const labels = [...(el.labels || [])].map(x => x.innerText || '').join(' ');
                    let parent = el.parentElement, context = '';
                    for (let depth = 0; parent && depth < 8; depth++, parent = parent.parentElement) {
                      const text = (parent.innerText || '').trim();
                      const fileCount = parent.querySelectorAll('input[type="file"]').length;
                      if (fileCount === 1 && text.length < 500) { context = text; break; }
                    }
                    return [attrs, labels, context].join(' ');
                }""") or ""
                if (not re.search(r"resume|\bcv\b|lebenslauf", str(identity), re.I)
                    or re.search(r"cover\s*letter|anschreiben", str(identity), re.I)):
                    continue
                try:
                    names = field.evaluate("el => Array.from(el.files || []).map(f => f.name)") or []
                except Exception:
                    names = []
                if expected_name in {str(name).casefold() for name in names}:
                    return True
                # Custom ATS widgets can clear input.files after accepting a
                # file. Only use a visible filename as retry evidence when it
                # appears inside this explicitly CV-labelled upload control's
                # own container, never anywhere else on the page.
                try:
                    visible_in_cv_control = field.evaluate(r"""(el, filename) => {
                      const wanted = String(filename || '').toLocaleLowerCase();
                      for (let parent = el.parentElement, depth = 0;
                           parent && depth < 10; parent = parent.parentElement, depth++) {
                        const text = (parent.innerText || '').replace(/\s+/g, ' ').trim().toLocaleLowerCase();
                        const fileCount = parent.querySelectorAll('input[type=\"file\"]').length;
                        if (fileCount === 1 && text.length < 500) return text.includes(wanted)
                          && !/cover\s*letter|anschreiben/.test(text)
                          && /resume|\bcv\b|lebenslauf/.test(text);
                        if (fileCount > 1) break;
                      }
                      return false;
                    }""", Path(cv_path).name)
                    if visible_in_cv_control:
                        logger.info("Skipping repeated CV upload because %s is visible in its CV field", Path(cv_path).name)
                        return True
                except Exception:
                    pass
                try:
                    field.set_input_files(str(cv_path), timeout=5000)
                    page.wait_for_timeout(500)
                    names = field.evaluate("el => Array.from(el.files || []).map(f => f.name)") or []
                    if expected_name in {str(name).casefold() for name in names}:
                        logger.info("Attached the confirmed CV to the explicit resume upload field")
                        return True
                except Exception as exc:
                    logger.info("Direct CV upload attempt did not register (%s)", type(exc).__name__)
                # Some custom ATS components only initialize their upload state
                # after the visible, explicitly labeled dropzone opens a chooser.
                try:
                    label = _first_visible_match(
                        scope.get_by_text(re.compile(r"^\s*(?:Lebenslauf|Resume|CV)\s*\*?\s*$", re.I)),
                        limit=4,
                    )
                    if label:
                        with page.expect_file_chooser(timeout=2500) as chooser:
                            label.click(timeout=3000, force=True)
                        chooser.value.set_files(str(cv_path), timeout=5000)
                        page.wait_for_timeout(500)
                        names = field.evaluate("el => Array.from(el.files || []).map(f => f.name)") or []
                        if expected_name in {str(name).casefold() for name in names}:
                            logger.info("Attached the confirmed CV through the labeled file chooser")
                            return True
                except Exception as exc:
                    logger.debug("Labeled CV chooser fallback did not complete (%s)", type(exc).__name__)
        except Exception:
            continue
    return False


def _ensure_required_cover_letter_upload(page, cover_path: str | Path | None) -> tuple[bool, bool]:
    """Return (required_slot_present, correct_file_attached) for explicit cover-letter controls."""
    if not cover_path or not Path(cover_path).is_file():
        return False, False
    expected = Path(cover_path).name.casefold()
    try:
        scopes = [page, *list(getattr(page, "frames", []) or [])]
    except Exception:
        scopes = [page]
    found_required = False
    for scope in scopes:
        try:
            uploads = scope.locator('input[type="file"]')
            for index in range(min(uploads.count(), 30)):
                field = uploads.nth(index)
                meta = str(field.evaluate(r"""el => {
                  const bits = [el.name, el.id, el.getAttribute('aria-label'), el.getAttribute('accept'),
                    ...(el.labels || []).map(x => x.innerText || x.textContent || '')];
                  const refs=(el.getAttribute('aria-labelledby')||'').split(/\s+/).filter(Boolean);
                  bits.push(...refs.map(id=>document.getElementById(id)?.innerText||''));
                  let p=el.parentElement;
                  for(let i=0;p && i<7;i++,p=p.parentElement){
                    const t=(p.innerText||'').trim();
                    if(p.querySelectorAll('input[type=file]').length===1 && t.length<700){bits.push(t);break;}
                  }
                  return bits.filter(Boolean).join(' ').replace(/\s+/g,' ').trim();
                }""") or "")
                if not re.search(r"cover\s*letter|anschreiben", meta, re.I):
                    continue
                required = bool(re.search(r"\*|required|erforderlich|pflichtfeld", meta, re.I))
                found_required = found_required or required
                names = field.evaluate("el => Array.from(el.files || []).map(f => f.name)") or []
                if expected in {str(name).casefold() for name in names}:
                    return found_required, True
                if not required:
                    continue
                try:
                    # A previous generic upload pass may have put the CV in
                    # the required cover-letter slot. Replace that selection
                    # explicitly before uploading the tailored letter.
                    if names:
                        field.set_input_files([], timeout=5000)
                        try:
                            scope.wait_for_timeout(250)
                        except Exception:
                            pass
                    field.set_input_files(str(cover_path), timeout=5000)
                    try:
                        scope.wait_for_timeout(400)
                    except Exception:
                        pass
                    names = field.evaluate("el => Array.from(el.files || []).map(f => f.name)") or []
                    if expected in {str(name).casefold() for name in names}:
                        logger.info("Attached the tailored cover letter to the required cover-letter upload")
                        return found_required, True
                    visible_expected = field.evaluate(r"""(el, filename) => {
                      const wanted=String(filename||'').toLocaleLowerCase();
                      for(let p=el.parentElement,depth=0;p&&depth<10;p=p.parentElement,depth++){
                        const text=(p.innerText||'').replace(/\s+/g,' ').trim().toLocaleLowerCase();
                        if(p.querySelectorAll('input[type=\"file\"]').length===1 && text.length<900)
                          return text.includes(wanted);
                      }
                      return false;
                    }""", Path(cover_path).name)
                    if visible_expected:
                        logger.info("Verified the tailored cover letter by its visible name in the required upload field")
                        return found_required, True
                except Exception as exc:
                    logger.info("Required cover-letter upload did not register (%s)", type(exc).__name__)
        except Exception:
            continue
    return found_required, not found_required


def _page_stale_listing_reason(page, expected_job: dict, max_age_hours: float = 144) -> str | None:
    """Detect a visibly posted age near the expected listing heading before applying."""
    title = re.sub(r"\s+", " ", str(expected_job.get("title") or "")).strip()
    company = re.sub(r"\s+", " ", str(expected_job.get("company") or "")).strip()
    try:
        body = re.sub(r"\s+", " ", page.locator("body").inner_text(timeout=1200)).strip()
    except Exception:
        return None
    folded = body.casefold()
    identity = title.casefold()
    position = folded.find(identity) if identity else -1
    if position < 0 and title:
        # Employer headings may use '&' instead of 'und', a different dash,
        # or soft hyphens. Match a specific heading by its substantive words
        # before locating that exact heading in the visible body text.
        def title_words(value):
            return {word for word in re.findall(r"[^\W_]+", str(value).replace("\u00ad", "").casefold())
                    if len(word) > 3 and word not in {"deutschland", "germany"}}
        wanted = title_words(title)
        try:
            headings = page.locator('h1,h2,[role=heading]').all_inner_texts()
        except Exception:
            headings = []
        for heading in headings:
            shared = wanted & title_words(heading)
            if len(shared) >= 3 and len(shared) / max(1, len(wanted)) >= 0.8:
                heading_text = re.sub(r"\s+", " ", str(heading)).strip().casefold()
                position = folded.find(heading_text)
                if position >= 0:
                    break
    if position < 0:
        return None
    context = body[max(0, position - 100):position + 1100]
    now = datetime.now().astimezone().replace(tzinfo=None)
    relative_patterns = (
        (r"\bvor\s+(\d+(?:[.,]\d+)?)\s*(minuten?|minutes?|stunden?|hours?|tage?n?|days?|wochen?|weeks?|monate?n?|months?|jahre?n?|years?)\b", False),
        (r"\b(\d+(?:[.,]\d+)?)\s*(minutes?|mins?|hours?|hrs?|days?|weeks?|months?|years?)\s+ago\b", True),
    )
    age_matches = []
    title_offset = position - max(0, position - 100)
    for pattern, _english in relative_patterns:
        age_matches.extend(re.finditer(pattern, context, re.I))
    # Job pages often place "similar jobs" above or below the actual listing.
    # Those cards have their own posting ages, so use the age label nearest the
    # matched job heading instead of the first relative date anywhere nearby.
    nearby_age_matches = [
        match for match in age_matches
        if min(abs(match.start() - title_offset), abs(match.end() - title_offset)) <= 180
    ]
    if nearby_age_matches:
        match = min(
            nearby_age_matches,
            key=lambda item: min(abs(item.start() - title_offset), abs(item.end() - title_offset)),
        )
        amount = float(match.group(1).replace(",", "."))
        unit = match.group(2).casefold()
        if unit.startswith(("min",)):
            age_hours = amount / 60
        elif unit.startswith(("stund", "hour", "hr")):
            age_hours = amount
        elif unit.startswith(("woch", "week")):
            age_hours = amount * 168
        elif unit.startswith(("monat", "month")):
            age_hours = amount * 30 * 24
        elif unit.startswith(("jahr", "year")):
            age_hours = amount * 365 * 24
        else:
            age_hours = amount * 24
        if age_hours > max_age_hours:
            return f"Listing is stale: the employer page says it was posted about {age_hours:g} hours ago (limit {max_age_hours:g})."
        return None

    # Some boards show a bare publication date beside the listing title. Use
    # the first date in that title block, not dates buried in the description.
    date_match = re.search(r"\b(\d{1,2})[./](\d{1,2})[./](\d{4})\b", context)
    if date_match:
        try:
            posted = datetime.strptime(".".join(date_match.groups()), "%d.%m.%Y")
            posted += timedelta(days=1, microseconds=-1)  # date-only, conservative upper bound
            age_hours = (now - posted).total_seconds() / 3600
            if age_hours > max_age_hours:
                return f"Listing is stale: the employer page publication date is about {age_hours:g} hours old (limit {max_age_hours:g})."
        except ValueError:
            pass
    iso_match = re.search(r"\b(20\d{2})-(\d{2})-(\d{2})\b", context)
    if iso_match:
        try:
            posted = datetime.strptime("-".join(iso_match.groups()), "%Y-%m-%d")
            posted += timedelta(days=1, microseconds=-1)
            age_hours = (now - posted).total_seconds() / 3600
            if age_hours > max_age_hours:
                return f"Listing is stale: the employer page publication date is about {age_hours:g} hours old (limit {max_age_hours:g})."
        except ValueError:
            pass
    return None


def _application_job_title_mismatch(page, expected_job: dict) -> str | None:
    """Reject an employer form whose explicit job-advertisement title conflicts with the Sheet row."""
    expected = re.sub(r"\s+", " ", str((expected_job or {}).get("title") or "")).strip()
    if not expected:
        return None
    try:
        page_url = urlsplit(str(getattr(page, "url", "") or ""))
        body_text = re.sub(r"\s+", " ", page.locator("body").inner_text(timeout=900)).strip()
        folded_body = body_text.casefold()
        # Some tracking links (notably J-Vers/AimlyX) resolve to a broad
        # recommendations feed. Its heading can still repeat the role family
        # (for example, "Senior Data Scientist Jobs in München"), so title
        # overlap alone is not enough to establish that an application form
        # belongs to the sheet row. Require the distinctive job-alert modal,
        # a search-results heading, and a results count, while ensuring this
        # is not an actual application form.
        generic_feed_markers = (
            re.search(r"neue jobs\.?\s*direkt in dein postfach|job[- ]alarm erstellen|"
                      r"erhalte passende jobs in dein postfach|subscribe to job alerts", folded_body)
            and re.search(r"\b(?:jobs|stellenangebote)\s+in\s+[^.]{1,100}", folded_body)
            and re.search(r"\b\d+\s+(?:stellenangebote gefunden|jobs? found|job offers found)\b", folded_body)
            and not re.search(r"bewerbung absenden|submit application|apply for this job|"
                              r"upload (?:your )?resume|lebenslauf hochladen", folded_body)
        )
        if generic_feed_markers:
            return (
                "The tracking link opened a generic job-search results feed instead of the listed vacancy. "
                "No matching application form was found, so the job title and employer could not be verified."
            )
        if ((page_url.hostname or "").casefold() == "apply.j-vers.com"
                and page_url.path.casefold().startswith("/v3/job/")):
            if (re.search(r"erhalte passende jobs in dein postfach|subscribe to job alerts", folded_body)
                    and expected.casefold() not in folded_body):
                return (
                    "The J-Vers link opened its generic job-search results page instead of the listed vacancy. "
                    "No application form was found, so the job title could not be verified."
                )
    except Exception:
        pass
    observed = ""
    def title_candidate(value):
        candidate = re.sub(r"\s+", " ", str(value or "")).strip(" :*-/\t")
        if not candidate or len(candidate) > 220:
            return ""
        # Form prompts and anti-bot headings are not job titles. XING's
        # application wizard commonly uses a question such as "How can
        # Workwise GmbH contact you?" as its main heading; treating that as
        # the selected vacancy falsely blocks the correct listing route.
        if candidate.endswith(("?", "？")) or re.match(
            r"^(?:how|what|when|where|why|who|which|can|could|would|do|does|did|is|are|will|"
            r"wie|was|wer|welche|welcher|welches|kann|können|sind|bist|haben)\b",
            candidate,
            re.I,
        ):
            return ""
        if re.fullmatch(
            r"(?:nur für menschen|only humans|verify you(?:'|’)re human|human verification)",
            candidate,
            re.I,
        ):
            return ""
        if re.fullmatch(
            r"(?:online\s+application|application\s+form|your\s+application|"
            r"bewerbungsformular|online-bewerbung|bewerbung|"
            r"questions from (?:the )?employer|employer questions|application questions|"
            r"add your documents|your documents|personal information|contact details|"
            r"your activity|about this job)",
            candidate, re.I,
        ):
            return ""
        if re.search(
            r"richtet sich an alle geschlechter|darüber hinaus|corporate benefits|"
            r"im sinne der gleichbehandlung|bewerbungen geeigneter|frauen werden bei gleicher",
            candidate, re.I,
        ):
            return ""
        if len(re.findall(r"[a-z0-9]+", candidate, re.I)) > 24:
            return ""
        return candidate
    scopes = [page]
    try:
        main_frame = getattr(page, "main_frame", None)
        scopes.extend(frame for frame in (getattr(page, "frames", []) or []) if frame is not main_frame)
    except Exception:
        pass
    # Only trust explicit heading/title controls. Scanning the entire page for
    # the word "Stellenausschreibung" can mistake an equal-opportunity notice
    # near the footer for the selected job title and falsely block a valid job.
    for scope in scopes:
        for selector in ("h1", "[itemprop='title']", "[data-testid*='job-title' i]"):
            try:
                candidates = scope.locator(selector)
                for index in range(min(candidates.count(), 6)):
                    candidate = candidates.nth(index)
                    if not candidate.is_visible(timeout=250):
                        continue
                    title = title_candidate(candidate.inner_text(timeout=500))
                    if title:
                        observed = title
                        break
            except Exception:
                continue
            if observed:
                break
        if observed:
            break
    if not observed:
        # Some bilingual portals render the vacancy title as a plain text row
        # under an explicit "Stellenausschreibung / Job advertisement" label.
        # Match only those structured labels. Broad whole-page matching falsely
        # read RWTH's footer equal-opportunity copy as the vacancy title.
        marker = re.compile(
            r"\b(?:stellenausschreibung\s*/\s*job\s+advertisement|"
            r"job\s+advertisement\s*/\s*stellenausschreibung|"
            r"job\s+advertisement(?:\s*[:：])?|stellenausschreibung\s*[:：])\s*",
            re.I,
        )
        for scope in scopes:
            try:
                body = scope.locator("body").inner_text(timeout=1000) or ""
            except Exception:
                continue
            lines = [re.sub(r"\s+", " ", line).strip(" *\t") for line in body.splitlines()]
            for index, line in enumerate(lines):
                match = marker.search(line)
                if not match:
                    continue
                observed = title_candidate(line[match.end():])
                if not observed:
                    observed = next((candidate for candidate in
                                     (title_candidate(text) for text in lines[index + 1:index + 4])
                                     if candidate), "")
                if observed:
                    break
            if observed:
                break
    if not observed:
        return None

    generic = {
        "the", "and", "for", "with", "from", "der", "die", "das", "und", "mit", "fur",
        "mwd", "wmd", "mfx", "wfx", "fmx", "job", "advertisement", "stellenausschreibung",
        "senior", "junior", "engineer", "engineering", "developer", "development", "specialist",
        "researcher", "research", "scientist", "position", "role", "expert", "manager", "lead",
        "application", "apply", "bewerbung", "stellenangebot", "jobangebot", "form", "online",
        "ai", "ml", "petra", "iv", "besoldung", "entgelt", "salary", "compensation", "gehalt",
    }
    def core_tokens(value):
        normalized = unicodedata.normalize("NFKD", str(value or "").replace("\u00ad", ""))
        normalized = "".join(char for char in normalized if not unicodedata.combining(char))
        return {token for token in re.findall(r"[a-z0-9]+", normalized.casefold())
                if len(token) >= 3 and token not in generic}

    expected_tokens = core_tokens(expected)
    observed_tokens = core_tokens(observed)
    if not expected_tokens or not observed_tokens:
        return None
    shared = expected_tokens & observed_tokens
    minimum_shared = 1 if len(expected_tokens) <= 2 else 2
    if len(shared) < minimum_shared:
        return (
            f"The employer application names '{observed}' while the Google Sheet row is '{expected}'. "
            "The job titles do not match, so submission was blocked."
        )
    return None


def _xing_route_mismatch_reason(expected_job: dict, target_url: str) -> str | None:
    """Reject an XING application wizard whose listing id differs from the sheet row."""
    expected_url = str((expected_job or {}).get("_job_agent_original_url") or
                       (expected_job or {}).get("url") or "").strip()
    try:
        expected_parts = urlsplit(expected_url)
        target_parts = urlsplit(str(target_url or "").strip())
    except Exception:
        return None
    expected_host = (expected_parts.hostname or "").casefold()
    target_host = (target_parts.hostname or "").casefold()
    if not (expected_host == "xing.com" or expected_host.endswith(".xing.com")):
        return None
    if not (target_host == "xing.com" or target_host.endswith(".xing.com")):
        return None
    if not re.search(r"/jobs/(?:custom-apply|apply)(?:/|$)", target_parts.path, re.I):
        return None
    source_ids = re.findall(r"(?<!\d)(\d{7,})(?!\d)", expected_parts.path)
    target_ids = re.findall(r"(?<!\d)(\d{7,})(?!\d)", target_parts.path)
    if source_ids and target_ids and source_ids[-1] != target_ids[-1]:
        company = str((expected_job or {}).get("company") or "").strip()
        title = str((expected_job or {}).get("title") or "").strip()
        return (
            f"XING opened application {target_ids[-1]} while the sheet row points to listing "
            f"{source_ids[-1]} ({company} — {title}). The route IDs differ, so no form fields "
            "were filled and no application was submitted."
        )
    return None


def _xing_embedded_wizard_mismatch_reason(page, expected_job: dict) -> str | None:
    """Detect a stale, embedded XING wizard whose URL still belongs to a listing."""
    if not _is_xing_application_page(page):
        return None
    try:
        body = page.locator("body").inner_text(timeout=900)
    except Exception:
        return None
    match = re.search(
        r"your application for the role of\s*(.*?)\s+at\s*(.+?)\s*"
        r"(?=step\s+\d+\s+of\s+\d+|schritt\s+\d+\s+von\s+\d+|how can\s|add your documents|$)",
        body,
        re.I | re.S,
    )
    if not match:
        return None
    observed_title = re.sub(r"\s+", " ", match.group(1)).strip()
    observed_company = re.sub(r"\s+", " ", match.group(2)).strip()
    expected_title = str((expected_job or {}).get("title") or "").strip()
    expected_company = str((expected_job or {}).get("company") or "").strip()
    if _xing_context_matches_job(
        f"{observed_title} {observed_company}", expected_title, expected_company,
    ):
        return None
    return (
        f"XING's open application wizard is for {observed_title} at {observed_company}, "
        f"while this sheet row is {expected_title} at {expected_company}. "
        "The wizard does not match the selected job, so no fields were changed."
    )


def _dismiss_mismatched_xing_wizard(page) -> bool:
    """Close XING's explicit discard-confirmation dialog for a stale wizard."""
    try:
        body = page.locator("body").inner_text(timeout=700)
        if not re.search(r"save this job for later", body, re.I) or not re.search(
            r"your entries will be discarded", body, re.I,
        ):
            return False
        quit_button = page.get_by_role("button", name=re.compile(r"^\s*quit\s*$", re.I))
        if not quit_button.count() or not quit_button.is_visible(timeout=500):
            return False
        quit_button.click(timeout=2500)
        page.wait_for_timeout(500)
        return True
    except Exception as exc:
        logger.info("Could not dismiss stale XING wizard (%s)", type(exc).__name__)
        return False


def _click_xing_dialog_close(page, target: dict | bool) -> bool:
    """Use a real Playwright click on XING's narrowly identified dialog close control."""
    if not isinstance(target, dict):
        return bool(target)
    selector = str(target.get("selector") or "").strip()
    if selector:
        try:
            page.locator(selector).click(timeout=1800, force=True)
            logger.info(
                "Clicked XING dialog close control (tag=%s, role=%s, label=%s)",
                target.get("tag", ""), target.get("role", ""), target.get("label", ""),
            )
            return True
        except Exception:
            pass
    try:
        page.mouse.click(float(target["x"]), float(target["y"]))
        logger.info(
            "Used coordinate fallback for XING dialog close control (tag=%s, role=%s, label=%s)",
            target.get("tag", ""), target.get("role", ""), target.get("label", ""),
        )
        return True
    except Exception:
        logger.info("Could not click XING dialog close control (target metadata=%s)", {
            key: target.get(key) for key in ("tag", "role", "label", "cls")
        })
        return False


def _dismiss_xing_save_prompt(page) -> bool:
    """Dismiss XING's save/quit prompt through its close control, preserving the wizard."""
    try:
        clicked = page.evaluate(r"""() => {
          const norm = value => (value || '').replace(/\s+/g, ' ').trim();
          const visible = el => {
            const r = el.getBoundingClientRect(), s = getComputedStyle(el);
            return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility === 'visible';
          };
          const heading = [...document.querySelectorAll('h1,h2,h3,[role="heading"],div,p,span')]
            .find(el => norm(el.innerText || el.textContent).toLowerCase() === 'save this job for later');
          if (!heading || !/your entries will be discarded/i.test(document.body.innerText || '')) return -1;
          let close = null;
          // Walk outward until the dialog ancestor containing both the warning and
          // its close control is found. Some XING layouts place the heading/body in
          // an inner panel and the X button in a sibling header, so the first text
          // container alone does not contain the close target.
          for (let prompt = heading; prompt && prompt !== document.body && !close; prompt = prompt.parentElement) {
            const pr = prompt.getBoundingClientRect();
            if (!/your entries will be discarded/i.test(prompt.innerText || '') || pr.width < 250 || pr.height < 150) continue;
            const candidates = [...prompt.querySelectorAll('button,[role="button"],[tabindex],a,svg,div,span')]
              .filter(visible).map(el => {
              const r = el.getBoundingClientRect();
              const label = norm([el.innerText, el.getAttribute('aria-label'), el.title,
                el.getAttribute('data-testid'), el.className?.baseVal || el.className].join(' '));
              const inPrompt = r.left >= pr.left && r.right <= pr.right && r.top >= pr.top && r.bottom <= pr.bottom;
              const topRight = r.top < pr.top + 70 && r.left > pr.right - 85 && r.width <= 65 && r.height <= 65;
              const closeLabel = /^(?:close|schließen|schliessen|dismiss|cancel|abbrechen|x|×|✕|✖)$/i.test(label);
              return {el, inPrompt, topRight, closeLabel, label, area: r.width * r.height};
            });
            close = candidates.filter(x => x.inPrompt && x.topRight)
              .sort((a, b) => Number(b.closeLabel) - Number(a.closeLabel) || a.area - b.area)[0] || null;
          }
          if (!close) return false;
          const r = close.el.getBoundingClientRect();
          let target = close.el.closest('button,[role="button"],[tabindex],a') || close.el.parentElement || close.el;
          const parts = [];
          for (let node = target; node && node !== document.body; node = node.parentElement) {
            let part = node.tagName.toLowerCase();
            if (node.id) { part += '#' + CSS.escape(node.id); parts.unshift(part); break; }
            const parent = node.parentElement;
            if (parent) {
              const same = [...parent.children].filter(sibling => sibling.tagName === node.tagName);
              if (same.length > 1) part += ':nth-of-type(' + (same.indexOf(node) + 1) + ')';
            }
            parts.unshift(part);
          }
          return {selector: parts.join(' > '), x: r.left + r.width / 2, y: r.top + r.height / 2,
            tag: target.tagName, role: target.getAttribute('role') || '', label: target.getAttribute('aria-label') || '',
            cls: String(target.className?.baseVal || target.className || '').slice(0,120)};
        }""")
        if not _click_xing_dialog_close(page, clicked):
            logger.warning(
                "XING save/quit close target was not identified or clicked (result_type=%s)",
                type(clicked).__name__,
            )
            _save_application_checkpoint(page, None, "xing_save_prompt_close_target_missing")
            return False
        page.wait_for_timeout(350)
        body = page.locator("body").inner_text(timeout=700)
        dismissed = not re.search(r"save this job for later|your entries will be discarded", body, re.I)
        if not dismissed:
            if isinstance(clicked, dict) and clicked.get("x") is not None and clicked.get("y") is not None:
                page.mouse.click(float(clicked["x"]), float(clicked["y"]))
                page.wait_for_timeout(250)
                body = page.locator("body").inner_text(timeout=700)
                dismissed = not re.search(r"save this job for later|your entries will be discarded", body, re.I)
        if not dismissed:
            # Some XING dialogs use an unlabeled SVG close glyph whose click
            # handler does not fire consistently through the remote browser.
            # Escape closes only the overlay; verify the application remains.
            page.keyboard.press("Escape")
            page.wait_for_timeout(250)
            body = page.locator("body").inner_text(timeout=700)
            dismissed = not re.search(r"save this job for later|your entries will be discarded", body, re.I)
        if dismissed:
            logger.info("Dismissed XING's save/quit prompt and kept the current application open")
        else:
            logger.warning(
                "XING save/quit prompt remained after close attempts (target=%s)",
                {key: clicked.get(key) for key in ("tag", "role", "label", "cls")}
                if isinstance(clicked, dict) else clicked,
            )
            _save_application_checkpoint(page, None, "xing_save_prompt_close_failed")
        return dismissed
    except Exception as exc:
        logger.info("Could not dismiss XING's save/quit prompt (%s)", type(exc).__name__)
        return False


def _dismiss_xing_discard_confirmation(page) -> bool:
    """Close XING's discard-confirmation dialog without discarding the open form."""
    try:
        clicked = page.evaluate(r"""() => {
          const norm = value => (value || '').replace(/\s+/g, ' ').trim();
          const visible = el => {
            const r = el.getBoundingClientRect(), s = getComputedStyle(el);
            return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility === 'visible';
          };
          const heading = [...document.querySelectorAll('h1,h2,h3,[role="heading"],div,p,span')]
            .find(el => visible(el) && /^discard application\?$/i.test(norm(el.innerText || el.textContent)));
          if (!heading || !/recommend you e-mail this job ad to yourself/i.test(document.body.innerText || '')) return false;
          let dialog = heading;
          for (let node = heading; node && node !== document.body; node = node.parentElement) {
            const r = node.getBoundingClientRect();
            const text = norm(node.innerText || node.textContent);
            if (/recommend you e-mail this job ad to yourself/i.test(text) && r.width > 300 && r.height > 150) {
              dialog = node;
              break;
            }
          }
          const dr = dialog.getBoundingClientRect();
          const candidates = [...dialog.querySelectorAll('button,[role="button"],[tabindex],a,svg,div,span')]
            .filter(visible).map(el => {
              const r = el.getBoundingClientRect();
              const label = norm([el.innerText, el.getAttribute('aria-label'), el.title,
                el.getAttribute('data-testid'), el.className?.baseVal || el.className].join(' '));
              const inDialog = r.left >= dr.left && r.right <= dr.right && r.top >= dr.top && r.bottom <= dr.bottom;
              const topRight = r.top < dr.top + 70 && r.left > dr.right - 90 && r.width <= 65 && r.height <= 65;
              const closeLabel = /^(?:close|schlie(?:ß|ss)en|dismiss|cancel|x|×|✕|✖)$/i.test(label);
              return {el, inDialog, topRight, closeLabel, area: r.width * r.height};
            });
          const close = candidates.filter(x => x.inDialog && x.topRight)
            .sort((a, b) => Number(b.closeLabel) - Number(a.closeLabel) || a.area - b.area)[0];
          if (!close) return false;
          const r = close.el.getBoundingClientRect();
          let target = close.el.closest('button,[role="button"],[tabindex],a') || close.el.parentElement || close.el;
          const parts = [];
          for (let node = target; node && node !== document.body; node = node.parentElement) {
            let part = node.tagName.toLowerCase();
            if (node.id) { part += '#' + CSS.escape(node.id); parts.unshift(part); break; }
            const parent = node.parentElement;
            if (parent) {
              const same = [...parent.children].filter(sibling => sibling.tagName === node.tagName);
              if (same.length > 1) part += ':nth-of-type(' + (same.indexOf(node) + 1) + ')';
            }
            parts.unshift(part);
          }
          return {selector: parts.join(' > '), x: r.left + r.width / 2, y: r.top + r.height / 2,
            tag: target.tagName, role: target.getAttribute('role') || '', label: target.getAttribute('aria-label') || '',
            cls: String(target.className?.baseVal || target.className || '').slice(0,120)};
        }""")
        if not _click_xing_dialog_close(page, clicked):
            logger.warning(
                "XING discard close target was not identified or clicked (result_type=%s)",
                type(clicked).__name__,
            )
            _save_application_checkpoint(page, None, "xing_discard_close_target_missing")
            return False
        page.wait_for_timeout(350)
        body = page.locator("body").inner_text(timeout=700)
        dismissed = not re.search(r"^\s*discard application\?\s*$", body, re.I | re.M)
        preserved = bool(re.search(r"your application for the role of|step\s+\d+\s+of\s+\d+", body, re.I))
        if not dismissed and isinstance(clicked, dict) and clicked.get("x") is not None and clicked.get("y") is not None:
            page.mouse.click(float(clicked["x"]), float(clicked["y"]))
            page.wait_for_timeout(250)
            body = page.locator("body").inner_text(timeout=700)
            dismissed = not re.search(r"^\s*discard application\?\s*$", body, re.I | re.M)
            preserved = bool(re.search(r"your application for the role of|step\s+\d+\s+of\s+\d+", body, re.I))
        if not dismissed:
            page.keyboard.press("Escape")
            page.wait_for_timeout(250)
            body = page.locator("body").inner_text(timeout=700)
            dismissed = not re.search(r"^\s*discard application\?\s*$", body, re.I | re.M)
            preserved = bool(re.search(r"your application for the role of|step\s+\d+\s+of\s+\d+", body, re.I))
        if dismissed and preserved:
            logger.info("Closed XING's discard-confirmation dialog and preserved the application form")
            return True
        logger.warning(
            "XING discard-confirmation remained or application was not verified (target=%s)",
            {key: clicked.get(key) for key in ("tag", "role", "label", "cls")}
            if isinstance(clicked, dict) else clicked,
        )
        _save_application_checkpoint(page, None, "xing_discard_dialog_close_failed")
        return False
    except Exception as exc:
        logger.info("Could not close XING's discard-confirmation dialog (%s)", type(exc).__name__)
        return False


def _xing_handoff_mismatch_reason(page, expected_job: dict) -> str | None:
    """Validate an employer/ATS page reached from a XING listing before filling it."""
    expected_url = str((expected_job or {}).get("_job_agent_original_url") or
                       (expected_job or {}).get("url") or "").strip()
    try:
        page_title = str(page.title() or "")
    except Exception:
        page_title = ""
    try:
        headings = page.locator("h1, h2, h3, [role=heading]").all_inner_texts()
    except Exception:
        headings = []
    try:
        body = page.locator("body").inner_text(timeout=1200)
    except Exception:
        body = ""
    return application_identity_mismatch(
        expected_title=str((expected_job or {}).get("title") or ""),
        expected_company=str((expected_job or {}).get("company") or ""),
        source_url=expected_url,
        target_url=str(getattr(page, "url", "") or ""),
        page_title=page_title,
        headings=headings,
        body=body,
    )


def _patch_engine(engine, db_module, cover_path: Path | None, cover_text: str, state: dict, cfg: dict | None = None):
    _preserve_original_apply_url(engine)
    context = getattr(engine, "_job_agent_context", None)
    if context is None:
        context = {"state": {}, "cover_text": ""}
        engine._job_agent_context = context
        original_new_browser_context = getattr(engine, "new_browser_context", None)
        if callable(original_new_browser_context):
            def visible_browser_context(*args, **kwargs):
                browser_context = original_new_browser_context(*args, **kwargs)
                try:
                    browser_context.add_init_script(_CURSOR_MARKER_SCRIPT)
                except Exception as exc:
                    logger.debug("Could not add cursor marker to browser context (%s)", type(exc).__name__)
                return browser_context

            engine.new_browser_context = visible_browser_context
        original_fill_scope = engine.fill_scope
        original_ask = engine.ask_llm_answers
        original_click_apply = getattr(engine, "click_apply", lambda *args, **kwargs: False)
        original_safe_goto = getattr(engine, "safe_goto", None)
        original_fill_field = getattr(engine, "fill_field", None)
        original_extend_fill_budget = getattr(engine, "_extend_fill_budget", None)
        original_quit_requested = getattr(engine, "_quit_requested", None)

        # LinkedIn's direct modal path bypasses fill_scope and click_apply.
        # Apply the adapter's verified stop conditions at those entry points,
        # so a stale listing cannot open Easy Apply or write modal fields.
        def guard_direct_action(original, stopped_value):
            def guarded(*args, **kwargs):
                if any(context["state"].get(key) for key in (
                    "stale_listing", "listing_mismatch", "human_verification_required",
                    "account_required", "legal_agreement_required",
                )):
                    return stopped_value
                return original(*args, **kwargs)
            return guarded

        for action, stopped_value in (
            ("fill_form", 0), ("_fill_linkedin_application_dialog", 0),
            ("_linkedin_open_apply_cta", False),
        ):
            original = getattr(engine, action, None)
            if callable(original):
                setattr(engine, action, guard_direct_action(original, stopped_value))

        if callable(original_quit_requested):
            def quit_on_listing_mismatch(*args, **kwargs):
                if context["state"].get("listing_mismatch") or context["state"].get("stale_listing"):
                    return True
                return original_quit_requested(*args, **kwargs)

            engine._quit_requested = quit_on_listing_mismatch

        def unrelated_talent_search_result(page):
            """Block an aggregator or board redirect when it shows a different job."""
            if context["state"].get("listing_mismatch"):
                return True
            host = (urlsplit(getattr(page, "url", "") or "").hostname or "").casefold()
            expected = context.get("expected_job") or {}
            expected_title = str(expected.get("title") or "").strip()

            # StepStone embeds the job currently being applied to in a visible
            # "Du bewirbst dich auf" panel. Some XING/JobMESH redirects have
            # landed on a different employer's StepStone job. Compare that
            # panel's heading to the sheet title before account creation or
            # form filling can happen.
            if host == "stepstone.de" or host.endswith(".stepstone.de"):
                try:
                    stepstone_body = page.locator("body").inner_text(timeout=1200)
                except Exception:
                    stepstone_body = ""
                if expected_title and re.search(r"du bewirbst dich auf", stepstone_body, re.I):
                    try:
                        visible_titles = page.locator("h1, h2, h3").all_inner_texts()
                    except Exception:
                        visible_titles = []
                    visible_title = " ".join(str(value) for value in visible_titles if value).strip()

                    def title_tokens(value):
                        tokens = re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()).split()
                        tokens = ["robotics" if token in {"robotik", "robotic", "robotics"} else token for token in tokens]
                        return {
                            token for token in tokens
                            if len(token) > 2 and token not in {
                                "the", "and", "for", "with", "als", "und", "oder", "der", "die", "das",
                                "ein", "eine", "einer", "eines", "mwd", "wmd", "mfx", "wfx",
                            }
                        }

                    wanted = title_tokens(expected_title)
                    observed = title_tokens(visible_title)
                    overlap = wanted & observed
                    minimum_matches = 2 if len(wanted) >= 3 else 1
                    if visible_title and len(wanted) >= 2 and len(overlap) < minimum_matches:
                        state["listing_mismatch"] = (
                            f"StepStone displayed '{visible_title}' while the sheet row is '{expected_title}'. "
                            "The titles do not match, so the application was stopped before submission."
                        )
                        logger.warning("Blocked unrelated StepStone redirect: %s", state["listing_mismatch"])
                        _save_application_checkpoint(page, expected, "listing_mismatch")
                        return True

            if not (host == "talent.com" or host.endswith(".talent.com")):
                return False
            expected_company = str(expected.get("company") or "").strip()
            if not expected_title and not expected_company:
                return False
            try:
                body = page.locator("body").inner_text(timeout=1200)
            except Exception:
                return False
            if not re.search(r"\bJobs in\s+", body, re.I):
                return False
            try:
                headings = page.locator("h1, h2, h3").all_inner_texts()
            except Exception:
                headings = []
            visible_identity = " ".join(str(value) for value in headings if value)

            def normalized(value):
                return re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()).strip()

            def token_match(value):
                expected_norm = normalized(value)
                if len(expected_norm) < 3:
                    return False
                if expected_norm in normalized(visible_identity):
                    return True
                wanted = {token for token in expected_norm.split() if len(token) > 2}
                observed = set(normalized(visible_identity).split())
                return bool(wanted) and len(wanted & observed) / len(wanted) >= 0.6

            if token_match(expected_title) or token_match(expected_company):
                return False
            state["listing_mismatch"] = (
                f"Talent.com showed an unrelated search result while applying to "
                f"{expected_company} — {expected_title}. No apply control was used."
            )
            logger.error("Blocked apply on mismatched Talent.com search results (expected=%s — %s; headings=%s)",
                         expected_company, expected_title, visible_identity[:300])
            try:
                _save_application_checkpoint(page, expected, "listing_identity_mismatch")
            except Exception:
                pass
            return True

        if callable(original_extend_fill_budget):
            def guarded_extend_fill_budget(local_cfg):
                # Once an auth gate or human-verification challenge is known,
                # stop all follow-up fill/completeness retries for this page.
                # The application result is then surfaced as a pending action.
                if (
                    context["state"].get("account_required")
                    or context["state"].get("human_verification_required")
                    or context["state"].get("legal_agreement_required")
                    or context["state"].get("stale_listing")
                    or context["state"].get("listing_mismatch")
                ):
                    return False
                return original_extend_fill_budget(local_cfg)

            engine._extend_fill_budget = guarded_extend_fill_budget

        if callable(original_safe_goto):
            def safe_goto_with_local_account(page, url, *args, **kwargs):
                context["current_job_url"] = str(url or "")
                result = original_safe_goto(page, url, *args, **kwargs)
                xing_wizard_mismatch = _xing_embedded_wizard_mismatch_reason(
                    page, context.get("expected_job") or {},
                )
                if xing_wizard_mismatch:
                    context["state"]["listing_mismatch"] = xing_wizard_mismatch
                    logger.error("Blocked stale XING application wizard: %s", xing_wizard_mismatch)
                    try:
                        _save_application_checkpoint(page, context.get("expected_job") or {}, "xing_wizard_mismatch")
                    except Exception:
                        pass
                    _dismiss_mismatched_xing_wizard(page)
                    return result
                xing_mismatch = _xing_route_mismatch_reason(
                    context.get("expected_job") or {}, str(getattr(page, "url", "") or url or "")
                )
                if xing_mismatch:
                    context["state"]["listing_mismatch"] = xing_mismatch
                    logger.error("Blocked mismatched XING application route: %s", xing_mismatch)
                    try:
                        _save_application_checkpoint(page, context.get("expected_job") or {}, "xing_route_mismatch")
                    except Exception:
                        pass
                    return result
                handoff_mismatch = _xing_handoff_mismatch_reason(
                    page, context.get("expected_job") or {},
                )
                if handoff_mismatch:
                    context["state"]["listing_mismatch"] = handoff_mismatch
                    logger.error("Blocked mismatched XING employer handoff: %s", handoff_mismatch)
                    try:
                        _save_application_checkpoint(page, context.get("expected_job") or {}, "xing_handoff_mismatch")
                    except Exception:
                        pass
                    return result
                if unrelated_talent_search_result(page):
                    return result
                job_title_mismatch = _application_job_title_mismatch(
                    page, context.get("expected_job") or {},
                )
                if job_title_mismatch:
                    context["state"]["listing_mismatch"] = job_title_mismatch
                    logger.error("Blocked an application form for a different job: %s", job_title_mismatch)
                    try:
                        _save_application_checkpoint(
                            page, context.get("expected_job") or {}, "application_job_title_mismatch",
                        )
                    except Exception:
                        pass
                    return result
                if not context["state"].get("listing_age_checked"):
                    expected = context.get("expected_job") or {}
                    try:
                        body = re.sub(r"\s+", " ", page.locator("body").inner_text(timeout=1200)).casefold()
                    except Exception:
                        body = ""
                    title = re.sub(r"\s+", " ", str(expected.get("title") or "")).strip().casefold()
                    company = re.sub(r"\s+", " ", str(expected.get("company") or "")).strip().casefold()
                    if (title and title in body) or (company and company in body):
                        context["state"]["listing_age_checked"] = True
                        try:
                            max_age = float(context.get("max_job_age_hours", 72))
                        except (TypeError, ValueError):
                            max_age = 72.0
                        stale_reason = _page_stale_listing_reason(page, expected, max_age)
                        if stale_reason:
                            context["state"]["stale_listing"] = stale_reason
                            logger.info("Skipping stale listing before form activity: %s", stale_reason)
                            _save_application_checkpoint(page, expected, "stale_listing")
                            return result
                target_host = (urlsplit(str(url or "")).hostname or "").casefold()
                if target_host == "linkedin.com" or target_host.endswith(".linkedin.com"):
                    logger.info(
                        "LinkedIn navigation hook ran (target host=%s, page host=%s, path=%s)",
                        target_host,
                        (urlsplit(page.url or "").hostname or "").casefold(),
                        urlsplit(page.url or "").path,
                    )
                    # Public job pages often show an email sign-in modal while
                    # remaining on /jobs/view/. Open that form before the
                    # generic filler tries to discover application controls.
                    opened_email_sign_in = _open_linkedin_email_sign_in(page)
                    logger.info("LinkedIn email sign-in UI opened=%s", opened_email_sign_in)
                    _local_account_login(engine, db_module, context.get("cfg") or {}, page, {"url": str(url or "")}, context["state"])
                    # LinkedIn sometimes injects its sign-in/join overlay after
                    # the initial document load. Retry once after the overlay
                    # has had time to render, still entering credentials locally.
                    if not context["state"].get("login_attempted") and not context["state"].get("account_required"):
                        try:
                            page.wait_for_timeout(1500)
                        except Exception:
                            pass
                        _local_account_login(engine, db_module, context.get("cfg") or {}, page, {"url": str(url or "")}, context["state"])
                    if not context["state"].get("account_required"):
                        path = urlsplit(page.url or "").path.casefold()
                        if re.search(r"/(?:login|authwall|checkpoint)(?:/|$)", path) and not context["state"].get("login_form_pending"):
                            context["state"]["account_required"] = (
                                "LinkedIn requires an additional sign-in or verification step."
                            )
                        elif "/jobs/view/" in str(url).casefold() and "/jobs/view/" not in path:
                            result = original_safe_goto(page, url, *args, **kwargs)
                            if _human_verification_required(page):
                                context["state"]["human_verification_required"] = True
                                _save_application_checkpoint(
                                    page, context.get("expected_job") or {},
                                    "human_verification_after_linkedin_navigation",
                                )
                return result

            engine.safe_goto = safe_goto_with_local_account

        def explicit_xing_cover_slot(page):
            """Only attach a letter when XING exposes a dedicated letter input."""
            try:
                files = page.locator("input[type=file]")
                for index in range(min(files.count(), 12)):
                    label = str(engine.label_of(files.nth(index)) or "").strip()
                    if re.fullmatch(
                        r"(?:upload\s+)?(?:your\s+)?(?:cover letter|motivation letter|anschreiben|motivationsschreiben)",
                        label, re.I,
                    ):
                        return True
            except Exception:
                pass
            return False

        def safe_fill_scope(scope, cfg, cv_path, engine_cover_path, page=None, job=None):
            filled = 0
            if page is not None:
                # SCHUNK/Rheinmetall's CV import shortcut opens a confirmation
                # warning that it will overwrite the already-grounded answers.
                # Keep the current profile answers and dismiss only that exact
                # import confirmation before continuing the completeness loop.
                try:
                    body_text = page.locator("body").inner_text(timeout=500) or ""
                except Exception:
                    body_text = ""
                if (
                    re.search(r"Datenimport|import data", body_text, re.I)
                    and re.search(r"überschrieben|overwritten|erset(?:zt|zen)", body_text, re.I)
                ):
                    for role in ("button", "link"):
                        try:
                            cancel_buttons = page.get_by_role(
                                role, name=re.compile(r"^\s*(?:Abbrechen|Cancel)\s*$", re.I),
                            )
                            for index in range(min(cancel_buttons.count(), 4)):
                                cancel = cancel_buttons.nth(index)
                                if cancel.is_visible(timeout=300) and cancel.is_enabled(timeout=300):
                                    cancel.click(timeout=2500)
                                    logger.info("Dismissed CV import confirmation to preserve confirmed form answers")
                                    break
                            else:
                                continue
                            break
                        except Exception:
                            continue
            if context["state"].get("stale_listing") or context["state"].get("listing_mismatch"):
                return 0
            if page is not None:
                expected_listing = context.get("expected_job") or job or {}
                job_title_mismatch = (
                    _application_job_title_mismatch(scope, expected_listing)
                    or _application_job_title_mismatch(page, expected_listing)
                )
                if job_title_mismatch:
                    context["state"]["listing_mismatch"] = job_title_mismatch
                    logger.error("Blocked mismatched application form before filling: %s", job_title_mismatch)
                    try:
                        _save_application_checkpoint(
                            page, expected_listing,
                            "application_job_title_mismatch_before_fill",
                        )
                    except Exception:
                        pass
                    return 0
                if _use_base_email_when_alias_is_rejected(page, cfg or {}):
                    logger.info("Replaced the +ajob email after an application form rejected it")
                current_url = str(getattr(page, "url", "") or "")
                checked_urls = context["state"].setdefault("age_checked_fill_urls", set())
                if current_url not in checked_urls:
                    checked_urls.add(current_url)
                    stale_reason = _page_stale_listing_reason(
                        page, job or context.get("expected_job") or {},
                        float(context.get("max_job_age_hours", 144)),
                    )
                    if stale_reason:
                        context["state"]["stale_listing"] = stale_reason
                        logger.info("Stopped stale employer handoff before filling: %s", stale_reason)
                        _save_application_checkpoint(page, job or context.get("expected_job") or {}, "stale_employer_handoff")
                        return 0
            host = (urlsplit(str(getattr(page, "url", "") or "")).hostname or "").casefold() if page is not None else ""
            if page is not None:
                _, contact_unresolved = _set_confirmed_contact_fields(
                    page, (cfg or {}).get("profile") or {},
                )
                if contact_unresolved:
                    context["state"]["confirmed_contact_unresolved"] = contact_unresolved
                    logger.error("Could not enforce confirmed contact field(s): %s", ", ".join(contact_unresolved))
                    return 0
                bavaria_employment_fix = _fill_bavaria_prior_employment_answer(
                    page, ((cfg or {}).get("profile") or {}).get("previous_bavaria_state_employment"),
                )
                if bavaria_employment_fix < 0:
                    context["state"]["bavaria_prior_employment_unresolved"] = True
                    logger.error("Stopping form fill because the confirmed Bavaria employment answer could not be enforced")
                    return 0
                filled += bavaria_employment_fix
            if page is not None and host == "recruiting.ferchau.com":
                if _human_verification_required(page):
                    context["state"]["human_verification_required"] = True
                    try:
                        _save_application_checkpoint(page, job or context.get("expected_job") or {}, "ferchau_human_verification")
                    except Exception:
                        pass
                    return 0
                ferchau_filled = _fill_ferchau_confirmed_fields(
                    page, cfg or {}, cv_path,
                    context.get("expected_job") or context["state"].get("expected_job") or job or {},
                )
                if ferchau_filled:
                    filled += ferchau_filled
                    try:
                        _save_application_checkpoint(page, job or context.get("expected_job") or {}, "ferchau_confirmed_fields_filled")
                    except Exception:
                        pass
            if page is not None and ("personio." in host or host.endswith(".personio.de") or host.endswith(".personio.com")):
                personio_filled = _fill_personio_confirmed_fields(scope, cfg or {}, cv_path)
                personio_filled += _fill_personio_requested_documents(scope, cfg or {}, engine_cover_path)
                if personio_filled:
                    filled += personio_filled
                    logger.info("Filled %d confirmed Personio field(s), including the local CV upload", personio_filled)
                    try:
                        _save_application_checkpoint(page, job or context.get("expected_job") or {}, "personio_confirmed_fields_filled")
                    except Exception:
                        pass
            if page is not None and host.endswith("stellenpakete.de"):
                _save_usercentrics_essential_cookies_only(page)
                stellenpakete_filled = _fill_stellenpakete_confirmed_fields(
                    page, cfg or {}, cv_path, engine_cover_path,
                    job or context.get("expected_job") or {},
                )
                if stellenpakete_filled:
                    filled += stellenpakete_filled
                    try:
                        _save_application_checkpoint(
                            page, job or context.get("expected_job") or {},
                            "stellenpakete_confirmed_fields_filled",
                        )
                    except Exception:
                        pass
            cover_path_for_scope = engine_cover_path
            if page is not None:
                context["cv_path"] = str(cv_path or "")
                xing_wizard_mismatch = _xing_embedded_wizard_mismatch_reason(
                    page, job or context.get("expected_job") or {},
                )
                if xing_wizard_mismatch:
                    context["state"]["listing_mismatch"] = xing_wizard_mismatch
                    logger.error("Blocked stale XING application wizard before form filling: %s", xing_wizard_mismatch)
                    try:
                        _save_application_checkpoint(page, job or context.get("expected_job") or {}, "xing_wizard_mismatch")
                    except Exception:
                        pass
                    _dismiss_mismatched_xing_wizard(page)
                    return 0
                xing_mismatch = _xing_route_mismatch_reason(
                    job or context.get("expected_job") or {}, str(getattr(page, "url", "") or "")
                )
                if xing_mismatch:
                    context["state"]["listing_mismatch"] = xing_mismatch
                    logger.error("Blocked mismatched XING application route before form filling: %s", xing_mismatch)
                    try:
                        _save_application_checkpoint(page, job or context.get("expected_job") or {}, "xing_route_mismatch")
                    except Exception:
                        pass
                    return 0
                handoff_mismatch = _xing_handoff_mismatch_reason(
                    page, job or context.get("expected_job") or {},
                )
                if handoff_mismatch:
                    context["state"]["listing_mismatch"] = handoff_mismatch
                    logger.error("Blocked mismatched XING employer handoff before form filling: %s", handoff_mismatch)
                    try:
                        _save_application_checkpoint(page, job or context.get("expected_job") or {}, "xing_handoff_mismatch")
                    except Exception:
                        pass
                    return 0
                if _is_xing_application_page(page):
                    try:
                        body = page.locator("body").inner_text(timeout=700)
                    except Exception:
                        body = ""
                    if re.search(r"discard application\?", body, re.I) and re.search(
                        r"recommend you e-mail this job ad to yourself", body, re.I,
                    ):
                        try:
                            _save_application_checkpoint(page, job or context.get("expected_job") or {}, "xing_discard_confirmation_before")
                        except Exception:
                            pass
                        if not _dismiss_xing_discard_confirmation(page):
                            context["state"]["listing_mismatch"] = (
                                "XING's discard-confirmation dialog could not be safely closed, so the open application was left unchanged."
                            )
                            return 0
                        body = page.locator("body").inner_text(timeout=700)
                        _save_application_checkpoint(page, job or context.get("expected_job") or {}, "xing_discard_confirmation_after")
                    if re.search(r"save this job for later", body, re.I) and re.search(
                        r"your entries will be discarded", body, re.I,
                    ):
                        try:
                            _save_application_checkpoint(page, job or context.get("expected_job") or {}, "xing_save_prompt_before")
                        except Exception:
                            pass
                        if not _dismiss_xing_save_prompt(page):
                            context["state"]["listing_mismatch"] = (
                                "XING's save/quit prompt stayed over the application, so the agent stopped before changing or submitting the form."
                            )
                            return 0
                        _save_application_checkpoint(page, job or context.get("expected_job") or {}, "xing_save_prompt_after")
                if unrelated_talent_search_result(page):
                    return 0
                _install_cursor_marker(page)
                _local_account_login(engine, db_module, cfg, page, job or {}, context["state"])
                if _stepstone_email_gate(page, cfg, context["state"]):
                    logger.info("Advanced StepStone email-first application gate with the confirmed apply address")
                    _save_application_checkpoint(page, job, "stepstone_email_gate_advanced")
                    _local_account_login(engine, db_module, cfg, page, job or {}, context["state"])
                _resume_stepstone_application_after_login(
                    page, cfg, engine, db_module,
                    job or context.get("expected_job") or {}, context["state"],
                )
                if context["state"].get("account_required"):
                    return 0
                if context["state"].get("login_form_pending"):
                    context["state"]["account_required"] = (
                        "LinkedIn's sign-in controls did not load, so this application needs manual review."
                    )
                    return 0
                filled += _fill_kempten_confirmed_fields(page, cfg, cv_path)
                if _human_verification_required(page):
                    context["state"]["human_verification_required"] = True
                    _save_application_checkpoint(
                        page, job or context.get("expected_job") or {},
                        "human_verification_before_form_progress",
                    )
                    return 0
                terms_required = bool(_terms_agreement_checkbox_labels(page)) or _terms_agreement_copy_present(page)
                if terms_required and not _accept_job_specific_terms(
                    page,
                    job or context.get("expected_job") or {},
                    context["state"],
                ):
                    context["state"]["legal_agreement_required"] = True
                    _save_application_checkpoint(page, job, "terms_acceptance_needs_user")
                    logger.info("Stopped before accepting job-site terms without job-specific user authorization")
                    return 0
                if terms_required and context["state"].get("terms_agreement_accepted"):
                    _advance_stepstone_terms_page(
                        page,
                        job or context.get("expected_job") or {},
                        context["state"],
                    )
                _replace_template_cover_letter(scope, context["cover_text"])
                filled += _upload_xing_application_documents(page, cv_path, engine_cover_path)
                cfg = _xing_phone_config(page, cfg)
                host = (urlsplit(getattr(page, "url", "") or "").hostname or "").casefold()
                path = urlsplit(getattr(page, "url", "") or "").path.casefold()
                is_xing_form = _is_xing_application_page(page)
                if is_xing_form:
                    filled += _fill_xing_confirmed_local_phone(page, cfg)
                    country_selected = _fill_xing_residence_country(page, cfg)
                    if country_selected:
                        logger.info("Selected the confirmed country for XING's residence question")
                        filled += country_selected
                if is_xing_form and not explicit_xing_cover_slot(page):
                    # XING's generic CV uploader also mentions cover letters in
                    # its help text. Do not let the engine's unlabeled second
                    # file-input fallback attach a cover letter to the CV slot.
                    cover_path_for_scope = None
                if page is not None:
                    filled += _fill_rheinmetall_confirmed_fields(page, cfg or {})
            filled += original_fill_scope(
                scope, cfg, cv_path, cover_path_for_scope, page=page, job=job,
            )
            if page is not None and is_xing_form:
                filled += _fill_xing_confirmed_employer_questions(page, cfg or {})
            if page is not None and context["state"].get("umantis_account_application"):
                filled += _prepare_umantis_application_credentials(
                    page, cfg or {}, context["state"], job or context.get("expected_job") or {},
                )
            if page is not None and _ensure_explicit_cv_upload(page, cv_path):
                filled += 1
            consent_changes = _enforce_authorized_consent_choices(scope)
            if consent_changes:
                logger.info("Applied authorized privacy choice(s); declined optional consent(s)")
                filled += consent_changes
            if page is not None:
                filled += _fill_xing_salary_fields(page, engine)
                if is_xing_form:
                    # XING uses intermediate "Continue" and "Review your
                    # application" controls before its final submit button.
                    # Advance only those explicit non-submit steps, refilling
                    # each page. The vendor engine retains ownership of the
                    # final submit and confirmation check.
                    next_rx = re.compile(
                        r"^(?:continue|next(?: step)?|review your application|"
                        r"weiter|fortfahren|bewerbung prüfen|bewerbung ueberprüfen)$", re.I,
                    )
                    for _step in range(8):
                        try:
                            body = page.locator("body").inner_text(timeout=700)
                            if _xing_step_has_validation_blocker(body):
                                _save_application_checkpoint(page, job, f"xing_step_{_step + 1}_blocked")
                                break
                            action = None
                            for role in ("button", "link"):
                                candidate = page.get_by_role(role, name=next_rx).first
                                if candidate.count() and candidate.is_visible(timeout=400):
                                    action = candidate
                                    break
                            if action is None:
                                _save_application_checkpoint(page, job, f"xing_step_{_step + 1}_no_next")
                                break
                            before_url = page.url
                            before_text = body[:6000]
                            action.click(timeout=5000)
                            page.wait_for_timeout(900)
                            after_text = page.locator("body").inner_text(timeout=1000)
                            if page.url == before_url and after_text[:6000] == before_text:
                                _save_application_checkpoint(page, job, f"xing_step_{_step + 1}_unchanged")
                                break
                            _save_application_checkpoint(page, job, f"xing_step_{_step + 1}_advanced")
                            country_selected = _fill_xing_residence_country(page, cfg)
                            if country_selected:
                                logger.info("Selected the confirmed country for XING's residence question")
                                filled += country_selected
                            # XING renders its CV and cover-letter slots only
                            # after the questions step. Re-run the explicit
                            # document mapper after each transition so step 4
                            # receives the files instead of advancing empty.
                            uploaded_xing_docs = _upload_xing_application_documents(
                                page, cv_path, cover_path_for_scope,
                            )
                            if uploaded_xing_docs:
                                logger.info("Attached %s confirmed document(s) on the XING wizard step", uploaded_xing_docs)
                                filled += uploaded_xing_docs
                            filled += original_fill_scope(
                                page, cfg, cv_path, cover_path_for_scope, page=page, job=job,
                            )
                            filled += _fill_xing_confirmed_employer_questions(page, cfg or {})
                            filled += _fill_xing_salary_fields(page, engine)
                            _save_application_checkpoint(page, job, f"xing_step_{_step + 1}_filled")
                        except Exception as exc:
                            logger.debug("XING wizard step stopped (%s)", type(exc).__name__)
                            break
            if host == "stellen.hs-kempten.de":
                # Kempten separates contact details, attachments, and review
                # across three pages. Advance only after the engine's same
                # required/starred-field audit reports a complete page.
                for _kempten_step in range(2):
                    try:
                        issues = engine.required_field_issues(page)
                        issues.extend(_kempten_manual_required_issues(page, cfg))
                    except Exception as exc:
                        logger.info("Kempten required-field audit failed (%s)", type(exc).__name__)
                        break
                    if not _advance_kempten_review_steps(page, job, issues, cfg, cv_path):
                        break
                    filled += _fill_kempten_confirmed_fields(page, cfg, cv_path)
                    filled += original_fill_scope(
                        page, cfg, cv_path, cover_path_for_scope, page=page, job=job,
                    )
            if page is not None:
                # The generic form model sometimes mistakes publication or
                # workshop text for street/city values. Reapply confirmed
                # contact data after every generic fill pass, allow React/Vue
                # state to settle, then enforce it once more before the form
                # checkpoint is captured.
                contact_scopes = [page]
                try:
                    contact_scopes.extend(frame for frame in page.frames if frame is not page.main_frame)
                except Exception:
                    pass
                for _contact_pass in range(2):
                    contact_changes = 0
                    contact_unresolved = []
                    for contact_scope in contact_scopes:
                        changes, unresolved = _set_confirmed_contact_fields(
                            contact_scope, (cfg or {}).get("profile") or {},
                        )
                        contact_changes += changes
                        contact_unresolved.extend(unresolved)
                    if contact_unresolved:
                        contact_unresolved = list(dict.fromkeys(contact_unresolved))
                        context["state"]["confirmed_contact_unresolved"] = contact_unresolved
                        logger.error(
                            "Blocking form progress because confirmed contact fields remain unresolved: %s",
                            ", ".join(contact_unresolved),
                        )
                        return 0
                    if contact_changes:
                        logger.info(
                            "Reapplied %d confirmed contact field(s) after generic form filling",
                            contact_changes,
                        )
                    try:
                        page.wait_for_timeout(250)
                    except Exception:
                        pass
                required_cover, cover_attached = _ensure_required_cover_letter_upload(
                    page, cover_path_for_scope,
                )
                if required_cover and not cover_attached:
                    context["state"]["required_cover_letter_missing"] = True
                    logger.error("Blocking form progress because the required cover-letter field lacks the tailored letter")
                    try:
                        _save_application_checkpoint(
                            page, job or context.get("expected_job") or {},
                            "required_cover_letter_missing_after_fill",
                        )
                    except Exception:
                        pass
                    return 0
            if context["state"].get("confirmed_contact_unresolved"):
                try:
                    _save_application_checkpoint(
                        page, job or context.get("expected_job") or {},
                        "confirmed_contact_unresolved_after_fill",
                    )
                except Exception:
                    pass
                return 0
            return filled

        original_submit = getattr(engine, "_submit_if_running", None)

        def guarded_submit(page, button, cfg):
            if (
                context["state"].get("account_required")
                or context["state"].get("human_verification_required")
                or context["state"].get("listing_mismatch")
                or context["state"].get("bavaria_prior_employment_unresolved")
                or context["state"].get("confirmed_contact_unresolved")
                or context["state"].get("required_cover_letter_missing")
                or unrelated_talent_search_result(page)
            ):
                return False
            job_title_mismatch = _application_job_title_mismatch(
                page, context.get("expected_job") or {},
            )
            if job_title_mismatch:
                context["state"]["listing_mismatch"] = job_title_mismatch
                logger.error("Blocked submission to a different job: %s", job_title_mismatch)
                try:
                    _save_application_checkpoint(
                        page, context.get("expected_job") or {}, "application_job_title_mismatch",
                    )
                except Exception:
                    pass
                return False
            _use_base_email_when_alias_is_rejected(page, cfg)
            if context["state"].get("umantis_account_application"):
                _prepare_umantis_application_credentials(
                    page, cfg or {}, context["state"], context.get("expected_job") or {},
                )
                if context["state"].get("account_required"):
                    return False
            # Enforce the user's standing consent instruction immediately
            # before every final submit. A required applicant privacy notice
            # is confirmed, while any optional talent-pool/marketing opt-in
            # must be declined even if the site preselected it.
            scopes = [page]
            try:
                scopes.extend(frame for frame in page.frames if frame is not page.main_frame)
            except Exception:
                pass
            for scope in scopes:
                _, contact_unresolved = _set_confirmed_contact_fields(
                    scope, (cfg or {}).get("profile") or {},
                )
                if contact_unresolved:
                    context["state"]["confirmed_contact_unresolved"] = contact_unresolved
                    logger.error("Blocked submission because confirmed contact fields could not be enforced: %s",
                                 ", ".join(contact_unresolved))
                    return False
                bavaria_employment_fix = _fill_bavaria_prior_employment_answer(
                    scope, ((cfg or {}).get("profile") or {}).get("previous_bavaria_state_employment"),
                )
                if bavaria_employment_fix < 0:
                    context["state"]["bavaria_prior_employment_unresolved"] = True
                    logger.error("Blocked submission because the confirmed Bavaria employment answer could not be enforced")
                    return False
                _enforce_authorized_consent_choices(scope)
            required_cover, cover_attached = _ensure_required_cover_letter_upload(
                page, context.get("cover_path"),
            )
            if required_cover and not cover_attached:
                context["state"]["required_cover_letter_missing"] = True
                logger.error("Blocked submission because the required cover-letter field lacks the tailored cover letter")
                try:
                    _save_application_checkpoint(page, context.get("expected_job") or {}, "required_cover_letter_missing")
                except Exception:
                    pass
                return False
            issues = [issue for scope in scopes for issue in _authorized_consent_issues(scope)]
            if issues:
                context["state"]["consent_choice_required"] = "; ".join(dict.fromkeys(issues))
                logger.warning("Blocked application submission until authorized consent choices are correct: %s",
                               context["state"]["consent_choice_required"])
                try:
                    _save_application_checkpoint(page, context.get("expected_job") or {}, "consent_choices_blocked")
                except Exception:
                    pass
                return False
            if callable(original_submit):
                return original_submit(page, button, cfg)
            return False

        if callable(original_submit):
            engine._submit_if_running = guarded_submit

        original_llm_fill = getattr(engine, "llm_fill", None)

        def guarded_llm_fill(page, cfg, job):
            if (
                context["state"].get("account_required")
                or context["state"].get("human_verification_required")
                or context["state"].get("listing_mismatch")
                or unrelated_talent_search_result(page)
            ):
                return 0
            host = (urlsplit(str(getattr(page, "url", "") or "")).hostname or "").casefold()
            if host.endswith("stellenpakete.de"):
                # This verified form contains only confirmed identity fields,
                # the CV, optional additional documents, and required privacy
                # consent. Keep it deterministic instead of making repeated
                # model calls on the same static form.
                _fill_stellenpakete_confirmed_fields(
                    page, cfg or context.get("cfg") or {},
                    context.get("cv_path"), cover_path,
                    job or context.get("expected_job") or {},
                )
                if isinstance(job, dict) and job.get("_job_agent_stellenpakete_form_verified"):
                    return 0
            if not context["state"].get("xing_skills_onboarding_handled"):
                candidate_profile = (cfg or {}).get("profile") or context.get("profile") or {}
                skills_added = _fill_xing_skills_onboarding(page, candidate_profile.get("skills") or ())
                if skills_added:
                    context["state"]["xing_skills_onboarding_handled"] = True
            if not context["state"].get("xing_languages_onboarding_handled"):
                try:
                    on_language_step = bool(re.search(
                        r"your languages|sprachen",
                        page.locator("body").inner_text(timeout=700), re.I,
                    ))
                except Exception:
                    on_language_step = False
                if on_language_step:
                    candidate_profile = (cfg or {}).get("profile") or context.get("profile") or {}
                    _fill_xing_languages_onboarding(page, candidate_profile.get("languages") or ())
                    context["state"]["xing_languages_onboarding_handled"] = True
            if callable(original_llm_fill):
                return original_llm_fill(page, cfg, job)
            return 0

        if callable(original_llm_fill):
            engine.llm_fill = guarded_llm_fill

        def template_cover_answers(job, questions, cfg):
            current_cover_text = context["cover_text"]
            remaining = []
            for question in questions:
                label = str(question.get("label") or "")
                if re.fullmatch(r"\s*(?:please select|bitte ausw[äa]hlen|select an option)\s*[*.]?\s*", label, re.I):
                    # A placeholder is not a question. Its cached answer could
                    # otherwise leak into unrelated forms or language fields.
                    continue
                if re.search(r"security clearance|sicherheitsfreigabe", label, re.I):
                    clearance = cfg.get("apply", {}).get("answers", {}).get("security_clearance")
                    if clearance is not None:
                        job.setdefault("_job_agent_answers", {})[label] = str(clearance)
                    # An optional personal-status question stays blank when
                    # unconfirmed. A required one is caught by the form audit.
                    continue
                if _COVER_LETTER_LABEL.search(label):
                    if current_cover_text:
                        job.setdefault("_job_agent_answers", {})[label] = current_cover_text
                    # Respect the cover-letter toggle. Never let the vendor LLM
                    # replace the user's template with a newly generated letter.
                else:
                    remaining.append(question)
            if isinstance(job, dict) and job.get("_job_agent_stellenpakete_form_verified"):
                remaining = []
            answers = original_ask(job, remaining, cfg) if remaining else {}
            for question in questions:
                label = str(question.get("label") or "")
                if current_cover_text and _COVER_LETTER_LABEL.search(label):
                    answers[label] = current_cover_text
            return answers

        engine.fill_scope = safe_fill_scope
        engine.ask_llm_answers = template_cover_answers

        original_required_retry = getattr(engine, "_retry_required_fields_until_ready", None)
        if callable(original_required_retry):
            def retry_required_fields(page, cfg, job, cv_up, cover_up, filled):
                # Portal validation can reject the +alias only after the first
                # fill pass. Switch to the confirmed base address before the
                # required-field audit and its retries on every ATS, not only
                # Kempten. This also lets the retry fill radio groups missed by
                # the first pass, using only answers already confirmed by the
                # user.
                _use_base_email_when_alias_is_rejected(page, cfg or {})
                filled, issues = original_required_retry(
                    page, cfg, job, cv_up, cover_up, filled,
                )
                host = (urlsplit(getattr(page, "url", "") or "").hostname or "").casefold()
                if host != "stellen.hs-kempten.de":
                    return filled, issues
                issues.extend(_kempten_manual_required_issues(page, cfg))
                try:
                    current_text = page.locator("body").inner_text(timeout=800)
                except Exception:
                    current_text = ""
                logger.info(
                    "Kempten wizard audit: required issue count=%d, step2=%s, step3=%s",
                    len(issues),
                    bool(re.search(r"schritt\s*2\s*von\s*3", current_text, re.I)),
                    bool(re.search(r"schritt\s*3\s*von\s*3", current_text, re.I)),
                )
                for _step in range(2):
                    if issues or not _advance_kempten_review_steps(
                        page, job, issues, cfg, context.get("cv_path"),
                    ):
                        break
                    _use_base_email_when_alias_is_rejected(page, cfg or {})
                    retry_filled, issues = original_required_retry(
                        page, cfg, job, cv_up, cover_up, 0,
                    )
                    filled += retry_filled
                    host = (urlsplit(getattr(page, "url", "") or "").hostname or "").casefold()
                    if host != "stellen.hs-kempten.de":
                        break
                    issues.extend(_kempten_manual_required_issues(page, cfg))
                return filled, issues

            engine._retry_required_fields_until_ready = retry_required_fields

        if callable(original_fill_field):
            def grounded_salary_fill(el, cfg, *args, **kwargs):
                try:
                    label = engine.label_of(el)
                except Exception:
                    label = ""
                context_cfg = context.get("cfg") or {}
                profile_data = (cfg or {}).get("profile") or context_cfg.get("profile") or {}
                # A current-title field must describe current employment, not
                # an education phrase extracted from an older CV. The confirmed
                # profile has no current employment title, so leave an optional
                # field blank and never infer one from a degree/student status.
                if re.search(r"\bcurrent\s+(?:job\s+)?title\b|\bcurrent\s+(?:role|position)\b", str(label or ""), re.I) and not str(profile_data.get("current_title") or "").strip():
                    try:
                        required = bool(el.get_attribute("required")) or str(el.get_attribute("aria-required") or "").casefold() == "true"
                        if not required:
                            current_title = str(el.input_value(timeout=700) or "").strip()
                            if current_title:
                                el.fill("", timeout=1500)
                                if not str(el.input_value(timeout=700) or "").strip():
                                    logger.info("Cleared an unconfirmed optional current-title value")
                                    return True
                    except Exception:
                        pass
                confirmed_contact = _confirmed_contact_answer(label, profile_data)
                try:
                    control_type = str(el.get_attribute("type") or "").casefold()
                except Exception:
                    control_type = ""
                if control_type == "file":
                    upload_path = None
                    if re.search(r"cover\s*letter|anschreiben|komplette\s+unterlagen", str(label or ""), re.I):
                        upload_path = context.get("cover_path")
                    elif re.search(r"resume|\bcv\b|lebenslauf", str(label or ""), re.I):
                        upload_path = context.get("cv_path")
                    if upload_path and Path(str(upload_path)).is_file():
                        expected_name = Path(str(upload_path)).name.casefold()
                        try:
                            existing = el.evaluate("el => Array.from(el.files || []).map(f => f.name)") or []
                            if expected_name in {str(name).casefold() for name in existing}:
                                return True
                            if existing:
                                el.set_input_files([], timeout=5000)
                            el.set_input_files(str(upload_path), timeout=5000)
                            try:
                                el.evaluate("el => el.blur()")
                            except Exception:
                                pass
                            names = el.evaluate("el => Array.from(el.files || []).map(f => f.name)") or []
                            if expected_name in {str(name).casefold() for name in names}:
                                logger.info("Attached confirmed %s document to the labeled upload field",
                                            "cover letter" if upload_path == context.get("cover_path") else "CV")
                                return True
                        except Exception as exc:
                            logger.info("Could not attach the confirmed file to its labeled field (%s)", type(exc).__name__)
                        if upload_path == context.get("cover_path"):
                            context["state"]["required_cover_letter_missing"] = True
                        return False
                if confirmed_contact:
                    key, value = confirmed_contact
                    try:
                        is_select = bool(el.evaluate("el => el.tagName.toLowerCase() === 'select'"))
                        if is_select:
                            options = el.locator("option")
                            accepted = {value.casefold()}
                            if key == "country" and value.casefold() in {"germany", "deutschland"}:
                                accepted.update({"germany", "deutschland"})
                            option_value = None
                            for index in range(min(options.count(), 120)):
                                option = options.nth(index)
                                if str(option.inner_text(timeout=300) or "").strip().casefold() in accepted:
                                    option_value = option.get_attribute("value")
                                    break
                            if option_value is None:
                                context["state"].setdefault("confirmed_contact_unresolved", []).append(key)
                                logger.error("Confirmed %s value has no matching option in the application form", key)
                                return False
                            el.select_option(option_value, timeout=1500)
                        else:
                            el.fill(value, timeout=1500)
                        try:
                            el.evaluate("el => el.blur()")
                        except Exception:
                            pass
                        current = str(el.input_value(timeout=700) or "").strip()
                        if is_select:
                            selected_label = str(el.locator("option:checked").inner_text(timeout=500) or "").strip()
                            valid = current == option_value or selected_label.casefold() in accepted
                        else:
                            valid = current == value
                        if not valid:
                            context["state"].setdefault("confirmed_contact_unresolved", []).append(key)
                            logger.error("Confirmed %s value did not persist in the labeled application field", key)
                            return False
                        unresolved = context["state"].get("confirmed_contact_unresolved") or []
                        unresolved = [item for item in unresolved if item != key]
                        if unresolved:
                            context["state"]["confirmed_contact_unresolved"] = unresolved
                        else:
                            context["state"].pop("confirmed_contact_unresolved", None)
                        logger.info("Set %s from confirmed local profile data", key)
                        return True
                    except Exception as exc:
                        context["state"].setdefault("confirmed_contact_unresolved", []).append(key)
                        logger.error("Could not set confirmed %s application field (%s)", key, type(exc).__name__)
                        return False
                if _COVER_LETTER_LABEL.search(str(label or "")):
                    # Employer portals often restore a letter saved on an older
                    # account profile. Replace it with the approved generated
                    # template text, or clear it when the current toggle/template
                    # provides no letter. Never leave stale site-profile prose.
                    try:
                        el.fill(context["cover_text"] or "", timeout=1500)
                        return bool(context["cover_text"])
                    except TypeError:
                        try:
                            el.fill(context["cover_text"] or "")
                            return bool(context["cover_text"])
                        except Exception:
                            return False
                    except Exception:
                        return False
                # ATS forms often split the salary prompt and its period/currency
                # into adjacent nodes (e.g. "Gehaltsvorstellung?" + "Jährlich").
                # Always include the nearest bounded field card so the conversion
                # uses the displayed period even when the input has an associated label.
                try:
                    field_context = el.evaluate("""e => {
                        let p = e;
                        for (let i = 0; p && i < 7; i++, p = p.parentElement) {
                            const t = (p.innerText || '').trim();
                            if (/salary|compensation|pay|gehalt/i.test(t)) return t.slice(0, 600);
                        }
                        return '';
                    }""")
                    label = (str(label or "") + " " + str(field_context or "")).strip()
                except Exception:
                    pass
                value = _salary_value_for_form(label)
                if value:
                    cfg = dict(cfg)
                    cfg["profile"] = dict(cfg.get("profile") or {})
                    cfg["profile"]["salary_expectation"] = value
                return original_fill_field(el, cfg, *args, **kwargs)

            engine.fill_field = grounded_salary_fill

        def follow_supported_job_board_handoff(page, settled=False, cfg=None):
            if context["state"].get("stale_listing") or context["state"].get("human_verification_required"):
                return False
            if unrelated_talent_search_result(page):
                return False
            try:
                engine.dismiss_cookies(page)
            except Exception:
                pass
            if _human_verification_required(page):
                context["state"]["human_verification_required"] = True
                _save_application_checkpoint(
                    page, context.get("expected_job") or {},
                    "human_verification_before_job_board_handoff",
                )
                return False
            host = (urlsplit(getattr(page, "url", "") or "").hostname or "").casefold()
            # Use known site credentials before choosing a guest or employer
            # handoff. Many boards (including XING) expose the login route on
            # the job page before the application CTA. Checking here keeps the
            # application on the authenticated path while credentials remain
            # local to the browser adapter.
            try:
                from integrations.accounts_log import get_account_for_hostname
                login_origin_url = _saved_login_return_url(
                    host,
                    str(context.get("current_job_url") or ""),
                    str(page.url or ""),
                )
                saved_credentials = get_account_for_hostname(login_origin_url) if host else None
                if saved_credentials:
                    _local_account_login(
                        engine, db_module, cfg or context.get("cfg") or {},
                        page, context.get("expected_job") or {}, context["state"],
                    )
                    if context["state"].get("account_required"):
                        return False
                    if page.url != login_origin_url:
                        # Keep the authenticated browser session, then resume
                        # the original listing so its employer/apply CTA remains
                        # available after a board's login redirect.
                        try:
                            page.goto(
                                login_origin_url,
                                wait_until="domcontentloaded", timeout=20000,
                            )
                            page.wait_for_timeout(900)
                            logger.info("Returned to the job listing after saved-account login on %s", host)
                        except Exception as exc:
                            logger.info("Could not return to the job listing after login on %s (%s)", host, type(exc).__name__)
                            return False
                current = urlsplit(str(page.url or ""))
                if (
                    (host == "xing.com" or host.endswith(".xing.com"))
                    and current.path.casefold().rstrip("/") == "/onboarding"
                ):
                    # A new or incomplete XING account redirects job URLs to
                    # this profile checklist. Open the account's own completion
                    # form so the regular grounded form filler can work through
                    # its CV-backed profile fields, then resume_dest can return
                    # to the intended vacancy.
                    complete_profile = re.compile(r"^\s*complete\s+profile\s*$", re.I)
                    action = None
                    for role in ("button", "link"):
                        try:
                            action = _first_visible_match(
                                page.get_by_role(role, name=complete_profile), limit=3,
                            )
                        except Exception:
                            action = None
                        if action:
                            break
                    if not action:
                        try:
                            action = _first_visible_match(page.get_by_text(complete_profile), limit=3)
                        except Exception:
                            action = None
                    if action:
                        _save_application_checkpoint(
                            page, context.get("expected_job") or {},
                            "xing_profile_onboarding_before",
                        )
                        action.click(timeout=5000, force=True)
                        page.wait_for_timeout(1200)
                        logger.info(
                            "Opened XING profile completion gate (path=%s)",
                            urlsplit(str(page.url or "")).path,
                        )
                        manual_profile = re.compile(r"^\s*fill\s+profile\s+manually\s*$", re.I)
                        manual_choice = None
                        for role in ("button", "radio", "link"):
                            try:
                                manual_choice = _first_visible_match(
                                    page.get_by_role(role, name=manual_profile), limit=3,
                                )
                            except Exception:
                                manual_choice = None
                            if manual_choice:
                                break
                        if not manual_choice:
                            try:
                                manual_choice = _first_visible_match(
                                    page.get_by_text(manual_profile), limit=3,
                                )
                            except Exception:
                                manual_choice = None
                        if manual_choice:
                            manual_choice.click(timeout=5000, force=True)
                            page.wait_for_timeout(350)
                            next_button = _first_visible_match(
                                page.get_by_role(
                                    "button", name=re.compile(r"^\s*(?:next|continue|weiter)\s*$", re.I),
                                ), limit=3,
                            )
                            if next_button:
                                try:
                                    if next_button.is_enabled():
                                        next_button.click(timeout=5000, force=True)
                                        page.wait_for_timeout(1200)
                                except Exception as exc:
                                    logger.info("XING manual profile step did not advance (%s)", type(exc).__name__)
                            # Use the completed education entry from the confirmed
                            # profile when selecting XING's education route.
                            studies_choice_re = re.compile(r"^\s*(?:studies|education|studium)\s*$", re.I)
                            studies_choice = None
                            for role in ("button", "radio", "link"):
                                try:
                                    studies_choice = _first_visible_match(
                                        page.get_by_role(role, name=studies_choice_re), limit=3,
                                    )
                                except Exception:
                                    studies_choice = None
                                if studies_choice:
                                    break
                            if not studies_choice:
                                try:
                                    studies_choice = _first_visible_match(
                                        page.get_by_text(studies_choice_re), limit=3,
                                    )
                                except Exception:
                                    studies_choice = None
                            if studies_choice:
                                studies_choice.click(timeout=5000, force=True)
                                page.wait_for_timeout(350)
                                next_button = _first_visible_match(
                                    page.get_by_role(
                                        "button", name=re.compile(r"^\s*(?:next|continue|weiter)\s*$", re.I),
                                    ), limit=3,
                                )
                                if next_button and next_button.is_enabled():
                                    next_button.click(timeout=5000, force=True)
                                    page.wait_for_timeout(1200)
                                logger.info("Selected XING's education profile path from the CV")
                                _fill_xing_studies_onboarding(page)
                                candidate_profile = (context.get("cfg") or {}).get("profile") or context.get("profile") or {}
                                _fill_xing_skills_onboarding(page, candidate_profile.get("skills") or ())
                            logger.info(
                                "Selected XING manual profile setup (path=%s)",
                                urlsplit(str(page.url or "")).path,
                            )
                        _save_application_checkpoint(
                            page, context.get("expected_job") or {},
                            "xing_profile_onboarding_after",
                        )
            except Exception as exc:
                logger.info("Saved-account login check did not complete on %s (%s)", host, type(exc).__name__)
            if context["state"].get("human_verification_required"):
                return False
            if host == "stepstone.de" or host.endswith(".stepstone.de"):
                interest = re.compile(r"^\s*ich bin interessiert\s*$", re.I)
                for role in ("button", "link"):
                    try:
                        action = page.get_by_role(role, name=interest).first
                        if not action.count() or not action.is_visible(timeout=500):
                            continue
                        _save_application_checkpoint(page, {"url": page.url}, "stepstone_interest_before")
                        pages_before = list(page.context.pages)
                        clicked = False
                        popup = None
                        try:
                            with page.expect_popup(timeout=2500) as popup_info:
                                action.click(timeout=5000)
                                clicked = True
                            popup = popup_info.value
                        except Exception:
                            # A timeout after the click does not mean the click
                            # failed. Do not click the same CTA a second time.
                            if not clicked:
                                action.click(timeout=5000)
                                clicked = True
                        if popup is None:
                            new_pages = [candidate for candidate in page.context.pages if candidate not in pages_before]
                            popup = new_pages[-1] if new_pages else None
                        if popup is not None:
                            try:
                                popup.wait_for_load_state("domcontentloaded", timeout=12000)
                            except Exception:
                                pass
                            target = str(popup.url or "")
                            if target and target != page.url:
                                page.goto(target, wait_until="domcontentloaded", timeout=20000)
                            try:
                                popup.close()
                            except Exception:
                                pass
                        page.wait_for_timeout(1200)
                        local_cfg = cfg or context.get("cfg") or {}
                        gate_advanced = _stepstone_email_gate(page, local_cfg)
                        _install_cursor_marker(page)
                        _save_application_checkpoint(
                            page, {"url": page.url},
                            "stepstone_interest_advanced" if gate_advanced else "stepstone_interest_result",
                        )
                        logger.info(
                            "StepStone interest CTA clicked (popup=%s, email_gate_advanced=%s, path=%s)",
                            popup is not None, gate_advanced, urlsplit(page.url or "").path,
                        )
                        return bool(clicked)
                    except Exception as exc:
                        logger.info("StepStone interest CTA did not open (%s)", type(exc).__name__)
                        return False
            is_linkedin = host == "linkedin.com" or host.endswith(".linkedin.com")
            if is_linkedin:
                job_url = str(context.get("current_job_url") or page.url or "")
                local_cfg = cfg or context.get("cfg") or {}
                current_path = urlsplit(page.url or "").path.casefold()
                if not re.search(r"/(?:login|auth|authwall|checkpoint)(?:/|$)", current_path):
                    sign_in = re.compile(r"^(?:einloggen|anmelden|sign in|log in)$", re.I)
                    for role in ("button", "link"):
                        try:
                            action = page.get_by_role(role, name=sign_in).first
                            if action.count() and action.is_visible(timeout=500):
                                action.click(timeout=5000)
                                page.wait_for_timeout(1200)
                                break
                        except Exception:
                            continue
                    # LinkedIn's public-job sign-in control opens a chooser
                    # before exposing its email/password form.
                    email_sign_in = re.compile(
                        r"^(?:mit e-mail einloggen|sign in with email|email sign in)$", re.I,
                    )
                    for role in ("button", "link"):
                        try:
                            action = page.get_by_role(role, name=email_sign_in).first
                            if action.count() and action.is_visible(timeout=500):
                                action.click(timeout=5000)
                                page.wait_for_timeout(1000)
                                break
                        except Exception:
                            continue
                _local_account_login(
                    engine, db_module, local_cfg, page, {"url": job_url}, context["state"],
                )
                if context["state"].get("account_required"):
                    return False
                if not context["state"].get("login_attempted"):
                    # LinkedIn may render its login overlay asynchronously after
                    # the listing arrives. Give it one more local-only check.
                    try:
                        page.wait_for_timeout(1200)
                    except Exception:
                        pass
                    _local_account_login(
                        engine, db_module, local_cfg, page, {"url": job_url}, context["state"],
                    )
                if context["state"].get("account_required"):
                    return False
                if context["state"].get("human_verification_required") or _human_verification_required(page):
                    context["state"]["human_verification_required"] = True
                    _save_application_checkpoint(
                        page, context.get("expected_job") or {},
                        "human_verification_during_linkedin_apply",
                    )
                    return False
                if context["state"].get("login_attempted") and job_url:
                    try:
                        if page.url != job_url and "/jobs/view/" not in urlsplit(page.url or "").path.casefold():
                            original_safe_goto(page, job_url, wait_until="domcontentloaded", timeout=20000)
                            page.wait_for_timeout(1200)
                    except Exception as exc:
                        logger.info("Could not return to LinkedIn job after local sign-in (%s)", type(exc).__name__)
                        context["state"]["account_required"] = "LinkedIn sign-in did not return to the job listing."
                        return False
            # XING job details expose the actual employer application as a
            # separate, explicit CTA. The generic "Apply" matcher misses it.
            target = _xing_employer_apply_url(
                page,
                str((context.get("expected_job") or {}).get("title") or ""),
                str((context.get("expected_job") or {}).get("company") or ""),
            )
            if target:
                try:
                    page.goto(target, wait_until="domcontentloaded", timeout=15000)
                    page.wait_for_timeout(1800)
                    _install_cursor_marker(page)
                    logger.info(
                        "Opened XING employer handoff (host=%s, path=%s)",
                        (urlsplit(str(page.url or "")).hostname or "").casefold(),
                        urlsplit(str(page.url or "")).path,
                    )
                    _follow_service_bund_official_job_link(page)
                    if _indeed_login_wall(page):
                        _local_account_login(engine, db_module, cfg or {}, page, {}, context["state"])
                    return True
                except Exception as exc:
                    logger.info("XING employer application link failed to open (%s)", type(exc).__name__)
                    return False

            host = (urlsplit(getattr(page, "url", "") or "").hostname or "").casefold()
            if host == "xing.com" or host.endswith(".xing.com"):
                easy_apply = re.compile(r"^(?:easy apply|quick apply|einfach bewerben|direkt bewerben)$", re.I)
                for role in ("button", "link"):
                    try:
                        action = page.get_by_role(role, name=easy_apply).first
                        if action.count() and action.is_visible(timeout=500):
                            before_url = page.url
                            before_pages = list(page.context.pages)
                            clicked = False
                            popup = None
                            try:
                                with page.expect_popup(timeout=2200) as popup_info:
                                    action.click(timeout=5000)
                                    clicked = True
                                popup = popup_info.value
                            except Exception:
                                # A timeout means the click may still have
                                # succeeded in the current tab. Never click it
                                # again just because no popup was emitted.
                                if not clicked:
                                    action.click(timeout=5000)
                                    clicked = True
                            if popup is None:
                                new_pages = [p for p in page.context.pages if p not in before_pages]
                                popup = new_pages[-1] if new_pages else None
                            if popup is not None:
                                try:
                                    popup.wait_for_load_state("domcontentloaded", timeout=12000)
                                except Exception:
                                    pass
                                target = str(popup.url or "")
                                if target:
                                    page.goto(target, wait_until="domcontentloaded", timeout=20000)
                                try:
                                    popup.close()
                                except Exception:
                                    pass
                            page.wait_for_timeout(1200)
                            if clicked or page.url != before_url:
                                _install_cursor_marker(page)
                                return True
                    except Exception as exc:
                        logger.debug("Could not open XING Easy apply (%s)", type(exc).__name__)

                label = re.compile(
                    r"visit (?:the )?(?:employer|company) website|employer website|"
                    r"website des arbeitgebers|zur (?:unternehmens|arbeitgeber)[- ]website|"
                    r"(?:unternehmens|arbeitgeber)website besuchen",
                    re.I,
                )
                try:
                    action = None
                    for role in ("button", "link"):
                        candidate = page.get_by_role(role, name=label).first
                        if candidate.count() and candidate.is_visible(timeout=500):
                            action = candidate
                            break
                    if action is not None:
                        before = page.url
                        try:
                            with page.expect_popup(timeout=5000) as popup_info:
                                action.click(timeout=5000)
                            popup = popup_info.value
                            popup.wait_for_load_state("domcontentloaded", timeout=15000)
                            target = popup.url
                            target_host = (urlsplit(target).hostname or "").casefold().removeprefix("www.")
                            if target and target_host != "xing.com" and not target_host.endswith(".xing.com"):
                                page.goto(target, wait_until="domcontentloaded", timeout=20000)
                                try:
                                    popup.close()
                                except Exception:
                                    pass
                                page.wait_for_timeout(1200)
                                _install_cursor_marker(page)
                                return True
                        except Exception as exc:
                            logger.debug("XING employer CTA did not open a popup (%s)", type(exc).__name__)
                            if page.url != before and (urlsplit(page.url).hostname or "").casefold() not in {"xing.com", "www.xing.com"}:
                                return True
                except Exception as exc:
                    logger.info("Could not follow XING employer CTA (%s)", type(exc).__name__)

            # Some XING employer handoffs (including TGW) land on a public job
            # detail page whose explicit German application CTA opens a separate
            # ATS URL. Follow only the observed href of an exact application
            # label. A direct GET avoids popup interception and never submits a
            # form or accepts unrelated site actions.
            if not getattr(engine, "_job_agent_direct_apply_followed", False):
                direct_cta = re.compile(r"^\s*(?:jetzt bewerben|zum bewerbungsformular|online bewerben|zur bewerbung)\s*$", re.I)
                try:
                    anchors = page.locator("a[href]")
                    anchor_count = min(anchors.count(), 120)
                except Exception:
                    anchors, anchor_count = None, 0
                for index in range(anchor_count):
                    try:
                        candidate = anchors.nth(index)
                        if not candidate.is_visible(timeout=250):
                            continue
                        labels = [re.sub(r"\s+", " ", str(value or "")).strip() for value in (
                            candidate.inner_text(timeout=250),
                            candidate.get_attribute("aria-label"),
                            candidate.get_attribute("title"),
                        )]
                        label = next((value for value in labels if direct_cta.fullmatch(value)), "")
                        if not label:
                            continue
                        href = str(candidate.get_attribute("href") or "").strip()
                        if not href or href.startswith(("#", "javascript:")):
                            continue
                        target = urljoin(str(page.url or ""), href)
                        source_host = (urlsplit(str(page.url or "")).hostname or "").casefold()
                        target_host = (urlsplit(target).hostname or "").casefold()
                        if not target_host or target_host == source_host:
                            continue
                        original_url = str(page.url or "")
                        response = page.goto(target, wait_until="domcontentloaded", timeout=20000)
                        if response is not None and response.status >= 400:
                            logger.warning("Explicit employer application link returned HTTP %s", response.status)
                            page.goto(original_url, wait_until="domcontentloaded", timeout=15000)
                            continue
                        page.wait_for_timeout(900)
                        engine._job_agent_direct_apply_followed = True
                        _install_cursor_marker(page)
                        logger.info(
                            "Followed explicit employer application link (label=%s, source=%s, destination=%s)",
                            label[:60], source_host, target_host,
                        )
                        return True
                    except Exception as exc:
                        logger.debug("Could not follow explicit employer application link (%s)", type(exc).__name__)

            clicked = original_click_apply(page, settled=settled, cfg=cfg)
            # The XING listing's first CTA often opens the employer's job page.
            # A second explicit CTA on that page opens the actual ATS. Follow its
            # observed href here, after the first navigation has settled.
            target_info = _explicit_employer_application_url(page)
            if target_info:
                target, label = target_info
                original_url = str(page.url or "")
                target_host = (urlsplit(target).hostname or "").casefold()
                response = page.goto(target, wait_until="domcontentloaded", timeout=20000)
                if response is not None and response.status >= 400:
                    logger.warning(
                        "Explicit employer application link returned HTTP %s (label=%s)",
                        response.status, label,
                    )
                    page.goto(original_url, wait_until="domcontentloaded", timeout=15000)
                else:
                    page.wait_for_timeout(900)
                    clicked = True
                    _install_cursor_marker(page)
                    logger.info(
                        "Followed explicit employer application link after handoff (label=%s, destination=%s)",
                        label, target_host,
                    )
            # XING's visible employer button can open an external information
            # page through a popup or its own handler, bypassing the direct
            # href path above. Follow service.bund.de's official employer link
            # after that generic transition as well.
            try:
                if _follow_service_bund_official_job_link(page):
                    clicked = True
            except Exception as exc:
                logger.info("Official employer handoff check did not complete (%s)", type(exc).__name__)
            # A LinkedIn employer handoff can open a Workable job overview only
            # after the generic apply click has returned. Advance its explicit
            # Application tab now, before the form filler counts controls.
            try:
                if engine._workable_overview(page):
                    if engine._open_workable_application(page):
                        logger.info("Workable employer handoff advanced to its application form")
            except Exception as exc:
                logger.info("Workable employer application tab did not open (%s)", type(exc).__name__)
            # Indeed redirects some listings to an account wall before rendering
            # any application inputs. Record the account requirement at the
            # point of navigation so the sheet and Discord notification are clear.
            if _indeed_login_wall(page):
                _local_account_login(engine, db_module, cfg or {}, page, {}, context["state"])
            return clicked

        engine.click_apply = follow_supported_job_board_handoff
    context["state"] = state
    context["cover_text"] = cover_text
    if cfg is not None:
        context["cfg"] = cfg


def apply_job(*, url: str, title: str, company: str, location: str, source: str,
              description: str, score: float | None, profile: dict, config,
              cv_path: Path, cover_letter_path: Path | None,
              cover_letter_text: str = "", review: bool = False) -> ApplyPilotResult:
    """Run one sheet-approved job through ApplyPilot and normalize its outcome."""
    engine, db_module = _load_engine()
    engine._job_agent_direct_apply_followed = False
    cfg = _candidate_cfg(profile, config, cv_path, source=source)
    state: dict = {}
    _patch_engine(engine, db_module, cover_letter_path, cover_letter_text, state, cfg)
    engine._job_agent_context["max_job_age_hours"] = getattr(config, "MAX_JOB_AGE_HOURS", 144)
    engine._job_agent_context["state"] = state
    engine._job_agent_context["cover_text"] = cover_letter_text
    engine._job_agent_context["cover_path"] = str(cover_letter_path) if cover_letter_path else ""
    original_make_cover = engine.make_cover
    engine.make_cover = lambda job, _cfg: str(cover_letter_path) if cover_letter_path else ""

    normalized = engine.canonical_url(url)
    identity = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:24]
    job = {
        "id": identity,
        "source": str(source or "job-agent").casefold(),
        "keyword": "job-agent-sheet",
        "title": title,
        "company": company,
        "location": location,
        "url": normalized,
        "_job_agent_original_url": str(url or "").strip(),
        "description": description or "",
        "score": round((score or 0) * 100),
        "cv": str(cv_path.resolve()),
        "status": "pending",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "persona": "candidate",
        "cover_letter_file": str(cover_letter_path.resolve()) if cover_letter_path else "",
        "cover_letter_text": cover_letter_text,
    }
    engine._job_agent_context["expected_job"] = job
    if (urlsplit(normalized).hostname or "").casefold() == "linkedin.com" or (
        urlsplit(normalized).hostname or ""
    ).casefold().endswith(".linkedin.com"):
        cfg.setdefault("browser", {})["user_data_dir"] = str(
            Path(getattr(config, "SESSIONS_DIR", PROJECT_ROOT / "sessions")) / "linkedin_apply_profile"
        )
    con = db_module.connect()
    try:
        db_module.upsert_job(con, job)
        previous = con.execute(
            """SELECT a.submitted FROM applications a JOIN jobs j ON j.id=a.job_id
               WHERE j.url=? AND coalesce(a.dry_run,0)=0 AND a.submitted=1 LIMIT 1""",
            (normalized,),
        ).fetchone()
        if previous:
            return ApplyPilotResult("applied", "An earlier confirmed submission exists for this job URL.")
        con.close()
        con = None
        try:
            result = engine.apply_one(job, cfg, dry_run=False, submit=True, show=True, review=review)
        except Exception:
            raise
    finally:
        if con is not None:
            con.close()
        engine.make_cover = original_make_cover

    if state.get("listing_mismatch"):
        # Keep the database record as specific as the verified pre-submit
        # mismatch. The vendor's generic "stopped by user" reason otherwise
        # makes a known wrong-job route retryable on every controller restart.
        mismatch_reason = str(state["listing_mismatch"]).strip()
        if re.search(r"does not match|doesn't match|while this sheet row is|mismatched XING", mismatch_reason, re.I):
            try:
                con = db_module.connect()
                try:
                    row = con.execute(
                        "SELECT attempt_id FROM applications WHERE job_id=? ORDER BY attempt_id DESC LIMIT 1",
                        (identity,),
                    ).fetchone()
                    if row:
                        con.execute(
                            "UPDATE applications SET manual_reason=?, needs_manual=1, submitted=0 WHERE attempt_id=?",
                            ("blocked wrong-job route before form entry: " + mismatch_reason[:900], row[0]),
                        )
                        con.commit()
                finally:
                    con.close()
            except Exception as exc:
                logger.warning("Could not persist XING route-mismatch reason (%s)", type(exc).__name__)
        return ApplyPilotResult("failed", state["listing_mismatch"])

    if state.get("stale_listing"):
        return ApplyPilotResult("stale", state["stale_listing"])

    if state.get("legal_agreement_required"):
        return ApplyPilotResult(
            "pending_action",
            "This application requires accepting the site's Terms of Use. No agreement was accepted and no application was submitted.",
            pending_action=True,
        )

    if state.get("consent_choice_required"):
        return ApplyPilotResult(
            "pending_action",
            "The application was not submitted because the site's required privacy confirmation or optional-consent choice could not be set safely: "
            + str(state["consent_choice_required"]),
            pending_action=True,
        )

    if result.get("submitted"):
        if state.get("umantis_account_application") and state.get("umantis_generated_password"):
            try:
                from integrations.accounts_log import log_account
                log_account(
                    PROJECT_ROOT / "logs" / "accounts.csv",
                    str(job.get("company") or ""), str(job.get("title") or ""),
                    str(job.get("_job_agent_original_url") or job.get("url") or ""),
                    str(state.get("umantis_registration_email") or ""),
                    str(state.get("umantis_generated_password") or ""),
                )
                logger.info("Saved confirmed Umantis application-account credentials to the encrypted vault")
            except Exception:
                logger.exception("Confirmed application was submitted, but Umantis credentials could not be saved")
        return ApplyPilotResult(
            "applied", str(result.get("confirmation") or "Application submission was confirmed."),
            registration_detected=bool(state.get("registration_detected")),
        )
    if result.get("dead_listing"):
        return ApplyPilotResult(
            "closed", str(result.get("manual_reason") or "The job listing is closed."),
            registration_detected=bool(state.get("registration_detected")),
        )
    reason = str(result.get("manual_reason") or result.get("skipped") or "Application did not receive a confirmed submission.")
    if state.get("account_required"):
        reason = state["account_required"]
    if state.get("human_verification_required"):
        return ApplyPilotResult(
            "pending_action",
            "A CAPTCHA or human verification challenge blocks the form. Complete it manually; no application was submitted.",
            pending_action=True,
        )
    if (
        _retryable_empty_form(reason)
        and not state.get("account_required")
        and not result.get("skipped")
    ):
        # Empty forms and missing submit controls are recoverable navigation or
        # rendering failures, not user actions. Keep them retryable as Error.
        return ApplyPilotResult("failed", reason)
    if result.get("skipped"):
        return ApplyPilotResult(
            "pending_action", f"Application was stopped by a form eligibility gate: {reason}",
            pending_action=True, registration_detected=bool(state.get("registration_detected")),
            account_domain=str(state.get("account_domain") or ""),
        )
    if result.get("needs_manual") or state.get("account_required"):
        return ApplyPilotResult(
            "pending_action", reason, pending_action=True,
            registration_detected=bool(state.get("registration_detected")),
            account_domain=str(state.get("account_domain") or ""),
        )
    return ApplyPilotResult(
        "failed", reason, registration_detected=bool(state.get("registration_detected")),
    )
