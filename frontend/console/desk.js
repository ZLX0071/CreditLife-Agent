'use strict'
const ledger=$('#ledger')
const money=cents=>'¥'+(cents/100).toFixed(2)
let refreshId=0, deskTopic='dispute', deskConversation=''
function openDesk(topic,conv){
  deskTopic=topic
  ledger.replaceChildren()
  deskConversation=conv
  tabs[5].click()
}
function control(box,title,run,primary=false,validate=null){
  const b=append(box,'button',title,primary?'primary':'')
  b.onclick=async()=>{
    const fields=validate?[...box.querySelectorAll('select,input,textarea')].filter(el=>!el.disabled):[]
    fields.forEach(el=>el.disabled=true)
    b.disabled=true
    $('#error').hidden=true
    try{await run()}catch(e){error(e)}finally{
      fields.forEach(el=>el.disabled=false)
      if(validate)validate()
      else b.disabled=false
    }
  }
  return b
}
function field(box,title,value='',length=500){
  const el=append(append(box,'label',title),'textarea','')
  el.maxLength=length
  el.value=value
  return el
}
function choices(box,title,items){
  const el=append(box,'select','')
  el.setAttribute('aria-label',title)
  for(const [key,title] of items)append(el,'option',title).value=key
  return el
}
function source(box,doc,title='核查依据'){
  if(!doc)return append(box,'p','缺少唯一有效依据，请交由人工复核。','caution')
  const d=append(box,'details','')
  append(d,'summary',title+' · '+doc.title+' v'+doc.revision)
  append(d,'p',doc.text)
  append(d,'small',doc.product+' · '+doc.start+' 至 '+doc.end+' · 模拟规则')
}
async function changeDesk(action,values){
  await api('/desk',{action,...values})
  await loadDesk()
}
function statement(box,data){
  const a=append(box,'article','','statement')
  const month=choices(a,'账单月份',[[0,'本月'],[1,'上月']])
  const total=append(a,'h2','')
  const lines=append(a,'div','')
  const actions=append(a,'div','')
  month.onchange=()=>{
    const rows=data.bills[month.value]
    total.textContent='已入账　'+money(rows.reduce((n,r)=>n+(r[3]==='已入账'?r[2]:0),0))
    lines.replaceChildren()
    for(const [merchant,time,cents,status] of rows){
      const row=append(lines,'div','','trade')
      append(append(row,'span',merchant),'small',time)
      append(row,'span',status,status==='预授权'?'caution':'')
      append(row,'b',money(cents))
    }
    actions.hidden=month.value!=='0'
  }
  month.onchange()
  source(actions,data.policy)
  if(!data.cases.length){
    if(data.selfConfirmed)append(actions,'p','已确认自助解决，仍可申请核查。')
    else control(actions,'已看懂，自助解决',()=>changeDesk('self',{confirmed:true}))
    const note=field(actions,'争议说明（选填，仅模拟小票信息）')
    const check=append(actions,'label','我已核对两条记录，申请人工核查')
    const tick=document.createElement('input')
    tick.type='checkbox'
    check.prepend(tick)
    const send=control(actions,'提交模拟申请',()=>changeDesk('submit',{
      text:note.value,confirmed:tick.checked,conversation:deskConversation}),true,validate)
    function validate(){send.disabled=!tick.checked}
    tick.onchange=validate
    note.oninput=()=>{tick.checked=false;validate()}
    validate()
  }
  const plan=append(box,'article','')
  append(plan,'h3','本月分期试算')
  const n=choices(plan,'分期期数',[3,6,12].map(i=>[i,i+' 期']))
  const output=append(plan,'p','')
  function show(q){
    output.textContent='每期按本金 0.5% 计费 · 总费用 '+money(q.fee)+' · 合计 '+money(q.total)+'\n各期应还　'+q.payments.map(money).join(' / ')
  }
  show(data.quote)
  n.onchange=async()=>{
    try{
      const q=(await api('/desk?periods='+n.value)).quote
      if(+n.value===q.periods)show(q)
    }catch(e){error(e)}
  }
  if(data.reminder)append(plan,'p','站内提醒 · 本月模拟账单待还 ¥328.00','caution')
  control(plan,data.reminder?'关闭站内提醒':'开启站内提醒',()=>changeDesk('remind',{confirmed:!data.reminder,version:data.prefsVersion}))

}
function service(box,r,data){
  const a=append(box,'article','')
  const label={pending:'等待接管',rejected:'已关闭',processing:'处理中',waiting:'等待补充',resolved:'待客户确认',confirmed:'已确认'}
  const guide=data.guides[r.topic]
  const policy=guide?guide.policy:data.policy
  if(guide)append(a,'small',guide.label)
  append(a,'h3',label[r.state]+'　'+r.ticket)
  append(a,'p',r.facts)
  source(a,r.source,'提交时依据')
  if(r.answerSource)source(a,r.answerSource,'最近答复依据')
  for(const m of r.messages){
    const line=append(a,'div','','entry')
    append(line,'small',m.by+' · '+new Date(m.at).toLocaleString('zh-CN')+(m.revision?' · 依据 v'+m.revision:''))
    append(line,'div',m.text)
  }
  const base={ticket:r.ticket,version:r.version}
  if(identity.role==='admin'){
    append(a,'h3',r.risk+' · '+(r.review?.result||'待复核'),'caution')
    if(r.review)append(a,'p',r.review.by+' · '+r.review.note)
    const note=field(a,'质检意见')
    control(a,'确认风险',()=>changeDesk('flag',{...base,text:note.value}))
    control(a,'标为误报',()=>changeDesk('dismiss',{...base,text:note.value}))
    if(!r.mine)return
  }
  if(identity.role==='customer'){
    if(r.state==='waiting'){
      const el=field(a,'补充说明，请勿提供个人信息')
      let tick
      if(r.missing){
        const label=append(a,'label','已补齐模拟材料 · '+r.missing)
        tick=document.createElement('input')
        tick.type='checkbox'
        label.prepend(tick)
      }
      control(a,'发送补充',()=>changeDesk('supplement',{...base,text:el.value,confirmed:!!tick?.checked}),true)
    }
    if(r.state==='resolved'){
      const score=choices(a,'服务评分',[[0,'选择评分'],...[5,4,3,2,1].map(n=>[n,n+' 星'])])
      control(a,'确认解决',()=>changeDesk('confirm',{...base,rating:+score.value}),true)
      const more=append(a,'details','')
      append(more,'summary','仍未解决？继续跟进')
      const reason=field(more,'请说明仍需核查的问题')
      control(more,'退回坐席',()=>changeDesk('reopen',{...base,text:reason.value}))
    }
  }else if(r.state==='processing'){
    append(a,'h3','坐席助手 · '+r.risk)
    if(['危机','疑似欺诈'].includes(r.risk))append(a,'p','高风险，请优先交由专项人员核实，勿直接套用账单话术。','caution')
    const summary=field(a,'交接摘要（内部）',r.summary,300)
    source(a,policy,'当前依据')
    if(!policy)return
    const reply=field(a,'对客回复',['危机','疑似欺诈'].includes(r.risk)?'':policy.text)
    append(a,'p',guide?.hint||'待核对小票与支付次数。请勿承诺退款或索取验证码。','caution')
    const send=action=>changeDesk(action,{...base,summary:summary.value,text:reply.value,revision:policy.revision})
    control(a,'要求补充',()=>send('request'))
    if(r.missing)append(a,'p','待补齐模拟材料 · '+r.missing+'，补齐后方可结单。','caution')
    else control(a,'回复并标记解决',()=>send('resolve'),true)
  }
}
async function loadDesk(){
  const id=++refreshId
  ledger.inert=true
  ledger.setAttribute('aria-busy','true')
  let data
  try{data=await api('/desk')}
  finally{
    if(id===refreshId){
      ledger.inert=false
      ledger.removeAttribute('aria-busy')
    }
  }
  if(id!==refreshId)return
  $('#desk h1').textContent=tabs[5].textContent
  ledger.replaceChildren()
  append(ledger,'p','虚构数据 · 不会产生真实扣款、退款或外部通知')
  drawDesk(data)
}
function drawDesk(data){
  ledger.querySelector('.topics')?.remove()
  ledger.querySelector('.book')?.remove()
  const customer=identity.role==='customer'
  const nav=append(ledger,'div','','topics')
  if(customer){
    for(const [topic,label] of [['dispute','交易核查'],...Object.entries(data.guides).map(([k,v])=>[k,v.label])]){
      const btn=control(nav,label,()=>{
        if(deskTopic===topic)return
        deskTopic=topic
        deskConversation=''
        drawDesk(data)
      })
      btn.setAttribute('aria-pressed',String(topic===deskTopic))
    }
  }
  const cols=append(ledger,'div','','book')
  const left=append(cols,'div',''),right=append(cols,'div','')
  if(customer){
    const selected={...data,cases:data.cases.filter(r=>r.topic===deskTopic)}
    if(deskTopic==='dispute')statement(left,selected)
    else application(left,selected)
    if(!selected.cases.length)append(append(right,'article',''),'p','暂无申请。提交后可在这里查看进度。')
    selected.cases.forEach(r=>service(right,r,selected))
    return
  }
  const list=left
  if(!data.cases.length)append(append(list,'article',''),'p','暂无跟进记录，请先在人工工单中接管业务。')
  if(data.report){
    reportView(right,data.report)
    const filter=choices(list,'风险筛选',[['','全部风险'],...Object.keys(data.report['风险分布']).map(k=>[k,k])])
    const records=append(list,'div','')
    filter.onchange=()=>{
      records.replaceChildren()
      data.cases.filter(r=>!filter.value||filter.value===r.risk).forEach(r=>service(records,r,data))
    }
    filter.onchange()
  }else data.cases.forEach(r=>service(list,r,data))
  const disputes=data.cases.filter(r=>r.topic==='dispute')
  if(data.drafts&&(disputes.length||data.drafts.length))learningView(right,{...data,cases:disputes})
  if(!data.report&&!disputes.length)cols.classList.add('worklist')
}
bind('#syncDesk',loadDesk)
function reportView(box,report){
  const a=append(box,'article','')
  append(a,'h3','PoC 验收报告')
  for(const [key,v] of Object.entries(report)){
    if(typeof v==='string'){append(a,'p',v);continue}
    const row=append(a,'div','','measure')
    append(row,'span',key)
    let shown=v??'—'
    if(v&&typeof v==='object'){
      if('percent' in v)shown=(v.percent===null?'—':v.percent+'%')+'　'+v.count+'/'+v.denominator
      else if('seconds' in v)shown=(v.seconds===null?'—':v.seconds+' 秒')+'　'+v.samples+' 笔'
      else shown=Object.entries(v).map(([k,n])=>k+' '+n).join(' · ')||'—'
    }
    append(row,'b',shown)
  }
  control(a,'导出脱敏报告',()=>{
    const link=document.createElement('a')
    link.download='creditlife-poc.json'
    link.href=URL.createObjectURL(new Blob([json({generated:new Date(),report})],{type:'application/json'}))
    link.click()
    setTimeout(()=>URL.revokeObjectURL(link.href),5000)
  },true)
}
function learningView(box,data){
  const a=append(box,'article','')
  append(a,'h3','知识改进 · 交易核查')
  const gaps=Object.entries(data.gaps).map(([k,n])=>k+' '+n+' 笔')
  append(a,'p','未确认或低分（≤3 星，排除已关闭） · '+(gaps.join(' / ')||'暂无'))
  source(a,data.policy,'生效版本')
  if(identity.role==='agent'&&identity.permissions.includes('revise')&&data.cases.length&&data.policy){
    const ticket=choices(a,'关联工单',data.cases.map(r=>[r.ticket,r.ticket+' · '+r.risk]))
    const el=field(a,'知识草案（保留核查依据，写明如何申请人工核查）',data.policy.text)
    control(a,'提交主管审核',()=>changeDesk('propose',{ticket:ticket.value,text:el.value,revision:data.policy.revision}))
  }
  for(const d of data.drafts){
    const block=append(a,'div','','entry')
    append(block,'h3',d.status+' · '+d.author)
    source(block,d.base,'修改前')
    append(block,'p',d.text)
    for(const [k,v] of Object.entries(d.after)){
      append(block,'div',k+'　'+(d.before[k]?'通过':'未过')+' → '+(v?'通过':'未过'),v?'':'caution')
    }
    append(block,'small','固定文本规则回放，仍需人工核对语义。'+(d.note||''))
    if(identity.role==='admin'&&d.status==='待审核'){
      const note=field(block,'审核意见')
      const decide=action=>changeDesk(action,{proposal:d.id,version:d.version,text:note.value})
      control(block,'驳回',()=>decide('decline'))
      control(block,'发布模拟规则',()=>{
        if(confirm('确认在本租户模拟业务中启用此版本？'))return decide('publish')
      },true).disabled=!Object.values(d.after).every(Boolean)||data.policy?.revision!==d.base.revision
    }
  }
}
function application(box,data){
  const topic=deskTopic, guide=data.guides[topic]
  const a=append(box,'article','','application')
  append(a,'h2',guide.label)
  append(a,'p',guide.policy?.text||'规则不可用，需人工核实。')
  source(a,guide.policy,'查看依据')
  if(data.cases.length)return
  control(a,'带着示例去咨询',()=>{
    tabs[0].click()
    input.value=guide.sample
    input.focus()
  })
  function pick([label,items]){
    const parent=append(a,'label',label)
    return choices(parent,label,[['','请选择'],...items.map(i=>[i,topic==='installment'?i+' 期':i])])
  }
  const option=pick(guide.field)
  const extra=guide.extra?pick(guide.extra):null
  let capacity,valid=true
  if(topic==='overdue'){
    capacity=append(append(a,'label','每月可负担金额（模拟，元）'),'input','')
    Object.assign(capacity,{type:'number',min:'1',max:'10000',required:true})
  }
  const preview=append(a,'p','','estimate')
  const note=field(a,'补充说明（选填，请勿填写敏感信息）')
  const check=append(a,'label','我已核对上述模拟信息')
  const tick=document.createElement('input')
  tick.type='checkbox'
  check.prepend(tick)
  const send=control(a,'提交模拟申请',()=>changeDesk('submit',{
    topic,option:option.value,extra:extra?.value||'',capacity:Number(capacity?.value||0),
    text:note.value,conversation:deskConversation,confirmed:tick.checked
  }),true,validate)
  function validate(){
    send.disabled=!tick.checked||!option.value||(extra&&!extra.value)||(capacity&&!capacity.checkValidity())||!valid
  }
  tick.onchange=validate
  if(extra)extra.onchange=()=>{tick.checked=false;validate()}
  if(capacity)capacity.oninput=()=>{tick.checked=false;validate()}
  note.oninput=()=>{tick.checked=false;validate()}
  option.onchange=async()=>{
    tick.checked=false
    validate()
    if(topic!=='installment')return
    valid=false
    validate()
    const selected=option.value
    preview.textContent=''
    if(!selected)return
    try{
      const q=(await api('/desk?periods='+selected)).quote
      if(selected!==option.value)return
      preview.textContent='总费用 '+money(q.fee)+' · 合计 '+money(q.total)
      const schedule=append(preview,'span','','payments')
      q.payments.forEach((p,i)=>append(schedule,'span','第 '+(i+1)+' 期　'+money(p)))
      valid=true
      tick.checked=false
      validate()
    }catch(e){error(e)}
  }
  validate()
}
