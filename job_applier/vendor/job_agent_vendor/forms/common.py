"""ATS-agnostic form discovery and filling. Works on rendered DOM via Playwright."""
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

@dataclass
class Field:
    handle: object
    kind: str            # text|email|tel|textarea|select|file|checkbox|radio-group
    label: str
    required: bool
    options: list = field(default_factory=list)
    name: str = ""

H = [  # (regex on label, profile path)
    (r"\bfirst\s*name\b|\bvorname\b", "candidate.first_name"),
    (r"\blegal name\b", "candidate.full_name"),
    (r"\blast\s*name|surname|family name\b|\bnachname\b|\bfamilienname\b", "candidate.last_name"),
    (r"^(full\s*)?name\b", "candidate.full_name"),
    (r"\be-?mail\b", "candidate.email"),
    (r"\bphone|mobile\b|\btelefon\b|\brufnummer\b", "candidate.phone"),
    (r"\blinkedin\b", "candidate.linkedin"),
    (r"(portfolio|work samples?).{0,12}password", "candidate.portfolio_password"),
    (r"\bpronouns?\b", "candidate.pronouns"),
    (r"\bportfolio|website|personal site|url\b", "candidate.website"),
    (r"\blocation|city|where.*based|current.*residence\b|\bwohnort\b|\bort\b|\bstadt\b", "candidate.location"),
    (r"\bcountry\b|\bland\b", "candidate.country"),
    (r"\bzip|postal\b|\bpostleitzahl\b|\bplz\b", "candidate.zip"),
    (r"\b(street )?address\b|\banschrift\b|\bstra(?:ß|ss)e\b", "candidate.address"),
    (r"\bcurrent (company|employer)|most recent (company|employer)\b|^company name", "work.most_recent_employer"),
    (r"\b(current |recent )?title\b", "work.current_title"),
    (r"how.*(hear|find|learn).*about|wie.*stelle.*aufmerksam|auf.*stelle.*aufmerksam", "work.how_heard"),
    (r"employment type|full.?time|part.?time|\banstellungsart\b|\bbeschäftigungsart\b", "work.employment_types"),
    (r"\bnotice period|start date|available\b|when can you start|start a new role|earliest.*start|früh.*einstieg|eintrittstermin|verfügbar ab|ab wann (?:können|kannst) sie? anfangen|wann (?:können|kannst) sie? anfangen|frühestmöglicher einstieg", "work.notice_period"),
    (r"(state|where).*(reside|currently live)|which (u\.?s\.? )?state", "candidate.state"),
]
SENSITIVE = [
    (r"sponsor", "work.requires_sponsorship"),
    (r"visa", "work.visa_status"),
    (r"authoriz|legally.*work|right to work|arbeitserlaubnis|beschäftigungserlaubnis", "work.work_authorization"),
    (r"salary|compensation|pay (expectation|range)|gehaltsvorstellung|gehaltswunsch", "work.salary_expectation"),
    (r"\bgender\b", "eeoc.gender"),
    (r"transgender", "eeoc.transgender"),
    (r"sexual orientation|lgbtq?", "eeoc.sexual_orientation"),
    (r"first.?generation", "eeoc.first_generation"),
    (r"hispanic|latin", "eeoc.hispanic_latino"),
    (r"race|ethnic", "eeoc.race_ethnicity"),
    (r"veteran", "eeoc.veteran_status"),
    (r"disab", "eeoc.disability_status"),
    (r"18\+|over (the age of )?18|at least 18 years", "candidate.over_18"),
    (r"^i identify\b|^do you identify\b", "eeoc.self_id_misc"),  # catch-all: must stay last
]
DECLINE_RX = re.compile(r"decline|prefer not|don[’']?t wish|do not wish|i don'?t", re.I)

def get(profile: dict, path: str):
    cur = profile
    for p in path.split("."):
        if not isinstance(cur, dict) or p not in cur:
            # User-confirmed facts are persisted as a flat profile overlay,
            # while CV facts often remain grouped under candidate/work.
            # Resolve their leaf key at the root when the nested branch is
            # absent, preserving nested values as the higher-priority source.
            leaf = path.split(".")[-1]
            if not isinstance(profile, dict):
                return None
            if leaf in profile:
                return profile[leaf]
            aliases = {"address": "home_address", "zip": "zip_code", "location": "city"}
            return profile.get(aliases.get(leaf, ""))
        cur = cur[p]
    return cur


from pathlib import Path
_SNAP = Path(__file__).with_name("snapshot.js").read_text()
_RETAG = Path(__file__).with_name("retag.js").read_text()
_COOKIE_BANNER_RX = re.compile(r"cookies?|cookiesettings|cookie settings", re.I)
_COOKIE_REJECT_RX = re.compile(
    r"^(?:alle cookies ablehnen|alle ablehnen|alles ablehnen|ablehnen|"
    r"nur notwendige(?: cookies)?|nur erforderliche(?: cookies)?|"
    r"nur essenzielle(?: cookies)?|only necessary(?: cookies)?|"
    r"essential(?: cookies)? only|reject all|decline all)$",
    re.I,
)
_COOKIE_SETTINGS_RX = re.compile(
    r"^(?:cookie[- ]einstellungen(?: ändern)?|cookie settings|manage cookies|"
    r"einstellungen ändern|preferences)$",
    re.I,
)
_COOKIE_CONFIRM_RX = re.compile(
    r"^(?:meine auswahl bestätigen|auswahl (?:speichern|bestätigen)|"
    r"confirm my selection|save (?:my )?preferences)$",
    re.I,
)
_OPTIONAL_COOKIE_HEADING_RX = re.compile(
    r"(?:functional|funktionale|marketing|analyse|analytics|statistik|performance)"
    r"\s+cookies?",
    re.I,
)
_COOKIE_TOGGLE_STATE_RX = re.compile(r"\b(ja|yes|nein|no)\b", re.I)
_NECESSARY_ONLY_COOKIE_RX = re.compile(
    r"(?:necessary|essential|strictly necessary)\s+cookies?.{0,180}"
    r"(?:required|cannot be disabled|cannot be deactivated|can't be disabled)|"
    r"(?:notwendige|erforderliche|essenzielle)\s+cookies?.{0,180}"
    r"(?:erforderlich|notwendig|können nicht deaktiviert werden)",
    re.I | re.S,
)


def _optional_cookie_states(text: str) -> list[str]:
    """Read each optional-cookie toggle from its own text section."""
    headings = list(_OPTIONAL_COOKIE_HEADING_RX.finditer(text or ""))
    states = []
    for index, heading in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
        section = text[heading.end():end]
        state = _COOKIE_TOGGLE_STATE_RX.search(section)
        if state:
            states.append(state.group(1).casefold())
    return states


async def _click_cookie_choice(page, pattern):
    buttons = page.locator('button, [role="button"], a, input[type="button"], input[type="submit"]')
    for index in range(min(await buttons.count(), 40)):
        button = buttons.nth(index)
        try:
            if not await button.is_visible():
                continue
            label = re.sub(r"\s+", " ", (await button.inner_text()).strip())
            if not label and await button.get_attribute("value"):
                label = str(await button.get_attribute("value")).strip()
            if pattern.fullmatch(label):
                await button.click(timeout=2000)
                return True
        except Exception:
            continue
    return False


