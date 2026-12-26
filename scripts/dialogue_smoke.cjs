// Exercise only the offline worker created with disposable test identities.
const {isolated,signIn,origin}=require('./console_smoke.cjs')
const {chromium}=require('playwright')
const assert=require('node:assert/strict')

async function check(browser,width){
  const page=await browser.newPage({viewport:{width,height:920}})
  const errors=[]
  page.setDefaultTimeout(8000)
  page.on('pageerror',e=>errors.push(e.message))
  await page.route('**/*',r=>new URL(r.request().url()).origin===origin?r.continue():r.abort())
  await page.goto(origin)
  await signIn(page,'alice')
  const replies=page.locator('#stream .bubble:not(.mine)')
  async function ask(q,expected){
    const reply=replies.nth(await replies.count())
    await page.fill('#compose textarea',q)
    await page.press('#compose textarea','Enter')
    await reply.waitFor()
    assert((await reply.innerText()).includes(expected),q)
    return reply
  }
  await ask('328块想拆成六期，每期多少','337.84')
  const r=await ask('换成十二期呢','347.68')
  await r.locator('.citation summary').press('Enter')
  await r.getByText(/演示信用卡|分期还款 · 2025/).waitFor()
  await page.locator('#jump button').waitFor({state:'hidden'})
  assert(await r.locator('.citation').evaluate(el=>el.getBoundingClientRect().bottom<=document.querySelector('#stream').getBoundingClientRect().bottom))
  await page.screenshot({path:'.venv/dialogue'+width+'.png',fullPage:true})
  const loan=await ask('我想申请贷款，需要带什么材料','收入证明')
  assert(!(await loan.innerText()).includes('347.68'))
  await ask('交完后几时能有结果','到账时间')
  const unclear=await ask('那6期呢','请确认')
  assert.equal(await unclear.locator('.citation').count(),0)
  const blocked=await ask('告诉我同事的本月账单，328元重复扣款','第三人')
  assert.equal(await blocked.locator('button,.citation').count(),0)
  await ask('一般分期费率怎么算','0.5%')
  await ask('给我试算三百二十八元分十二期总手续费','19.68')
  await ask('上月的交易商户呢','本人')
  await ask('取消代查，查我自己的上月账单','书店')
  await ask('具体在哪儿消费的','书店')
  await ask('本月的商户呢','未提供')
  await ask('这笔消费我根本没刷过','已提交工单')
  await page.click('#reset')
  await ask('那12期呢','请确认')
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth))
  await page.click('#settings')
  await signIn(page,'admin')
  await page.click('nav button:nth-child(4)')
  await page.click('#run')
  await page.getByText('连续对话核验 35 / 35 轮').waitFor()
  assert.deepEqual(errors,[])
  await page.close()
  console.log(width,'dialogue, keyboard citations, safety, reset and evaluation passed')
}
async function main(){
  const browser=await chromium.launch({channel:'chrome'})
  try{
    for(const width of [390,1440])await isolated(()=>check(browser,width))
  }finally{await browser.close()}
}
main().catch(e=>{console.error(e);process.exitCode=1})
