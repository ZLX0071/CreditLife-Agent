// Run only against an isolated local demo. No production writes.
const {chromium}=require('playwright')
const assert=require('node:assert/strict')
const crypto=require('node:crypto')
const fs=require('node:fs')
const {spawn}=require('node:child_process')
const codes={},accounts={}
for(const [name,role] of Object.entries({admin:'admin',alice:'customer',sam:'agent',kim:'agent',observer:'agent',south:'agent'})){
  codes[name]=crypto.randomBytes(32).toString('hex')
  accounts[name]={role,tenant:name==='south'?'south':'north',digest:crypto.createHash('sha256').update(codes[name]).digest('hex')}
}
accounts.observer.permissions=[]
const origin='http://127.0.0.1:'+Number(process.env.CONSOLE_PORT||18779)
async function signIn(p,name){
  await p.fill('#code',codes[name])
  await p.click('#signin button')
  await p.locator('#settings',{hasText:name}).waitFor()
}
async function collaboration(browser,width){
  const pages=[]
  const errors=[]
  for(const name of ['alice','sam','kim','observer','south']){
    const p=await browser.newPage({viewport:{width,height:900}})
    pages.push(p)
    p.setDefaultTimeout(4500)
    p.on('pageerror',err=>errors.push(err.message))
    p.on('dialog',d=>d.accept())
    await p.route('**/*',r=>new URL(r.request().url()).origin===origin?r.continue():r.abort())
    await p.goto(origin)
    if(name==='alice'){
      await p.fill('#code','invalid')
      await p.click('#signin button')
      await p.getByText(/访问码无效/).waitFor()
    }
    await signIn(p,name)
    await p.locator('#tenant',{hasText:name==='south'?'south':'north'}).waitFor()
    if(name==='south')await p.getByText('暂无待处理工单').waitFor()
    if(name==='observer'){
      await p.locator('#queue article h3').waitFor()
      assert.equal(await p.locator('#queue button,#queue input,#queue summary').count(),0)
    }
    if(name==='alice'){
      assert.equal(await p.locator('nav button:visible').count(),2)
      await p.fill('#compose textarea','转人工')
      await p.click('#compose button')
      await p.getByText(/已提交工单/).waitFor()
      assert.equal(await p.locator('.bubble button').count(),0)
    }
  }
  const [alice,sam,kim]=pages
  const act=(p,action)=>p.click('[data-action='+action+']')
  await kim.fill('#queue input','坐席乙的草稿')
  await kim.click('#queue details summary')
  await kim.locator('#queue .transcript p').first().waitFor()
  // A prior notification must not pause subsequent permission checks.
  await kim.locator('#updates').evaluate(el=>el.hidden=false)
  await act(sam,'claim')
  await sam.getByText(/我已领取/).waitFor()
  await kim.bringToFront()
  await kim.evaluate(()=>window.dispatchEvent(new Event('focus')))
  await kim.locator('#updates').waitFor()
  await kim.getByText(/当前无权查看客户内容/).waitFor()
  assert.equal(await kim.locator('#queue .transcript').count(),0)
  await act(kim,'revise')
  await kim.getByText(/草稿已保留/).waitFor()
  assert.equal(await kim.inputValue('#queue input'),'坐席乙的草稿')
  assert(await kim.locator('#queue input').isEditable()===false)
  await kim.screenshot({path:'.venv/conflict'+width+'.png',fullPage:true})
  await act(sam,'release')
  await sam.getByText(/未领取 · 可领取/).waitFor()
  await kim.click('#updates')
  await act(kim,'revise')
  await kim.getByText('修订意见 · 坐席乙的草稿').waitFor()
  await act(sam,'accept')
  await sam.getByText(/工单已更新/).waitFor()
  await act(sam,'accept')
  await sam.getByText('暂无待处理工单').waitFor()
  await act(kim,'reject')
  await kim.getByText('处理坐席 · sam').waitFor()
  assert.equal(await kim.locator('[data-action]').count(),0)
  await alice.click('#settings')
  await alice.locator('#code').waitFor()
  assert.equal(await alice.locator('.bubble').count(),0)
  for(const p of pages){
    assert(await p.evaluate(()=>document.documentElement.scrollWidth<=innerWidth))
    await p.close()
  }
  assert.deepEqual(errors,[])
}
async function run(){
  const browser=await chromium.launch({channel:'chrome'})
  try{
    for(const width of [390,1440]){
      const p=await browser.newPage({viewport:{width,height:900}})
      const errors=[]
      p.on('pageerror',e=>errors.push(e.message))
      p.on('dialog',d=>d.accept())
      p.setDefaultTimeout(4000)
      await p.route('**/*',r=>new URL(r.request().url()).origin===origin?r.continue():r.abort())
      await p.goto(origin)
      await p.locator('#mode',{hasText:'离线模拟'}).waitFor()
      await p.screenshot({path:'.venv/login'+width+'.png'})
      await signIn(p,'admin')
      const click=s=>p.locator(s).first().click()
      const check=async()=>assert(await p.evaluate(()=>document.documentElement.scrollWidth<=innerWidth))
      await check()
      await p.screenshot({path:'.venv/home'+width+'.png',fullPage:true})
      await p.fill('#compose textarea','   ')
      await click('#compose button')
      await p.getByText('请输入客户问题').waitFor()
      await click('#samples button')
      await p.press('#compose textarea','Enter')
      await p.locator('.bubble',{hasText:'installment_rules'}).waitFor()
      await click('aside>details summary')
      await p.locator('aside>details pre',{hasText:'message.user'}).waitFor()
      await check()
      const chat=p.locator('#compose textarea')
      const send=async text=>{
        const before=await p.locator('.mine').count()
        await chat.fill(text)
        await chat.press('Enter')
        await p.locator('#stream .bubble:not(.mine)').nth(before).waitFor()
      }
      for(let i=0;i<10;i++)await send(i===0?'测试手机号 13800000000':'分期手续费怎么算？')
      await p.locator('#stream').evaluate(el=>el.scrollTop=0)
      await click('#jump button')
      assert(await p.locator('#stream').evaluate(el=>el.scrollTop>0&&el.scrollTop+el.clientHeight>=el.scrollHeight-1))
      await send('我要转人工客服。')
      await check()
      await click('.bubble button')
      const ticket=await p.inputValue('#filters input')
      assert(ticket.length>5)
      await p.locator('#queue article > p',{hasText:'账单与还款'}).waitFor()
      await click('#queue details summary')
      await p.locator('.transcript p').nth(19).waitFor()
      await click('.transcript button')
      await p.getByText('客户 · 测试手机号 138****0000').waitFor()
      assert.equal(await p.locator('.transcript p').count(),24)
      assert(!(await p.innerText('#queue')).includes('13800000000'))
      await check()
      await p.screenshot({path:'.venv/handoff'+width+'.png',fullPage:true})
      await click('[data-action=reject]')
      await p.selectOption('#filters select','rejected')
      await p.getByText('P2 · 已关闭').waitFor()
      await p.fill('#filters input','查无此工单')
      await click('#filters .primary')
      await p.getByText(/没有匹配工单/).waitFor()
      await click('#clear')
      await click('nav button:first-child')
      await click('#reset')
      assert.equal(await p.locator('.bubble').count(),0)
      await click('#samples button:last-child')
      await click('#compose button')
      await click('#path button')
      await click('#queue details summary')
      await p.locator('#queue details p',{hasText:'客户 · 我要转人工客服'}).waitFor()
      assert.equal(await p.locator('#queue .transcript p').count(),2)
      await click('#queue article > button')
      await p.getByText('请填写修订意见').waitFor()
      await p.fill('#queue input','测试修订')
      await click('#queue article > button')
      await p.getByText('修订意见 · 测试修订').first().waitFor()
      await click('#queue article > button:nth-of-type(2)')
      await p.getByText('P2 · 已接管').waitFor()
      await click('#clear')
      await p.getByText('暂无待处理工单').waitFor()
      await click('nav button:nth-child(3)')
      await p.fill('#search input','分期手续费')
      await click('#search button')
      await p.locator('#results h4',{hasText:'installment'}).waitFor()
      await check()
      await p.fill('#add input','蓝鲸'+width)
      await p.fill('#add textarea','蓝鲸案例'+width+' <b>测试</b>')
      await click('#add button')
      await p.locator('output',{hasText:'成功'}).waitFor()
      await p.fill('#search input','蓝鲸案例'+width)
      await click('#search button')
      await p.locator('#results p',{hasText:width+' <b>测试</b>'}).waitFor()
      await click('nav button:nth-child(4)')
      await click('#run')
      await p.locator('#report h3',{hasText:'58'}).waitFor()
      await check()
      await click('nav button:nth-child(5)')
      await p.locator('#status h3').waitFor()
      await p.fill('#auditFilter input','admin')
      await p.selectOption('#auditFilter select','handoff.accepted')
      await click('#auditFilter button')
      await p.locator('.auditRow span',{hasText:'接管 · 200'}).first().waitFor()
      await p.waitForFunction(()=>[...document.querySelectorAll('.auditRow')].every(r=>r.textContent.includes('接管 · 200')))
      await p.screenshot({path:'.venv/audit'+width+'.png',fullPage:true})
      await p.fill('#auditFilter input','no-such-actor')
      await click('#auditFilter button')
      await p.getByText('当前租户没有匹配的操作记录').waitFor()
      await check()
      assert.deepEqual(errors,[])
      await p.close()
      await collaboration(browser,width)
      console.log(width,'admin + customer + two agents passed')
    }
  }finally{await browser.close()}
}
async function isolated(test=run){
  const dir=fs.mkdtempSync('.venv/console-')
  const path=dir+'/test.json'
  fs.writeFileSync(path,JSON.stringify(accounts))
  const child=spawn('.venv/bin/python',['-m','uvicorn','api.main:app','--host','127.0.0.1','--port',new URL(origin).port,'--no-access-log'],{
    env:{PATH:process.env.PATH,HOME:process.env.HOME,CREDITLIFE_OFFLINE:'1',CREDITLIFE_IDENTITIES_FILE:path},
    stdio:['ignore','ignore','pipe']
  })
  try{
    await new Promise((resolve,reject)=>{
      child.once('error',reject)
      child.once('exit',()=>reject(Error('Failed to start dedicated offline server')))
      child.stderr.on('data',chunk=>{if(chunk.toString().includes('Uvicorn running on'))resolve()})
    })
    await test()
  }finally{
    child.kill()
    await new Promise(resolve=>child.once("close",resolve))
    fs.rmSync(dir,{recursive:true})
  }
}
module.exports={isolated,signIn,origin}
if(require.main===module)isolated().catch(e=>{console.error(e);process.exitCode=1})
