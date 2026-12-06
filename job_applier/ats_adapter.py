"""Small ATS navigation adapter layer integrated from the autoapply project.

This layer only opens hosted Greenhouse and Lever forms. The existing Job Agent
continues to own profile mapping, user notifications, application decisions,
submission verification, and Google Sheets updates.

Adapted from Sraote/autoapply (MIT), specifically its GreenhouseAdapter and
LeverAdapter navigation hooks. See vendor/autoapply/LICENSE.
"""

from __future__ import annotations

from urllib.parse import urlparse


GREENHOUSE_FORM_SELECTOR = (
    "#application-form, #application_form, form#application, "
    "form[action*='applications']"
)
LEVER_FORM_SELECTOR = "form#application-form, .application-form form, form[action*='/apply']"


def lever_application_url(url: str) -> str:
    """Return the Lever application endpoint used by the upstream adapter."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").casefold()
    if host == "jobs.lever.co" and not parsed.path.rstrip("/").casefold().endswith("/apply"):
        path = parsed.path.rstrip("/") + "/apply"
        return parsed._replace(path=path).geturl()
    return url


def is_greenhouse_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").casefold()
    return host == "greenhouse.io" or host.endswith(".greenhouse.io")


async def open_application_page(page, job_url: str) -> bool:
    """Open an ATS form directly when possible; return whether a form is ready.

    Non-ATS jobs still open at their original URL and use the existing generic
    application flow. Greenhouse iframe forms and Lever's /apply endpoint use
    the upstream adapter's direct-navigation behavior.
    """
    await page.goto(job_url, wait_until="load")
    fallback_url = page.url

    # Employer career sites often embed the hosted Greenhouse form. Preserve
    # the upstream adapter's behavior of opening that iframe source directly.
    iframe = page.locator("iframe#grnhse_iframe")
    if await iframe.count():
        src = await iframe.first.get_attribute("src")
        if src:
            await page.goto(src, wait_until="domcontentloaded")

    if (urlparse(page.url).hostname or "").casefold() == "jobs.lever.co":
        application_url = lever_application_url(page.url)
        if application_url != page.url:
            await page.goto(application_url, wait_until="domcontentloaded")

    host = (urlparse(page.url).hostname or "").casefold()
    selector = (
        GREENHOUSE_FORM_SELECTOR if is_greenhouse_url(page.url)
        else LEVER_FORM_SELECTOR if host == "jobs.lever.co"
        else None
    )
    if selector is None:
        if page.url != fallback_url:
            await page.goto(fallback_url, wait_until="domcontentloaded")
        return False

    form = page.locator(selector).first
    try:
        await form.wait_for(state="attached", timeout=4000)
        await form.scroll_into_view_if_needed()
        return True
    except Exception:
        # The ordinary Apply-button and AI navigation flow remains the fallback.
        if page.url != fallback_url:
            await page.goto(fallback_url, wait_until="domcontentloaded")
        return False
