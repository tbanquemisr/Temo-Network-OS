"""Offline Chromium -> ASGI -> SQLite -> quota state. No live gateway needed."""
import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from playwright.async_api import async_playwright
from test_clients_v11 import lab


async def exercise(browser, language, width, standalone):
    with TemporaryDirectory() as tmp:
        async with lab(Path(tmp)) as (gw, db, client):
            await db.create_user("Lab family", "fixed", 7)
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
            await page.goto("http://lab/#/quota")
            await page.evaluate("""async lang => {
                (await import('/js/core/i18n.js')).setLang(lang);
                const people = (await import('/js/pages/quota.js')).default;
                const ctx={touch(){document.querySelector("main").replaceChildren(people(ctx))},
                           async refresh(){ctx.dashboard=await (await fetch("/api/dashboard")).json();ctx.touch()}};
                window.testCtx = ctx; await ctx.refresh();
            }""", language)
            card = page.locator("#download-plan")
            await card.locator("button").click()
            dialog = page.get_by_role("dialog")
            await dialog.locator("[name=allow_all_devices]").check()
            assert await dialog.locator("[name=enabled]").is_checked()
            await dialog.locator("[name=daily_gb]").fill("60")
            await dialog.locator("[name=fallback_mbps]").fill("1.5")
            await dialog.locator("[name=mode]").select_option("fixed")
            await dialog.locator("[name=fixed_mbps]").fill("15")
            add = dialog.locator("button[data-add]")
            await add.click()
            await dialog.locator("[name=start]").first.select_option("22")
            await dialog.locator("[name=end]").first.select_option("3")
            await dialog.locator("[name=period_mode]").first.select_option("smart")
            await add.click()
            await dialog.locator("[name=start]").last.select_option("1")
            await dialog.locator("[name=end]").last.select_option("4")
            submit=dialog.locator("button[type=submit]")
            await submit.click()
            await dialog.locator("[role=alert]").wait_for()
            assert not writes
            await dialog.locator("[name=start]").last.select_option("4")
            await dialog.locator("[name=end]").last.select_option("6")
            await dialog.locator("[name=period_mode]").last.select_option("fixed")
            await dialog.locator("[name=period_rate]").last.fill("8.5")
            assert await dialog.evaluate("el=>el.scrollWidth<=el.clientWidth+1")
            await submit.click()
            await dialog.wait_for(state="detached")
            assert len(writes)==1 and writes[0]["daily_gb"]==60
            data=(await client.get("/api/bundle/download-plan")).json()["config"]
            assert data["allow_all_devices"]
            assert data["enabled"] and data["fallback_mbps"]==1.5 and data["windows"][1]["fixed_mbps"]==8.5
            assert "22:00" in await card.inner_text()
            await card.locator("button").click()
            assert await dialog.locator("[name=start]").count()==2
            await dialog.locator("[data-remove]").last.click()
            await dialog.locator("[name=enabled]").uncheck()
            await submit.click()
            await dialog.wait_for(state="detached")
            assert not writes[-1]["enabled"] and len(writes[-1]["windows"])==1
            assert not writes[-1]["allow_all_devices"]
            await page.evaluate("""async () => {
                const users=(await import('/js/pages/people.js')).default;
                const ctx=window.testCtx;
                ctx.touch=()=>document.querySelector('main').replaceChildren(users(ctx));
                ctx.touch();
            }""")
            await page.locator("[data-sharing]").click()
            await dialog.locator("[name=allow_all_devices]").check()
            await submit.click()
            await dialog.wait_for(state="detached")
            assert writes[-1]["allow_all_devices"] and writes[-1]["enabled"]
            assert not errors,errors
            print("PASS daily download plan",language,width,"save, overnight, reject overlap, remove, disable, Allow all devices via Quota and People")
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