async def dismiss_optional_cookie_banner(page):
    """Dismiss cookie banners using an explicit reject/necessary-only choice.

    Never accept optional cookies automatically. If the site only offers an
    accept-all control, leave the banner in place for a human decision.
    """
    scopes = list(getattr(page, "frames", []) or []) or [page]
    for scope in scopes:
        try:
            body = (await scope.locator("body").inner_text(timeout=1000))[:5000]
        except Exception:
            continue
        if not _COOKIE_BANNER_RX.search(body):
            continue
        if await _click_cookie_choice(scope, _COOKIE_REJECT_RX):
            await page.wait_for_timeout(500)
            return True
        # Some CMPs open directly on the preferences panel. If every visible
        # optional category is already set to No, save that necessary-only
        # choice before trying a settings control that may sit behind the modal.
        try:
            preferences = (await scope.locator("body").inner_text(timeout=1000))[:8000]
        except Exception:
            preferences = ""
        optional_states = _optional_cookie_states(preferences)
        if optional_states and all(value in {"nein", "no"} for value in optional_states):
            if await _click_cookie_choice(scope, _COOKIE_CONFIRM_RX):
                await page.wait_for_timeout(500)
                return True
        # Some consent dialogs expose only the required-cookie category and
        # its current selection. Confirm that explicit necessary-only choice
        # without accepting optional cookies.
        elif not optional_states and _NECESSARY_ONLY_COOKIE_RX.search(preferences):
            if await _click_cookie_choice(scope, _COOKIE_CONFIRM_RX):
                await page.wait_for_timeout(500)
                return True
        if await _click_cookie_choice(scope, _COOKIE_SETTINGS_RX):
            await page.wait_for_timeout(500)
            if await _click_cookie_choice(scope, _COOKIE_REJECT_RX):
                await page.wait_for_timeout(500)
                return True
            try:
                preferences = (await scope.locator("body").inner_text(timeout=1000))[:8000]
            except Exception:
                continue
            optional_states = _optional_cookie_states(preferences)
            if optional_states and all(value in {"nein", "no"} for value in optional_states):
                if await _click_cookie_choice(scope, _COOKIE_CONFIRM_RX):
                    await page.wait_for_timeout(500)
                    return True
    return False

def _mk(page, d):
    f = Field(page.locator(f'[data-aa="{d["aa"]}"]'), d["kind"], d["label"], d["required"],
              [(t, v) for t, v in d["options"]], d.get("name", ""))
    f.page, f.aa = page, d["aa"]
    if d["kind"] == "radio-group":
        f.options = [(t, page.locator(f'[data-aa="{aa}"]')) for t, aa in d["options"]]
    return f


def _page_for_field(f: Field):
    """Return the top-level Playwright page for keyboard operations from a frame."""
    return getattr(f.page, "page", None) or f.page

async def discover(page) -> list[Field]:
    data = await page.evaluate(_SNAP)
    return [_mk(page, d) for d in data]

async def retag(f: Field):
    aa = await f.page.evaluate(_RETAG, [f.label, f.kind])
    if aa is None: return False
    f.aa, f.handle = aa, f.page.locator(f'[data-aa="{aa}"]')
    return True


async def _click_nearest_file_remove(root, *, physical: bool = False, filename: str | None = None) -> bool:
    """Click an unlabeled remove icon beside a filename chip, within its field."""
    try:
        found = await root.evaluate("""root => {
          root.querySelectorAll('[data-job-agent-near-file]').forEach(e => e.removeAttribute('data-job-agent-near-file'));
          const fileRx = /[^\\s]+\\.(?:pdf|docx?|odt|rtf|txt|jpe?g|png|gif|webp|zip|xlsx?)(?:\\b|$)/i;
          const requested = %FILENAME%;
          const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
          let fileNode = null, node;
          while ((node = walker.nextNode())) {
            const text = (node.textContent || '').trim();
            if (fileRx.test(text) && (!requested || text.toLocaleLowerCase().includes(requested.toLocaleLowerCase()))) { fileNode = node; break; }
          }
          if (!fileNode) return false;
          const range = document.createRange();
          range.selectNode(fileNode);
          const fileRect = range.getBoundingClientRect();
          // Some Softgarden themes render the chip's X as a span or SVG with
          // only a pointer cursor. Limit candidates to small clickable targets
          // on the same row and to the right of the filename, inside this
          // attachment field. This avoids clicking the filename or upload UI.
          let candidates = [...root.querySelectorAll('*')].filter(e => {
            const r = e.getBoundingClientRect(), s = getComputedStyle(e);
            const cls = String(e.className || '');
            const namedRemove = /rm-lnk|remove|close|delete/i.test(cls);
            const interactive = /^(button|a)$/i.test(e.tagName)
              || e.getAttribute('role') === 'button'
              || e.hasAttribute('onclick')
              || e.tabIndex >= 0
              || s.cursor === 'pointer'
              || namedRemove;
            const usableSize = (r.width > 1 && r.height > 1 && r.width <= 80 && r.height <= 64)
              // Softgarden's attachment__rm-lnk is a zero-width anchor. Its
              // remove behavior is bound to the anchor despite the CSS width.
              || (namedRemove && r.width >= 0 && r.width <= 2 && r.height > 0 && r.height <= 64);
            return interactive && usableSize
              && r.left >= fileRect.right - 2
              && Math.abs((r.top + r.height / 2) - (fileRect.top + fileRect.height / 2)) <= 32
              && s.visibility !== 'hidden' && s.display !== 'none';
          });
          // A few themes omit all semantics and cursor styling from the X.
          // In that case, accept only a tiny X glyph on the filename row.
          if (!candidates.length) {
            candidates = [...root.querySelectorAll('*')].filter(e => {
              const r = e.getBoundingClientRect(), s = getComputedStyle(e);
              const glyph = (e.textContent || '').trim();
              return /^[×✕✖✗x]$/i.test(glyph)
                && r.width > 1 && r.height > 1 && r.width <= 48 && r.height <= 48
                && r.left >= fileRect.right - 2
                && Math.abs((r.top + r.height / 2) - (fileRect.top + fileRect.height / 2)) <= 24
                && s.visibility !== 'hidden' && s.display !== 'none';
            });
          }
          if (!candidates.length) {
            let container = fileNode.parentElement;
            const structure = [];
            for (let depth = 0; depth < 4 && container; depth++, container = container.parentElement) {
              const r = container.getBoundingClientRect();
              structure.push({tag:container.tagName, cls:String(container.className || '').slice(0,80), rect:[r.width,r.height], children:[...container.children].slice(0,8).map(e => {
                const cr=e.getBoundingClientRect(), text=(e.textContent || '').trim();
                return {tag:e.tagName, cls:String(e.className || '').slice(0,80), role:e.getAttribute('role'), aria:e.getAttribute('aria-label'), title:e.getAttribute('title'), rect:[cr.left,cr.top,cr.width,cr.height], isX:/^[×✕✖✗x]$/i.test(text), hasFile:fileRx.test(text)};
              })});
            }
            return {ok:false, structure};
          }
          candidates.sort((a, b) => {
            const score = e => {
              const r = e.getBoundingClientRect();
              const row = Math.abs((r.top + r.height / 2) - (fileRect.top + fileRect.height / 2));
              const horizontal = r.left - fileRect.right;
              return row * 10 + horizontal + Math.max(0, r.width - 36) + Math.max(0, r.height - 36);
            };
            return score(a) - score(b);
          });
          candidates[0].setAttribute('data-job-agent-near-file', 'true');
          const row = candidates[0].closest('.upload-item');
          if (row) row.setAttribute('data-job-agent-remove-row', 'true');
          return true;
        }""".replace("%FILENAME%", json.dumps(filename)))
        if not found or (isinstance(found, dict) and not found.get("ok", True)):
            import sys
            print(f"    attachment cleanup: no nearby remove control found; structure={found.get('structure') if isinstance(found, dict) else 'no file text node'}", file=sys.stderr)
            return False
        control = root.locator('[data-job-agent-near-file="true"]')
        details = await control.evaluate("e => ({tag:e.tagName, cls:String(e.className || '').slice(0,80), role:e.getAttribute('role'), text:(e.innerText || e.textContent || '').trim().slice(0,16), parentTag:e.parentElement && e.parentElement.tagName, parentClass:String(e.parentElement && e.parentElement.className || '').slice(0,80)})")
        import sys
        print(f"    attachment cleanup target: {details}", file=sys.stderr)
        if physical:
            # Softgarden paints the X with ::after on a zero-width anchor. Its
            # handler responds to pointer events at the visible X position, not
            # to HTMLElement.click() on the anchor's empty layout box.
            row = root.locator('[data-job-agent-remove-row="true"]')
            box = await row.bounding_box()
            if not box or box["width"] < 24 or box["height"] < 8:
                return False
            await row.click(
                position={"x": max(1, box["width"] - 16), "y": box["height"] / 2},
                timeout=3000,
            )
        else:
            # A fixed footer/navigation bar can cover the chip after scrolling
            # it into view. Dispatch the click on the narrowly scoped remove
            # control itself so the overlay cannot intercept the cleanup.
            await control.evaluate("e => e.click()")
        return True
    except Exception:
        return False


