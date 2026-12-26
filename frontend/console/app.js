'use strict'
const $ = s => document.querySelector(s)
const tabs = [...document.querySelectorAll('nav button')]
const pages = [...document.querySelectorAll('section')]
const json = value => JSON.stringify(value,null,2)
const pct = n => Math.round(n*1000)/10 + '%'
let key='', conversation=null, timer, offline, runId, identity
function append(parent,tag,text,cls=''){
  const item=document.createElement(tag)
  item.className=cls
  item.textContent=text
  parent.append(item)
  return item
}
function details(parent,label,value){
  const d=append(parent,'details','')
  append(d,'summary',label)
  append(d,'pre',json(value))
}
function error(e){
  clearTimeout(timer)
  $('#error').textContent=e.message
  $('#error').hidden=false
  timer=setTimeout(()=>$('#error').hidden=true,5000)
}
async function api(path,body){
  const headers=key?{Authorization:'Bearer '+key}:{}
  if(body && !(body instanceof FormData)){
    headers['Content-Type']='application/json'
    body=JSON.stringify(body)
  }
  const r=await fetch(path,{method:body?'POST':'GET',headers,body,signal:AbortSignal.timeout(path==='/eval/run'?600000:90000)})
  if(r.status===401&&key)lock()
  const data=await r.json()
  if(!r.ok){
    const message=data.detail?.message || (typeof data.detail==='string'?data.detail:'请求失败，请检查输入或连接 · '+r.status)
    throw Object.assign(Error(message),{status:r.status,current:data.detail?.current})
  }
  return data
}
function bind(selector,action){
  const el=$(selector), form=el.tagName==='FORM'
  el[form?'onsubmit':'onclick']=async e=>{
    e.preventDefault()
    const btn=form?el.querySelector('button'):el
    const label=btn.textContent
    btn.disabled=true
    btn.textContent='处理中…'
    $('#error').hidden=true
    try{await action(el)}catch(e){error(e)}
    finally{btn.disabled=false;btn.textContent=label}
  }
}
const dialog=$('dialog')
dialog.oncancel=e=>e.preventDefault()
dialog.showModal()
if(location.hash==='#logout-unconfirmed'){
  $('#failure').textContent='此页已退出，服务端未确认撤销。请在会话服务恢复后联系管理员。'
  history.replaceState(null,'',location.pathname)
}
function lock(){
  key=''
  document.body.replaceChildren()
  location.reload()
}
window.addEventListener('pageshow',event=>{if(event.persisted)lock()})
async function connect(){
  const state=await api('/health')
  offline=state.offline
  $('#mode').textContent=offline?'当前为离线模拟，仅使用虚构数据。':'在线模式会向模型发送问题及上下文。'
  $('#compose textarea').placeholder=offline?'输入测试问题，请勿填写真实个人信息':'问题及上下文会发送至模型，请只使用虚构数据'
  $('#protocol').textContent=offline?'54 条意图、40 组对话。离线检查工具执行、回复非空、隐私及必要转人工，语义质量需人工复核。':'在线评测会调用模型并产生费用。'
}
connect().catch(()=>$('#mode').textContent='服务暂不可用，登录时将重试。')
$('#signin').onsubmit=async e=>{
  e.preventDefault()
  const btn=$('#signin button')
  if(btn.disabled)return
  btn.disabled=true
  $('#failure').textContent=''
  try{
    await connect()
    const code=$('#code').value.trim()
    $('#code').value=''
    const r=await fetch('/auth/login',{method:'POST',headers:{'X-API-Key':code},signal:AbortSignal.timeout(8000)})
    if(!r.ok)throw Error(r.status===401?'访问码无效，请重新输入。':'登录失败，请稍后重试。')
    const {token,expires_in,name,role,tenant,permissions}=await r.json()
    key=token
    identity={name,role,tenant,permissions}
    const roles={agent:'坐席',admin:'管理员',customer:'客户'}
    $('#tenant').textContent='租户 '+tenant+'　/　'+roles[role]+' · '+name
    if(role==='agent'&&!permissions.length)$('#tenant').textContent+=' · 只读'
    setTimeout(lock,expires_in*1000)
    $('#settings').textContent=(offline?'离线模拟':'在线')+' · '+name+'　退出'
    tabs.forEach((tab,i)=>tab.hidden=role!=='admin'&&i!==(role==='agent'?1:0))
    tabs[5].hidden=!offline||role==='agent'&&!['accept','history'].every(p=>permissions.includes(p))
    tabs[5].textContent=({customer:'业务办理',agent:'接管跟进',admin:'质检运营'})[role]
    if(role==='customer'){
      tabs[0].textContent='客服对话'
      if(offline){
        const sample=$('#samples button')
        sample.querySelector('span').firstChild.textContent='交易核查'
        sample.querySelector('small').textContent='餐厅扣了两次 328 元'
        sample.onclick=()=>{input.value='我昨天在一家餐厅消费了328元，为什么信用卡被扣了两次？';input.focus()}
      }
      $('#chat').parentElement.classList.add('personal')
      $('#chat + aside').hidden=true
    }
    tabs[role==='agent'?1:0].click()
    dialog.close()
    document.body.classList.remove('locked')
  }catch(e){$('#failure').textContent=e.message}
  finally{btn.disabled=false}
}
$('#settings').onclick=async()=>{
  document.body.classList.add('locked')
  try{
    const r=await fetch('/auth/logout',{method:'POST',headers:{Authorization:'Bearer '+key},signal:AbortSignal.timeout(3000)})
    if(!r.ok)location.hash='logout-unconfirmed'
  }catch{location.hash='logout-unconfirmed'}
  finally{lock()}
}
tabs.forEach((tab,i)=>tab.onclick=()=>{
  tabs.forEach(t=>t.removeAttribute('aria-current'))
  tab.setAttribute('aria-current','page')
  pages.forEach((page,j)=>page.hidden=i!==j)
  const action=[null,queue,stats,null,statusView,loadDesk][i]
  if(action) action().catch(error)
})
for(let i=0;i<24;i++) $('#waves').insertAdjacentHTML('beforeend', '<path d="M42 90 Q'+(100+i*2)+' '+(75-i*5)+' 150 '+(45+i*3)+'"/>')
const input=$('#compose textarea'), stream=$('#stream')
const samples=[
 ['账单分期','分期手续费怎么算？','信用卡分期手续费怎么算？','M3 5h18v14H3zM3 10h18M7 15h4'],
 ['还款异常','自动扣款未成功','自动还款今天怎么没扣款成功？','M4 10a8 8 0 1 1 1 7M4 4v6h6M12 8v5l3 2'],
 ['交易安全','收到陌生消费短信','我卡在身上，却收到了一条消费短信，是不是被盗刷了？','M12 2l8 4v6q0 6-8 10-8-4-8-10V6zM12 7v5m0 4v.2'],
 ['人工服务','申请转接客服','我要转人工客服。','M3 16v-5a9 9 0 0 1 18 0v5M3 12h4v6H3zM21 12h-4v6h4q0 3-8 3']
]
for(const [name,hint,msg,path] of samples){
  const btn=append($('#samples'),'button','')
  btn.innerHTML='<svg width="40" height="40" viewBox="0 0 24 24" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" stroke-width="1.7" fill="none"><path d="'+path+'"/></svg>'
  append(append(btn,'span',name),'small',hint)
  btn.onclick=()=>{input.value=msg;input.focus()}
}
function decision(r){
  const panel=$('#path')
  panel.replaceChildren()
  const labels=['意图识别','坐席路由','知识检索','人工复核']
  const values=r?[r.intent+' · '+pct(r.intent_confidence),r.agent_types.join(' + ')+' · '+pct(r.routing_confidence),r.knowledge_used?'已调用知识库':'未调用知识库',r.ticket_id?'已创建工单':'本轮未转人工']:['等待客户问题','识别后分配处理坐席','按需查询业务规则','检查是否需要转接']
  labels.forEach((label,i)=>{
    const row=append(panel,'div',label,r?'step done':'step')
    append(row,'p',values[i])
  })
  if(r){
    append(panel,'small','本轮耗时 '+r.latency_ms+' ms')
    if(r.ticket_id) append(panel,'button','查看工单').onclick=()=>openTicket(r.ticket_id)
    details(panel,'路由依据',{原因:r.routing_reason,来源:r.intent_source_scores,工具:r.tools_used,运行编号:r.run_id})
  }
  $('aside>details pre').textContent=''
  runId=r?.run_id
  $('aside>details').hidden=!r
  $('aside>details').open=false
}
decision()
$('aside>details').ontoggle=async e=>{
  if(!e.target.open)return
  const id=runId, pre=$('aside>details pre')
  pre.textContent='读取中…'
  try{
    const data=await api('/runs/'+id+'/events')
    if(id===runId) pre.textContent=json(data.events)
  }catch(e){if(id===runId)pre.textContent=e.message}
}
const jump=$('#jump button')
const atEnd=()=>stream.scrollHeight-stream.scrollTop-stream.clientHeight<48
function latest(){
  stream.scrollTop=stream.scrollHeight
  jump.hidden=true
}
jump.onclick=latest
stream.onscroll=()=>jump.hidden=atEnd()
$('#reset').onclick=()=>{
  jump.hidden=true
  deskConversation=''
  conversation=null
  stream.querySelectorAll('.bubble').forEach(el=>el.remove())
  $('#intro').hidden=false
  input.value=''
  decision()
}
input.onkeydown=e=>{
  if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){
    e.preventDefault()
    if(!input.readOnly) $('#compose').requestSubmit()
  }
}
bind('#compose',async()=>{
  const message=input.value.trim()
  if(!message) throw Error('请输入客户问题')
  if(offline===undefined) throw Error('请先连接服务')
  $('#intro').hidden=true
  $('#reset').disabled=input.readOnly=true
  const displayed=message.replace(/((?:验\s*证\s*码|动态码|短信码|密码|CVV2?|安全码|OTP)\s*(?:是|为|[：:=])?\s*)[0-9０-９](?:[ \-\u200b]?[0-9０-９]){2,}/gi,'$1***')
  const mine=append(stream,'div',displayed,'bubble mine')
  latest()
  try{
    const r=await api('/chat',{message,conv_id:conversation})
    conversation=r.conv_id
    const follow=atEnd()
    const answer=r.sources?.length?r.response.replace(/\n\n演示资料 · [^\n]+$/,''):r.response
    const reply=append(stream,'div',answer,'bubble')
    for(const doc of r.sources||[]){
      const cite=append(reply,'details','','citation')
      cite.ontoggle=()=>{
        if(!cite.open||pages[0].hidden)return
        if(reply===stream.lastElementChild)latest()
        else{
          const bottom=cite.getBoundingClientRect().bottom-stream.getBoundingClientRect().bottom+70
          if(bottom>0)stream.scrollTop+=Math.min(bottom,cite.getBoundingClientRect().top-stream.getBoundingClientRect().top)
        }
      }
      append(cite,'summary','查看依据 · '+doc.title+(doc.revision?' v'+doc.revision:''))
      append(cite,'p',doc.text)
      append(cite,'small',doc.revision?doc.product+' · '+doc.start+' 至 '+doc.end+' · 模拟规则':
        '本地知识库 · 片段 '+(doc.chunk+1)+' · 未标注有效期')
    }
    if(r.ticket_id&&identity.role==='customer')append(reply,'small','已提交工单 · '+r.ticket_id)
    else if(r.ticket_id)append(reply,'button','查看工单 · '+r.ticket_id).onclick=()=>openTicket(r.ticket_id)
    if(offline&&identity.role==='customer'){
      if(r.service_topic)append(reply,'button',r.ticket_id?'跟进升级记录':'查看办理方案').onclick=()=>openDesk(r.service_topic,r.conv_id)
      else if(r.tools_used.includes('desk_policy'))append(reply,'button','核对交易与申请').onclick=()=>openDesk('dispute',r.conv_id)
    }
    if(r.revision_applied)append(reply,'small','已附坐席修订 · '+r.revision_applied.revision_note)
    if(identity.role==='admin')decision(r)
    input.value=''
    if(follow)latest()
    else jump.hidden=false
  }catch(e){
    mine.remove()
    $('#intro').hidden=!!conversation
    throw e
  }finally{$('#reset').disabled=input.readOnly=false;if(!pages[0].hidden)input.focus({preventScroll:true})}
})
const filter=$('#filters select'), term=$('#filters input'), list=$('#queue')
const statusNames={pending:'待处理',accepted:'已接管',rejected:'已关闭'}
let generation=0, nextPage=0, activeFilters
function openTicket(id){
  term.value=id
  filter.value=''
  tabs[1].click()
  window.scrollTo(0,0)
}
function transcript(article,t){
  const history=append(article,'details','')
  append(history,'summary','查看脱敏对话')
  const log=append(history,'div','','transcript')
  const earlier=append(log,'button','加载更早消息')
  let before
  async function load(){
    earlier.disabled=true
    try{
      const params=new URLSearchParams({limit:21})
      if(before)params.set('before_id',before)
      const {messages}=await api('/conversations/'+encodeURIComponent(t.conv_id)+'/messages?'+params)
      const page=messages.slice(-20)
      const anchor=earlier.nextElementSibling
      const top=anchor?.getBoundingClientRect().top
      const fragment=document.createDocumentFragment()
      for(const m of page){
        const line=append(fragment,'p',(m.role==='user'?'客户 · ':'客服 · ')+m.content)
        if(m.run_id===t.run_id)line.className='related'
      }
      earlier.after(fragment)
      earlier.hidden=messages.length<=20
      before=page[0]?.id
      if(anchor)log.scrollTop+=anchor.getBoundingClientRect().top-top
      else log.scrollTop=log.scrollHeight
    }catch(e){error(e)}
    finally{earlier.disabled=false}
  }
  earlier.onclick=load
  history.ontoggle=()=>{if(history.open&&!before&&!earlier.disabled)load()}
}
const drafts=new Map()
function ticket(t,notice=''){
  const a=append(list,'article','')
  a.dataset.id=t.ticket_id
  a.dataset.version=t.version
  const header=append(a,'h3',t.kind==='crisis'?'危机干预':t.kind==='dispute'?'交易核查':t.kind==='service'?'业务办理':'人工服务')
  append(header,'span','P'+t.priority+' · '+statusNames[t.status],t.priority===1?'urgent':'')
  append(a,'small',t.ticket_id+' · '+new Date(t.created_at).toLocaleString('zh-CN',{hour12:false})+' · 版本 '+t.version)
  if(notice)append(a,'p',notice,'notice').setAttribute('role','alert')
  append(a,'p',t.summary||'仅显示工单状态，当前无权查看客户内容。','ticket-summary')
  if(t.revision_note){
    append(a,'p','修订意见 · '+t.revision_note,'ticket-revision')
    if(t.revised_by)append(a,'small','第 '+t.revision_count+' 次修订 · '+t.revised_by,'ticket-revision')
  }
  if(t.conv_id&&identity.permissions.includes('history'))transcript(a,t)
  const pending=t.status==='pending'
  const mine=t.assignee===identity.name
  const available=pending&&(!t.assignee||mine)
  const owner=append(a,'div','','owner')
  if(!pending)owner.textContent='处理坐席 · '+t.resolver
  else if(t.assignee){
    const end=new Date(t.lease_until).toLocaleTimeString('zh-CN',{hour12:false})
    owner.textContent=(mine?'我已领取':t.assignee+' 已领取')+' · '+end+' 到期'
    a.dataset.until=t.lease_until
  }else owner.textContent=identity.permissions.includes('claim')?'未领取 · 可领取 5 分钟':'未领取'
  const canWrite=identity.permissions.some(p=>['revise','accept','reject'].includes(p))
  if(!canWrite&&!identity.permissions.includes('claim')&&!mine)return a
  if(!available&&!drafts.has(t.ticket_id))return a
  const note=append(a,'input','')
  note.hidden=!canWrite
  note.placeholder='填写处理意见（修订时必填）'
  note.setAttribute('aria-label','处理意见')
  note.value=drafts.get(t.ticket_id)||''
  note.oninput=()=>note.value?drafts.set(t.ticket_id,note.value):drafts.delete(t.ticket_id)
  if(!available){
    note.readOnly=true
    append(a,'small','草稿未提交，可复制留存。')
    return a
  }
  const actions=[['revise','提交修订'],['accept','接管'],['reject','关闭误报']]
  actions.push(['claim',mine?'续期 5 分钟':'领取 5 分钟'])
  if(mine)actions.push(['release','释放'])
  for(const [decision,label] of actions){
    if(!identity.permissions.includes(decision))continue
    if(['dispute','service'].includes(t.kind)&&decision==='accept'&&!identity.permissions.includes('history'))continue
    const btn=append(a,'button',label)
    btn.dataset.action=decision
    btn.onclick=async()=>{
      if(decision==='revise'&&!note.value.trim())return error(Error('请填写修订意见'))
      if(!confirm('确认'+label+'工单 '+t.ticket_id+'？'))return
      const buttons=a.querySelectorAll(':scope > button')
      buttons.forEach(el=>el.disabled=true)
      note.readOnly=true
      try{
        const lease=['claim','release'].includes(decision)
        await api('/handoffs/'+t.ticket_id+'/resolve',{decision,version:t.version,note:lease?'':note.value.trim()})
        if(!lease)drafts.delete(t.ticket_id)
        if(['dispute','service'].includes(t.kind)&&decision==='accept'&&!tabs[5].hidden)tabs[5].click()
        await queue()
      }catch(e){
        if(e.status===409&&e.current&&a.isConnected){
          const hint=drafts.has(t.ticket_id)?'草稿已保留，请核对后再提交。':'请核对最新状态。'
          a.replaceWith(ticket(e.current,'工单已更新。'+hint))
        }else error(e)
      }finally{buttons.forEach(el=>el.disabled=false);note.readOnly=false}
    }
  }
  return a
}
// Compare the loaded window without replacing focused controls or open history.
let polling=false
async function checkQueue(){
  if(!key||polling||pages[1].hidden||document.hidden||!activeFilters||!$('#updates').hidden)return
  const id=generation
  polling=true
  try{
    const cards=[...list.querySelectorAll('[data-id]')]
    for(let i=0;i<Math.max(cards.length,1);i+=100){
      const batch=cards.slice(i,i+100)
      const limit=batch.length+(i+100>=cards.length?1:0)
      const params=new URLSearchParams({...activeFilters,offset:i,limit})
      const {items}=await api('/handoffs?'+params)
      if(id!==generation)return
      // A lease change may revoke history access while a local draft is open.
      const fresh=new Map(items.map(t=>[t.ticket_id,t]))
      for(const card of batch){
        if(fresh.get(card.dataset.id)?.conv_id)continue
        card.querySelectorAll('details,.ticket-revision').forEach(el=>el.remove())
        card.querySelector('.ticket-summary').textContent='仅显示工单状态，当前无权查看客户内容。'
      }
      const changed=batch.some((card,j)=>{
        const t=items[j]
        return !t||t.ticket_id!==card.dataset.id||String(t.version)!==card.dataset.version||
          (t.lease_until||'')!==(card.dataset.until||'')
      })
      if(changed||(i+100>=cards.length&&((items.length>batch.length)===$('#more').hidden))){
        $('#updates').hidden=false
        return
      }
    }
  }catch(e){
    if(id===generation)error(e)
  }finally{polling=false}
}
setInterval(checkQueue,10000)
window.addEventListener('focus',checkQueue)
bind('#updates',()=>queue())
async function queue(more=false){
  const id=++generation
  $('#updates').hidden=true
  if(!more){
    activeFilters={status:filter.value,q:term.value.trim()}
    nextPage=0
    list.replaceChildren()
  }
  $('#more').hidden=true
  const params=new URLSearchParams({...activeFilters,limit:11,offset:nextPage})
  const {items}=await api('/handoffs?'+params)
  if(id!==generation)return
  if(more&&items.some(t=>list.querySelector('[data-id="'+CSS.escape(t.ticket_id)+'"]'))){
    $('#updates').hidden=false
    return
  }
  if(!items.length&&!more)append(list,'article',activeFilters.q?'没有匹配工单，请更换关键词或重置筛选':activeFilters.status==='pending'?'暂无待处理工单':'暂无工单')
  items.slice(0,10).forEach(item=>ticket(item))
  nextPage+=Math.min(items.length,10)
  $('#more').hidden=items.length<=10
}
filter.onchange=()=>queue().catch(error)
bind('#filters',()=>queue())
bind('#refresh',()=>queue())
bind('#more',()=>queue(true))
bind('#clear',()=>{$('#filters').reset();return queue()})
async function stats(){
  $('#count').textContent=(await api('/knowledge/stats')).total_chunks+' 个片段'
}
bind('#search',async form=>{
  const area=$('#results')
  area.replaceChildren()
  const {results}=await api('/search?query='+encodeURIComponent(form.elements[0].value),{})
  if(!results?.length)append(area,'p','未找到相关内容')
  for(const r of results||[]){
    append(area,'h4',r.title)
    append(area,'p',r.content)
  }
})
for(const action of ['add','upload'])bind('#'+action,async form=>{
  $('output').textContent=''
  const [title,content]=form.elements
  const body=action==='add'?{documents:[{title:title.value,content:content.value}]}:new FormData()
  if(action==='upload')body.append('file',title.files[0])
  $('output').textContent=(await api('/knowledge/'+action,body)).message
  form.reset()
  await stats()
})
bind('#run',async()=>{
  if(!offline&&!confirm('在线评测可能产生模型费用，继续吗？'))return
  const area=$('#report')
  area.replaceChildren()
  const r=await api('/eval/run',{})
  const intent=r.results.find(x=>x.test_id==='intent_recognition')
  if(intent){
    append(area,'h2','意图命中 '+intent.metadata.correct+' / '+intent.metadata.total)
    append(area,'p',intent.detail)
    for(const c of intent.metadata.cases.filter(c=>c.predicted!==c.expected))
      append(area,'p',c.message+' · 预期 '+c.expected+'，识别为 '+c.predicted)
  }
  if(r.conversations){
    const v=r.conversations
    append(area,'h2','连续对话核验 '+v.passed+' / '+v.total+' 轮')
    append(area,'p','按场景、引用、事实、禁用信息和升级逐轮检查。')
    for(const row of v.rows.filter(row=>row.failed.length))
      details(area,row.path+' · 第 '+row.turn+' 轮 · '+row.failed.join('、'),row)
    details(area,'查看分轮答复与依据',v.rows)
  }
  if(r.business){
    const b=r.business
    append(area,'h2','业务答复核验 '+b.passed+' / '+b.checks.length)
    append(area,'p','原话检索 · 首位 '+b.top1+'/'+b.retrieval.length+' · 前三 '+b.top3+'/'+b.retrieval.length)
    append(area,'p','分别核对场景、升级、引用、关键事实和禁用表述。固定样本不代表真实客户准确率。')
    details(area,'查看原话检索排名',b.retrieval)
    for(const c of b.checks.filter(c=>c.failed.length))details(area,'未通过 · '+c.question,c)
    details(area,'查看业务样本与检查结果',b.checks)
  }
  const turns=r.results.filter(x=>x!==intent)
  append(area,'h3','对话通过 '+turns.filter(t=>t.passed).length+' / '+turns.length+' 轮')
  for(const t of turns.sort((a,b)=>a.passed-b.passed))details(area,(t.passed?'通过 · ':'失败 · ')+t.detail,t)
  details(area,'评分、回归与建议',{评分:r.avg_scores,回归:r.regressions,建议:r.recommendations})
})
let auditRequest=0
async function auditView(){
  const id=++auditRequest
  const params=new URLSearchParams({actor:$('#auditFilter input').value.trim(),action:$('#auditFilter select').value,limit:20})
  const {items}=await api('/audit?'+params)
  if(id!==auditRequest)return
  const area=$('#auditRows')
  area.replaceChildren()
  if(!items.length)append(area,'p','当前租户没有匹配的操作记录')
  const labels=Object.fromEntries([...$('#auditFilter select').options].map(o=>[o.value,o.textContent]))
  Object.assign(labels,{'handoff.list':'查看队列','handoff.read':'查看工单','audit.read':'查询审计',
    'operation.write':'业务请求','request.failed':'请求失败','handoff.created':'创建工单','chat.turn':'对话'})
  for(const item of items){
    const row=append(area,'div','','auditRow')
    append(row,'b',item.actor||item.user_id||'系统')
    const label=labels[item.action]||item.action
    const code=item.details.status
    append(row,'span',label+(code?' · '+code:''),code>=400?'warning':'')
    append(row,'small',item.resource_id||item.details.route||item.resource_type)
    append(row,'small',new Date(item.ts).toLocaleString('zh-CN',{hour12:false}))
  }
}
bind('#auditFilter',auditView)
async function statusView(){
  await auditView()
  const [m,s]=await Promise.all([api('/monitor'),api('/skills')])
  const a=$('#status')
  a.replaceChildren()
  append(a,'h3',m.active_alerts.length+' 条告警 · '+s.count+' 项技能')
  for(const skill of s.skills)details(a,skill.name+' · '+skill.description,skill)
  details(a,'坐席、工具与告警',m)
}
bind('#reload',async()=>{await api('/skills/reload',{});await statusView()})
