// Offline role journeys on an isolated loopback server.
const {isolated,signIn,origin}=require('./console_smoke.cjs')
const {chromium}=require('playwright')
const assert=require('node:assert/strict')

const scenarios=[
  ['信用卡账单','本月 · 已入账金额',null,'已入账 328.00 元','请核对账单月份'],
  ['分期还款','6',null,'合计 337.84 元','请确认期数'],
  ['贷款申请','教育培训','待补收入证明','收入证明','请补充材料说明'],
  ['逾期催收','收入减少','下午','人工协商','请核对联系时段'],
  ['疑似盗刷',null,null,'申请冻结','请核对异常交易时间，勿提供完整卡号']
]
async function check(browser,width){
  const errors=[]
  async function open(name){
    const p=await browser.newPage({viewport:{width,height:915}})
    p.setDefaultTimeout(7500)
    p.on('pageerror',e=>errors.push(e.message))
    p.on('dialog',d=>d.accept())
    await p.route('**/*',r=>new URL(r.request().url()).origin===origin?r.continue():r.abort())
    await p.goto(origin)
    await signIn(p,name)
    return p
  }
  const [c,a,m]=await Promise.all(['alice','sam','admin'].map(open))
  const click=(p,s)=>p.getByText(s,{exact:true}).click()
  const refresh=p=>p.click('#syncDesk')
  const shot=async(p,name)=>{
    assert(await p.evaluate(()=>document.documentElement.scrollWidth<=innerWidth))
    await p.screenshot({path:'.venv/service-'+name+width+'.png',fullPage:true})
  }
  await c.click('#deskTab')
  await m.click('#deskTab')
  for(const [label,option,extra,fact,question] of scenarios){
    await c.locator('.topics button',{hasText:label}).click()
    await click(c,'带着示例去咨询')
    await c.click('#compose button')
    const reply=c.locator('.bubble:not(.mine)').nth(scenarios.findIndex(r=>r[0]===label))
    await reply.locator('button').waitFor()
    assert((await reply.innerText()).includes(fact),label)
    await reply.locator('button').click()
    if(option){
      const box=c.locator('.application',{hasText:label})
      const btn=box.getByText('提交模拟申请')
      assert(await btn.isDisabled())
      await box.locator('select').first().selectOption(option)
      if(extra)await box.locator('select').last().selectOption(extra)
      if(label==='分期还款')await box.getByText(/56.34/).waitFor()
      if(label==='逾期催收'){
        await box.locator('input[type=number]').fill('-1')
        await box.locator('input[type=checkbox]').check()
        assert(await btn.isDisabled())
        await box.locator('input[type=number]').fill('800')
      }
      await box.locator('input[type=checkbox]').check()
      if(label==='分期还款'){
        await shot(c,'plan')
        let fail
        const pending=new Promise(resolve=>{fail=resolve})
        await c.route('**/desk',async route=>{
          await pending
          await route.fulfill({status:503,json:{detail:'模拟提交中断'}})
        },{times:1})
        await btn.click()
        await box.locator('textarea:disabled').waitFor()
        assert(await box.locator('select').first().isDisabled())
        assert(await box.locator('input[type=checkbox]').isDisabled())
        fail()
        await c.locator('#error',{hasText:'模拟提交中断'}).waitFor()
        await box.locator('textarea').fill('重新核对')
        assert(await btn.isDisabled())
        await box.locator('input[type=checkbox]').check()
      }
      await btn.click()
    }
    const pending=c.locator('#ledger h3',{hasText:'等待接管'})
    await pending.waitFor()
    const id=(await pending.innerText()).split('　').pop()
    const card=p=>p.locator('#ledger article',{hasText:id})
    await a.click('nav button:nth-child(2)')
    const ticket=a.locator('#queue article',{hasText:id})
    await ticket.locator('[data-action=claim]').click()
    await ticket.getByText(/我已领取/).waitFor()
    await ticket.locator('[data-action=accept]').click()
    const edit=card(a).getByLabel('对客回复')
    await edit.fill('保证已放款')
    await card(a).getByText('要求补充').click()
    await a.locator('#error',{hasText:'退款承诺'}).waitFor()
    await edit.fill(question)
    await card(a).getByText('要求补充').click()
    await card(a).getByText(/等待补充/).waitFor()
    await refresh(c)
    await card(c).getByLabel(/补充说明/).fill(label==='贷款申请'?'已补充模拟收入证明和用途说明':'已核实，模拟信息无误')
    if(label==='贷款申请'){
      await card(c).getByText('发送补充').click()
      await c.locator('#error',{hasText:'请确认已补齐'}).waitFor()
      await card(c).getByLabel(/已补齐模拟材料/).check()
    }
    await card(c).getByText('发送补充').click()
    await card(c).getByText(/处理中　/).waitFor()
    await refresh(a)
    await edit.waitFor()
    if(!option)await edit.fill('已登记核实请求，请通过官方渠道核实并申请止付。')
    await card(a).getByText('回复并标记解决').click()
    await card(a).getByText(/待客户确认/).waitFor()
    await refresh(c)
    await card(c).getByLabel('服务评分').selectOption('4')
    await card(c).getByText('确认解决',{exact:true}).click()
    await card(c).getByText(/已确认　/).waitFor()
    await refresh(m)
    await card(m).getByLabel('质检意见').fill('已复核本次模拟办理')
    await card(m).getByText('确认风险',{exact:true}).click()
    await card(m).getByText(/· 确认风险/).waitFor()
    console.log(width,label,'passed')
  }
  await m.getByText(/5\/5/).first().waitFor()
  await m.click('nav button:nth-child(4)')
  await m.click('#run')
  await m.getByText(/业务答复核验 28 \/ 28/).waitFor()
  await shot(m,'eval')
  for(const p of [c,a,m])await p.close()
  assert.deepEqual(errors,[])
}
async function main(){
  const browser=await chromium.launch({channel:'chrome'})
  try{
    for(const width of [390,1440])await isolated(()=>check(browser,width))
  }finally{await browser.close()}
}
main().catch(e=>{console.error(e);process.exitCode=1})
