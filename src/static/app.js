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
let token = sessionStorage.getItem('token'), snapshot, historyMode = false, busy = false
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
function logout() {
  token = snapshot = null
  sessionStorage.removeItem('token')
  dialog.close()
  $('login').hidden = false
  $('session').hidden = $('console').hidden = true
  $('rows').replaceChildren()
  $('error').hidden = true
}
async function send(action,key) {
  if (busy || !token) return
  busy = true
  $('logout').disabled = true
  $('create').querySelector('.primary').disabled = true
  $('feedback').textContent = ''
  $('error').hidden = true
  const headers = {Authorization:'Bearer '+token,'Content-Type':'application/json'}
  async function request(url, options={}) {
    const r = await fetch(url,{headers,signal:AbortSignal.timeout(25000),...options})
    if (r.status===401) logout()
    if (!r.ok) throw new Error(({400:'请填写有效的微博 UID 或链接',401:'管理令牌无效',
      409:'目标已存在或状态已改变',503:'监控服务正在初始化'})[r.status] || '请求失败，请重试')
    return r.json()
  }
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
    sessionStorage.setItem('token',token)
    $('token').value = ''
    $('login').hidden = true
    $('session').hidden = $('console').hidden = false
    $('sync').textContent = snapshot.ready ? '已同步 '+date(Date.now()/1000) : '初始化中'
  } catch(e) {
    const message = dialog.open ? $('feedback') : $('error')
    if (snapshot) $('sync').textContent = '同步失败'
    message.hidden = false
    message.textContent = e instanceof TypeError ? '连接失败，请检查服务和令牌' : e.message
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
$('login').onsubmit = e => { e.preventDefault(); token = $('token').value.trim(); send() }
$('logout').onclick = logout
$('add').onclick = () => { $('feedback').textContent=''; dialog.showModal(); $('raw').focus() }
$('close').onclick = () => dialog.close()
$('create').onsubmit = e => { e.preventDefault(); send('add',$('raw').value) }
$('history').onclick = () => switchTab(true)
$('targets').onclick = () => switchTab(false)
$('query').oninput = render
send()
setInterval(()=>{ if (snapshot && !dialog.open && !document.hidden) send() },5000)