async def clear_unmapped_file(f: Field) -> bool:
    """Remove an unapproved file, including an already-uploaded attachment chip.

    Some application sites keep an uploaded file on the form after the browser
    input has been cleared. Returning False when a filename remains makes the
    caller stop before submission instead of sending an unrelated document.
    """
    try:
        await f.handle.set_input_files([])
    except Exception:
        if not await retag(f):
            return False
        try:
            await f.handle.set_input_files([])
        except Exception:
            return False

    try:
        await _page_for_field(f).wait_for_timeout(250)
        state = await f.handle.evaluate("""e => {
          document.querySelectorAll('[data-job-agent-clear-scope]').forEach(n => n.removeAttribute('data-job-agent-clear-scope'));
          let root = e;
          for (let i = 0; i < 8 && root; i++, root = root.parentElement) {
            const text = (root.innerText || '').replace(/\\s+/g, ' ').trim();
            if (/additional attachments|other attachments|weitere anhänge|sonstige anhänge/i.test(text)
                && text.length < 900) {
              root.setAttribute('data-job-agent-clear-scope', 'true');
              return {found: true, inputFiles: e.files ? e.files.length : 0};
            }
          }
          return {found: false, inputFiles: e.files ? e.files.length : 0};
        }""")
    except Exception:
        return False

    if state.get("inputFiles", 0):
        return False
    if not state.get("found"):
        return True
    root = f.page.locator('[data-job-agent-clear-scope="true"]')

    # Filename chips can survive set_input_files([]) when the ATS has already
    # staged the upload. Click only a remove control inside this field's own
    # attachment container.
    filenames = await root.evaluate("""root => {
      const re = /[^\\s]+\\.(?:pdf|docx?|odt|rtf|txt|jpe?g|png|gif|webp|zip|xlsx?)(?:\\b|$)/i;
      return (root.innerText || '').match(new RegExp(re.source, 'ig')) || [];
    }""")
    if filenames:
        buttons = root.locator(
            'button, [role="button"], a, [class*="remove" i], [class*="delete" i], [data-dismiss]'
        )
        removed = False
        for index in range(await buttons.count()):
            button = buttons.nth(index)
            try:
                if not await button.is_visible():
                    continue
                label = " ".join(filter(None, [
                    await button.get_attribute("aria-label"),
                    await button.get_attribute("title"),
                    await button.get_attribute("class"),
                    await button.get_attribute("data-dismiss"),
                    (await button.inner_text()).strip(),
                ])).strip()
                if re.search(r"remove|delete|entfern|löschen|dismiss|^\s*[×✕x]\s*$", label, re.I):
                    await button.click(timeout=2000)
                    await _page_for_field(f).wait_for_timeout(1200)
                    removed = True
                    break
            except Exception:
                continue
        if not removed:
            removed = await _click_nearest_file_remove(root)
            if removed:
                await _page_for_field(f).wait_for_timeout(1200)
        remaining = await root.evaluate("""root => {
          const re = /[^\\s]+\\.(?:pdf|docx?|odt|rtf|txt|jpe?g|png|gif|webp|zip|xlsx?)(?:\\b|$)/i;
          return re.test(root.innerText || '');
        }""")
        if remaining and removed:
            removed = await _click_nearest_file_remove(root, physical=True)
            if removed:
                await _page_for_field(f).wait_for_timeout(1200)
                remaining = await root.evaluate("""root => {
                  const re = /[^\\s]+\\.(?:pdf|docx?|odt|rtf|txt|jpe?g|png|gif|webp|zip|xlsx?)(?:\\b|$)/i;
                  return re.test(root.innerText || '');
                }""")
        if remaining:
            return False
    try:
        await root.evaluate("e => e.removeAttribute('data-job-agent-clear-scope')")
    except Exception:
        pass
    return True


async def clear_staged_additional_attachments(scope, allowed_filenames=()) -> bool:
    """Clear stray staged files from a generic additional-attachments section.

    Some ATSes render saved file chips without an associated file input, so
    clearing discovered input[type=file] controls alone cannot remove them.
    """
    allowed = sorted({Path(str(name)).name.strip().casefold() for name in allowed_filenames if str(name).strip()})
    try:
        state = await scope.evaluate("""() => {
          document.querySelectorAll('[data-job-agent-staged-file-scope]').forEach(n => n.removeAttribute('data-job-agent-staged-file-scope'));
          const labelRx = /additional attachments|other attachments|weitere anhänge|sonstige anhänge/i;
          const fileRx = /[^\\s]+\\.(?:pdf|docx?|odt|rtf|txt|jpe?g|png|gif|webp|zip|xlsx?)(?:\\b|$)/i;
          const allowed = new Set(%ALLOWED%);
          const isAllowed = name => allowed.has(name.trim().toLocaleLowerCase());
          const isCvFile = e => {
            for (let n = e; n; n = n.parentElement) {
              const cls = String(n.className || '').toLowerCase();
              const testid = (n.getAttribute('data-testid') || '').toLowerCase();
              if (/(^|[-_])(cv|resume|lebenslauf)([-_]|$)/i.test(cls + ' ' + testid)) return true;
            }
            return false;
          };
          const labels = [...document.querySelectorAll('label, legend, section, fieldset, div')]
            .filter(e => {
              const t = (e.innerText || '').replace(/\\s+/g, ' ').trim();
              return t && t.length < 300 && labelRx.test(t);
            })
            .sort((a, b) => (a.innerText || '').length - (b.innerText || '').length);
          for (const label of labels) {
            let root = label;
            for (let i = 0; i < 8 && root; i++, root = root.parentElement) {
              const text = (root.innerText || '').replace(/\\s+/g, ' ').trim();
              if (text.length >= 1400 || !labelRx.test(text)) continue;

              // Prefer the closest container owning a file input. A broad
              // application-form parent often contains the approved CV chip
              // and an empty extra-attachments slot; treating that CV as an
              // extra file incorrectly blocks an otherwise ready submission.
              const ownsFileInput = !!root.querySelector('input[type=file]');
              const fileNodes = [...root.querySelectorAll('*')].filter(e =>
                e.children.length === 0 && fileRx.test((e.innerText || e.textContent || '').trim())
              );
              const additionalFiles = fileNodes.filter(e => {
                const filename = (e.innerText || e.textContent || '').trim();
                return !isCvFile(e) && !isAllowed(filename);
              });
              if (ownsFileInput) {
                if (additionalFiles.length) {
                  root.setAttribute('data-job-agent-staged-file-scope', 'true');
                  return {sectionFound: true, fileFound: true};
                }
                // This is the nearest section for the extra-file control and
                // it contains no extra file. Do not climb into a form-wide
                // parent that also contains the CV upload.
                break;
              }
              if (additionalFiles.length) {
                root.setAttribute('data-job-agent-staged-file-scope', 'true');
                return {sectionFound: true, fileFound: true};
              }
            }
          }
          return {sectionFound: labels.length > 0, fileFound: false};
        }""".replace("%ALLOWED%", json.dumps(allowed)))
    except Exception:
        return False

    if not state.get("sectionFound") or not state.get("fileFound"):
        return True
    root = scope.locator('[data-job-agent-staged-file-scope="true"]')
    removed_any = False
    for _attempt in range(8):
        try:
            filenames = await root.evaluate("""(root, allowed) => [...root.querySelectorAll('*')]
              .filter(e => e.children.length === 0)
              .map(e => (e.innerText || e.textContent || '').replace(/\\s+/g, ' ').trim())
              .filter(name => /^.+\\.(?:pdf|docx?|odt|rtf|txt|jpe?g|png|gif|webp|zip|xlsx?)$/i.test(name)
                && !allowed.includes(name.toLocaleLowerCase()))""", allowed)
        except Exception:
            return False
        if not filenames:
            break
        before_count = len(filenames)
        removed = await _click_nearest_file_remove(root, filename=filenames[0])
        if removed:
            removed_any = True
            await scope.wait_for_timeout(700)
        try:
            after = await root.evaluate("""(root, allowed) => [...root.querySelectorAll('*')]
              .filter(e => e.children.length === 0)
              .map(e => (e.innerText || e.textContent || '').replace(/\\s+/g, ' ').trim())
              .filter(name => /^.+\\.(?:pdf|docx?|odt|rtf|txt|jpe?g|png|gif|webp|zip|xlsx?)$/i.test(name)
                && !allowed.includes(name.toLocaleLowerCase()))""", allowed)
        except Exception:
            return False
        if len(after) >= before_count:
            # Some ATS themes paint the remove icon on a zero-width anchor and
            # only respond to a pointer at the visible X position.
            removed = await _click_nearest_file_remove(root, physical=True, filename=filenames[0])
            if removed:
                removed_any = True
                await scope.wait_for_timeout(900)
            try:
                after = await root.evaluate("""(root, allowed) => [...root.querySelectorAll('*')]
                  .filter(e => e.children.length === 0)
                  .map(e => (e.innerText || e.textContent || '').replace(/\\s+/g, ' ').trim())
                  .filter(name => /^.+\\.(?:pdf|docx?|odt|rtf|txt|jpe?g|png|gif|webp|zip|xlsx?)$/i.test(name)
                    && !allowed.includes(name.toLocaleLowerCase()))""", allowed)
            except Exception:
                return False
            if len(after) >= before_count:
                break
    try:
        remaining = await root.evaluate("""(root, allowed) => [...root.querySelectorAll('*')]
          .filter(e => e.children.length === 0)
          .map(e => (e.innerText || e.textContent || '').replace(/\\s+/g, ' ').trim())
          .some(name => /^.+\\.(?:pdf|docx?|odt|rtf|txt|jpe?g|png|gif|webp|zip|xlsx?)$/i.test(name)
            && !allowed.includes(name.toLocaleLowerCase()))""", allowed)
    except Exception:
        return False
    try:
        await root.evaluate("e => e.removeAttribute('data-job-agent-staged-file-scope')")
    except Exception:
        pass
    if remaining:
        import sys
        print(f"    attachment cleanup: filename remains after removal attempts (clicked={removed_any})", file=sys.stderr)
    return not remaining


