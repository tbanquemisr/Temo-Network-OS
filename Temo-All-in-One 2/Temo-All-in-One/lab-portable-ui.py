"""Optional Chromium smoke test with real production JS and simulated API responses.
Run explicitly with Python + Playwright: python test_portable_ui.py /path/to/app.
No router is accessed. API/SQLite behavior is covered in test_portable_v9.py.
"""
import json, sys
from pathlib import Path

def run(app):
    from playwright.sync_api import sync_playwright
    root=Path(app)/'web'; origin='http://127.0.0.1:18765'
    doc={'format':'temo-portable-policy-v2','options':['people','devices','limits','settings'],'people':[], 'devices':[], 'settings':{}}
    calls=[]; errors=[]
    with sync_playwright() as pw:
        browser=pw.chromium.launch(executable_path='/usr/bin/chromium',headless=True,args=['--no-sandbox','--disable-dev-shm-usage','--no-proxy-server'])
        page=browser.new_page(accept_downloads=True)
        page.on('pageerror',lambda e: errors.append(str(e)))
        def route(r):
            path=r.request.url.removeprefix(origin)
            if path=='/':return r.fulfill(content_type='text/html',body='<html><body><main></main></body></html>')
            if path.startswith('/js/'):return r.fulfill(content_type='text/javascript',body=(root/path.lstrip('/')).read_text())
            if path.startswith('/api/portable/'):
                body=r.request.post_data_json;calls.append((path,body))
                if path.endswith('/export'):return r.fulfill(json=doc)
                if path.endswith('/preview'):return r.fulfill(json={'token':'test','already_imported':False,'conflicts':[],'people':1,'devices':2,'complete_people':1,'complete_devices':2,'limits':True,'settings':[]})
                if path.endswith('/import'):return r.fulfill(json={'committed':True,'reconciliation_pending':False})
            return r.abort()
        page.route('**/*',route);page.goto(origin,timeout=10000)
        page.evaluate('''async()=>{const {default:portable}=await import('/js/pages/portable.js'); const {setLang}=await import('/js/core/i18n.js'); const ctx={touch(){document.querySelector('main').replaceChildren(portable(ctx));},refresh(){ctx.touch();}}; window.render=(lang)=>{setLang(lang);ctx.touch();};window.render('en');}''')
        with page.expect_download(timeout=10000) as download:
            page.get_by_role('button',name='Export JSON').click()
        assert json.loads(Path(download.value.path()).read_text())==doc
        with page.expect_file_chooser(timeout=10000) as fc:page.get_by_role('button',name='Choose JSON file').click()
        fc.value.set_files({'name':'test.json','mimeType':'application/json','buffer':json.dumps(doc).encode()})
        page.get_by_role('button',name='Preview and check conflicts').click()
        page.get_by_text('Complete limits (people/devices): 1/2',exact=False).wait_for(timeout=10000)
        assert not page.get_by_role('button',name='Confirm import').is_enabled()
        page.get_by_label('I confirm creation of new accounts',exact=False).check()
        page.get_by_role('button',name='Confirm import').click()
        page.get_by_text('Import committed without replacing existing records.').wait_for(timeout=10000)
        assert calls[-1][1]['confirm']=='IMPORT' and 'settings' not in calls[-1][1]['options']
        page.evaluate("window.render('ar')")
        assert page.get_by_role('button',name='تصدير JSON').is_visible() and page.locator('html').get_attribute('dir')=='rtl'
        assert not errors, errors
        browser.close();print('PASS: Chromium export download, V2 file chooser, preview, completion counts, confirmation, import, RTL and no JS exceptions (mock API).')

if __name__=='__main__':run(sys.argv[1])
