"""Offline Chromium -> ASGI -> SQLite -> quota state. No live gateway needed."""
import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from playwright.async_api import async_playwright
from test_clients_v11 import lab, MAC, IP


async def exercise(browser, language, width, standalone):
    with TemporaryDirectory() as tmp:
        async with lab(Path(tmp)) as (gw, db, client):
            owner = await db.create_user("Lab family", "fixed", 7)
            await gw.service.recompute_allowances()
            page = await browser.new_page(viewport={"width":width, "height":840})
            page.set_default_timeout(3500)
            errors, writes = [], []
            page.on("pageerror", lambda error: errors.append(str(error)))
            async def serve(route):
                req = route.request
                url = urlsplit(req.url)
                if url.hostname != "lab":
                    return await route.abort()
                if url.path == "/":
                    html = '<html data-theme="dark"><head><meta name="viewport" content="width=device-width, initial-scale=1">' + ''.join(
                        f'<link rel="stylesheet" href="/css/{css}.css">' for css in ("tokens","base","layout","components")) + '</head><body><main></main></body></html>'
                    return await route.fulfill(content_type="text/html", body=html)
                if req.method == "POST":
                    assert req.headers["x-qm-csrf"] == "1"
                    writes.append(req.post_data_json)
                response = await client.request(req.method, req.url, content=req.post_data_buffer,
                    headers={"origin":"http://lab", "content-type":req.headers.get("content-type", "application/json")})
                await route.fulfill(status=response.status_code, body=response.content,
                                    content_type=response.headers.get("content-type", "application/octet-stream"))
            await page.route("**/*", serve)
            await page.goto("http://lab/#/people")
            await page.evaluate("""async lang => {
                (await import('/js/core/i18n.js')).setLang(lang);
                const people = (await import('/js/pages/people.js')).default;
                const ctx={touch(){document.querySelector("main").replaceChildren(people(ctx))},
                           async refresh(){ctx.dashboard=await (await fetch("/api/dashboard")).json();ctx.touch()}};
                window.testCtx = ctx; await ctx.refresh();
            }""", language)
            button = page.get_by_role("button", name="اسمح" if language=="ar" else "Allow", exact=True)
            await button.click()
            dialog = page.get_by_role("dialog")
            await dialog.wait_for()
            assert not writes and IP in await dialog.inner_text()
            assert await dialog.evaluate("el=>el.scrollWidth<=el.clientWidth+1")
            assert not await page.locator(".row-sw [role=switch]").count()
            await page.keyboard.press("Escape")
            assert not writes
            await button.click()
            choice = dialog.get_by_role("combobox")
            assert await choice.input_value() == ""
            await choice.select_option("unlimited" if standalone else str(owner.id))
            await dialog.locator("button[type=submit]").click()
            await dialog.wait_for(state="detached")
            await button.wait_for(state="detached")
            assert len(writes)==1 and writes[0]["mac"]==MAC and writes[0]["ip"]==IP
            state = (await gw.service.snapshot_state())[MAC]
            assert not state["blocked"] and state["ip"]==IP
            assert state["temo_budget_bytes"] == (None if standalone else 7*1024**3)
            if not standalone:
                from temo import plan_lifecycle
                await gw.service.start_kick(MAC, 30)
                await page.evaluate("() => window.testCtx.refresh()")
                family = page.locator(".urow").filter(has_text="Lab family")
                await family.locator(".chev").click()
                end = page.get_by_role("button", name="إنهاء الفصل" if language=="ar" else "End kick", exact=True)
                await end.click()
                await end.wait_for(state="detached")
                assert not (await gw.service.snapshot_state())[MAC]["blocked"]
                await plan_lifecycle.save(db, owner.id, paused=True)
                await page.evaluate("() => window.testCtx.refresh()")
                await page.get_by_text("موقوف مؤقتًا" if language=="ar" else "Paused", exact=True).first.wait_for()
                assert not await family.locator("[role=switch]").count()
            assert not errors, errors
            print("PASS", language, width, "standalone" if standalone else "existing owner")
            await page.close()


async def main():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=os.environ.get("CHROMIUM"), headless=True)
        try:
            for lang in ("ar", "en"):
                for width in (390, 1440):
                    await exercise(browser, lang, width, width==390)
        finally:
            await browser.close()


if __name__=="__main__":
    asyncio.run(main())