CONSENT_RX = re.compile(
    r"acknowledge|privacy (notice|policy)|terms|consent to|datenschutz|"
    r"personenbezogen(?:e|en|er)? daten|einwilligung|ich stimme zu|ich willige ein",
    re.I,
)
PRIVACY_CONSENT_RX = re.compile(
    r"privacy|personal data|personal information|data processing|data use|"
    r"application data|application details|contact details|datenschutz|"
    r"personenbezogen(?:e|en|er)? daten|datenverarbeitung|verarbeitung|einwilligung|"
    r"gespeichert|speicherung|bewerbung|anfrage",
    re.I,
)
SALARY_LABEL_RX = re.compile(
    r"salary|compensation|pay (?:expectation|range)|gehaltsvorstellung|gehaltswunsch|gehalt",
    re.I,
)
ANNUAL_SALARY_RX = re.compile(
    r"annual|yearly|per year|per annum|jahresgehalt|bruttojahresgehalt|"
    r"gesamtjahresbrutto|jahresbrutto|"
    r"jährlich|jaehrlich|im jahr|p\.?\s*a\.?",
    re.I,
)
ACCEPT_RX = re.compile(
    r"acknowledge|agree|accept|consent|^yes\b|i have read|"
    r"ich stimme zu|ich willige.{0,160}ein|ich bin einverstanden|ich akzeptiere|"
    r"ich habe gelesen|ich bestätige|ich bestaetige|einverstanden",
    re.I,
)

