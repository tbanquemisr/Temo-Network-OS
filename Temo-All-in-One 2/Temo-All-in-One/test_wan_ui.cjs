// Run with Node, Playwright and Chromium, with the extracted app directory as argv[2].
// No live requests or changes to a router. Only production ES modules are served.
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const root = path.resolve(process.argv[2], 'web');
const origin = 'http://temo.test';
(async () => {
  const browser = await chromium.launch({executablePath:process.env.CHROMIUM || undefined, headless:true});
  try {
    const page = await browser.newPage();
    const errors = [];
    const posts = [];
    page.on('pageerror', e => errors.push(e.message));
    let snapshot = {initial_wan:'wan1', revision:'rev1', transaction:{phase:'idle'}, job:{},
      adapters:[{interface:'enxusb',mac:'02:00:00:00:00:03',driver:'usb'}]};
    const wan = {enabled:true, active:'wan1', policy:{preferred:'wan1',mode:'manual',weights:{},
      failure_threshold:2,recovery_threshold:3}, wans:[{name:'wan1',interface:'wan0',capacity:{}}]};
    await page.route('**/*', route => {
      const req = route.request(), url = new URL(req.url()), p = url.pathname;
      if (url.origin !== origin) return route.abort();
      if (p === '/') return route.fulfill({contentType:'text/html',body:'<html lang="en"><body><main></main></body></html>'});
      if (p.startsWith('/js/')) return route.fulfill({contentType:'text/javascript',body:fs.readFileSync(path.join(root,p))});
      if (p === '/api/temo/wan') return route.fulfill({json:wan});
      if (p === '/api/temo/wan-adapters') return route.fulfill({json:snapshot});
      if (p === '/api/temo/wan-adapters/add') {
        posts.push(req.postDataJSON());
        return route.fulfill({json:{id:'a'.repeat(32),scheduled:true}});
      }
      return route.abort();
    });
    await page.goto(origin);
    await page.evaluate(async () => {
      const {temoWanCard} = await import('/js/pages/temoWan.js');
      // Replicate the shell's focus guard while editing a field.
      const ctx = {touch(){
        if (!/^(INPUT|SELECT|TEXTAREA)$/.test(document.activeElement.tagName))
          document.querySelector('main').replaceChildren(temoWanCard(ctx));
      }};
      window.draw = ctx.touch;
      ctx.touch();
    });
    const add = page.getByRole('button',{name:'Add WAN',exact:true});
    await add.waitFor({timeout:4000});
    const selects = page.locator('select');
    await selects.nth(0).focus();
    await selects.nth(0).selectOption('weighted');
    assert(await page.getByText('wan1 weight override').isVisible(), 'No weight input on mode change');
    await selects.nth(0).selectOption('manual');
    await add.click({timeout:4000});
    await selects.nth(2).focus();
    await selects.nth(2).selectOption('enxusb');
    const submit = page.getByRole('button',{name:'Test and apply temporarily'});
    assert(await submit.isEnabled(), 'Adapter selection did not enable submit while focused');
    const oldMac = snapshot.adapters[0].mac;
    snapshot.adapters[0].mac='02:00:00:00:00:44';
    const scan = () => page.getByRole('button',{name:'Rescan adapters'}).click({timeout:1800});
    await scan();
    await page.getByText(/02:00:00:00:00:44/).waitFor({state:'attached',timeout:1800});
    assert(await submit.isDisabled(), 'An adapter swapped under the same interface name stayed selected');
    snapshot.adapters[0].mac=oldMac;
    await scan();
    await page.getByText(/02:00:00:00:00:03/).waitFor({state:'attached',timeout:1800});
    await selects.nth(2).selectOption('enxusb');
    await selects.nth(3).focus();
    await selects.nth(3).selectOption('static');
    assert(await page.getByPlaceholder('192.168.2.10/24').isVisible(),'Static field did not appear');
    await page.getByPlaceholder('192.168.2.10/24').fill('192.168.2.22/24');
    await page.getByPlaceholder('192.168.2.1',{exact:true}).fill('192.168.2.1');
    page.on('dialog', d => d.accept());
    const rescan = page.waitForResponse(r => r.url() === origin+'/api/temo/wan-adapters' && posts.length > 0, {timeout:3000});
    await submit.click({timeout:2000});
    await (await rescan).finished();
    await page.getByText('Network operation in progress.', {exact:false}).waitFor({timeout:2500});
    assert.deepEqual(posts[0],{revision:'rev1',interface:'enxusb',mac:'02:00:00:00:00:03',name:'wan2',
      address:'192.168.2.22/24',gateway:'192.168.2.1',upstream_subnet:''});
    snapshot = {...snapshot,transaction_id:'a'.repeat(32),transaction:{phase:'pending',seconds_remaining:210},
      job:{id:'a'.repeat(32),phase:'running',action:'add'}};
    await page.evaluate(()=>{const now=Date.now();Date.now=()=>now+35000;});
    const confirm = page.getByRole('button',{name:'Confirm addition'});
    await confirm.waitFor({timeout:8000});
    assert(await confirm.isEnabled(),'Pending transaction stranded by a stale running job');
    assert.deepEqual(errors,[]);
    console.log('PASS: weighted mode, replacement adapter, static form, submission, independent polling, stale worker');
  } finally {await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
