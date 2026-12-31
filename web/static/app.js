'use strict'
const $ = sel => document.querySelector(sel)
const view = $('#view'), dialog = $('dialog')
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))
const icon = name => `<svg class="icon" aria-hidden="true"><use href="/static/icons.svg#${name}"/></svg>`
document.querySelectorAll('[data-i]').forEach(el => el.outerHTML = icon(el.dataset.i))
const quality = {PASS:'通过', CONSIDER_ACCEPTANCE:'考虑接受', FAIL:'未通过', UNCERTAIN:'待核实', UNRATED:'未评定', SKIPPED:'未评审'}
const hues = {PASS:'#12ad90', CONSIDER_ACCEPTANCE:'#6595ed', FAIL:'#fa7770', UNCERTAIN:'#f4b644', UNRATED:'#8996a8', SKIPPED:'#bac3ce'}
const states = {ready:'待评测', running:'评测中', done:'已完成', incomplete:'已结束，部分质检输出未采纳', partial:'部分运行出错', failed:'评测出错', interrupted:'已中断'}
const defaults = () => ({query:'', software:'', task:'', verdict:'', desc:true, page:1, metric:'issues'})
let filters = defaults(), data, toastTimer, timer, generation = 0, chartObserver, uploading
const selectedReports = new Set()
let downloading = 0
const pageSize = 10
const date = raw => new Date(raw).toISOString().slice(0,19).replace('T',' ')
const size = n => n >= 1048576 ? (n/1048576).toFixed(1)+' MB' : Math.ceil(n/1024)+' KB'
const count = row => row.Critical + row.Major + row.Minor
const label = task => task.split('::').pop().replace(/\/task$/, '').split('/').pop()
const method = r => (r.harness==='codex'?'Codex':'Claude Code')+' Agent Judge'
const badge = (state, manual=false) => `<span class="badge ${esc(state)}">${manual?'人工 · ':''}${esc(quality[state] || states[state] || state)}</span>`
const editButton = r => `<button class="link revise" data-decision="${r.id}">修改结论</button>`
function toast(text) {
  clearTimeout(toastTimer)
  $('#toast').textContent = text
  $('#toast').hidden = false
  toastTimer = setTimeout(() => $('#toast').hidden = true, 3200)
}
async function api(path, body, download=false) {
  const opts = body == null ? {} : {method:'POST', headers:{'X-Harbor':'1'}, body}
  const res = await fetch(path, opts)
  if (download && res.ok && res.headers.get('Content-Type') === 'application/zip') return res.blob()
  const result = await res.json().catch(() => null)
  if (download || !res.ok || !result) throw Object.assign(new Error(result?.error || '请求失败，请检查服务后重试'), {package:result?.package})
  return result
}
function titleBar(title, extra='') {
  return `<div class="titlebar"><h1>${title}</h1>${extra}<div class="actions">
    <button data-action="refresh" class="square" title="刷新数据" aria-label="刷新数据">${icon('refresh-cw')}</button>
    <button data-action="upload" class="primary">${icon('upload')}上传任务包</button></div></div>`
}
function renderReports() {
  const available = new Set(data.reports.map(r => r.id))
  for (const id of selectedReports) if (!available.has(id)) selectedReports.delete(id)
  const categories = new Map()
  for (const r of data.reports) categories.set(r.software, (categories.get(r.software) || 0) + 1)
  if (!categories.has(filters.software)) filters.software = ''
  const softwareOptions = [['',data.reports.length], ...[...categories].sort((a,b) => b[1]-a[1])]
  const softwareBar = `<div class="software-bar" role="group" aria-label="软件分类">
    ${softwareOptions.map(([s,n])=>`<button data-software="${esc(s)}" aria-pressed="${s===filters.software}">${esc(s || '全部软件')}<span>${n}</span></button>`).join('')}
  </div>`
  const tasks = [...new Set(data.reports.filter(r => !filters.software || r.software === filters.software).map(r => r.task))]
  if (!tasks.includes(filters.task)) filters.task = ''
  const names = new Map()
  for (const task of tasks) names.set(label(task), (names.get(label(task)) || 0) + 1)
  const taskOptions = tasks.map(t => [t,names.get(label(t)) > 1 ? label(t)+' · '+t : label(t)])
  const options = (pairs, value) => pairs.map(([v, t]) => `<option value="${esc(v)}" title="${esc(v)}" ${value === v ? 'selected':''}>${esc(t)}</option>`).join('')
  view.innerHTML = titleBar('评测报告',softwareBar) + `
    <section class="charts">
      <div class="card distribution"><h2>评测结论分布</h2><div id="donut"></div></div>
      <div class="card trend"><div class="row"><h2>评测趋势</h2>
        <div class="segment"><button data-metric="issues">问题数</button><button data-metric="coverage">至少部分覆盖率</button></div>
      </div><div id="plot"></div></div>
    </section>
    <section class="card list">
      <div class="toolbar"><h2>报告列表 <span id="total"></span></h2><div class="filters">
        <label class="field">${icon('search')}<input id="query" type="search" aria-label="搜索任务、问题或模型" value="${esc(filters.query)}" placeholder="搜索任务、问题或模型"></label>
        <label class="select"><select id="task" aria-label="任务筛选"><option value="">全部任务</option>${options(taskOptions,filters.task)}</select>${icon('chevron-down')}</label>
        <label class="select"><select id="verdict" aria-label="结论筛选"><option value="">全部结论</option>${options(Object.entries(quality),filters.verdict)}</select>${icon('chevron-down')}</label>
      </div></div>
      <div id="bulk-tools" hidden>
        <label class="pick"><input type="checkbox" id="pick-page">全选本页</label>
        <button class="link" id="pick-matches"></button>
        <div class="selection"><span id="picked" role="status"></span><button class="link" id="clear-picks">清空选择</button></div>
        <button class="primary" id="download-reports" title="下载 ZIP，含离线 HTML、Markdown 和 JSON">${icon('download')}<span>批量下载</span></button>
      </div>
      <div id="table"></div>
    </section>`
  $('#download-reports').onclick = downloadReports
  for (const key of ['query','task','verdict']) $('#'+key).oninput = e => {
    filters[key] = e.target.value
    filters.page = 1
    updateList()
  }
  updateList()
}
function updateList() {
  const q = filters.query.trim().toLowerCase()
  const rows = data.reports.filter(r => (!filters.software || r.software === filters.software)
    && (!filters.task || r.task === filters.task)
    && (!filters.verdict || r.task_quality === filters.verdict)
    && [r.software, r.task, r.display_name, r.description, r.primary_issue, r.batch, r.model_id, r.reviewer, date(r.created)].join(' ').toLowerCase().includes(q))
  $('#total').textContent = rows.length
  renderCharts(rows)
  if (!filters.desc) rows.reverse()
  const pages = Math.max(1, Math.ceil(rows.length/pageSize))
  filters.page = Math.min(pages, Math.max(1,filters.page))
  const start = (filters.page - 1)*pageSize
  const pageRows = rows.slice(start,start+pageSize)
  $('#table').innerHTML = rows.length ? `
    <div class="tablewrap"><table class="reports"><thead><tr>
      <th>任务与主要问题</th><th><button class="plain" data-action="sort">评测时间 <small>UTC</small>${icon(filters.desc?'arrow-down':'arrow-up')}</button></th>
      <th>评测模型</th><th>任务质量</th><th>评分覆盖情况</th><th>确认问题</th><th>评分规则</th><th>操作</th>
    </tr></thead><tbody>${pageRows.map(reportRow).join('')}</tbody></table></div>
    <div class="pagination">共 ${rows.length} 份报告<span></span>
      <button class="square" data-action="prev" aria-label="上一页" ${filters.page===1?'disabled':''}>${icon('chevron-left')}</button>
      ${filters.page} / ${pages}
      <button class="square" data-action="next" aria-label="下一页" ${filters.page===pages?'disabled':''}>${icon('chevron-right')}</button></div>`
    : `<div class="empty">${icon('inbox')}${data.reports.length ? '没有匹配的报告<button data-action="reset">清除筛选</button>' : '暂无评测报告，上传任务包后可启动评测'}</div>`
  const page = $('#pick-page'), matches = $('#pick-matches'), clear = $('#clear-picks')
  const boxes = view.querySelectorAll('[data-pick]')
  function syncSelection() {
    const n = selectedReports.size
    const onPage = pageRows.filter(r => selectedReports.has(r.id)).length
    const matched = rows.filter(r => selectedReports.has(r.id)).length
    $('#bulk-tools').hidden = !rows.length && !n
    page.disabled = !pageRows.length
    page.checked = onPage > 0 && onPage === pageRows.length
    page.indeterminate = onPage > 0 && !page.checked
    boxes.forEach(box => box.checked = selectedReports.has(box.dataset.pick))
    matches.hidden = pages === 1
    matches.disabled = matched === rows.length
    matches.textContent = `全选筛选结果（${rows.length} 份）`
    $('#picked').textContent = `已选 ${n} 份` + (n > matched ? `（${n-matched} 份不在当前筛选内）` : '')
    clear.hidden = !n
    updateDownloadButton()
  }
  page.onchange = () => {
    for (const r of pageRows) page.checked ? selectedReports.add(r.id) : selectedReports.delete(r.id)
    syncSelection()
  }
  boxes.forEach(box => box.onchange = () => {
    if (box.checked) selectedReports.add(box.dataset.pick)
    else selectedReports.delete(box.dataset.pick)
    syncSelection()
  })
  matches.onclick = () => { rows.forEach(r => selectedReports.add(r.id)); syncSelection() }
  clear.onclick = () => { selectedReports.clear(); syncSelection() }
  syncSelection()
}
function updateDownloadButton() {
  const button = $('#download-reports')
  if (!button) return
  button.disabled = !!downloading || !selectedReports.size
  button.querySelector('span').textContent = downloading ? `正在打包 ${downloading} 份…` : '批量下载'
}
function saveBlob(blob, name) {
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = name
  a.click()
  setTimeout(()=>URL.revokeObjectURL(url),60000)
}
async function downloadReports() {
  if (downloading || !selectedReports.size) return
  const ids = [...selectedReports]
  downloading = ids.length
  updateDownloadButton()
  try {
    const zip = await api('/api/reports/download', JSON.stringify({ids}), true)
    saveBlob(zip, `harbor-reports-${ids.length}.zip`)
    toast(`已打包 ${ids.length} 份报告，解压后打开 index.html 查看`)
  } catch (err) {
    toast('批量下载失败，' + err.message)
  } finally {
    downloading = 0
    updateDownloadButton()
  }
}
function reportRow(r) {
  const brief = r.primary_issue || r.description
  return `<tr data-report="${r.id}">
    <td><div class="task" title="${esc(r.task)}"><label class="pick" title="选择报告"><input type="checkbox" data-pick="${r.id}" aria-label="选择 ${esc(label(r.task))}，批次 ${esc(r.batch)}"></label><div><strong>${esc(label(r.task))}</strong>
      ${brief?`<small class="brief" title="${esc(brief)}">${esc(brief)}</small>`:''}</div></div></td>
    <td title="批次 ${esc(r.batch)}">${date(r.created)}<br><small class="software-label">${esc(r.software)}</small></td>
    <td>${esc(method(r))}<br><small>${esc(r.model_id)}</small></td>
    <td>${badge(r.task_quality,r.manual_verdict)}${editButton(r)}${r.review_process==='incomplete'?'<br><small>质检记录不完整</small>':''}</td>
    <td>${r.coverage_total == null ? '—' : `完整 ${esc(r.coverage_full)} 项 · 部分 ${esc(r.coverage_partial)} 项<br><small>未生效 ${esc(r.coverage_missing)} 项 · 未纳入 ${esc(r.coverage_excluded)} 项</small>`}</td>
    <td title="Critical ${r.Critical} / Major ${r.Major} / Minor ${r.Minor}">${count(r)}</td>
    <td>${badge(r.judgement_quality)}<br><small>${esc(r.trace_count)} 条可读轨迹</small></td>
    <td><a class="link" href="#report/${r.id}">查看报告 ${icon('chevron-right')}</a>
      <button type="button" class="link" data-history="${r.id}">历史</button></td>
  </tr>`
}
function renderCharts(rows) {
  const n = rows.length
  let offset = 0, circles = '', legend = ''
  for (const [k,color] of Object.entries(hues)) {
    const value = rows.filter(r => r.task_quality === k).length
    if (!value && ['UNRATED','SKIPPED'].includes(k)) continue
    const percent = n ? value/n*100 : 0
    const gap = percent === 100 ? 0 : Math.min(percent/3, 0.65)
    if (value) circles += `<circle cx="80" cy="80" r="67" pathLength="100" stroke="${color}" stroke-dasharray="${percent-gap} 100" stroke-dashoffset="-${offset}" />`
    offset += percent
    legend += `<div><i style="background:${color}"></i>${quality[k]}<b>${value}</b><span>${+percent.toFixed(1)}%</span></div>`
  }
  $('#donut').innerHTML = `<div class="ring">
    <svg viewBox="0 0 160 160" fill="none" stroke-width="19"><circle cx="80" cy="80" r="67" stroke="#eff3f6"/>${circles}</svg>
    <div><strong>${n}</strong>报告总数</div>
    </div><div class="legend">${legend}</div>`
  document.querySelectorAll('[data-metric]').forEach(btn => btn.classList.toggle('active',btn.dataset.metric===filters.metric))
  chartObserver?.disconnect()
  const recent = rows.slice(0, 12).reverse()
  const render = () => drawPlot(recent)
  chartObserver = new ResizeObserver(render)
  chartObserver.observe($('#plot'))
  render()
}
function drawPlot(rows) {
  const plot = $('#plot')
  if (!plot) return
  const coverage = filters.metric === 'coverage'
  const values = rows.map(r => coverage ? r.coverage_percent : count(r))
  if (!values.some(v => v != null)) {
    plot.innerHTML = '<div class="empty">暂无趋势数据</div>'
    return
  }
  const max = coverage ? 100 : Math.max(4, Math.ceil(Math.max(...values)/4)*4)
  const w = plot.clientWidth, h = plot.clientHeight, left = coverage ? 47 : 30, right = w-24
  const bottom = h-30
  const x = i => values.length===1 ? (left+right)/2 : left+(right-left)*i/(values.length-1)
  const y = v => bottom - (bottom-13)*v/max
  let grid='', curves='', points='', line='', first, last
  for(let i=0; i<=4; i++) {
    const v = max*i/4
    grid += `<path d="M${left} ${y(v)} H${right}" stroke="#dee5eb" stroke-dasharray="4,4"/><text x="${left-12}" y="${y(v)+4}" text-anchor="end">${v}${coverage?'%':''}</text>`
  }
  const gap = Math.max(1,Math.ceil((values.length-1)*56/(right-left)))
  const sameDay = new Set(rows.map(r=>date(r.created).slice(0,10))).size===1
  values.forEach((v,i) => {
    const xx=x(i), yy=y(v)
    if ((values.length-1-i)%gap === 0) grid += `<text x="${xx}" y="${h-5}" text-anchor="middle">${date(rows[i].created).slice(...(sameDay?[11,16]:[5,10]))}</text>`
    if (v == null) return
    if (!line) { first = xx; line = `M${xx} ${yy}` }
    else {
      const dx=(xx-last)*0.4
      line += ` C${last+dx} ${y(values[i-1])} ${xx-dx} ${yy} ${xx} ${yy}`
    }
    last = xx
    if (values[i+1] == null) {
      curves += `<path d="${line} V${bottom} H${first} Z" fill="url(#fill)"/><path d="${line}" fill="none" stroke="#0b9c90" stroke-width="2.6"/>`
      line=''
    }
    points += `<circle cx="${xx}" cy="${yy}" r="4" stroke="#0b9c90" stroke-width="2.4" fill="#fff"/>
      <rect data-index="${i}" x="${xx-Math.min(28,(right-left)/values.length/2)}" y="0" width="${Math.min(56,(right-left)/values.length)}" height="${bottom+6}" fill="transparent"/>`
  })
  plot.innerHTML = `<svg width="100%" height="100%" aria-label="最近 ${rows.length} 份报告按 UTC 时间排列">
    <defs><linearGradient id="fill" x1="0" x2="0" y1="0" y2="1"><stop stop-color="#20b7a6" stop-opacity=".22"/><stop offset="1" stop-color="#20b7a6" stop-opacity=".015"/></linearGradient></defs>${grid}${curves}${points}</svg><div class="tooltip" hidden></div>`
  const tip = plot.lastElementChild
  plot.onpointermove = e => {
    const i=e.target.dataset.index
    tip.hidden = i == null
    if (tip.hidden) return
    tip.innerHTML = `${esc(label(rows[i].task))} · ${date(rows[i].created).slice(5)} UTC<br>${coverage?'至少部分覆盖率 '+(+values[i].toFixed(2))+'%':'确认问题 '+values[i]+' 项'}`
    tip.style.left = Math.max(0,Math.min(w-tip.offsetWidth,x(i)-tip.offsetWidth/2))+'px'
    tip.style.top = (y(values[i])>80 ? y(values[i])-70 : y(values[i])+12)+'px'
  }
  plot.onpointerleave = () => tip.hidden=true
}
const levelStyle = {'严重':'critical', '主要':'major', '次要':'minor'}
function findingCard(f, open, models) {
  const tone = f.confirmed ? levelStyle[f.level] : 'pending'
  const refs = f.refs.map(ref => {
    const lines = ref.start === ref.end ? ref.start : ref.start + '–' + ref.end
    return `<div class="excerpt"><b>${esc(ref.source)} · 第 ${esc(lines)} 行</b><pre>${esc(ref.quote)}</pre></div>`
  }).join('')
  const related = f.trials.map(id => models.has(id) ? models.get(id)+'（'+id+'）' : id)
  return `<details class="finding ${tone}" ${open?'open':''}>
    <summary class="finding-title"><span class="severity">${f.confirmed ? esc(f.level) : '待核实'}</span>
      <strong>${esc(f.title)}</strong>${icon('chevron-down')}</summary>
    <div class="finding-body">
      ${f.cause ? `<p><b>原因</b><span>${esc(f.cause)}</span></p>` : ''}
      <p><b>${f.check ? (f.group?'原因':'问题') : '影响'}</b><span>${esc(f.impact)}</span></p>
      ${f.check ? `<p><b>${f.group?'影响':'核对结果'}</b><span>${esc(f.check)}</span></p>` : ''}
      <p class="suggestion"><b>怎么改</b><span>${esc(f.fix)}</span></p>
      <details class="proof">
        <summary>${icon('file-text')}查看原始依据（${f.refs.length} 处）${icon('chevron-down')}</summary>
        <div class="proof-meta">${esc(f.id)} · ${esc(f.area)} · ${esc(f.where)}
          ${related.length ? `<div>相关提交　${esc(related.join('、'))}</div>` : ''}</div>
        ${f.observed ? `<div class="excerpt"><b>补充核对来源</b><pre>${esc(f.observed)}</pre></div>` : ''}
        ${refs}
      </details>
    </div>
  </details>`
}
function coverageCard(r) {
  if (r.coverage_total == null) return ''
  const full=r.coverage_full, partial=r.coverage_partial, missing=r.coverage_missing, excluded=r.coverage_excluded
  if (!r.coverage_total) return `<section class="card coverage-card">
    <h2>评分程序检查了多少要求？</h2><p>全部 ${esc(excluded)} 项要求均未纳入评分，无法计算覆盖率。</p>
  </section>`
  const items = [[full,'完整检查','complete'],[partial,'只检查了一部分','partial-check'],[missing,'检查未生效','missing']]
  return `<section class="card coverage-card">
    <h2>评分程序检查了多少要求？</h2>
    <p>共统计 ${esc(r.coverage_total)} 项要求，完整检查了 <b>${esc(full)} 项</b>。</p>
    <div class="coverage-bar" aria-hidden="true">${items.filter(([n])=>n).map(([n,,type])=>`<span class="${type}" data-count="${esc(n)}"></span>`).join('')}</div>
    <div class="coverage-list">${items.map(([n,name,type])=>`<div><i class="${type}"></i>${name}<b>${esc(n)} 项</b></div>`).join('')}</div>
    <p class="help-text"><b>${esc(r.coverage_covered)} / ${esc(r.coverage_total)}</b> 包括只检查了一部分的要求，不能当作评分准确率。${excluded ? `另有 ${esc(excluded)} 项要求未纳入评分。` : ''}</p>
  </section>`
}
function historyCard(brief, executions, models) {
  if(!executions.length) return '<section class="card"><h2>历史成绩</h2>没有历史提交记录。</section>'
  const percent = brief.unit_scores && executions.every(t=>t.score_conflict || t.score == null ||
    (String(t.score).trim() && Number(t.score)>=0 && Number(t.score)<=1))
  const rows = executions.map(t=>{
    const score = t.score_conflict ? '分数冲突' : t.score == null ? '—' : percent ?
      +(+t.score * 100).toFixed(2) : /^-?\d+\.\d{5,}$/.test(t.score) ? Number(t.score).toFixed(4) : t.score
    return `<tr><td title="${esc(t.model_name)} · ${esc(t.id)}">${esc(models.get(t.id))}</td><td>${esc(score)}</td></tr>`
  }).join('')
  return `<section class="card history-card"><h2>历史提交成绩${percent?'（满分 100）':''}</h2>
    <p>这里列的是每份提交当时的得分。质检评的是题目和评分规则。</p>
    <div class="run-table"><table aria-label="历史提交成绩"><tbody>${rows}</tbody></table></div>
    <details class="run-details"><summary>查看原始分数和执行记录 ${icon('chevron-down')}</summary>
      ${executions.map(t=>`<div><b>${esc(t.id)} · ${esc(t.model_name)}</b><br>原始分数 ${esc(t.score_conflict?'分数冲突':t.score??'—')}　步数 ${esc(t.steps??'—')}
        ${t.warning?' · '+esc(t.warning):''}<br>${esc(t.trial)}</div>`).join('')}
    </details>
  </section>`
}
function reportOverview(r, brief, executions) {
  const models = new Map(executions.map(t=>[t.id, brief.execution_labels?.[t.id] || t.model_name]))
  const confirmed = brief.findings.filter(f=>f.confirmed)
  const pending = brief.findings.filter(f=>!f.confirmed)
  const counts = [[r.Critical,'严重'],[r.Major,'主要'],[r.Minor,'次要']].filter(([n])=>n).map(([n,name])=>n+' 项'+name).join(' · ')
  const groups = new Map()
  for(const f of confirmed) {
    const group = f.group || ''
    if(!groups.has(group)) groups.set(group, [])
    groups.get(group).push(f)
  }
  const renderGroup = (name, items) => `<section class="card finding-group">
    ${name ? `<h3>${esc(name)}<span>${items.length} 项</span></h3>` : ''}
    ${items.map(f=>findingCard(f,f===brief.findings[0],models)).join('')}
  </section>`
  const manual = r.manual_verdict
  return `<article class="report-grid">
    <section class="card conclusion">
      <div><h2>${esc(brief.verdict.replace(/。$/,''))}</h2>
        ${brief.takeaway?`<p>${manual?'<b>自动质检建议　</b>':''}${esc(brief.takeaway)}</p>`:''}</div>
      <div class="grades">
        <div class="grade">${manual?'自动 · ':''}任务设计 ${badge(r.task_design_quality)}</div>
        <div class="grade">${manual?'自动 · ':''}评分规则 ${badge(r.judgement_quality)}</div>
      </div>
    </section>
    <div class="findings">
      ${brief.findings.length ? `<div class="row findings-heading">
        <h2>${confirmed.length ? `确认了 ${confirmed.length} 个问题` : '待核实的问题'}</h2>
        <span>${esc(counts)}</span>
        ${brief.findings.length>1?'<button class="link" data-action="toggle-findings">全部展开</button>':''}
      </div>`:''}
      ${Array.from(groups, ([name,items])=>renderGroup(name,items)).join('')}
      ${pending.length ? renderGroup(confirmed.length?'还需要核实的问题':'',pending):''}
      ${brief.process_notes?.length ? `<details class="card notes" ${r.review_process==='incomplete'?'open':''}><summary>质检过程记录 ${icon('chevron-down')}</summary>${brief.process_notes.map(t=>`<p>${esc(t)}</p>`).join('')}</details>` : ''}
      ${brief.remarks.length ? `<details class="card notes"><summary>核查范围与限制 ${icon('chevron-down')}</summary>${brief.remarks.map(t=>`<p>${esc(t)}</p>`).join('')}</details>`:''}
    </div>
    <div class="report-side">
      ${coverageCard(r)}
      ${historyCard(brief, executions, models)}
    </div>
  </article>`
}
// The standalone overview uses native disclosures and needs no server or script.
async function downloadOverview(button) {
  button.disabled = true
  try {
    const title = view.querySelector('.headline h1').textContent
    const main = document.createElement('main')
    main.className = 'wrap offline-report'
    for (const el of view.querySelectorAll('.report-head,.report-grid')) main.append(el.cloneNode(true))
    main.querySelectorAll('button').forEach(el=>el.remove())
    main.querySelectorAll('use').forEach(el=>el.setAttribute('href', el.getAttribute('href').replace('/static/icons.svg#','#')))
    const [css, icons] = await Promise.all(['site.css','icons.svg'].map(async file=>{
      const response = await fetch('/static/'+file)
      if (!response.ok) throw new Error()
      return response.text()
    }))
    const html = `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
      <meta name="viewport" content="width=device-width,initial-scale=1">
      <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'">
      <title>${esc(title)} · 质检结论与建议</title><style>${css}</style></head><body>
      <div hidden>${icons}</div>${main.outerHTML}</body></html>`
    saveBlob(new Blob([html], {type:'text/html;charset=utf-8'}),
      title.replace(/[^\p{L}\p{N}_.-]+/gu,'-').slice(0,90)+'-inspection.html')
  } catch {
    toast('HTML 下载失败，请刷新后重试')
  } finally {
    button.disabled = false
  }
}
function renderDetail({row:r, pages, html, brief, executions}, index) {
  const url='/api/reports/'+r.id+'?download='
  const names=['结论与建议','批次概览','任务要求','评分细则','历史复核']
  const help=['','同一批次的任务、质检结论和历史成绩。','题目要求提交什么，以及每次提交的原始成绩。','逐项对照题目要求和评分代码，查看哪些要求只检查了一部分。','对照模型的操作记录和评分日志，核实每个问题是否实际发生。']
  const intro = brief?.intro || r.description || ''
  view.innerHTML = `<div class="titlebar detail-title"><a class="back" href="#reports">${icon('arrow-left')}报告列表</a>
    <div class="actions"><a class="btn" href="${url}batch">全库报告</a><a class="btn" href="${url}json">JSON</a>
      <a class="btn" href="${url}md" title="下载完整单题报告">Markdown</a>
      ${brief ? `<button class="primary" data-action="download-overview" title="离线查看结论、问题和原始依据">${icon('download')}下载 HTML</button>` : ''}</div></div>
    <section class="report-head">
      <div class="headline"><h1 title="${esc(r.task)}">${esc(label(r.task))}</h1>${badge(r.task_quality,r.manual_verdict)}${editButton(r)}</div>
      ${r.manual_verdict ? `<div class="decision-note">自动结论为${esc(quality[r.automatic_quality])}　·　${date(r.manual_time)} UTC 人工修改
        ${r.manual_reason ? `<div>${esc(r.manual_reason)}</div>`:''}</div>` : ''}
      ${!index && intro ? `<p>${esc(intro)}</p>` : ''}
      <div class="report-meta"><span class="software-label">${esc(r.software)}</span><span title="${esc(r.batch)}">${date(r.created)} UTC</span><span>${esc(r.model_id)} ${esc(r.reasoning_effort)}</span><button class="link" data-log="${esc(r.batch)}">质检日志</button></div>
    </section>
    <aside class="report-tabs" aria-label="报告目录">${pages.map((name,i)=>`<a ${index===i?'class="active" aria-current="page"':''} href="#report/${r.id}/${i}">${esc(names[i]||name)}</a>`).join('')}</aside>
    ${brief ? reportOverview(r,brief,executions) : `<article class="card report-source">${help[index]?`<p class="page-help">${help[index]}</p>`:''}${html}</article>`}`
  const findings = [...view.querySelectorAll('.finding')]
  const toggle = view.querySelector('[data-action="toggle-findings"]')
  if (toggle) {
    const allOpen = () => findings.every(f=>f.open)
    const refresh = () => { toggle.textContent = allOpen() ? '全部收起' : '全部展开' }
    toggle.onclick = () => {
      const open = !allOpen()
      findings.forEach(f=>f.open=open)
      refresh()
    }
    findings.forEach(f=>f.addEventListener('toggle',refresh))
  }
  view.querySelectorAll('.coverage-bar span').forEach(el=>el.style.flexGrow=el.dataset.count)
  view.querySelectorAll('.report-source table').forEach(table=>{
    const div = document.createElement('div')
    div.className='tablewrap'
    table.replaceWith(div)
    div.append(table)
  })
}
function renderPackages() {
  view.innerHTML = titleBar('任务包') + `<section class="card list">
    <div class="toolbar"><h2>上传记录 <span>${data.packages.length}</span></h2></div>
    ${data.packages.length ? data.packages.map(p=>{
      const running = p.state==='running'
      const missing = p.tasks.filter(t=>t.issues?.length).length
      return `<div class="package">
        <div class="pack-name"><span class="docicon">${icon('file-archive')}</span><div>
          <strong>${esc(p.name)}</strong>
          <p class="muted">${size(p.size)} · 上传于 ${date(p.created)} UTC</p></div></div>
        <button class="link" data-tasks="${p.id}">预检详情 · ${p.tasks.length} 个任务 ${icon('chevron-right')}</button>
        <div>${badge(p.state)} ${running && p.total ? p.done+' / '+p.total : ''}</div>
        <div class="actions">
          ${data.reports.some(r=>r.batch===p.batch) ? `<button class="link" data-batch="${esc(p.batch)}">查看报告</button>` : ''}
          ${p.resumable ? `<button class="link" data-log="${esc(p.batch)}">Agent 日志</button>`:''}
          ${p.resumable && !running && (p.stage<3 || p.state!=='done') ? `<button class="primary" data-resume="${p.id}">${p.state==='done'?'继续评测':p.state==='incomplete'?'补充质检':'失败重试'}</button>`:''}
          <button data-start="${p.id}" ${running?'disabled':''}>${running?'评测中':p.state==='ready'?'开始评测':'重新评测'}</button>
        </div>
        ${missing?`<div class="scan-note">${icon('info')}${missing} 个任务有材料提示。所有任务均保留，按可用材料质检。</div>`:''}
        ${p.selected && p.selected.length<p.tasks.length?`<div class="scan-note">本批次已跳过 ${p.tasks.length-p.selected.length} 个任务。</div>`:''}
        ${['failed','partial','interrupted'].includes(p.state)?'<div class="error">评测未全部完成，请检查服务端任务包目录下的 evaluation.log。</div>':''}
      </div>`
    }).join('') : `<div class="empty packages-empty">${icon('package')}<h2>暂无上传记录</h2><p>上传 ZIP 或 TAR 任务包，校验通过后即可评测。</p><button data-action="upload">${icon('upload')}上传任务包</button></div>`}
  </section>`
}
function popup(title, content) {
  dialog.innerHTML = `<div class="row"><h2 id="dialog-title">${title}</h2><button class="plain" aria-label="关闭" data-action="close">${icon('x')}</button></div>${content}`
  if (!dialog.open) dialog.showModal()
}
async function openDecision(id) {
  const path='/api/reports/'+id+'/decision'
  popup('修改结论','<p id="decision-loading">正在读取当前结论…</p>')
  const pending=$('#decision-loading')
  let state
  try { state=await api(path) }
  catch(err) { pending.textContent=err.message; return }
  if(!pending.isConnected || !dialog.open) return
  const choices=['PASS','FAIL','UNCERTAIN','CONSIDER_ACCEPTANCE']
  const history=state.history.slice().reverse().map(h=>`<li>
    <small>${date(h.time)} UTC</small>
    ${esc(quality[h.previous])} → ${h.verdict==='AUTO'?'恢复自动结论 · '+esc(quality[h.automatic]):esc(quality[h.verdict])}
    ${h.reason?`<div>${esc(h.reason)}</div>`:''}</li>`).join('')
  popup('修改结论',`<form id="decision-form">
    <strong title="${esc(state.task)}">${esc(label(state.task))}</strong>
    <div class="current-decision">自动结论 ${badge(state.automatic_quality)}
      ${state.manual_verdict?`当前人工结论 ${badge(state.manual_verdict)}`:''}</div>
    <fieldset><legend>人工结论</legend>
      <div class="choices">${choices.map(v=>`<label><input type="radio" name="verdict" value="${v}" ${v===state.manual_verdict?'checked':''} required>${quality[v]}</label>`).join('')}</div>
    </fieldset>
    <label for="decision-reason">说明（可选）</label>
    <textarea id="decision-reason" maxlength="500" rows="3" placeholder="填写修改原因，最多 500 字">${esc(state.manual_reason)}</textarea>
    <div class="muted">只修改本批次本题的综合结论。保留原始问题和得分，无需重新评测。</div>
    ${history?`<details><summary>修改记录（${state.history.length}）</summary><ol>${history}</ol></details>`:''}
    <div class="error" role="alert"></div>
    <div class="actions">
      ${state.manual_verdict?'<button class="link" type="button" id="restore-auto">恢复自动结论</button>':''}
      <button type="button" data-action="close">取消</button>
      <button type="submit" class="primary" ${state.manual_verdict?'':'disabled'}>保存结论</button>
    </div>
  </form>`)
  const form=$('#decision-form'), save=$('#decision-form .primary')
  form.onchange=()=>{save.disabled=!form.elements.verdict.value}
  async function submit(verdict) {
    const reason=verdict==='AUTO'?'':$('#decision-reason').value
    const controls=dialog.querySelectorAll('button,textarea,input')
    controls.forEach(el=>el.disabled=true)
    try {
      const row=await api(path, JSON.stringify({verdict, reason, version:state.decision_version}))
      if(form.isConnected) dialog.close()
      await load()
      toast((verdict==='AUTO'?'已恢复自动结论，当前为':'已人工标记为')+quality[row.task_quality])
    } catch(err) {
      controls.forEach(el=>el.disabled=false)
      form.querySelector('.error').textContent=err.message
    }
  }
  form.onsubmit=e=>{e.preventDefault(); submit(form.elements.verdict.value)}
  if(state.manual_verdict) $('#restore-auto').onclick=()=>submit('AUTO')
}
function guide() {
  popup('使用指南',`<div class="guide">
    <h3>准备任务包</h3><p>使用 ZIP、TAR、TAR.GZ、TAR.BZ2 或 TAR.XZ，可包含多个任务。每个任务应有 task.toml 和 instruction.md，多步骤任务支持 steps 目录。</p>
    <pre>my_task/
  task/
    task.toml
    instruction.md
    environment/Dockerfile
    tests/test.sh
  traj/model/001/execution-0001/
    trial/trajectory.json</pre>
    <h3>三阶段任务质检</h3><p>第一阶段由 Agent 提取简介，程序列出每条历史执行的 Step 数和得分。第二阶段在同一会话检查任务、环境与 Judgement。第三阶段结合已有执行复核任务问题，所有可读轨迹合并为一次调用。</p>
    <p>历史轨迹可选。任务有可读轨迹时完整质检共 3 次 Agent 调用，无轨迹时共 2 次。缺少部分材料的任务仍会列入报告。</p>
    <h3>启动评测</h3><p>上传后先在服务器本地校验。选择评测范围并确认后，系统才会将相应材料发送到已配置的模型网关。请预先脱敏。</p>
    <h3>阅读报告</h3><p>先看「结论与建议」。点问题标题看原因和建议，展开「查看原始依据」可读文件位置和原文。点「下载 HTML」可离线查看这一页，完整报告请下载 Markdown。质检模型的输出错误只列在「质检过程记录」中。未评定表示没有取得有效的完整结论，待核实表示任务本身仍有疑点或材料缺口。详情页按完整检查、部分检查、未生效和未纳入评分分别统计。覆盖率包含部分检查，不能单凭覆盖率判定评分规则是否合格。</p>
    <p>可切换到全库概览或各阶段详情，并下载 Markdown 和 JSON。历史得分按原量表展示，精确数值见任务概览。</p>
    <h3>按软件筛选和批量下载</h3><p>点击页面顶部的软件名称（如 Godot），图表和列表将只显示该软件的报告。分类优先使用任务元数据，再根据任务名和简介识别，无法判断的列入「未分类」。</p>
    <p>在报告列表勾选任务，或点「全选本页」。结果跨页时，可点「全选筛选结果」。翻页、排序和切换软件会保留已选报告，下载前请核对已选数量。点「批量下载」保存 ZIP，解压后打开 index.html 查看目录和各题报告。</p>
    <h3>人工修改结论</h3><p>在报告列表或详情页点「修改结论」，选择人工结论后保存。再次打开可查看修改记录或恢复自动结论。若续跑后质检依据发生变化，系统会保留修改记录，并采用新的自动结论。</p></div>`)
}
function uploadDialog(file) {
  popup('上传任务包',`
    <button class="drop" data-action="choose">${icon(file?'file-archive':'cloud-upload')}
      <strong>${file?esc(file.name):'拖放任务包到这里，或点击选择文件'}</strong>
      <span>${file?size(file.size)+' · 点击重新选择':'支持 ZIP、TAR 及压缩 TAR，单个文件不超过 1 GiB'}</span>
    </button>
    <input type="file" hidden id="file" accept=".zip,.tar,.tar.gz,.tgz,.tar.bz2,.tbz2,.tar.xz,.txz">
    <div id="progress" hidden><progress max="100"></progress><span></span></div>
    <p class="muted">上传后自动预检，按评测范围列出缺失项和补充格式。确认评测前不会调用模型。</p>
    <p class="error" role="alert"></p>
    <div class="actions"><button data-action="close">取消</button><button id="submit" class="primary" disabled>${icon('upload')}确认上传</button></div>`)
  const drop=$('.drop')
  $('#file').onchange=e=>{if(e.target.files.length) uploadDialog(e.target.files[0])}
  drop.ondragover=e=>{e.preventDefault();drop.classList.add('over')}
  drop.ondragleave=()=>drop.classList.remove('over')
  drop.ondrop=e=>{
    e.preventDefault()
    if (!uploading && e.dataTransfer.files.length) uploadDialog(e.dataTransfer.files[0])
  }
  if (!file) return
  if (!/\.(zip|tar|tar\.(gz|bz2|xz)|tgz|tbz2|txz)$/i.test(file.name) || !file.size || file.size>1073741824) {
    $('dialog .error').textContent='请检查任务包格式和大小'
    return
  }
  const submit=$('#submit')
  submit.disabled=false
  submit.onclick=()=>{
    drop.disabled=submit.disabled=true
    $('dialog .error').textContent=''
    $('#progress').hidden=false
    const xhr = uploading = new XMLHttpRequest()
    xhr.open('POST','/api/packages?name='+encodeURIComponent(file.name))
    xhr.setRequestHeader('X-Harbor','1')
    xhr.responseType='json'
    xhr.upload.onprogress=e=>{
      const value=Math.round(100*e.loaded/e.total)
      $('progress').value=value
      $('#progress span').textContent=value===100?'校验中…':value+'%'
    }
    xhr.onloadend=async ()=>{
      if (uploading!==xhr) return
      uploading=null
      if (xhr.status!==201) {
        $('#progress').hidden=true
        drop.disabled=submit.disabled=false
        $('dialog .error').textContent=xhr.response?.error || '上传失败，请重试'
        return
      }
      dialog.close()
      if (location.hash!=='#packages') history.pushState(null,'','#packages')
      await load()
      if (data && location.hash==='#packages') showPackage(xhr.response.id,true)
    }
    xhr.send(file)
  }
}
dialog.onclose=()=>{
  if(uploading) {
    const xhr=uploading
    uploading=null
    xhr.abort()
  }
}
function scanRows(item, stage, resume) {
  const rows = item.tasks.map(t=>({...t, notes:t.issues.filter(i=>i.stage<=stage)}))
  const ready = rows.filter(t=>t.has_instruction)
  const calls = ready.length*Math.min(stage,2) + (stage===3 ? ready.filter(t=>t.trials>0).length : 0)
  const names = ['','题面','任务与 Judgement','历史执行']
  const results = rows.map(t=>`<div class="scan-task">
    <div class="row"><strong title="${esc(t.name)}">${esc(label(t.name))}</strong>
      ${!t.has_instruction?'<span class="badge UNCERTAIN">仅保留清单</span>':
        t.notes.length?'<span class="badge UNCERTAIN">按可用材料质检</span>':'<span class="badge PASS">可评测</span>'}</div>
    ${t.notes.map(i=>`<div class="problem"><b>${icon('circle-alert')}${names[i.stage]} · ${esc(i.reason)}</b>
      <code>${esc(i.path)}</code><span>${esc(i.fix)}</span></div>`).join('')}
    <small>${t.trials} 条可读轨迹${!t.trials && stage===3?' · 无需执行第三阶段':''}</small>
  </div>`).join('')
  $('#scan-result').innerHTML = `<div class="scan-summary">
    ${icon('circle-check')}<div><strong>共 ${rows.length} 个任务，${ready.length} 个可交给 Agent 质检</strong>
    <div>历史轨迹可选，所有任务均列入报告。</div></div></div><div class="scan-list">${results}</div>`
  const run = $('#run')
  if (run) {
    run.textContent = (resume?'确认继续 ':'确认评测 ')+rows.length+' 个任务'
    run.disabled = calls>0 && !data.model
    $('#cost').textContent = !calls ? '仅生成任务清单，不调用 Agent。' :
      data.model ? `Codex · ${data.model} · ${data.effort} · 并发 ${data.concurrency}。${resume?'复用已完成阶段，最多':'预计'} ${calls} 次 Agent 调用。`+
        (stage===3?'有可读轨迹每题 3 次，无轨迹每题 2 次。':'')+
        '材料将发送到配置的模型网关，可能产生费用，请先脱敏。' :
        'Codex Agent 不可用，请检查服务端 CLI 和模型配置。'
  }
  $('#replace').hidden = !rows.some(t=>t.notes.length)
}
async function showPackage(id, run, rescan=false, stage=3, resume=false) {
  const item = data.packages.find(p=>p.id===id)
  if(!item) return
  if (item.state!=='running' && (rescan || item.tasks.some(t=>t.has_instruction===undefined))) {
    popup('任务包预检','<p id="checking">正在扫描配置、题面、运行环境、评分规则和轨迹…</p>')
    const pending = $('#checking')
    try {
      Object.assign(item,await api('/api/packages/'+id+'/check',''))
      if (!dialog.open || !pending.isConnected) return
      renderPackages()
    } catch(err) {
      pending.textContent=err.message
      return
    }
  }
  if(item.tasks.some(t=>!t.issues)) return popup('任务包预检','<p>当前正在评测，请在结束后重新预检。</p>')
  popup(resume?'继续原批次':run && item.batch?'重新评测':'任务包预检',`<div class="scan">
    ${resume?`<p>沿用批次 ${esc(item.batch)}，跳过已核验的单元。选择更高阶段即可继续。</p>`:run && item.batch?'<p>将创建新批次并保留历史报告。</p>':''}
    <div class="scan-name">${icon('file-archive')}<strong>${esc(item.name)}</strong><span>${item.tasks.length} 个任务</span></div>
    <label class="scope">评测范围<span class="select"><select id="stage" aria-label="评测范围">
      <option value="3">完整任务质检（含可选轨迹复核）</option>
      <option value="2">任务概览与静态质检（阶段 1–2）</option><option value="1">仅生成任务概览（阶段 1）</option>
    </select>${icon('chevron-down')}</span></label>
    <div id="scan-result" aria-live="polite"></div>
    ${run?'<p id="cost" class="muted"></p>':''}
    <p class="error" role="alert"></p>
    <div class="actions"><button data-action="close">关闭</button><button id="replace" data-action="upload">重新上传</button>
      ${run?'<button class="primary" id="run" disabled>确认评测</button>':''}</div></div>`)
  const scope = $('#stage')
  if(resume) {
    for (const opt of scope.options) opt.disabled = Number(opt.value)<item.stage
    stage = item.state==='done' ? 3 : item.stage
  }
  scope.value=stage
  scope.onchange=()=>{
    $('.scan .error').textContent=''
    scanRows(item, Number(scope.value),resume)
  }
  scope.onchange()
  if(run) $('#run').onclick=async e=>{
    const btn=e.currentTarget
    btn.disabled=scope.disabled=true
    btn.textContent='正在复检…'
    $('.scan .error').textContent=''
    try {
      const endpoint = resume ? '/resume?batch='+encodeURIComponent(item.batch)+'&stage=' : '/start?stage='
      await api('/api/packages/'+id+endpoint+scope.value,'')
      if(scope.isConnected) dialog.close()
      toast('已启动评测，进度将自动更新')
      await load()
    } catch(err) {
      if(!scope.isConnected || !dialog.open) return
      if(err.package) {
        Object.assign(item,err.package)
        renderPackages()
      }
      scope.disabled=false
      scope.onchange()
      $('.scan .error').textContent=err.message
    }
  }
}
async function load(refresh=false) {
  const current=++generation
  clearInterval(timer)
  const [, route='reports', key, page='0'] = location.hash.match(/^#(report|reports|packages)(?:\/([0-9a-f]+)(?:\/(\d+))?)?$/) || []
  try {
    const result=await api(route==='report'?'/api/reports/'+key+'?page='+page:'/api/dashboard')
    if(current!==generation) return
    $('header').hidden=false
    document.querySelectorAll('nav a').forEach(a=>a.classList.toggle('active', a.dataset.tab===(route==='packages'?'packages':'reports')))
    chartObserver?.disconnect()
    if(route==='report') renderDetail(result, Number(page))
    else {
      data=result
      if(route==='packages') {
        renderPackages()
        if (data.packages.some(p=>p.state==='running')) timer=setInterval(()=>load(),6000)
      } else renderReports()
    }
    if(refresh) toast('数据已刷新')
  } catch(err) {
    if (current===generation)
      view.innerHTML=`<div class="empty">${esc(err.message)}<button data-action="refresh">重试</button><a class="link" href="#reports">返回评测报告</a></div>`
  }
}
document.addEventListener('click',async e=>{
  if (e.target.closest('.pick')) return
  const target=e.target.closest('button,a,[data-report]')
  const action=target?.dataset.action
  if (!target) return
  const {start, tasks, batch, metric, report, resume, log, history:historyId}=target.dataset
  if (target.dataset.software !== undefined) {
    filters.software = target.dataset.software
    filters.page = 1
    renderReports()
    $('.software-bar [aria-pressed="true"]').focus({preventScroll:true})
    return
  }
  if (target.dataset.decision) return openDecision(target.dataset.decision)
  if (historyId) {
    filters=defaults()
    filters.task=data.reports.find(r=>r.id===historyId).task
    renderReports()
    return
  }
  if (resume) return showPackage(resume,true,true,3,true)
  if (log) {
    popup('Agent 日志','<p class="muted">当前批次最近 32 KiB，每 6 秒刷新</p><pre id="agent-log"></pre>')
    const el=$('#agent-log')
    const refresh=async()=>{
      if (!el.isConnected || !dialog.open) return
      try {
        el.textContent=(await api('/api/logs/'+encodeURIComponent(log))).text
        el.scrollTop=el.scrollHeight
        setTimeout(refresh,6000)
      } catch(err) { el.textContent=err.message }
    }
    return refresh()
  }
  if (start || tasks) showPackage(start||tasks,!!start,!!tasks)
  if (report) location.hash='report/'+report
  if (metric) { filters.metric=metric; updateList() }
  if (batch) { filters=defaults();filters.query=batch;location.hash='reports' }
  switch(action) {
    case 'download-overview': return downloadOverview(target)
    case 'refresh': return load(true)
    case 'help': return guide()
    case 'upload': return uploadDialog()
    case 'choose': return $('#file').click()
    case 'close': return dialog.close()
    case 'sort': filters.desc=!filters.desc;filters.page=1;updateList();break
    case 'prev': case 'next':
      filters.page+=action==='prev'?-1:1; updateList(); $('.list').scrollIntoView(); break
    case 'reset': filters=defaults();renderReports();break
  }
})
window.onhashchange=()=>{dialog.close();window.scrollTo(0,0);load()}
window.onpageshow=e=>{if(e.persisted) load()}
load()