def map_field(f: Field, profile: dict):
    """Returns (value, source) or (None, None). source: 'profile'|'sensitive'|'decline'."""
    lab = f.label.lower()
    file_lab = re.sub(
        r"\b[^\s<>\"']+\.(?:pdf|docx?|rtf|jpe?g|png|gif|odt)\b", " ", lab, flags=re.I,
    ) if f.kind == "file" else lab
    required = bool(getattr(f, "required", False))
    if re.search(
        r"talent.?pool|talent.?community|future opportunities|other suitable (?:jobs|positions)|"
        r"recommendations for other",
        lab,
        re.I,
    ):
        # The candidate explicitly opted out of optional talent-pool use.
        # Prefer the form's localized negative choice when it exposes options.
        if f.options:
            for text, _value in f.options:
                if re.search(r"^\s*(?:no|nein|don't|do not|not join|nicht)\b", str(text), re.I):
                    return (str(text), "profile")
        if f.kind == "checkbox":
            return ("No", "profile")
    if re.search(r"\b(?:anrede|salutation|form of address)\b", lab):
        confirmed = (
            get(profile, "candidate.salutation")
            or get(profile, "personal.salutation")
            or get(profile, "salutation")
        )
        if confirmed:
            return (str(confirmed), "profile")
        # A name, CV, or email does not establish a preferred honorific.
        # Use an explicit neutral/decline option when present; otherwise leave
        # a required field unresolved for human review instead of guessing.
        if f.options:
            for text, _value in f.options:
                if DECLINE_RX.search(str(text)):
                    return (str(text), "decline")
        return (None, "sensitive-missing")
    if re.search(r"date of birth|birth date|geburtsdatum", lab, re.I):
        birth_date = (
            get(profile, "candidate.date_of_birth")
            or get(profile, "personal.date_of_birth")
            or get(profile, "date_of_birth")
        )
        if birth_date and re.search(r"tt\s*[./-]\s*mm\s*[./-]\s*j{2,4}|dd\s*[./-]\s*mm\s*[./-]\s*y{2,4}", lab, re.I):
            day_first = re.fullmatch(r"\s*(\d{1,2})[./-](\d{1,2})[./-](\d{4})\s*", str(birth_date))
            year_first = re.fullmatch(r"\s*(\d{4})-(\d{2})-(\d{2})\s*", str(birth_date))
            if day_first:
                birth_date = f"{int(day_first.group(1)):02d}.{int(day_first.group(2)):02d}.{day_first.group(3)}"
            elif year_first:
                birth_date = f"{year_first.group(3)}.{year_first.group(2)}.{year_first.group(1)}"
        return (str(birth_date), "profile") if birth_date else (None, "sensitive-missing")
    if re.search(r"\b(?:place|city) of birth\b|\bbirthplace\b|\bgeburtsort\b", lab, re.I):
        birthplace = (
            get(profile, "candidate.birthplace")
            or get(profile, "candidate.place_of_birth")
            or get(profile, "birthplace")
        )
        return (str(birthplace), "profile") if birthplace else (None, "sensitive-missing")
    if re.search(r"\b(?:imitation|reinforcement) learning\b", lab, re.I) and re.search(
        r"\b(?:real )?robots?\b|\brobotics?\b", lab, re.I,
    ) and re.search(r"\byears?\b|\bexperience\b|\bhow long\b", lab, re.I):
        years = get(profile, "work.robot_imitation_learning_years")
        if years is None:
            return (None, "sensitive-missing")
        if f.options:
            target = str(int(float(years))) if str(years).strip().replace(".", "", 1).isdigit() else str(years).strip()
            for text, value in f.options:
                option = str(text).strip()
                raw_value = str(value).strip()
                if raw_value == target or re.search(rf"(?<!\d){re.escape(target)}(?:\+)?(?:\s+years?)?(?!\d)", option, re.I):
                    return (option, "profile")
            if str(years).strip() not in {"0", "0.0"}:
                return (None, "sensitive-missing")
        if str(years).strip() in {"0", "0.0"} and f.options:
            no_experience = next((
                str(text) for text, _value in f.options
                if re.search(
                    r"^\s*(?:no(?:ne)?(?:\s+(?:professional\s+)?experience)?|0(?:\s+years?)?|"
                    r"0\s*(?:-|–|to)\s*\d+\s+years?|(?:less than|under) \d+ years?|"
                    r"\d+ years? or less|up to \d+ years?|keine(?:\s+berufserfahrung)?)\s*$",
                    str(text), re.I,
                )
            ), None)
            if no_experience:
                return (no_experience, "profile")
        return (str(years), "profile")
    if re.search(r"\brelocat", lab, re.I):
        preference = str(get(profile, "work.relocation_preference") or "")
        listing_type = str(get(profile, "work.listing_employment_type") or "")
        if preference and re.search(r"full.?time|full time|vollzeit", listing_type, re.I):
            if f.options:
                for text, _value in f.options:
                    if re.search(r"^\s*(?:yes|ja)\b", str(text), re.I):
                        return (str(text), "profile")
            if f.kind in {"radio-group", "checkbox", "select"}:
                return ("Yes", "profile")
            if f.kind in {"text", "textarea"}:
                return ("Willing to relocate for full-time employment.", "profile")
        return (None, "sensitive-missing")
    is_additional_attachments = f.kind == "file" and re.search(
        r"additional attachments|other attachments|weitere anhänge|sonstige anhänge", file_lab,
    )
    is_school_record = bool(re.search(
        r"schul(?:zeugnis|abschluss|nachweis)|school (?:report|certificate|record)|"
        r"high[ -]?school|secondary[ -]?school",
        file_lab,
        re.I,
    ))
    if is_additional_attachments:
        # Keep truly generic attachment slots empty. If the form names document
        # types in its examples (for example, Zeugnisse/Zertifikate), the more
        # specific mappings below are valid requests and should use the local
        # document map instead of opening a native file picker for the user.
        # A few ATSes merge adjacent status text such as "CV.pdf attached" into
        # this field's discovered label, so resolve only the documents named by
        # the additional-upload prompt before matching résumé/cover-letter words.
        if re.search(r"transcript|academic record|grade report|notenspiegel|leistungsübersicht", file_lab):
            path = get(profile, "candidate.transcript_path")
            return (path, "profile") if path and Path(path).exists() else (None, "file-missing")
        is_employment_reference = bool(re.search(
            r"\barbeitszeugnis(?:se)?\b|employment (?:reference|certificate)|work (?:reference|certificate)|reference letter|testimonial",
            file_lab,
        ))
        if not is_employment_reference and not is_school_record and re.search(
            r"certificate|diploma|zertifikat|abschlussurkunde|hochschulzeugnis|"
            r"degree proof|degree certificate|university certificate|academic degree",
            file_lab,
        ):
            path = get(profile, "candidate.certificate_path")
            return (path, "profile") if path and Path(path).exists() else (None, "file-missing")
        if re.search(r"\be\.g\.|\bfor example\b|\bz\.?\s*b\.?", lab) and not re.search(
            r"transcript|academic record|grade report|notenspiegel|leistungsübersicht|"
            r"certificate|diploma|zeugnis|zertifikat|abschlussurkunde",
            lab,
        ):
            return (None, None)
        return (None, None)
    if re.search(
        r"(?:german|deutsch).*(?:level|proficiency|language|gut|kenntnisse)|"
        r"(?:language|sprach).*(?:german|deutsch)|sprachniveau.*deutsch|"
        r"wie gut ist dein deutsch",
        lab,
    ):
        languages = get(profile, "candidate.languages") or get(profile, "languages") or []
        languages = languages if isinstance(languages, (list, tuple)) else [languages]
        for item in languages:
            if isinstance(item, dict):
                language = str(item.get("language") or item.get("name") or "").casefold()
                level = str(item.get("level") or "").strip()
            else:
                language, level = str(item).casefold(), str(item)
            if "german" in language or "deutsch" in language:
                match = re.search(r"\b(?:A1|A2|B1|B2|C1|C2|native|fluent)\b", level, re.I)
                if match:
                    return (match.group(0).upper() if match.group(0).upper().startswith(("A", "B", "C")) else match.group(0), "profile")
    if SALARY_LABEL_RX.search(lab):
        monthly_amount = get(profile, "work.salary_monthly_amount")
        if monthly_amount not in (None, ""):
            try:
                from decimal import Decimal
                amount = Decimal(str(monthly_amount).replace(",", "."))
                if not amount.is_finite() or amount <= 0:
                    raise ValueError("invalid confirmed monthly salary")
                if ANNUAL_SALARY_RX.search(lab):
                    amount *= 12
                normalized = format(amount.normalize(), "f")
                return (normalized, "profile")
            except (ArithmeticError, ValueError):
                return (None, "sensitive-missing")
        existing_expectation = get(profile, "work.salary_expectation")
        if existing_expectation not in (None, "") and not ANNUAL_SALARY_RX.search(lab):
            # Preserve an existing candidate-provided prose answer for generic
            # salary questions. Never place a monthly prose value into an
            # annual field without a confirmed numeric monthly amount.
            return (existing_expectation, "sensitive")
        # A prose salary string is not safe to place into a numeric or
        # combobox field. Leave it unresolved unless the profile carries the
        # confirmed monthly amount used above.
        return (None, "sensitive-missing")
    employment_types = get(profile, "work.employment_types") or []
    if re.search(r"employment type|full.?time|part.?time", lab) and employment_types:
        if f.options:
            options = [item[0] for item in f.options]
            preferred = next((option for option in options if re.search(r"full.?time", option, re.I)), None)
            if preferred:
                return (preferred, "profile")
            preferred = next((option for option in options if re.search(r"part.?time", option, re.I)), None)
            if preferred:
                return (preferred, "profile")
        if f.kind in {"text", "textarea"}:
            return ("Full-time or part-time", "profile")
    if required and CONSENT_RX.search(lab) and f.options:
        for text, _ in f.options:
            if ACCEPT_RX.search(text): return (text, "profile")
    if required and CONSENT_RX.search(lab) and f.kind == "text":
        return ("acknowledge", "sensitive")  # combobox acknowledgments: pick the accept option
    # A work-authorization STATUS question needs the candidate's actual visa
    # category, not a generic Yes. Some forms offer an option such as
    # "without any restrictions", which would overstate a temporary work visa.
    # Pick only an option that explicitly describes the confirmed visa or
    # permission to work. Otherwise leave the required choice unresolved.
    if re.search(r"work authorization.{0,50}\bstatus\b|\bstatus\b.{0,50}work authorization", lab):
        visa = str(get(profile, "work.visa_status") or "").strip()
        if not visa:
            return (None, "sensitive-missing")
        confirmed_authorization = str(get(profile, "work.work_authorization") or "")
        allows_employment = bool(re.search(
            r"full.?time.{0,80}part.?time|part.?time.{0,80}full.?time", confirmed_authorization, re.I,
        ))
        if f.options:
            visa_rx = re.compile(r"job.?seeker|job.?search|arbeitssuchend|arbeitsuchend", re.I)
            permission_rx = re.compile(r"visa|residence permit|work permit|aufenthalt", re.I)
            confirmed_options = [
                str(text) for text, _value in f.options
                if visa_rx.search(str(text)) and permission_rx.search(str(text))
            ]
            if not confirmed_options:
                confirmed_options = [
                    str(text) for text, _value in f.options
                    if permission_rx.search(str(text))
                    and re.search(r"work|employment|arbeit|berechtigt|berechtigung", str(text), re.I)
                    and not re.search(r"without restrictions|no restrictions|unrestricted|uneingeschränkt", str(text), re.I)
                ]
            if len(confirmed_options) == 1:
                return (confirmed_options[0], "sensitive")
            if re.search(r"job.?seeker|job.?search", visa, re.I) and allows_employment:
                limited_options = [
                    str(text) for text, _value in f.options
                    if re.search(r"limited time|fixed period|temporary|(?<!un)befristet\w*|begrenzte zeit", str(text), re.I)
                ]
                if limited_options:
                    return (limited_options[0], "sensitive")
            return (None, "sensitive-missing")
        if f.kind == "select" and re.search(r"job.?seeker|job.?search", visa, re.I) and allows_employment:
            return ("limited time", "sensitive")
        if f.kind in {"text", "textarea"}:
            return (visa, "sensitive")
        return (None, "sensitive-missing")

    # The confirmed profile stores both a visa type and an explicit statement
    # that it authorizes employment in Germany. Keep those answers distinct:
    # a visa-type question gets the confirmed visa label, while a yes/no
    # work-right question gets a direct yes. Avoid feeding the full prose
    # confirmation into a combobox matcher, where its first words would not
    # correspond to any available option.
    if re.search(
        r"work authorization|authorized to work|right to work|legally.*work|"
        r"arbeitserlaubnis|beschäftigungserlaubnis",
        lab,
    ):
        visa = get(profile, "work.visa_status")
        confirmed_authorization = str(get(profile, "work.work_authorization") or "")
        if re.search(r"job.?seeker|job.?search", str(visa or ""), re.I) and re.search(
            r"full.?time.{0,80}part.?time|part.?time.{0,80}full.?time", confirmed_authorization, re.I,
        ):
            if f.options:
                temporary_options = [
                    str(text) for text, _value in f.options
                    if re.search(r"(?<!un)befristet\w*|limited time|temporary|fixed period", str(text), re.I)
                    and re.search(r"work permit|work authorization|arbeitserlaubnis", str(text), re.I)
                ]
                if len(temporary_options) == 1:
                    return (temporary_options[0], "sensitive")
        asks_type = bool(re.search(r"which|what type|type of|\bstatus\b|visa|permit|welche|welcher|welches|art der", lab))
        if asks_type and visa:
            return (str(visa), "sensitive")
        authorization_question = re.search(
            r"authoriz|right to work|legally.*work|arbeitserlaubnis|beschäftigungserlaubnis", lab
        )
        has_yes_no_options = any(re.search(r"^\s*(?:yes|no|ja|nein)\b", str(text), re.I) for text, _ in f.options)
        if authorization_question and (has_yes_no_options or f.kind == "radio-group") and re.search(
            r"authoriz|work|arbeitserlaubnis|beschäftigung", confirmed_authorization, re.I
        ):
            return ("Yes", "sensitive")
        if authorization_question and f.kind == "select" and f.options:
            return (None, "sensitive-missing")
    for rx, path in SENSITIVE:
        if re.search(rx, lab):
            v = get(profile, path)
            if v is None and f.options:
                for text, opt in f.options:
                    if DECLINE_RX.search(text): return (text, "decline")
            if v is None: return (None, "sensitive-missing")
            if isinstance(v, bool): v = "Yes" if v else "No"
            return (v, "sensitive")
    if f.kind == "checkbox":
        employment_types = [str(value).casefold() for value in employment_types]
        if re.search(r"full.?time", lab) and any("full" in value for value in employment_types):
            return ("Yes", "profile")
        if re.search(r"part.?time", lab) and any("part" in value for value in employment_types):
            return ("Yes", "profile")
        if required and PRIVACY_CONSENT_RX.search(lab) and ACCEPT_RX.search(lab):
            return ("Yes", "profile")
        hh = get(profile, "work.how_heard") or []
        hh = hh if isinstance(hh, list) else [hh]
        if any(h.lower() == lab.strip().lower() for h in hh):
            return ("Yes", "profile")
        return (None, None)
    for entry in (get(profile, "answers.custom") or []):
        try:
            if re.search(entry.get("match", ""), lab, re.I):
                return (str(entry.get("answer", "")), "profile")
        except re.error:
            if entry.get("match", "").lower() in lab:
                return (str(entry.get("answer", "")), "profile")
    # Some ATS portals render an unlabeled type=email input while keeping its
    # visible label in an unrelated element. The control type itself is enough
    # to map the candidate's confirmed application email.
    if f.kind == "email":
        v = get(profile, "candidate.email")
        if v:
            return (str(v), "profile")
    if re.search(r"which country do you live in|country of residence|current country of residence", lab):
        v = (
            get(profile, "candidate.country_of_residence")
            or get(profile, "candidate.country")
            or get(profile, "candidate.location")
        )
        if v:
            country = str(v).rsplit(",", 1)[-1].strip()
            if country:
                return (country, "profile")
    if re.search(r"straße|strasse|street", lab, re.I) and re.search(r"hausnummer|house number|street address", lab, re.I):
        street = get(profile, "candidate.street") or get(profile, "street")
        number = get(profile, "candidate.house_number") or get(profile, "house_number")
        if street and number:
            return (f"{str(street).strip()} {str(number).strip()}", "profile")
        address = get(profile, "candidate.address") or get(profile, "home_address")
        if address:
            return (str(address), "profile")
    if re.fullmatch(r"\s*(?:country|land)\s*\*?\s*", lab, re.I):
        country = get(profile, "candidate.country") or get(profile, "country")
        if country:
            country_text = str(country).strip()
            if f.options:
                aliases = {
                    "germany": r"^(?:deutschland|germany)$",
                    "united states": r"^(?:united states|usa|vereinigte staaten(?: von amerika)?)$",
                    "united kingdom": r"^(?:united kingdom|uk|vereinigtes königreich)$",
                    "egypt": r"^(?:egypt|ägypten|aegypten)$",
                }
                alias_rx = aliases.get(country_text.casefold(), r"^" + re.escape(country_text) + r"$")
                option = next((str(text) for text, _value in f.options if re.search(alias_rx, str(text), re.I)), None)
                if option:
                    return (option, "profile")
            if country_text.casefold() == "germany":
                country_text = "Deutschland" if "land" in lab else "Germany"
            return (country_text, "profile")
    for rx, path in H:
        if re.search(rx, lab):
            v = get(profile, path)
            if v:
                if path == "work.notice_period" and re.search(
                    r"immediate|as soon as possible|available now|ab sofort|sofort|per sofort",
                    str(v), re.I,
                ):
                    # An explicit "Immediately" preference maps to today's
                    # date only when the employer uses a native date input.
                    # Playwright expects ISO format for input[type=date], even
                    # when the browser displays a locale-specific placeholder.
                    if f.kind == "date":
                        from datetime import date
                        return (date.today().isoformat(), "profile")
                    if f.options:
                        matches = [
                            str(text) for text, _value in f.options
                            if re.search(r"immediate|as soon as possible|available now|ab sofort|sofort|per sofort", str(text), re.I)
                        ]
                        if len(matches) == 1:
                            return (matches[0], "profile")
                        return (None, "sensitive-missing")
                return (str(v), "profile")
    if f.kind == "file" and (re.search(
        r"resume|cv|lebenslauf|bewerbungsdokument(?:e|en)?|bewerbungsunterlagen|application documents?",
        file_lab,
    ) or not lab):
        p = get(profile, "candidate.resume_path")
        return (p, "profile") if p and Path(p).exists() else (None, "file-missing")
    if f.kind == "file" and re.search(r"cover|anschreiben|motivationsschreiben", file_lab):
        p = get(profile, "candidate.cover_letter_path")
        return (p, "profile") if p and Path(p).exists() else (None, "file-missing")
    if f.kind == "file" and re.search(r"transcript|academic record|grade report|notenspiegel|leistungsübersicht", file_lab):
        p = get(profile, "candidate.transcript_path")
        return (p, "profile") if p and Path(p).exists() else (None, "file-missing")
    is_employment_reference = bool(re.search(
        r"\barbeitszeugnis(?:se)?\b|employment (?:reference|certificate)|work (?:reference|certificate)|reference letter|testimonial",
        file_lab,
    ))
    if f.kind == "file" and not is_employment_reference and not is_school_record and re.search(
        r"certificate|diploma|zertifikat|abschlussurkunde|hochschulzeugnis|"
        r"degree proof|degree certificate|university certificate|academic degree", file_lab
    ):
        p = get(profile, "candidate.certificate_path")
        return (p, "profile") if p and Path(p).exists() else (None, "file-missing")
    # The residence permit is sensitive and only applies to explicit ID or
    # residence-permit requests. "Work permit" on its own is not enough.
    if f.kind == "file" and re.search(r"residence permit|proof of identity|identity document|government.?issued id|\bid\b|passport|aufenthaltstitel|personalausweis", file_lab):
        p = get(profile, "candidate.residence_permit_path")
        return (p, "profile") if p and Path(p).exists() else (None, "file-missing")
    return (None, None)

