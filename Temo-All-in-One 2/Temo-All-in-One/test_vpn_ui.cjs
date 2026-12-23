// Playwright, Chromium and actual dashboard modules. All HTTP is intercepted.
const fs=require('node:fs'), path=require('node:path'), assert=require('node:assert/strict');
const {chromium}=require('playwright');
const root=path.resolve(process.argv[2],'web'), origin='http://temo.test';
(async()=>{
  const browser=await chromium.launch({executablePath:process.env.CHROMIUM || undefined,headless:true});
  try {
    for(const lang of ['ar','en']){
      const page=await browser.newPage({viewport:{width:390,height:844}});
      page.setDefaultTimeout(3500);
      const errors=[],posts=[];
      const snapshot={wans:['wan1','wan2'],wan_weights:{wan1:1,wan2:1},state:'off',
        engines:{xray:true},tun_available:true,
        policy:{mode:'off',node_id:null,wan:'',resolver:'1.1.1.1',fallback:false,timeout:4,account_ids:[],device_ids:[]},
        nodes:[{id:1,name:'Blue',backend:'xray',protocol:'vless'},{id:2,name:'Orange',backend:'xray',protocol:'vless'}]};
      page.on('pageerror',e=>errors.push(e.message));
      await page.route('**/*',route=>{
        const req=route.request(), url=new URL(req.url()), p=url.pathname;
        if(url.origin!==origin) return route.abort();
        if(p==='/') return route.fulfill({contentType:'text/html',body:'<html lang="'+lang+'" dir="'+(lang==='ar'?'rtl':'ltr')+'" data-theme="dark"><head><meta name="viewport" content="width=device-width, initial-scale=1">'
          +['tokens','base','layout','components'].map(n=>'<link rel="stylesheet" href="/css/'+n+'.css">').join('')
          +'</head><body><main></main></body></html>'});
        if(p.startsWith('/css/'))return route.fulfill({contentType:'text/css',body:fs.readFileSync(path.join(root,p))});
        if(p.startsWith('/fonts/'))return route.fulfill({contentType:'font/woff2',body:fs.readFileSync(path.join(root,p))});
        if(p.startsWith('/js/'))return route.fulfill({contentType:'text/javascript',body:fs.readFileSync(path.join(root,p))});
        if(p==='/api/temo/vpn'){
          if(req.method()==='POST'){
            assert.equal(req.headers()['x-qm-csrf'],'1');
            const data=req.postDataJSON();
            posts.push(data);
            snapshot.policy=data;
            snapshot.state='connected';
            snapshot.paths=data.path_mode==='single'?[]:snapshot.wans.map(wan=>({wan,ready:true,selected_for_new:data.path_mode==='weighted'||wan===data.primary}));
          }
          return route.fulfill({json:snapshot});
        }
        return route.abort();
      });
      await page.goto(origin+'/#/vpn');
      await page.evaluate(async()=>{
        const {default:temoVpnPage}=await import('/js/pages/vpn.js');
        const ctx={dashboard:{routed_vpn:true,users:[{id:23,name:'Sample'}]},touch(){
          document.querySelector('main').replaceChildren(temoVpnPage(ctx));
        }};
        ctx.touch();
      });
      const open=()=>page.getByRole('button',{name:lang==='ar'?'إعداد التشغيل':'Connection settings'}).click();
      const dialog=page.getByRole('dialog');
      const apply=async()=>{await dialog.locator('button[type=submit]').click();await dialog.waitFor({state:'detached'});};
      const mode=dialog.locator('select[name=path_mode]'), kill=dialog.locator('input[name=kill_switch]');
      const weights=dialog.locator('input[data-weight]'), servers=dialog.locator('select[data-server]');
      await open();
      assert.equal(await mode.inputValue(),'single');
      assert(await kill.isChecked());
      assert.equal(await weights.first().isVisible(),false);
      await dialog.locator('select').nth(0).selectOption('all');
      await dialog.locator('select').nth(1).selectOption('1');
      await mode.selectOption('weighted');
      await weights.first().fill('70');await weights.last().fill('30');
      assert.match(await dialog.innerText(),/70%/);
      assert.match(await dialog.innerText(),/30%/);
      await servers.last().selectOption('2');
      assert(await dialog.evaluate(d=>d.scrollWidth<=d.clientWidth+1),'Dialog overflow');
      if(process.env.VPN_PREVIEW)await page.screenshot({path:process.env.VPN_PREVIEW+lang+'.png'});
      await apply();
      assert.deepEqual(posts[0],{mode:'all',node_id:1,wan:'',path_mode:'weighted',weights:{wan1:70,wan2:30},
        wan_nodes:{wan2:2},resolver:'1.1.1.1',timeout:4,fallback:false,account_ids:[],device_ids:[]});
      assert.equal(await page.locator('main .route-row button:disabled').count(),4);
      await open();
      assert.equal(await weights.first().inputValue(),'70');
      assert.equal(await servers.last().inputValue(),'2');
      await mode.selectOption('failover');
      assert(!(await weights.first().isVisible()));
      await dialog.locator('select[name=primary]').selectOption('wan2');
      await servers.last().selectOption('');
      await kill.uncheck();
      await apply();
      assert.equal(posts[1].primary,'wan2');
      assert.equal(posts[1].fallback,true);
      assert.deepEqual(posts[1].weights,{});assert.deepEqual(posts[1].wan_nodes,{});
      await open();
      assert.equal(await dialog.locator('select[name=primary]').inputValue(),'wan2');
      assert(!(await kill.isChecked()));
      await kill.check();
      await mode.selectOption('single');
      await dialog.locator('select[name=wan]').selectOption('wan1');
      await dialog.locator('select').first().selectOption('selected');
      await dialog.getByText('Sample').locator('input').check();
      await apply();
      assert.equal(posts[2].wan,'wan1');assert.deepEqual(posts[2].account_ids,[23]);
      assert.equal(posts[2].fallback,false);assert(!('primary' in posts[2]));
      assert.deepEqual(posts[2].wan_nodes,{});assert.deepEqual(posts[2].weights,{});
      snapshot.wans=['wan1'];
      await page.reload();
      await page.evaluate(async()=>{
        const {default:temoVpnPage}=await import('/js/pages/vpn.js');
        const ctx={dashboard:{routed_vpn:true},touch(){document.querySelector('main').replaceChildren(temoVpnPage(ctx));}};
        ctx.touch();
      });
      await open();
      assert.equal(await mode.locator('option').count(),1);
      assert.deepEqual(errors,[]);
      console.log('PASS',lang,'Single WAN default, 70/30, separate and shared nodes, preferred failover, Kill Switch, selection, single-line compatibility');
      await page.close();
    }
  }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
