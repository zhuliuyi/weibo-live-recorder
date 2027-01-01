const $ = id => document.getElementById(id)
const dialog = document.querySelector('dialog')
const states = {
  waiting:'待检测', paused:'已暂停', live:'直播中', offline:'未开播', auth_expired:'登录失效',
  error:'检测异常', downloaded:'回放已下载', recorded_url:'已存地址', failed:'下载失败',
  not_found:'未找到回放', pending:'待处理'
}
const icons = [
  'M3 4h18v13H3z M8 21h8 M12 17v4',
  'M5 5Q-1 12 5 19 M19 5q6 7 0 14 M8 8q-4 4 0 8 M16 8q4 4 0 8 M12 11a1 1 0 1 0 .01 0',
  'M12 2a10 10 0 1 0 .01 0 M12 8a4 4 0 1 0 .01 0',
  'M12 3 1 21h22z M12 10v4 M12 17v.2'
]
let setup = false, snapshot, historyMode = false, busy = false
function node(tag, text, cls='') {
  const n = document.createElement(tag)
  n.textContent = text
  n.className = cls
  return n
}
function row(...cells) {
  const r = node('div','','row')
  for (const value of cells) {
    const cell = node('div','')
    cell.append(value || '—')
    r.append(cell)
  }
  $('rows').append(r)
  return r
}
function date(ts, full=false) {
  const d = new Date(ts * 1000)
  return !ts ? '—' : full ? d.toLocaleString('zh-CN',{hour12:false}) : d.toLocaleTimeString('zh-CN',{hour12:false})
}
function render() {
  const {targets, history, ready, quality, protocol, record, replay} = snapshot
  showAccount(snapshot.account)
  $('add').disabled = !ready || busy
  $('settings').textContent = '首选画质 ' + quality + ' · ' + protocol.toUpperCase() +
    '　直播录制 ' + (record?'开启':'关闭') + '　回放下载 ' + (replay?'开启':'关闭') + '　每 5 秒刷新'
  const counts = [targets.length, targets.filter(t=>t.active).length, targets.filter(t=>t.recording).length,
    targets.filter(t=>t.exhausted || ['error','auth_expired'].includes(t.state)).length]
  $('stats').replaceChildren(...['监控目标','直播中','录制中','异常目标'].map((label,i)=>{
    const card = node('article',label)
    const svg = document.createElementNS('http://www.w3.org/2000/svg','svg')
    svg.setAttribute('viewBox','0 0 24 24')
    const path = document.createElementNS(svg.namespaceURI,'path')
    path.setAttribute('d',icons[i])
    svg.append(path)
    card.append(svg,node('b',counts[i]))
    return card
  }))
  $('rows').replaceChildren()
  const q = $('query').value.trim().toLowerCase()
  const headers = historyMode ? ['主播','回放状态','直播标题','开播时间','直播 ID'] :
    ['监控目标','状态','当前标题','上次检测','操作']
  row(...headers).classList.add('head')
  for (const t of historyMode ? history : targets) {
    if (![t.name,t.nickname,t.title,t.key,t.live_id].some(x=>String(x||'').toLowerCase().includes(q))) continue
    const state = t.replay_status || t.state
    const color = ['error','auth_expired','failed','not_found'].includes(state)||t.exhausted ? 'warn' :
      ['live','downloaded','recorded_url'].includes(state)?'good':'idle'
    const badge = node('span',states[state]||state,'badge '+color)
    if (historyMode) {
      row(t.nickname,badge,t.title,date(t.start_time,true),t.live_id)
      continue
    }
    const name = node('b',t.name)
    name.append(node('sub',t.key))
    const actions = node('div','')
    function button(label, action) {
      const b = node('button',label)
      b.disabled = !ready || busy
      b.onclick = () => {
        if (action==='remove' && !confirm('移除该目标？历史记录与文件将保留。')) return
        if (action==='pause' && t.active && !confirm('暂停将结束当前分段，暂停期间不会追踪下播。继续吗？')) return
        send(action,t.key)
      }
      actions.append(b)
    }
    if (state==='paused') {
      button('恢复','resume')
      if (!t.configured) button('移除','remove')
    } else button('暂停','pause')
    const status = node('div','')
    status.append(badge)
    if (t.recording) status.append(node('span','● 录制中','badge rec'))
    else if (t.exhausted) status.append(node('sub','重启次数已用尽'))
    else if (t.active && record) status.append(node('sub','等待录制'))
    row(name,status,t.title,date(t.checked),actions)
  }
  if ($('rows').childElementCount===1)
    $('rows').append(node('div',q?'未找到匹配项':historyMode?'暂无直播记录':'暂无监控目标，点击「添加目标」开始监控','empty'))
}
function locked(first) {
  setup = first
  snapshot = null
  document.querySelectorAll('dialog[open]').forEach(d=>d.close())
  $('session').hidden = $('console').hidden = true
  $('rows').replaceChildren()
  $('login').hidden = false
  $('loginTitle').textContent = first ? '设置管理密码' : '登录管理台'
  $('hint').textContent = first ? '首次使用，请设置至少 8 位密码。登录后即可绑定微博。' : '登录状态保留 30 天。'
  $('password').autocomplete = first ? 'new-password' : 'current-password'
  $('repeat').hidden = !first
  $('confirmPassword').required = first
  $('submitLogin').textContent = first ? '设置密码并进入' : '登录'
}
async function request(url, options={}) {
  const headers = {'X-Recorder':'1','Content-Type':'application/json'}
  const r = await fetch(url,{headers,signal:AbortSignal.timeout(40000),...options})
  if (r.status===401) locked(false)
  if (!r.ok && url.startsWith('/api/account/') && r.headers.get('Content-Type')?.includes('application/json')) {
    const failure = await r.json()
    throw new Error(failure.message || '微博登录失败，请重试')
  }
  if (!r.ok) throw new Error(({400:'输入内容格式有误，请检查后重试',401:'登录已过期，请重新登录',
    403:'管理密码不正确',409:'状态已改变，请刷新页面',413:'输入内容过长',422:'微博登录已失效，请重新获取 Cookie',
    429:'尝试过于频繁，请稍后再试',502:'暂时无法验证微博账号，请检查网络或 Cookie',503:'监控服务正在初始化'})[r.status] || '请求失败，请重试')
  return r.json()
}
const post = (url,body={})=>request(url,{method:'POST',body:JSON.stringify(body)})
function error(e) {
  $('error').hidden = false
  $('error').textContent = e.message
}
async function send(action,key) {
  if (busy) return
  busy = true
  $('logout').disabled = true
  $('create').querySelector('.primary').disabled = true
  $('feedback').textContent = ''
  $('error').hidden = true
  try {
    if (action) {
      await request('/api/targets',{method:'POST',body:JSON.stringify({action,key})})
      if (action==='add') {
        dialog.close()
        $('query').value = $('raw').value = ''
        switchTab(false)
      }
    }
    snapshot = await request('/api/status')
    $('login').reset()
    $('login').hidden = true
    $('session').hidden = $('console').hidden = false
    $('sync').textContent = snapshot.ready ? '已同步 '+date(Date.now()/1000) : '初始化中'
  } catch(e) {
    const message = dialog.open ? $('feedback') : $('error')
    if (snapshot) $('sync').textContent = '同步失败'
    message.hidden = false
    message.textContent = e instanceof TypeError ? '连接失败，请检查服务' : e.message
  } finally {
    busy = false
    $('logout').disabled = false
    $('create').querySelector('.primary').disabled = false
    if (snapshot) render()
  }
}
function switchTab(history) {
  historyMode = history
  $('history').setAttribute('aria-pressed',history)
  $('targets').setAttribute('aria-pressed',!history)
  render()
}
$('login').onsubmit = async e => {
  e.preventDefault()
  $('submitLogin').disabled = true
  try {
    const password = $('password').value
    if (setup && password !== $('confirmPassword').value) throw new Error('两次输入的密码不一致')
    await post('/api/auth/'+(setup?'setup':'login'),{password})
    await send()
  } catch(e) { error(e) }
  finally { $('submitLogin').disabled = false }
}
$('logout').onclick = async () => {
  try { await post('/api/auth/logout'); location.reload() } catch(e) { error(e) }
}
$('passwordBtn').onclick = ()=>{ $('pwError').textContent=''; $('passwordDialog').showModal() }
$('changePassword').onsubmit = async e=>{
  e.preventDefault()
  try {
    const password = $('next').value
    if (password !== $('again').value) throw new Error('两次输入的密码不一致')
    await post('/api/auth/change',{current:$('current').value,password})
    $('passwordDialog').close()
    alert('管理密码已更新')
  } catch(e) { $('pwError').textContent=e.message }
}
$('passwordDialog').onclose = ()=>$('changePassword').reset()
document.querySelectorAll('[data-close]').forEach(b=>b.onclick=()=>b.closest('dialog').close())
$('add').onclick = () => { $('feedback').textContent=''; dialog.showModal(); $('raw').focus() }
$('close').onclick = () => dialog.close()
$('create').onsubmit = e => { e.preventDefault(); send('add',$('raw').value) }
$('history').onclick = () => switchTab(true)
$('targets').onclick = () => switchTab(false)
$('query').oninput = render
const accountDialog = $('accountDialog')
const accountStates = {online:'已登录', guest:'访客模式 · 仅能监控公开直播', expired:'登录已失效，请重新登录',unknown:'登录信息已保存，等待验证'}
function showAccount(a) {
  const title = (a.name || '微博账号') + (a.uid ? ' · UID ' + a.uid : '')
  $('accountName').textContent = title
  $('accountInfo').textContent = accountStates[a.state]
  $('accountInfo').className = ['expired','unknown'].includes(a.state) ? 'warn' : ''
  $('identity').textContent = title+' · '+accountStates[a.state]+(a.detail ? '。'+a.detail : '')
  $('accountBtn').textContent = ['online','unknown'].includes(a.state)?'管理账号':'登录微博'
  $('controls').hidden = a.state==='guest'
  $('avatar').hidden = !a.avatar
  if (a.avatar && $('avatar').src!==a.avatar) $('avatar').src=a.avatar
  if (!a.avatar) $('avatar').removeAttribute('src')
}
let scanId = 0
const accountRequest = (action,data)=>post('/api/account/'+action,data)
function clearQR() {
  scanId++
  $('qr').hidden=true
  $('qr').removeAttribute('src')
  $('scanStatus').textContent=''
}
async function tab(scan) {
  clearQR()
  const id=scanId
  $('scanTab').setAttribute('aria-pressed',scan)
  $('cookieTab').setAttribute('aria-pressed',!scan)
  $('scanPanel').hidden=!scan
  $('cookiePanel').hidden=scan
  $('accountError').textContent=''
  try {
    if (!scan) return await accountRequest('cancel')
    $('cookiePanel').reset()
    $('scanStatus').textContent='正在获取二维码…'
    await accountRequest('scan')
    while (id===scanId) {
      await new Promise(resolve=>setTimeout(resolve,1800))
      if (id!==scanId) return
      const result=await accountRequest('qr-status')
      if (id!==scanId) return
      if (result.state==='done') {
        clearQR()
        await send()
        if (snapshot?.account.state==='unknown') await tab(false)
        else accountDialog.close()
        return
      }
      if (result.state==='waiting') {
        if ($('qr').hidden) $('qr').src='data:image/png;base64,'+result.image
        $('qr').hidden=false
        $('scanStatus').textContent='等待扫码确认'
      } else if (result.state==='checking') {
        $('qr').hidden=true
        $('scanStatus').textContent='正在验证微博账号…'
      } else if (result.state!=='loading') throw new Error(result.message || '扫码未完成，请重新获取二维码')
    }
  } catch(e) {
    if (id===scanId) { clearQR(); $('accountError').textContent=e.message }
  }
}
$('accountBtn').onclick=()=>{
  accountDialog.showModal()
  tab(['guest','expired'].includes(snapshot.account.state))
}
$('scanTab').onclick=$('refreshQR').onclick=()=>tab(true)
$('cookieTab').onclick=()=>tab(false)
accountDialog.onclose=()=>{
  clearQR()
  $('cookiePanel').reset()
  accountRequest('cancel').catch(()=>{})
}
async function updateAccount(action, data) {
  $('accountError').textContent=''
  $('accountDialog').querySelectorAll('button').forEach(b=>b.disabled=true)
  try {
    const profile=await accountRequest(action,data)
    if (!snapshot) return
    snapshot.account=profile
    showAccount(profile)
    if (action!=='check' && profile.state!=='unknown') accountDialog.close()
  } catch(e) { $('accountError').textContent=e.message }
  finally { $('accountDialog').querySelectorAll('button').forEach(b=>b.disabled=false) }
}
$('cookiePanel').onsubmit=e=>{
  e.preventDefault()
  updateAccount('cookie',{cookie:$('cookieValue').value})
  $('cookiePanel').reset()
}
$('checkAccount').onclick=()=>updateAccount('check')
$('signOut').onclick=()=>{
  if (confirm('清除录制台保存的微博登录信息并切换为访客模式？')) updateAccount('logout')
}
sessionStorage.removeItem('token')
request('/api/auth/state').then(s=>s.loggedIn?send():locked(s.setup)).catch(error)
setInterval(()=>{ if (snapshot && !document.querySelector('dialog[open]') && !document.hidden) send() },5000)