async def pick_combobox_option(f, rx):
    """Open a custom combobox (react-select style) and click the option matching rx."""
    try:
        pg = _page_for_field(f)
        # Native <select> choices live in browser chrome, so visible DOM
        # option/menu queries cannot see them. Match against the element's
        # actual options and select the confirmed label/value directly.
        try:
            tag = await f.handle.evaluate("e => e.tagName")
        except Exception:
            tag = ""
        if str(tag).upper() == "SELECT":
            option_count = await f.handle.locator("option").count()
            for index in range(option_count):
                option = f.handle.locator("option").nth(index)
                label = (await option.inner_text()).strip()
                value = await option.get_attribute("value")
                if label and rx.search(label):
                    await f.handle.select_option(value=value)
                    return label
        await pg.keyboard.press("Escape")
        await f.handle.scroll_into_view_if_needed()
        await f.handle.click(timeout=5000)
        # XING's wizard renders its custom listbox after a short animation.
        # Give the portal time to mount before treating an empty option set as
        # a failed match.
        await pg.wait_for_timeout(1400)
        try:
            option_probe = pg.locator(
                '[role="listbox"] [role="option"]:visible, [role="option"]:visible, '
                '[role="listitem"]:visible, [role="menuitem"]:visible, '
                '[class*="option" i]:visible, [data-value]:visible'
            )
            if not await option_probe.count():
                # Some button-backed XING selects open on keyboard navigation
                # instead of a pointer click. ArrowDown opens the menu without
                # committing a choice; the confirmed matching option is still
                # selected explicitly below.
                await f.handle.press("ArrowDown", timeout=1500)
                await pg.wait_for_timeout(600)
        except Exception:
            pass
        ctrl = await f.handle.get_attribute("aria-controls")
        # XING renders some country menus in a portal attached to the top-level
        # document even when the combobox itself lives inside an iframe.
        scopes = [f.page]
        if pg is not f.page:
            scopes.append(pg)
        opts = None
        n = 0
        for scope in scopes:
            # Prefer the exact menu owned by aria-controls. Do not fall back
            # to every visible <li> on the page: ATS headers and sidebars often
            # contain unrelated list items, which can pollute option matching.
            option_selector = (
                '[role="option"]:visible, li:visible, button:visible, '
                '[data-value]:visible, [class*="option" i]:visible'
            )
            # Softgarden and similar ATS widgets sometimes omit listbox roles
            # and menu classes. If so, constrain ordinary list items to the
            # actual form containing this control, which excludes site chrome.
            try:
                form_marked = await f.handle.evaluate("""el => {
                  document.querySelectorAll('[data-job-agent-option-form]').forEach(n => n.removeAttribute('data-job-agent-option-form'));
                  const form = el.closest('form, [role="form"]');
                  if (!form) return false;
                  form.setAttribute('data-job-agent-option-form', 'true');
                  return true;
                }""")
            except Exception:
                form_marked = False
            if form_marked:
                form = scope.locator('[data-job-agent-option-form="true"]')
                if await form.count():
                    form_opts = form.locator(
                        '[role="option"]:visible, li:visible, button:visible, '
                        '[data-value]:visible, [class*="option" i]:visible'
                    )
                    form_count = await form_opts.count()
                    for i in range(form_count):
                        option = form_opts.nth(i)
                        t = (await option.inner_text()).strip()
                        if rx.search(t):
                            await option.click(timeout=5000)
                            return t
            if ctrl:
                for control_id in str(ctrl).split():
                    controlled = scope.locator(f'#{control_id}')
                    if not await controlled.count():
                        continue
                    opts = controlled.locator(option_selector)
                    n = await opts.count()
                    for i in range(n):
                        option = opts.nth(i)
                        t = (await option.inner_text()).strip()
                        if rx.search(t):
                            await option.click(timeout=5000)
                            return t

            # Custom ATS widgets vary, but real open menus expose listbox,
            # menu, select, dropdown, autocomplete, or suggestion containers.
            # Keep these lookups tied to menu-like containers and exclude the
            # page-wide navigation list fallback that caused false choices.
            opts = scope.locator(
                '[role="listbox"] [role="option"]:visible, '
                '[role="listbox"] li:visible, [role="listbox"] [role]:visible, '
                '[role="listbox"] [role="listitem"]:visible, '
                '[role="menu"] [role="menuitem"]:visible, [role="menu"] li:visible, '
                '[role="option"]:visible, [role="listitem"]:visible, [role="menuitem"]:visible, '
                '[class*="option" i]:visible, [data-value]:visible, '
                '.select__menu [class*="option" i]:visible, '
                '.select2-results__option:visible, ul[class*="select" i]:visible li, '
                'ul[class*="dropdown" i]:visible li, ul[class*="option" i]:visible li, '
                '[class*="autocomplete" i] li:visible, [class*="suggestion" i] li:visible'
            )
            n = await opts.count()
            for i in range(n):
                option = opts.nth(i)
                t = (await option.inner_text()).strip()
                if rx.search(t):
                    await option.click(timeout=5000)
                    return t
        import sys
        texts=[(await opts.nth(i).inner_text()).strip()[:45] for i in range(n)]
        try:
            control = await f.handle.evaluate("""e => ({
              tag: e.tagName, role: e.getAttribute('role'), type: e.getAttribute('type'),
              ariaLabel: e.getAttribute('aria-label'), haspopup: e.getAttribute('aria-haspopup'),
              controls: e.getAttribute('aria-controls'), expanded: e.getAttribute('aria-expanded'),
              text: (e.innerText || e.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 100),
              html: e.outerHTML.slice(0, 450),
              parent: e.parentElement ? e.parentElement.outerHTML.slice(0, 700) : ''
            })""")
        except Exception as exc:
            control = {"inspect_error": type(exc).__name__}
        debug_image = ""
        if n == 0 and f.kind == "select":
            try:
                debug_dir = Path.cwd() / "screenshots" / "agent_apply" / "debug"
                debug_dir.mkdir(parents=True, exist_ok=True)
                safe_label = re.sub(r"[^a-zA-Z0-9_-]+", "_", f.label[:55]).strip("_") or "select"
                image_path = debug_dir / f"custom_select_{safe_label}.png"
                await pg.screenshot(path=str(image_path), full_page=False)
                debug_image = str(image_path)
            except Exception as exc:
                debug_image = f"capture-failed:{type(exc).__name__}"
        print(
            f"    pick: no match among {n} options for {f.label[:45]!r}: {texts}; "
            f"control={control}; screenshot={debug_image}",
            file=sys.stderr,
        )
        await pg.keyboard.press("Escape")
    except Exception as e:
        import sys; print(f"    pick error on {f.label[:50]!r}: {e!r}"[:160], file=sys.stderr)
        raise
    return None

import re as _re
def sensitive_rx(value):
    v = str(value).strip().lower()
    if "hispanic" in v: return _re.compile(r"hispanic|latin[oax]", _re.I)
    if v == "acknowledge": return ACCEPT_RX
    if _re.match(r"yes\b", v): return _re.compile(r"^\s*yes\b", _re.I)
    if _re.match(r"no\b", v):  return _re.compile(r"^\s*no\b(?!ne)", _re.I)
    if v == "male":   return _re.compile(r"^\s*(male|man)\b", _re.I)
    if v == "female": return _re.compile(r"^\s*(female|woman)\b", _re.I)
    return value_rx(value)

def value_rx(value):
    words = [w for w in re.findall(r"[a-zA-Z]{3,}", str(value))][:4]
    return re.compile("(?=.*" + ")(?=.*".join(map(re.escape, words)) + ")", re.I | re.S) if words else re.compile(re.escape(str(value)), re.I)

async def fill_field(f: Field, value):
    if f.kind == "file":
        expected_name = Path(str(value)).name.strip().casefold()
        try:
            already_present = await f.handle.evaluate("""(el, expected) => {
              const same = name => (name || '').trim().toLocaleLowerCase() === expected;
              if ([...(el.files || [])].some(file => same(file.name))) return true;
              // ATS upload widgets often clear the native input after staging
              // the upload while retaining a filename chip in the field. The
              // retry/audit loop must treat that chip as already uploaded.
              let node = el;
              // Upload components often put the filename tile several nested
              // containers above the native input. Retry loops must inspect
              // the complete field/form before attaching the same file again.
              for (let i = 0; i < 24 && node; i++, node = node.parentElement) {
                const text = (node.innerText || '').toLocaleLowerCase();
                if (expected && text.length < 6000 && text.includes(expected)) return true;
                if (node.matches && node.matches('form, body')) break;
              }
              return false;
            }""", expected_name)
        except Exception:
            already_present = False
        if already_present:
            return
        await f.handle.set_input_files(value); return
    if f.kind == "select":
        if re.fullmatch(r"\s*arbeitserlaubnis\s*\*?\s*", f.label or "", re.I):
            # This German permit category is easy to misread because
            # "unbefristet" contains "befristet" as a substring. Select only
            # the explicitly temporary non-EU option and verify the resulting
            # native select label before the form is allowed to continue.
            try:
                native_options = []
                for index in range(await f.handle.locator("option").count()):
                    option = f.handle.locator("option").nth(index)
                    text = (await option.inner_text()).strip()
                    value_attr = await option.get_attribute("value")
                    if text:
                        native_options.append((text, value_attr))
            except Exception:
                native_options = list(f.options or [])
            temporary_non_eu = [
                (text, option_value) for text, option_value in native_options
                if re.search(r"(?<!un)befristet\w*|limited time|temporary|fixed period", str(text), re.I)
                and re.search(r"nicht\s*[- ]?eu|non\s*[- ]?eu|third.?country", str(text), re.I)
                and not re.search(r"unbefristet|without restrictions|unrestricted", str(text), re.I)
            ]
            if len(temporary_non_eu) != 1:
                raise ValueError("work-permit choice is not uniquely confirmed as temporary non-EU authorization")
            wanted_text, wanted_value = temporary_non_eu[0]
            await f.handle.select_option(value=wanted_value)
            selected_text = (await f.handle.locator("option:checked").inner_text()).strip()
            if selected_text.casefold() != wanted_text.casefold() or re.search(
                r"unbefristet|without restrictions|unrestricted", selected_text, re.I,
            ):
                raise ValueError("work-permit select did not retain the confirmed temporary option")
            return
        normalized_value = re.sub(r"\s+", " ", str(value)).strip().casefold()
        exact = [
            (text, val) for text, val in f.options
            if re.sub(r"\s+", " ", str(text)).strip().casefold() == normalized_value
        ]
        if len(exact) == 1:
            await f.handle.select_option(value=exact[0][1])
            selected = (await f.handle.locator("option:checked").inner_text()).strip()
            if selected.casefold() != normalized_value:
                raise ValueError(f"select did not retain the exact option for {f.label!r}")
            return
        for text, val in f.options:
            if str(value).lower() in text.lower() or text.lower() in str(value).lower():
                await f.handle.select_option(value=val); return
        if not f.options or await f.handle.evaluate("e=>e.getAttribute('role')==='combobox'||e.getAttribute('aria-haspopup')==='listbox'"):
            option_rx = value_rx(value)
            if (
                re.search(r"\b(?:imitation|reinforcement) learning\b", f.label, re.I)
                and re.search(r"\b(?:real )?robots?\b|\brobotics?\b", f.label, re.I)
                and str(value).strip() in {"0", "0.0"}
            ):
                option_rx = re.compile(
                    r"^\s*(?:no(?:ne)?(?:\s+(?:professional\s+)?experience)?|"
                    r"0(?:\s+years?)?|0\s*(?:-|–|to)\s*\d+\s+years?|"
                    r"(?:less than|under) \d+ years?|\d+ years? or less|up to \d+ years?|"
                    r"keine(?:\s+berufserfahrung)?)\s*$",
                    re.I,
                )
            chosen = await pick_combobox_option(f, option_rx)
            if chosen:
                return
        choices = [str(text)[:60] for text, _val in f.options[:20]]
        raise ValueError(f"no select option matched {value!r} for {f.label!r}; options={choices!r}")
    if f.kind == "radio-group":
        for text, opt in f.options:
            if str(value).lower() in text.lower():
                await opt.check(); return
        raise ValueError(f"no radio matched {value!r} for {f.label!r}")
    if f.kind == "checkbox":
        if str(value).lower() in ("yes", "true", "1"):
            await f.handle.check()
            if not await f.handle.evaluate("e=>e.checked"):
                raise ValueError(f"checkbox did not register: {f.label!r}")
        return
    await f.handle.fill(str(value))
    combo = await f.handle.evaluate("""e=>e.getAttribute('aria-autocomplete')==='list'||e.getAttribute('role')==='combobox'||!!e.closest('[role=combobox]')""")
    if combo:
        pg = _page_for_field(f)
        await pg.keyboard.press("Escape")
        await f.handle.click(timeout=5000)
        await pg.wait_for_timeout(500)

        async def options():
            ctrl = await f.handle.get_attribute("aria-controls")
            o = pg.locator(f'#{ctrl} [role=option]') if ctrl else pg.locator('[role=option]:visible')
            if ctrl and not await o.count():
                o = pg.locator('[role=option]:visible')
            return o

        o = await options()
        if not await o.count():  # type-ahead widget: real keystrokes, short query
            await f.handle.fill("")
            await pg.keyboard.type(" ".join(str(value).split()[:2]), delay=50)
            await pg.wait_for_timeout(1600)
            o = await options()
        n, rx, pick = await o.count(), value_rx(value), None
        for i in range(min(n, 60)):
            if rx.search((await o.nth(i).inner_text()).strip()):
                pick = o.nth(i); break
        if pick is None and n:
            pick = o.first  # nothing ranks: take the top suggestion
        if pick is None:
            await f.handle.fill(str(value))   # no suggestion list: treat as plain text input
            return
        await pick.click(timeout=5000)
        await pg.keyboard.press("Escape")
        return
