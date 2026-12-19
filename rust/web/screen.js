'use strict';
const $ = selector => document.querySelector(selector);
const make = (tag, cls, text) => {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  if (text != null) el.textContent = text;
  return el;
};
const icon = (name, cls = '') => {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('class', 'i ' + cls);
  svg.setAttribute('aria-hidden', 'true');
  const use = document.createElementNS(svg.namespaceURI, 'use');
  use.setAttribute('href', '#' + name);
  svg.append(use);
  return svg;
};
const root = document.documentElement;
const nav = $('nav');
let inventory=null, host=null, working=false, routeState=null;
const connection = $('#connection');
const taskPanel = $('#taskPanel');
let sectionScroll=0;
let inbox=null, activeTask=null, section=null, posting=false, seenProject=null, since=0;
let allOutputs=false, versionA=null, versionB=null;
const drafts=new Map(), sendIds=new Map(), memory=new Map();
let connections = new Map(), selected = null, pending = null;
let data = null, view = 'devices', filter = null, lastRequest = 0;
let tip;
function notify(text) {
  clearTimeout(tip);
  $('#notice').textContent = text;
  tip = setTimeout(() => { $('#notice').textContent = ''; }, 3200);
}

// A small displacement lens on a procedural ribbon, drawn only when a control changes.
// Text lives above the refracted layer to stay crisp at every scale.
function drawLens() {
  const canvas = $('#lens');
  const ctx = canvas.getContext('2d');
  if (!ctx || !canvas.clientWidth) return;
  const ratio = Math.min(2, window.devicePixelRatio || 1);
  const w = canvas.width = Math.round(canvas.clientWidth * ratio);
  const h = canvas.height = Math.round(canvas.clientHeight * ratio);
  const dark = root.dataset.theme === 'dark';
  const image = ctx.createImageData(w,h);
  const pixels = image.data;
  const radius = h / 2 - 4 * ratio;
  const segment = (w-8*ratio)/3;
  const start = 4*ratio+['devices','slots','tasks'].indexOf(view)*segment;
  const end = start+segment;
  for (let y = 0; y < h; y++) {
    for (let x = 0; x < w; x++) {
      const dx = x - Math.min(end-radius, Math.max(start+radius, x));
      const dy = y-h/2;
      const dist = Math.hypot(dx,dy)/radius;
      const edge = dist < 1 ? Math.pow(dist, 5) : 0;
      const u = (x - dx*edge*.74)/w;
      const v = (y - dy*edge*.74)/h;
      const wave = Math.sin(6.5*u + 2.8*v)*.5+.5;
      const sheen = Math.exp(-Math.pow(6*(v+.5*u-.51),2));
      const i = 4*(w*y+x);
      pixels[i] = 42 + 112*wave + sheen*83 + edge*120;
      pixels[i+1] = 153 + 55*(1-wave) + edge*90;
      pixels[i+2] = 255;
      pixels[i+3] = (dark ? 54 : 42)+edge*103+sheen*24;
    }
  }
  ctx.putImageData(image,0,0);
}
function displayTheme() {
  const dark = root.dataset.theme === 'dark';
  const title = dark ? '라이트 모드로 전환' : '다크 모드로 전환';
  $('#themeBtn').setAttribute('aria-label', title);
  $('#themeBtn').title = title;
  $('#themeBtn').replaceChildren(icon(dark ? 'sun' : 'moon'));
  drawLens();
}
$('#themeBtn').onclick = () => {
  root.dataset.theme = root.dataset.theme === 'dark' ? 'light' : 'dark';
  try { localStorage.setItem('pocketcrew.theme', root.dataset.theme); } catch {}
  displayTheme();
};
displayTheme();
if (window.ResizeObserver) new ResizeObserver(drawLens).observe(nav);

const stages = [
  ['확인 필요','attention',['blocked','expired','rejected']],
  ['검수 대기','active',['review_ready','gate_ready']],
  ['반영 중','active',['landing']],
  ['진행 중','active',['running','reviewing']],
  ['대기','other',['queued']],
  ['완료','done',['done']],
  ['취소','other',['cancelled']]
];
const wording = {blocked:'진행 불가',expired:'작업 기한 만료',rejected:'검수 반려',review_ready:'검수 요청',gate_ready:'기기 검사 대기',reviewing:'검수 중',running:'작업 중',landing:'반영 중',queued:'대기',done:'완료',cancelled:'취소'};
const more = new Map();
function groupsForView() {
  if (view === 'slots') {
    const groups = new Map();
    for (const slot of data.slots) {
      if (!groups.has(slot.provider)) groups.set(slot.provider, {name:slot.provider, rows:[]});
      groups.get(slot.provider).rows.push(slot);
    }
    return [...groups.values()];
  }
  const tasks = data.project?.tasks || [];
  const unknown = tasks.filter(task => !Object.hasOwn(wording,task.status));
  const groups = stages.map(([name,tone,kinds]) => ({name, tone, rows:tasks.filter(task => kinds.includes(task.status))}));
  if (unknown.length) groups.push({name:'기타', tone:'other', rows:unknown});
  return groups.filter(group => group.rows.length);
}
function marker(tone) {
  const dot = make('span','dot');
  if (tone) dot.dataset.tone = tone;
  return dot;
}
const states = new Map([
  ['unbound',['미연결','other']],
  ['switched',['로그인 변경','attention','다른 계정으로 전환되어 기존 슬롯의 배정을 보류합니다.']],
  ['pool_limited',['일부 한도 소진','attention','조회 전용입니다. 모델 그룹별 잔량을 확인하세요.']],
  ['pending',['조회 전','other','상태 확인을 누르면 이 슬롯의 로그인과 한도를 조회합니다.']],
  ['available',['사용 가능','done']],
  ['busy',['사용 중','active','사용 중에는 연결을 변경하거나 상태를 확인할 수 없습니다.']],
  ['limited',['한도 소진','attention','한도가 초기화되면 상태를 다시 확인하세요.']],
  ['stale',['재확인 필요','attention','최근 10분 이내의 기록이 없습니다. 아래는 마지막 조회 결과입니다.']],
  ['refresh',['재확인 필요','attention','한도 초기화 시각이 지났습니다. 상태를 다시 확인하세요.']],
  ['offline',['로그인 확인','attention','실행 위치에서 공식 CLI 로그인을 확인하세요.']],
  ['observe_only',['조회 전용','other','현재 이 연결은 작업을 실행할 수 없습니다.']],
  ['unknown',['한도 미확인','other','모델별 남은 한도를 확인할 수 없습니다.']]
]);
const slotId = key => JSON.stringify([key.provider,key.number]);
const slotName = row => row.provider + ' ' + row.number;
function stateOf(entry) {
  return states.get(entry ? entry.state : 'unbound') ?? states.get('unknown');
}
function stateLabel(entry) {
  const [text,tone] = stateOf(entry);
  const label = make('span','stateLabel');
  label.dataset.tone=tone;
  label.append(marker(tone), text);
  return label;
}
function ledgerSlot(slot) {
  const ledger=data.account_ledger;
  if(!ledger||!slot)return null;
  const matches=key=>key&&key.number===slot.number&&key.provider.toLowerCase()===slot.provider.toLowerCase();
  const account=ledger.accounts.find(matches);
  if(!account?.identified)return null;
  const devices=[],last=[];
  for(const device of ledger.devices){
    const active=device.bindings.find(b=>matches(b.slot));
    const binding=active??device.bindings.find(b=>matches(b.last_slot));
    if(binding)(active?devices:last).push({...device,binding});
  }
  return {account,devices,last};
}
function slotLine(row) {
  const el = make('button','slot');
  el.type='button';
  el.dataset.slot=slotId(row);
  el.setAttribute('aria-expanded',String(!!selected && slotId(selected)===el.dataset.slot));
  el.setAttribute('aria-controls','connection');
  const name=make('span','slotName');
  name.append(make('strong','',slotName(row)));
  if (row.label) name.append(make('span','slotAlias',row.label));
  const ledger=ledgerSlot(row);
  const entry=connections.get(el.dataset.slot);
  if(ledger){
    const count=ledger.devices.length;
    const recent=ledger.account.windows.filter(w=>w.current&&w.name!=='5h');
    const detail=make('span','slotAlias',[
      count?'기기 '+count+'대':'로그인 미확인',
      ...recent.map(w=>(w.pool==='*'?'':w.pool+' ')+percent(w.remaining))
    ].join(' · '));
    detail.title=ledger.devices.map(d=>d.name).join(', ');
    name.append(detail);
  }
  el.append(icon('slots'),name,stateLabel(entry??(ledger?.devices.length?{state:'observe_only'}:null)),icon('arrow','arrow'));
  el.onclick=()=>openConnection(row);
  return el;
}
function taskLine(row,tone) {
  const el = make('button','task');
  el.type='button';
  el.dataset.task=String(row.id);
  el.setAttribute('aria-controls','taskPanel');
  el.setAttribute('aria-expanded',String(!taskPanel.hidden && activeTask===row.id));
  const person = row.status === 'reviewing' ? row.reviewer : row.worker;
  const count=inbox?.decisions.filter(d=>d.id===row.id && d.status==='open').length;
  const request=byTask('requests',row.id).sort((a,b)=>b.followup_job_id-a.followup_job_id)[0];
  const pendingRequest=['requested','received','started'].includes(request?.status);
  const label=count?'결정 '+count+'건':pendingRequest?'결과물 '+(request.status==='requested'?'응답 대기':statusName(request.status)):person || wording[row.status] || '—';
  el.append(marker(tone),make('b','',row.title),make('span',count?'who actionable':'who',label),icon('arrow','arrow'));
  el.onclick=()=>{
    if(posting) return;
    if(!taskPanel.hidden && activeTask===row.id && !section) return closePanel();
    section=null;openTask(row.id);
  };
  return el;
}
function showFilters(groups, title, total) {
  const box=$('#filters');
  const choices=[{name:null,rows:{length:total}},...groups];
  const unit=view==='slots'?'개':'건';
  const narrow=$('#narrowFilter');
  narrow.replaceChildren(...choices.map((g,i)=>new Option((g.name??title)+' · '+g.rows.length+unit,String(i),false,filter===g.name)));
  narrow.disabled=false;
  narrow.setAttribute('aria-label','목록 필터');
  const select=(choice)=>{
    closeConnection();
    filter=choice.name;
    $('#query').value='';
    const index=choices.indexOf(choice);
    narrow.selectedIndex=index;
    for(const [i,button] of controls.entries()) button.setAttribute('aria-pressed',String(i===index));
    renderList();
  };
  narrow.onchange=()=>select(choices[narrow.selectedIndex]);
  const controls=choices.map(group=>{
    const button=make('button');
    const mark=group.name===null ? icon('grid') : marker(group.tone);
    button.append(mark,make('span','name',group.name ?? title),make('span','count',group.rows.length+unit));
    button.setAttribute('aria-pressed',String(filter===group.name));
    button.onclick=()=>select(group);
    return button;
  });
  box.replaceChildren(...controls);
}
function renderList() {
  const result = $('#list');
  result.replaceChildren();
  const slots = view === 'slots';
  const query = $('#query').value.trim().toLowerCase();
  const groups=groupsForView();
  for (const {name,rows,tone} of groups) {
    if (filter!==null && filter!==name) continue;
    const matches=rows.filter(row=>{
      // A probe or a bind can change the status used by the current search.
      if(slots && selected && slotId(selected)===slotId(row)) return true;
      const entry=slots ? connections.get(slotId(row)) : null;
      const fields=slots ? [row.provider,row.number,row.label,stateOf(entry)[0],entry?.endpoint.driver,entry?hostName(entry.endpoint.host):'',entry?.endpoint.profile]
        : [row.id,row.title,row.scope,row.worker,row.reviewer,wording[row.status],row.gate,row.commit,row.reason];
      if(slots)fields.push(...(ledgerSlot(row)?.devices??[]).map(d=>d.name));
      return fields.join(' ').toLowerCase().includes(query);
    });
    if (!matches.length) continue;
    if (slots) {
      for(const row of matches) {
        result.append(slotLine(row));
        if(selected && slotId(selected)===slotId(row)) result.append(connection);
      }
      continue;
    }
    const group=make('details','group');
    const heading=make('summary');
    const key=view+':'+name;
    group.open=query || filter!==null || more.get(key)!==false;
    group.ontoggle=()=>{ if (group.isConnected && !query && filter===null) more.set(key,group.open); };
    heading.append(marker(tone),make('span','',name),make('span','count',matches.length+'건'),icon('arrow','arrow'));
    group.append(heading,...matches.map(row=>taskLine(row,tone)));
    result.append(group);
  }
  if (!result.children.length) result.append(make('p','noResult','검색 결과가 없습니다.'));
}
function render() {
  renderBrief();
  const lead=data.project?.lead;
  $('#lead').textContent=data.project_unavailable?'작업 장부 확인 필요':
    lead?.active?'리드  ·  '+lead.leader:lead?'활성 리드 없음':'프로젝트 미연결';
  $('#devicePanel').hidden=view!=='devices';
  $('#peerBadge').parentElement.classList.toggle('deviceNav',view==='devices');
  if(view==='devices') {
    $('#surface').classList.toggle('empty',false);
    $('aside').hidden=false;
    $('.toolbar').hidden=$('.blank').hidden=true;
    $('#list').replaceChildren();
    renderDevices();
    return;
  }
  const slots = view==='slots';
  const groups=groupsForView();
  const count=groups.reduce((n,g)=>n+g.rows.length,0);
  const blank=!count;
  const title=slots?'전체 슬롯':'전체 작업';
  $('#surface').classList.toggle('empty',blank);
  $('aside').hidden=$('.toolbar').hidden=blank;
  $('.blank').hidden=!blank;
  $('#list').replaceChildren();
  if (blank) {
    const unavailable=!slots && data.project_unavailable;
    $('.blank .art .i use').setAttribute('href',slots?'#slots':'#tasks');
    $('#emptyTitle').textContent=slots?'연결된 슬롯이 없습니다':unavailable?'작업 장부를 열 수 없습니다':'등록된 작업이 없습니다';
    $('#emptyText').textContent=slots?'기기에서 사용할 CLI를 연결하면 슬롯이 만들어집니다.':
      unavailable?'연결한 장부의 경로와 형식을 확인하세요.':'리드가 작업을 등록하면 여기에서 진행 상황을 볼 수 있습니다.';
    $('#first').hidden=!slots;
    $('#firstTask').hidden=slots || unavailable;
  } else {
    $('#add').hidden=!slots;
    $('#title').textContent=slots?'슬롯 목록':'작업 현황';
    $('#groupTitle').textContent=slots?'프로바이더':'작업 상태';
    if (!groups.some(g=>g.name===filter)) filter=null;
    showFilters(groups,title,count);
    renderList();
  }
}
function navigate(name) {
  if (!data || posting) return;
  closePanel(false);
  if(view===name) return;
  closeConnection();
  if(!working) deviceMessage('');
  view=name;
  nav.dataset.view=name;
  filter=null;
  $('#query').value='';
  $('#deviceView').setAttribute('aria-pressed',String(view==='devices'));
  $('#slotView').setAttribute('aria-pressed',String(view==='slots'));
  $('#taskView').setAttribute('aria-pressed',String(view==='tasks'));
  drawLens();
  render();
}
$('#deviceView').onclick=()=>navigate('devices');
$('#slotView').onclick=()=>navigate('slots');
$('#taskView').onclick=()=>navigate('tasks');
$('#setupSlots').onclick=()=>navigate('devices');
$('#query').oninput=()=>{closeConnection();renderList();};

const headers={'X-PocketCrew':'dashboard'};
async function readInbox() {
  try {
    const response=await fetch('/api/inbox',{headers,cache:'no-store'});
    if(response.ok) {
      const result=await response.json();
      if(['decisions','outputs','requests'].every(k=>Array.isArray(result[k]))) return result;
    }
  } catch {}
  return null;
}
async function refresh(manual=false) {
  const key=++lastRequest;
  $('#surface').setAttribute('aria-busy','true');
  try {
    const response=await fetch('/api/overview',{headers,cache:'no-store'});
    if (!response.ok) throw Error();
    const [result,box,devices]=await Promise.all([response.json(),readInbox(),readDevices()]);
    if(key!==lastRequest)return;
    const changed=JSON.stringify(result)!==JSON.stringify(data) || JSON.stringify(box)!==JSON.stringify(inbox) || JSON.stringify(devices)!==JSON.stringify(inventory);
    const panelChanged=!taskPanel.hidden && !posting &&
      (JSON.stringify(box)!==JSON.stringify(inbox) || JSON.stringify(result.project?.tasks)!==JSON.stringify(data?.project?.tasks));
    inventory=devices;
    data=result;
    inbox=box;
    recordVisit();
    if(changed || $('#stamp').textContent==='연결 끊김') {
      connections=new Map((result.connections ?? []).map(entry=>[slotId(entry.key),entry]));
      for(const account of result.observed_accounts??[]){
        if(!account.observe_only)continue;
        const pinned=account.pinned_slot&&connections.get(slotId(account.pinned_slot));
        if(pinned&&pinned.state==='pending'&&!result.accounts_stale)pinned.state='switched';
        if(!account.slot||connections.has(slotId(account.slot)))continue;
        connections.set(slotId(account.slot),{
          key:account.slot,endpoint:{driver:account.driver},monitorOnly:true,
          observed_at:result.accounts_at,observation:{windows:account.windows},
          state:result.accounts_stale?'stale':account.usage==='limited'?'pool_limited':'observe_only'
        });
      }
      if(selected && !data.slots.some(slot=>slotId(slot)===slotId(selected))) closeConnection();
      const active=document.activeElement?.dataset?.slot;
      const scroll=$('#list').scrollTop;
      render();
      $('#list').scrollTop=scroll;
      if(selected && !pending) renderConnection();
      if (active) focusSlot(active);
    } else renderBrief();
    if(panelChanged && !taskPanel.hidden) updatePanel();
    $('#stamp').textContent=new Date().toLocaleTimeString('ko-KR',{hour12:false})+' 갱신';
    if(manual) notify('최신 장부를 읽었습니다.');
    return true;
  } catch {
    if(key!==lastRequest)return;
    $('#stamp').textContent='연결 끊김';
    $('#lead').textContent=data?'마지막 조회 기록':'';
    if(!data) $('#list').replaceChildren(make('p','noResult','대시보드를 실행한 뒤 새로고침하세요.'));
    if(manual) notify('장부를 읽을 수 없습니다.');
  } finally {
    if(key===lastRequest) $('#surface').setAttribute('aria-busy','false');
  }
}
const drivers=new Map([['codex','Codex'],['agy','Antigravity'],['claude','Claude Code'],['grok','Grok']]);
const driverName=driver=>drivers.get(driver) ?? driver;
const profileName=profile=>profile?'프로필 '+profile:'기본 프로필';
const deviceFor=host=>inventory?.devices.find(device=>device.host===host);
const hosts=()=> (inventory?.devices ?? []).map(d=>d.host);
const machineName=d=>d.name || d.os;
const systemName=d=>({windows:'Windows',macos:'macOS',linux:'Linux'}[d.os] || d.os);
const deviceLabel=d=>machineName(d)+' · '+systemName(d)+' · '+d.id.slice(0,8);
const hostName=route=>deviceFor(route)?deviceLabel(deviceFor(route)):'등록 정보 없음';
let selectedId=null,addingDevice=false;
const sessionSources=new Map([['claude_agents','Claude Code'],['history_file','기기 기록'],['process','프로세스 목록'],['agy_list','Antigravity'],['grok_list','Grok']]);
const expandedSessions=new Map();
async function readDevices() {
  try {
    const response=await fetch('/api/devices',{headers,cache:'no-store'});
    if(response.ok) {
      const result=await response.json();
      if(Array.isArray(result.hosts) && Array.isArray(result.devices)) return result;
    }
  } catch {}
  return null;
}
function showHosts() {
  const registered=inventory?.devices ?? [];
  const active=registered.find(d=>d.id===selectedId) ?? registered[0];
  if(!active) addingDevice=true;
  if(!addingDevice && active) {
    selectedId=active.id;
    host=active.host;
  }
  const choose=id=>{
    if(working) return;
    addingDevice=!id;
    selectedId=id;
    host=null;
    routeState=null;
    deviceMessage('');
    renderDevices();
    if(document.activeElement!==narrow) {
      const selected=$('#filters').querySelector('[aria-pressed=true]');
      selected?.focus({preventScroll:true});
    }
  };
  $('#groupTitle').textContent='로컬 · SSH '+registered.length+'대';
  const narrow=$('#narrowFilter');
  narrow.disabled=working;
  narrow.setAttribute('aria-label','로컬 및 SSH 기기');
  narrow.replaceChildren(...registered.map(d=>new Option(deviceLabel(d),d.id,false,!addingDevice && selectedId===d.id)),
    new Option('＋ 기기 등록','',false,addingDevice));
  narrow.onchange=()=>choose(narrow.value);
  const add=button('＋ 기기 등록',()=>choose(null),'hostChoice');
  add.disabled=working;
  add.setAttribute('aria-pressed',String(addingDevice));
  $('#filters').replaceChildren(...registered.map(d=>{
    const item=button('',()=>choose(d.id),'hostChoice');
    item.dataset.device=d.id;
    item.setAttribute('aria-pressed',String(!addingDevice && d.id===selectedId));
    item.disabled=working;
    const name=make('span','name',machineName(d));
    name.append(make('small','deviceStamp',systemName(d)+' · '+d.id.slice(0,8)));
    item.append(icon('device'),name);
    return item;
  }),add);
}
let tipIndex=0;
let openHelp=null;
function dismissHelp(){
  if(openHelp){openHelp.tip.hidden=true;openHelp=null;}
}
document.addEventListener('keydown',e=>{if(e.key==='Escape') dismissHelp();});
document.addEventListener('pointerdown',e=>{
  if(openHelp && !openHelp.box.contains(e.target)) dismissHelp();
});
function helpHeading(title,description,controlId){
  const row=make('div','helpHeading');
  const box=make('span','tipBox');
  const trigger=button('i',()=>{},'tipButton');
  trigger.setAttribute('aria-label',title+' 도움말');
  const tip=make('span','infoTip',description);
  tip.id='tip-'+(++tipIndex);
  tip.hidden=true;
  tip.setAttribute('role','tooltip');
  trigger.setAttribute('aria-describedby',tip.id);
  const show=()=>{
    if(openHelp?.box!==box) dismissHelp();
    openHelp={box,tip};
    tip.hidden=false;
    const anchor=trigger.getBoundingClientRect();
    const width=tip.offsetWidth;
    tip.style.left=Math.max(10,Math.min(anchor.left-16,innerWidth-width-10))+'px';
    tip.style.top=(anchor.bottom+tip.offsetHeight+12<innerHeight?anchor.bottom+4:Math.max(6,anchor.top-tip.offsetHeight-4))+'px';
  };
  const hide=()=>{if(openHelp?.box===box)dismissHelp();};
  let touch=false;
  trigger.onpointerdown=e=>{touch=e.pointerType==='touch';};
  box.onpointerenter=e=>{if(e.pointerType==='mouse')show();};
  box.onpointerleave=e=>{if(e.pointerType==='mouse'&&!trigger.matches(':focus-visible'))hide();};
  trigger.onfocus=()=>{if(trigger.matches(':focus-visible'))show();};
  trigger.onblur=hide;
  trigger.onclick=()=>{if(touch && !tip.hidden)hide();else show();touch=false;};
  box.append(trigger,tip);
  const heading=make('h2');
  if(controlId) {
    const label=make('label','',title);
    label.htmlFor=controlId;
    heading.append(label);
  } else heading.textContent=title;
  row.append(heading,box);
  return row;
}
window.addEventListener('resize',dismissHelp);
document.addEventListener('scroll',dismissHelp,true);
const routeMessages=new Map([
  ['node_present','연결 도구가 응답하지 않습니다. 원격 기기에서 도구 버전을 확인하세요.'],
  ['python_missing','원격 기기에 Python 3을 설치한 뒤 다시 확인하세요.'],
  ['platform_unsupported','이 기기는 자동 설치를 지원하지 않습니다. 다른 경로를 선택하세요.'],
  ['bundle_invalid','설치 파일을 확인하지 못했습니다. PocketCrew 배포 파일을 다시 풀어 주세요.'],
  ['ssh_unavailable','SSH에 연결하지 못했습니다. 기기의 전원과 SSH 설정을 확인하세요.'],
  ['timeout','응답 시간이 초과됐습니다. 잠시 후 다시 확인하세요.'],
  ['custom_path','사용자 지정 경로에 있는 연결 도구를 확인하세요.'],
  ['install_failed','설치하지 못했습니다. 원격 계정의 쓰기 권한을 확인하세요.'],
  ['install_unconfirmed','설치 결과를 확인하지 못했습니다. 먼저 연결 상태를 다시 확인하세요.'],
  ['device_changed','기기 ID가 달라졌습니다. 선택한 경로가 맞는지 확인하세요.'],
  ['registry_conflict','기기 정보를 저장하지 못했습니다. 목록을 새로고침하세요.'],
  ['busy','이미 확인 중입니다. 잠시 후 다시 시도하세요.'],
  ['invalid_route','연결 경로가 바뀌었습니다. 목록을 새로고침하세요.'],
  ['node_missing','원격 기기에서 PocketCrew 연결 도구를 확인하세요.'],
  ['unavailable','연결을 확인하지 못했습니다. 잠시 후 다시 확인하세요.']
]);
const routeProgress=new Map([
  ['checking','연결 확인 중…'],['installing','설치 중…'],['registering','등록 중…']
]);
function routeError(code) {
  return routeMessages.get(code) ?? routeMessages.get('unavailable');
}
function enrollmentRoutes() {
  return inventory ? [null,...new Set(inventory.hosts)].filter(route=>!deviceFor(route)) : [];
}
function canInstall() {
  return addingDevice && !working && !!host && routeState?.host===host &&
    routeState.phase==='missing' && enrollmentRoutes().includes(host);
}
function showEnrollment(area) {
  const candidates=enrollmentRoutes();
  if(!candidates.includes(host)) host=candidates[0] ?? null;
  if(routeState?.host!==host) routeState=null;
  $('#deviceTitle').textContent='기기 등록';
  $('#deviceMeta').textContent='';
  $('#enrollment').hidden=!candidates.length;
  if(!candidates.length) {
    routeState=null;
    area.append(make('p','deviceHint','추가할 기기가 없습니다. 새 원격 기기는 SSH 설정에 연결 경로를 추가한 뒤 새로고침하세요.'));
    return;
  }
  const picker=$('#routePicker');
  picker.disabled=working;
  picker.replaceChildren(...candidates.map((route,i)=>new Option(route?'SSH · '+route:'이 컴퓨터',String(i),false,host===route)));
  picker.onchange=()=>{
    host=candidates[picker.selectedIndex];
    routeState=null;
    deviceMessage('');
    dismissHelp();
    showRouteStatus();
  };
  showRouteStatus();
}
function showRouteStatus() {
  const install=canInstall();
  const phase=routeState?.phase;
  const retry=phase==='error';
  const progress=routeProgress.get(phase);
  const help=install ? '선택한 SSH 계정의 ~/.pocketcrew/bin/crew-run에 설치하고 기기를 등록합니다. 기존 파일은 덮어쓰지 않습니다.' :
    'SSH 별칭은 연결에만 씁니다. 확인한 기기명과 운영체제, 고유 ID를 등록합니다.';
  $('#routeHeading').replaceChildren(helpHeading('연결 경로',help,'routePicker'));
  const feedback=$('#routeFeedback');
  feedback.dataset.state=phase ?? 'idle';
  // Keep the install target away from a second click on the discovery button.
  const installing=phase==='installing' || phase==='registering';
  feedback.parentElement.classList.toggle('needsInstall',install || installing);
  if(install || installing) {
    const ready=make('span','sshReady');
    ready.append(icon('check'),'SSH 연결됨');
    feedback.replaceChildren(ready);
    if(install) feedback.append('원격 기기에 PocketCrew 연결 도구가 필요합니다.');
  } else feedback.textContent=retry ? routeError(routeState.code) : '';
  $('#install').hidden=!install;
  const action=$('#enrollAction');
  action.hidden=install;
  action.disabled=working;
  action.replaceChildren(icon(progress||retry?'sync':'device'),progress ?? (retry?'다시 확인':'연결하고 등록'));
}
function deviceMessage(message,error=false) {
  const feedback=$('#deviceFeedback');
  feedback.textContent=message;
  feedback.dataset.error=String(error);
}
function manageSlot(key) {
  const slot=data.slots.find(row=>slotId(row)===slotId(key));
  if(!slot) return deviceMessage('슬롯 정보가 변경됐습니다. 새로고침하세요.',true);
  navigate('slots');
  openConnection(slot);
}
function providerRow(device,provider) {
  const {driver,profile,slot,signed_in,account}=provider;
  const row=make('div','providerRow');
  const label=make('div','providerName');
  const login=signed_in===true?'로그인 확인':signed_in===false && driver!=='grok'?'로그인 필요':'로그인 미확인';
  const detail=[profileName(profile),login];
  if(account) detail.push('계정 '+account);
  if(provider.changed) detail.push('계정 변경으로 배정 중지 · 연결 해제 후 다시 연결하세요');
  label.append(make('strong','',driverName(driver)),make('p','',detail.join(' · ')));
  row.append(label);
  const action=button('',()=>slot?manageSlot(slot):deviceAction('connect',{id:device.id,driver,profile:profile ?? null}),'providerAction');
  action.dataset.profile=profile ?? '';
  action.disabled=working;
  if(slot) {
    action.dataset.manage=driver;
    action.textContent=slotName(slot);
    action.append(icon('arrow','arrow'));
    action.setAttribute('aria-label',slotName(slot)+' 슬롯 관리');
    row.append(stateLabel(connections.get(slotId(slot))));
  } else {
    action.dataset.connect=driver;
    action.textContent='연결';
    action.setAttribute('aria-label',driverName(driver)+' '+profileName(profile)+' 연결');
    action.disabled=working || !drivers.has(driver);
  }
  row.append(action);
  return row;
}
function sessionsPanel(items,state,title) {
  const group=make('details','sessionGroup disclosure');
  group.dataset.state=state;
  const summary=make('summary','',title+(items.length?' '+items.length+'개':' · 확인된 항목 없음'));
  summary.append(icon('arrow','arrow'));
  group.append(summary);
  const sectionKey=JSON.stringify([host,state]);
  group.open=items.length>0 && (expandedSessions.get(sectionKey) ?? state==='live');
  group.ontoggle=()=>{if(group.isConnected && items.length) expandedSessions.set(sectionKey,group.open);};
  if(!items.length) group.append(make('p','','조회가 지연되거나 CLI에서 정보를 제공하지 않는 경우에도 목록이 비어 있을 수 있습니다.'));
  for(const item of items) {
    const row=make('div','sessionRow');
    const info=[driverName(item.driver)];
    if(item.profile && state!=='process') info.push(profileName(item.profile));
    const source=sessionSources.get(item.source);
    if(source && !info.includes(source)) info.push(source);
    row.append(make('span','',info.join(' · ')),make('code','',item.id),make('time','',when(item.at)));
    group.append(row);
  }
  return group;
}
function renderDevices() {
  dismissHelp();
  showHosts();
  const area=$('#inventory');
  area.replaceChildren();
  const device=deviceFor(host);
  $('#deviceTitle').textContent=device ? machineName(device) : '기기 등록';
  $('#deviceMeta').textContent=device?[systemName(device),device.arch,'ID '+device.id.slice(0,8),device.host?'원격':'로컬',when(device.at)+' 확인'].filter(Boolean).join(' · '):
    '';
  $('#discoverText').textContent=working?'처리 중':device?'다시 확인':'기기 확인';
  $('#discover').disabled=working || !inventory;
  $('#discover').hidden=addingDevice || !device;
  $('#enrollment').hidden=true;
  if(!inventory || !addingDevice) routeState=null;

  if(!inventory) {
    area.append(make('p','deviceHint','기기 목록을 읽을 수 없습니다. 오른쪽 위에서 새로고침하세요.'));
    return;
  }
  if(addingDevice || !device) return showEnrollment(area);
  const providers=device.providers ?? [];
  const sessions=device.sessions ?? [];
  const providerList=make('section','providerList');
  providerList.append(helpHeading('공식 CLI '+providers.length+'개','연결하면 프로바이더별로 슬롯 번호가 붙습니다. 로그인과 한도는 이 기기의 사용자 기준입니다.'));
  for(const provider of providers) providerList.append(providerRow(device,provider));
  if(!providers.length) providerList.append(make('p','deviceHint','공식 CLI를 찾지 못했습니다. 설치 후 기기를 다시 확인하세요.'));
  area.append(providerList,helpHeading('세션과 프로세스','마지막 확인 시점의 기록입니다. 프로세스만으로는 세션이나 사용 계정을 알 수 없습니다.'));
  for(const [state,title] of [['live','공식 CLI가 확인한 세션'],['history','과거 세션 기록'],['process','실행 중인 프로세스']]) {
    const shown=sessions.filter(item=>(item.source==='process'?'process':item.state)===state);
    area.append(sessionsPanel(shown,state,title));
  }

}
async function postDevice(action,body) {
  const response=await fetch('/api/'+action,{
    method:'POST',headers:{...headers,'Content-Type':'application/json'},body:JSON.stringify(body)
  });
  const result=await response.json();
  if(!response.ok) {
    const code=response.status===409 ? result?.error :
      response.status===429 ? 'busy' : response.status===400 ? 'invalid_route' : 'unavailable';
    return {error:routeMessages.has(code) ? code : 'unavailable'};
  }
  return {result};
}
async function deviceAction(action,body) {
  if(working || pending || !inventory) return;
  const slot=action==='connect';
  const installing=action==='install';
  const enroll=addingDevice && !slot;
  const origin=host;
  if(installing && !canInstall()) return;
  if(enroll && !enrollmentRoutes().includes(origin)) return;
  const current=()=>enroll && addingDevice && origin===host && enrollmentRoutes().includes(origin);
  working=true;
  routeState=enroll ? {host:origin,phase:installing?'installing':'checking'} : null;
  renderDevices();
  deviceMessage(enroll?'':slot?'슬롯을 연결하고 있습니다.':'기기의 CLI와 세션을 확인하고 있습니다.');
  let feedback='',failed=false;
  function fail(code) {
    failed=true;
    feedback=routeError(code);
    if(current()) routeState={host:origin,phase:'error',code};
  }
  try {
    if(installing) {
      const {result,error}=await postDevice('install',body);
      if(error || result?.ok!==true) {
        fail(error ?? 'install_unconfirmed');
        return;
      }
      if(!current()) {
        fail('invalid_route');
        return;
      }
      routeState={host:origin,phase:'registering'};
      showRouteStatus();
    }
    const {result,error}=await postDevice(slot?'connect':'discover',body);
    if(error || !(slot?result?.slot:result?.device?.id)) {
      if(slot) {
        failed=true;
        feedback='슬롯을 연결하지 못했습니다. 기기를 다시 확인하세요.';
        await refresh();
      } else if(error==='node_missing' && !installing && origin && current()) {
        routeState={host:origin,phase:'missing'};
        feedback='PocketCrew 연결 도구가 필요합니다.';
      } else fail(installing && error==='node_missing'?'install_unconfirmed':error ?? 'unavailable');
    } else {
      if(!slot && (!enroll || current())) {
        selectedId=result.device.id;
        addingDevice=false;
        routeState=null;
      }
      feedback=slot?slotName(result.slot)+'에 연결했습니다.':'';
      if(!await refresh() || !inventory) {
        feedback+=' 최신 목록을 불러오려면 새로고침하세요.';
        failed=true;
      }
    }
  } catch {
    fail(installing?'install_unconfirmed':'unavailable');
  } finally {
    working=false;
    if(view==='devices') {
      renderDevices();
      if(document.activeElement===document.body) {
        const next=slot && [...document.querySelectorAll('.providerAction')].find(node=>
          (node.dataset.manage || node.dataset.connect)===body.driver && node.dataset.profile===(body.profile ?? ''));
        (next || (addingDevice?$('#routePicker'):$('#discover'))).focus({preventScroll:true});
      }
    }
    if(view!=='devices' || origin!==host) notify(feedback || '기기 정보를 갱신했습니다.');
    else if(!current()) deviceMessage(feedback,failed);
  }
}
$('#install').onclick=event=>{
  if(event.detail<=1) deviceAction('install',{host});
};
$('#enrollAction').onclick=$('#discover').onclick=()=>deviceAction('discover',{host});
$('#first').onclick=$('#add').onclick=$('#findDevice').onclick=()=>navigate('devices');
const clockFormat=new Intl.DateTimeFormat('ko-KR',{month:'short',day:'numeric',hour:'2-digit',minute:'2-digit',hourCycle:'h23'});
const amountFormat=new Intl.NumberFormat('ko-KR',{style:'percent',maximumFractionDigits:1});
const periods=new Map([['weekly','주간'],['week','주간'],['daily','일간'],['day','일간'],['monthly','월간']]);
function periodName(value) {
  const name=value.toLowerCase();
  const match=/^(\d+)([mhdw])$/.exec(name);
  if(match) return match[1]+({m:'분',h:'시간',d:'일',w:'주'})[match[2]];
  return periods.get(name) ?? value;
}
function when(seconds) {
  if(!Number.isFinite(seconds)) return '미확인';
  const time=new Date(seconds*1000);
  return Number.isNaN(time.valueOf()) ? '미확인' : clockFormat.format(time);
}
function percent(amount) {
  if(!Number.isFinite(amount)) return '미확인';
  if(amount>0 && amount<0.001) return '0.1% 미만';
  return amountFormat.format(amount);
}
function byPool(items) {
  const groups=new Map();
  for(const item of items) {
    const pool=item.pool ?? '*';
    if(!groups.has(pool)) groups.set(pool,[]);
    groups.get(pool).push(item);
  }
  return groups;
}
function usage(sample) {
  const quota=$('#quota');
  quota.replaceChildren();
  for(const [pool,windows] of byPool(sample?.windows ?? [])) {
    const table=make('table');
    table.createCaption().textContent=pool==='*' ? '공통 한도' : pool;
    const header=table.createTHead().insertRow();
    for(const name of ['기간','남은 한도','초기화 · 현지 시각']) {
      const th=make('th','',name);
      th.scope='col';
      header.append(th);
    }
    const body=table.createTBody();
    for(const window of windows) {
      const row=body.insertRow();
      const title=make('th','',periodName(window.name));
      title.scope='row';
      const amount=make('td','amount',percent(window.remaining));
      if(window.remaining===0) amount.classList.add('exhausted');
      row.append(title,amount,make('td','',when(window.reset)));
    }
    quota.append(table);
  }
  const models=sample?.models ?? [];
  $('#modelInfo').hidden=!models.length;
  $('#modelInfo').open=models.length>0 && models.length<=4;
  $('#modelCount').textContent='확인된 모델 '+models.length+'개';
  const items=$('#models');
  items.replaceChildren();
  for(const [pool,group] of byPool(models)) {
    if(pool!=='*') items.append(make('h3','',pool==='unmapped'?'한도 그룹 미확인':pool));
    const list=make('ul');
    for(const model of group) list.append(make('li','',model.id));
    items.append(list);
  }
}
const hints=new Map([
  ['CLI or host unavailable. Check the official login and refresh.','실행 위치와 CLI 설치, 로그인 상태를 확인한 뒤 다시 조회하세요.'],
  ['Use Claude Code directly. Subscription routing and quota are unavailable','Claude Code에서 직접 사용하세요. 구독 한도 조회와 자동 배정은 지원하지 않습니다.'],
  ['Grok plan detected. Subscription-only execution unavailable','Grok 구독을 확인했습니다. 자동 배정은 지원하지 않습니다.'],
  ['Grok login and plan usage unconfirmed','Grok 로그인과 구독 상태를 확인할 수 없습니다.'],
  ['Only Claude subscription login is supported','Claude 구독 계정으로 로그인하세요.'],
  ['Codex login identity unavailable','Codex 로그인 계정을 구분할 수 없어 작업을 배정하지 않습니다.'],
  ['AGY login identity unavailable','Antigravity 로그인 계정을 구분할 수 없어 작업을 배정하지 않습니다.'],
  ['Included usage only cannot be confirmed','구독에 포함된 사용량인지 확인할 수 없어 배정을 중지했습니다.'],
  ['Codex limit unavailable','Codex 한도를 확인할 수 없습니다.'],
  ['Codex model list empty','Codex에서 모델 목록을 받지 못했습니다.'],
  ['AGY quota groups unavailable','Antigravity 한도 그룹을 확인할 수 없습니다.']
]);
function showConnection(entry) {
  const ep=entry.endpoint;
  const busy=entry.state==='busy';
  $('#configure').hidden=true;
  $('#connected').hidden=false;
  $('#endpointName').textContent=driverName(ep.driver);
  $('#endpointLocation').textContent=hostName(ep.host)+'  ·  '+(ep.profile?'프로필 '+ep.profile:'기본 프로필');
  $('#probe').disabled=busy||!!entry.monitorOnly;
  $('#editConnection').disabled=$('#unbind').disabled=busy||!!entry.monitorOnly;
  if(entry.monitorOnly)$('#endpointLocation').textContent='이 컴퓨터 · 조회 전용';
  const stamp=entry.observed_at==null?'':when(entry.observed_at)+(ep.driver==='claude'?' 로그인 확인':' 조회');
  const telemetry=entry.observation?.telemetry_at;
  const detail=[stamp,telemetry!=null?'한도 기록 '+when(telemetry):'',busy?'사용 기한 '+when(entry.busy_until):''].filter(Boolean).join(' · ');
  $('#connectionStatus').replaceChildren(stateLabel(entry),make('span','',detail));
  const note=hints.get(entry.observation?.note);
  $('#statusHint').textContent=(['observe_only','offline'].includes(entry.state) && note) || stateOf(entry)[2] || '';
  usage(entry.observation);
  $('#loginHelp').open=false;
  const named=ep.profile && !sharedProfile(ep.driver);
  $('#loginExample').hidden=!named;
  $('#loginHint').textContent=named
    ? '터미널에서 NAME과 N을 프로바이더 이름과 슬롯 번호로 바꿔 실행하세요. 별도 장부를 쓰면 대시보드와 같은 --slots 경로를 지정하세요.'
    : '실행 위치에서 해당 사용자의 공식 CLI로 로그인한 뒤 슬롯에서 상태 확인을 누르세요.';
}
function sharedProfile(driver) {
  return driver==='agy' || driver==='grok';
}
let candidates=[];
function configure(entry) {
  $('#connected').hidden=true;
  $('#configure').hidden=false;
  const options=$('#endpoint');
  candidates=[];
  for(const alias of hosts()) {
    const device=deviceFor(alias);
    for(const provider of device?.providers ?? []) {
      const {driver,profile,slot,account}=provider;
      if(slot || !drivers.has(driver)) continue;
      candidates.push({
        endpoint:{driver,profile:profile ?? null,host:alias},
        name:[hostName(alias),driverName(driver),profileName(profile),account].filter(Boolean).join(' · ')
      });
    }
  }
  options.replaceChildren(new Option('CLI 선택',''),...candidates.map(({name},i)=>new Option(name,String(i))));
  options.value='';
  options.hidden=!candidates.length;
  $('#endpointHelp').textContent=candidates.length?'아직 다른 슬롯과 연결하지 않은 CLI만 표시됩니다.':'연결 가능한 CLI가 없습니다. 기기에서 설치된 CLI를 먼저 확인하세요.';
  $('#bind').hidden=!candidates.length;
  $('#bind').disabled=true;
  options.onchange=()=>{ $('#bind').disabled=!options.value; };
  $('#cancelEdit').hidden=!entry;
  $('#bind').textContent=entry?'변경 저장':'연결 저장';
}
function focusSlot(id) {
  const row=[...document.querySelectorAll('.slot')].find(node=>node.dataset.slot===id);
  row?.focus({preventScroll:true});
}
function quotaSignature(windows) {
  return JSON.stringify(windows.map(w=>[w.pool,w.name,w.remaining,w.reset]).sort());
}
function renderQuotaHistory(entry) {
  const prior=$('#quotaHistory');
  const key=slotId(selected);
  const expanded=prior?.dataset.slot===key&&prior.open;
  prior?.remove();
  const live=entry?.observation?.windows??[];
  const seen=new Set();
  const history=make('details','disclosure');
  history.id='quotaHistory';
  history.dataset.slot=key;
  history.open=!!expanded;
  for(const sample of data.quota_history??[]) {
    if(!sample.slot||slotId(sample.slot)!==key||!sample.windows?.length)continue;
    const signature=JSON.stringify([sample.at,quotaSignature(sample.windows)]);
    if(seen.has(signature))continue;
    seen.add(signature);
    if(sample.at===entry?.observed_at&&quotaSignature(sample.windows)===quotaSignature(live))continue;
    const block=make('div');
    block.append(make('strong','',when(sample.at)+' 기록'));
    for(const [pool,windows] of byPool(sample.windows)){
      if(pool!=='*')block.append(make('p','',pool));
      for(const w of windows){
        block.append(make('p','',periodName(w.name)+' 잔량 '+percent(w.remaining)+' · 초기화 '+when(w.reset)));
      }
    }
    history.append(block);
  }
  if(!history.childElementCount)return;
  const summary=make('summary','', '이전 한도 기록 · '+history.childElementCount+'건');
  summary.append(icon('arrow','arrow'));
  history.prepend(summary);
  if(entry)$('#quota').after(history);
  else $('#connectionControls').before(history);
}
function renderLedgerSlot() {
  $('#ledgerSlot')?.remove();
  const ledger=ledgerSlot(selected);
  if(!ledger)return;
  const box=make('div','ledgerSlot');
  box.id='ledgerSlot';
  box.append(make('strong','','기기별 계정 관측'));
  const labels={in:'로그인 확인',reported:'가디언 보고',out:'로그아웃',unknown:'미확인',unavailable:'CLI 미확인',missing:'프로필 미확인'};
  for(const {name,state,binding} of [...ledger.devices,...ledger.last]){
    const label=state==='offline'&&!binding.slot?'연결 끊김':labels[binding.state]??'미확인';
    box.append(make('p','',name+' · '+label+' · '+when(binding.at)));
  }
  if(!ledger.account.windows.length)box.append(make('p','','한도 미확인'));
  for(const w of ledger.account.windows){
    const label=[w.pool==='*'?'':w.pool,periodName(w.name)].filter(Boolean).join(' ');
    const rest=w.current?'잔량 '+percent(w.remaining):'현재 미확인';
    box.append(make('p','',label+' · '+rest+' · 초기화 '+when(w.reset)));
  }
  if(ledger.account.at)box.append(make('small','','한도 측정 '+when(ledger.account.at)));
  $('#connectionControls').before(box);
}
function renderConnection() {
  const entry=connections.get(slotId(selected));
  if(entry) showConnection(entry); else configure(null);
  renderQuotaHistory(entry);
  renderLedgerSlot();
  if(!pending) focusPart(entry && !$('#probe').disabled?$('#probe'):!entry?($('#endpoint').hidden?$('#findDevice'):$('#endpoint')):$('#connectionClose'));
}
function closeConnection(restore=false) {
  if(!selected) return;
  const key=slotId(selected);
  selected=null;
  connection.hidden=true;
  $('#content').append(connection);
  if(restore) {
    renderList();
    focusSlot(key);
  }
}
function openConnection(row) {
  if(pending || working) { notify('요청이 진행 중입니다.'); return; }
  if(selected && slotId(selected)===slotId(row)) return closeConnection(true);
  selected=row;
  $('#slotTitle').textContent=slotName(row);
  $('#slotAlias').hidden=!row.label;
  $('#slotAlias').textContent=row.label || '';
  $('#connectionProgress').textContent=$('#connectionError').textContent='';
  renderList();
  connection.hidden=false;
  renderConnection();
}
$('#connectionClose').onclick=()=>closeConnection(true);
$('#editConnection').onclick=()=>{
  $('#connectionProgress').textContent=$('#connectionError').textContent='';
  configure(connections.get(slotId(selected)));
  focusPart($('#endpoint').hidden?$('#findDevice'):$('#endpoint'));
};
$('#cancelEdit').onclick=()=>{
  $('#connectionProgress').textContent=$('#connectionError').textContent='';
  renderConnection();
};
function connectionError(action, error) {
  const reason=typeof error==='string'?error:'';
  if (/too many probes/i.test(reason)) return '다른 슬롯을 확인하고 있습니다. 잠시 후 다시 시도하세요.';
  if (/separate OS login/i.test(reason)) return '이 CLI는 기본 프로필만 지원합니다. 다른 계정은 별도 OS 사용자로 연결하세요.';
  if (/registry unavailable|connections unavailable/i.test(reason)) return '슬롯 장부를 열 수 없습니다. 장부 경로와 접근 권한을 확인하세요.';
  if (/already bound|duplicate/i.test(reason)) return '이미 다른 슬롯에 연결된 프로필입니다. 실행 위치와 프로필을 확인하세요.';
  if (/busy/i.test(reason)) return '슬롯을 사용 중입니다. 사용이 끝난 뒤 다시 시도하세요.';
  if (/stale|changed|no CLI connected/i.test(reason)) return '연결이 변경됐습니다. 슬롯 목록을 새로고침하세요.';
  if (/SSH alias|profile and SSH|invalid endpoint/i.test(reason)) return '별칭은 영문자나 숫자로 시작하고 영문자, 숫자, 점, 밑줄, 붙임표만 사용하세요.';
  if (/timed out|timeout/i.test(reason)) return '확인 시간이 초과됐습니다. 실행 위치의 CLI 상태를 확인하세요.';
  if (/remote|SSH/i.test(reason)) return '원격 실행 위치에 연결할 수 없습니다. SSH 별칭과 원격 설치 상태를 확인하세요.';
  if (/profile unavailable/i.test(reason)) return '프로필을 열 수 없습니다. 터미널에서 해당 프로필로 로그인하세요.';
  if (/CLI not found/i.test(reason)) return '실행 위치에서 공식 CLI를 찾을 수 없습니다. 설치 상태를 확인하세요.';
  if (action==='probe') return '상태를 확인할 수 없습니다. 실행 위치와 CLI 로그인을 확인하세요.';
  if (action==='bind') return '연결을 저장할 수 없습니다. 기기에서 CLI를 다시 확인하세요.';
  return '연결을 해제할 수 없습니다. 슬롯 목록을 새로고침한 뒤 다시 시도하세요.';
}
const actions={
  bind:['연결을 저장하고 있습니다.','연결을 저장했습니다.'],
  probe:['이 슬롯의 CLI 상태를 확인하고 있습니다.','상태를 확인했습니다.'],
  unbind:['연결을 해제하고 있습니다.','연결을 해제했습니다.']
};
async function updateConnection(action, endpoint) {
  if(pending || !selected) return;
  const row=pending=selected;
  const key={provider:row.provider,number:row.number};
  const controls=$('#connectionControls');
  const progress=$('#connectionProgress');
  const error=$('#connectionError');
  controls.disabled=true;
  controls.setAttribute('aria-busy','true');
  error.textContent='';
  progress.textContent=actions[action][0];
  let failure='', reload=false;
  try {
    const response=await fetch('/api/'+action,{
      method:'POST',headers:{...headers,'Content-Type':'application/json'},
      body:JSON.stringify(endpoint?{key,endpoint}:{key})
    });
    const result=await response.json();
    if (!response.ok || !result.ok) failure=connectionError(action,result.error);
    if (!failure || action==='probe') {
      reload=await refresh();
      if(!reload) failure='최신 정보를 읽을 수 없습니다. 슬롯 목록을 새로고침하세요.';
    }
  } catch {
    failure='요청 결과를 확인할 수 없습니다. 대시보드 연결을 확인하고 목록을 새로고침하세요.';
  } finally {
    pending=null;
    controls.disabled=false;
    controls.setAttribute('aria-busy','false');
    progress.textContent='';
  }
  const message=actions[action][1];
  if (connection.hidden || selected!==row) {
    notify(slotName(row)+' · '+(failure || message));
    return;
  }
  if(reload) renderConnection();
  if(failure) error.textContent=failure;
  else progress.textContent=message;
}
$('#configure').onsubmit=event=>{
  event.preventDefault();
  const choice=$('#endpoint').value;
  if(choice && candidates[choice]) return updateConnection('bind',candidates[choice].endpoint);
};
$('#probe').onclick=()=>updateConnection('probe');
$('#unbind').onclick=()=>updateConnection('unbind');

const taskBody=$('#taskBody');
const seconds=()=>Math.floor(Date.now()/1000);
const sixHours=6*60*60;
const tasks=()=>data?.project?.tasks ?? [];
const taskById=id=>tasks().find(t=>t.id===id);
const byTask=(name,id)=>(inbox?.[name] ?? []).filter(item=>item.id===id);
const button=(text,handler,cls='textButton')=>{
  const el=make('button',cls,text);
  el.type='button';
  el.onclick=handler;
  return el;
};
function localTime(key, value) {
  const name='pocketcrew.'+seenProject+'.'+key;
  if(value!=null) {
    memory.set(name,value);
    try { localStorage.setItem(name,String(value)); } catch {}
  }
  try { return Number(localStorage.getItem(name)) || memory.get(name) || 0; }
  catch { return memory.get(name) || 0; }
}
function recordVisit() {
  if(!inbox?.project_id) return;
  if(seenProject!==inbox.project_id) {
    if(seenProject) closePanel(false);
    seenProject=inbox.project_id;
    since=localTime('seen');
    sendIds.clear();
    drafts.clear();
  }
  if(!document.hidden) localTime('seen',seconds());
}
function categories() {
  const stale=tasks().filter(t=>!['done','cancelled'].includes(t.status)
    && t.updated_at>0 && seconds()-t.updated_at>=sixHours);
  return {
    decisions:['결정 대기',(inbox?.decisions ?? []).filter(d=>d.status==='open')],
    stale:['6시간 이상 정체',stale],
    outputs:['결과물',inbox?.outputs ?? []],
    done:[since?'지난 방문 후 완료':'완료',tasks().filter(t=>t.status==='done' && (!since || t.updated_at>since))]
  };
}
function renderBrief() {
  const box=$('#brief');
  const groups=categories();
  box.hidden=!tasks().length && !groups.decisions[1].length && !groups.outputs[1].length;
  if(box.hidden) return;
  const links=[];
  for(const [key,[title,rows]] of Object.entries(groups)) {
    const el=button(title,()=>openSection(key),'briefItem');
    el.dataset.brief=key;
    el.setAttribute('aria-controls','taskPanel');
    el.setAttribute('aria-expanded',String(!taskPanel.hidden && section===key));
    const loading=!inbox && ['decisions','outputs'].includes(key);
    el.disabled=!rows.length;
    el.append(make('strong','',loading?'—':String(rows.length)));
    links.push(el);
  }
  if(!inbox) links.push(make('span','inboxHint','결정과 결과물을 읽을 수 없습니다. 다시 새로고침하세요.'));
  box.replaceChildren(...links);
  if(document.hidden || !inbox?.project_id || !taskPanel.hidden) return;
  const now=seconds();
  const due=groups.stale[1].filter(t=>now-localTime('reminder.'+t.id)>=sixHours);
  if(due.length) {
    for(const task of due) localTime('reminder.'+task.id,now);
    notify('6시간 이상 변화가 없는 작업이 '+due.length+'건 있습니다.');
  }
}
function taskMessage(message='',error=false) {
  $('#taskNotice').textContent=error?'':message;
  $('#taskAlert').textContent=error?message:'';
}
function openSection(key) {
  if(posting) return;
  if(section===key && activeTask==null && !taskPanel.hidden) return closePanel();
  section=key;
  activeTask=null;
  taskMessage();
  showPanel();
}
function openTask(id,decision=null,version=null) {
  if(posting) return;
  if(activeTask==null && section) sectionScroll=taskPanel.scrollTop;
  activeTask=id;
  versionA=version;
  versionB=null;
  allOutputs=false;
  taskMessage();
  showPanel();
  if(decision!=null) focusDecision(decision);
  else if(version!=null) {
    const content=taskBody.querySelector('.versionContent pre');
    if(content) focusPart(content);
  }
}
function focusPart(el) {
  if(!el) return;
  el.focus({preventScroll:true});
  el.scrollIntoView({block:'nearest'});
}
function focusDecision(id) {
  const node=[...taskBody.querySelectorAll('.decision')].find(el=>el.dataset.decision===String(id));
  focusPart(node);
}
function renderSection() {
  const [label,rows]=categories()[section];
  $('#taskPanelTitle').textContent=label+' '+rows.length+'건';
  if(!rows.length) taskBody.append(make('p','taskMeta','표시할 항목이 없습니다.'));
  for(const row of [...rows].reverse()) {
    const task=taskById(row.id);
    const title=task?.title || '작업 #'+row.id;
    const item=button('',()=>openTask(row.id,row.decision_id,row.version_id),'inboxRow');
    const line=section==='decisions'?row.question:section==='outputs'?'버전 '+row.version_id:title;
    item.append(make('b','',line),make('span','taskMeta',[
      line!==title?title:wording[task?.status],when(row.at ?? row.updated_at)
    ].filter(Boolean).join(' · ')),icon('arrow','arrow'));
    taskBody.append(item);
  }
}
const statusNames=new Map([
  ['open','결정 대기'],['approved','승인'],['rejected','반려'],['superseded','대체됨'],
  ['requested','요청 완료 · 응답 대기'],['received','수신'],['started','착수'],['submitted','제출']
]);
const statusName=value=>statusNames.get(value) || '상태 미확인';
function versionText(item) {
  return '버전 '+item.version_id+' · '+when(item.at);
}
function versionContent(item) {
  const block=make('div','versionContent');
  const meta=[item.actor,item.followup_job_id!=null?'요청 #'+item.followup_job_id+' 제출':null];
  const body=make('pre','',item.body);
  body.tabIndex=0;
  block.append(make('p','taskMeta',meta.filter(Boolean).join(' · ')),body);
  return block;
}
function decisionRow(record,outputs) {
  const block=make('article','decision');
  const key=record.decision_id;
  const open=record.status==='open';
  block.dataset.decision=String(key);
  block.tabIndex=-1;
  const info=['결정 #'+key,statusName(record.status),record.actor,when(record.at)];
  if(record.supersedes_id!=null) info.push('#'+record.supersedes_id+' 대체');
  if(record.resolved_at!=null) info.push(when(record.resolved_at)+' 처리');
  block.append(make('p','taskMeta',info.filter(Boolean).join(' · ')),make('h4','',record.question));
  const target=outputs.find(o=>o.version_id===record.version_id);
  if(record.version_id!=null) {
    const reference=make('details','targetVersion');
    reference.open=open;
    reference.append(make('summary','',target?'결정 대상 · '+versionText(target):'버전 '+record.version_id+' 확인 불가'));
    if(target) reference.append(versionContent(target));
    block.append(reference);
  }
  if(!open) {
    if(record.answer) block.append(make('p','decisionAnswer',record.answer));
    if(record.successor_id!=null) block.append(button('최신 결정 보기',()=>latestDecision(key)));
    return block;
  }
  if(record.version_id!=null && !target) return block;
  const answer=make('textarea');
  answer.maxLength=2000;
  answer.rows=2;
  answer.placeholder='답변 또는 사유 입력 (선택)';
  answer.setAttribute('aria-label','결정 #'+key+' 답변 또는 사유');
  answer.value=drafts.get(key) ?? '';
  answer.oninput=()=>drafts.set(key,answer.value);
  const controls=make('div','decisionButtons');
  for(const action of ['rejected','approved']) {
    const choice=button(statusName(action),()=>{
      const body={tool:'decision_resolve',id:record.id,decision_id:key,action};
      if(answer.value.trim()) body.answer=answer.value.trim();
      return postInbox(body);
    },action==='approved'?'primary':'textButton');
    choice.dataset.action=action;
    controls.append(choice);
  }
  block.append(answer,controls);
  return block;
}
function latestDecision(key) {
  const all=byTask('decisions',activeTask);
  const visited=new Set();
  while(!visited.has(key)) {
    visited.add(key);
    const next=all.find(d=>d.decision_id===key)?.successor_id;
    if(next==null) break;
    key=next;
  }
  focusDecision(key);
}

function outputPanel(outputs) {
  const area=make('section','taskArea');
  area.append(make('h3','','결과물 '+outputs.length+'개'));
  if(!outputs.length) {
    area.append(make('p','taskMeta','아직 제출된 결과물이 없습니다.'));
    return area;
  }
  const byVersion=id=>outputs.find(o=>o.version_id===id);
  if(!byVersion(versionA)) versionA=outputs[0].version_id;
  if(!byVersion(versionB) || versionB===versionA) versionB=outputs.find(o=>o.version_id!==versionA)?.version_id;
  const comparison=make('div','compare');
  const pane=(side,id)=>{
    const column=make('div','versionPane');
    const selector=make('select');
    selector.id='version'+side;
    selector.setAttribute('aria-label',side==='A'?'기준 결과물':'비교 결과물');
    for(const output of outputs) {
      selector.append(new Option(versionText(output),String(output.version_id),false,id===output.version_id));
    }
    selector.onchange=()=>{
      const next=Number(selector.value);
      if(side==='A') {
        if(versionB===next) versionB=versionA;
        versionA=next;
      } else {
        if(versionA===next) versionA=versionB;
        versionB=next;
      }
      const updated=outputPanel(outputs);
      area.replaceWith(updated);
      focusPart($('#version'+side));
    };
    column.append(selector,versionContent(byVersion(id)));
    comparison.append(column);
  };
  pane('A',versionA);
  if(outputs.length>1) pane('B',versionB);
  area.append(comparison);
  if(outputs.length>2) {
    const versions=make('div','allVersions');
    for(const item of outputs.slice(0,allOutputs?outputs.length:5)) {
      const version=make('details','outputVersion');
      version.append(make('summary','',versionText(item)+' · '+item.actor),versionContent(item));
      versions.append(version);
    }
    area.append(versions);
    if(outputs.length>5) {
      const more=button(allOutputs?'목록 접기':'전체 '+outputs.length+'개 중 5개 표시 · 모두 보기',()=>{
        allOutputs=!allOutputs;
        area.replaceWith(outputPanel(outputs));
        $('#showAllOutputs').focus({preventScroll:true});
      });
      more.id='showAllOutputs';
      area.append(more);
    }
  }
  return area;
}
function requestPanel(requests) {
  const area=make('section','taskArea');
  const title=make('div','requestHeading');
  title.append(make('h3','','결과물 요청'));
  area.append(title);
  const latest=requests[0];
  const waiting=latest && ['requested','received','started'].includes(latest.status);
  const retry=waiting && seconds()-latest.at>=sixHours;
  if(!latest || ['submitted','approved','rejected'].includes(latest.status) || retry) {
    const request=button(retry?'결과물 재요청':latest?'새 버전 요청':'결과물 요청',()=>{
      const payload={tool:'output_request',id:activeTask};
      if(retry) payload.supersedes_id=latest.followup_job_id;
      return postInbox(payload);
    });
    request.id='requestOutput';
    title.append(request);
  }
  if(!latest) area.append(make('p','taskMeta','작업 장부에 결과물 요청을 남깁니다.'));
  if(waiting && !retry) area.append(make('p','taskMeta',when(latest.at+sixHours)+'부터 다시 요청할 수 있습니다.'));
  for(const item of requests) {
    const history=make('details','requestHistory');
    history.open=item===latest;
    history.dataset.request=String(item.followup_job_id);
    const label=['요청 #'+item.followup_job_id,statusName(item.status),when(item.at)];
    if(item.supersedes_id!=null) label.push('#'+item.supersedes_id+' 재요청');
    history.append(make('summary','',label.join(' · ')));
    const list=make('ol');
    for(const event of item.history ?? []) {
      const line=make('li');
      line.append(make('span','',statusName(event.status)),make('span','taskMeta',event.actor+' · '+when(event.at)));
      list.append(line);
    }
    history.append(list);
    area.append(history);
  }
  return area;
}
function renderTask() {
  taskBody.replaceChildren();
  $('#briefBack').hidden=activeTask==null || !section;

  if(activeTask==null) return renderSection();
  const task=taskById(activeTask);
  $('#taskPanelTitle').textContent=task?.title || '작업 #'+activeTask;
  if(task) {
    const info=['#'+task.id,wording[task.status] || task.status,task.scope,
      task.worker?'작업자 '+task.worker:'',task.reviewer?'검수자 '+task.reviewer:'',
      task.updated_at?when(task.updated_at)+' 갱신':''];
    taskBody.append(make('p','taskMeta',info.filter(Boolean).join(' · ')));
    if(task.reason) taskBody.append(make('p','taskReason',task.reason));
    if(task.commit) taskBody.append(make('p','revision','커밋 '+task.commit));
    if(task.gate) taskBody.append(make('p','gate','검증 결과　'+task.gate));
  }
  if(!inbox) {
    taskBody.append(make('p','taskReason','결정과 결과물을 읽을 수 없습니다. 작업을 새로고침하세요.'));
    return;
  }
  const outputs=byTask('outputs',activeTask).sort((a,b)=>b.version_id-a.version_id);
  const decisions=byTask('decisions',activeTask).sort((a,b)=>
    Number(b.status==='open')-Number(a.status==='open') || b.decision_id-a.decision_id);
  if(decisions.length) {
    const area=make('section','taskArea');
    const pending=decisions.filter(d=>d.status==='open').length;
    area.append(make('h3','',pending?'결정 대기 '+pending+'건':'결정 이력'));
    for(const item of decisions) area.append(decisionRow(item,outputs));
    taskBody.append(area);
  }
  const requests=byTask('requests',activeTask).sort((a,b)=>b.followup_job_id-a.followup_job_id);
  taskBody.append(requestPanel(requests),outputPanel(outputs));
}
function updatePanel() {
  const scroll=taskPanel.scrollTop;
  const expanded=[...taskBody.querySelectorAll('details[open]')].map(el=>el.querySelector('summary')?.textContent);
  renderTask();
  for(const el of taskBody.querySelectorAll('details')) {
    if(expanded.includes(el.querySelector('summary')?.textContent)) el.open=true;
  }
  taskPanel.scrollTop=scroll;
}
async function reloadTask() {
  if(posting) return;
  posting=true;
  $('#taskReload').disabled=taskBody.disabled=true;
  taskMessage('최신 정보를 읽고 있습니다.');
  const ok=await refresh();
  posting=false;
  $('#taskReload').disabled=false;
  taskBody.disabled=!ok || !inbox;
  if(!ok || !inbox) return taskMessage('최신 기록을 읽지 못했습니다. 다시 새로고침하세요.',true);
  taskMessage();
  if(!taskPanel.hidden) updatePanel();
}
async function postInbox(body) {
  if(posting || !inbox || taskBody.disabled) return;
  posting=true;
  $('#taskReload').disabled=taskBody.disabled=true;
  taskMessage('기록하고 있습니다.');
  const fingerprint=JSON.stringify(body);
  if(!sendIds.has(fingerprint)) sendIds.set(fingerprint,crypto.randomUUID());
  let locked=false;
  try {
    const response=await fetch('/api/inbox',{
      method:'POST',headers:{...headers,'Content-Type':'application/json'},
      body:JSON.stringify({...body,request_id:sendIds.get(fingerprint)})
    });
    if(!response.ok && response.status!==409) throw Error();
    const conflict=response.status===409;
    const saved=conflict?null:await response.json();
    locked=true;
    if(!await refresh() || !inbox) {
      taskMessage('최신 기록을 읽지 못했습니다. 다시 새로고침하세요.',true);
      return;
    }
    sendIds.delete(fingerprint);
    if(body.decision_id!=null) drafts.delete(body.decision_id);
    locked=false;
    if(taskPanel.hidden) return;
    renderTask();
    if(conflict) {
      taskMessage(body.decision_id!=null?'이미 변경된 결정입니다.':'이미 변경된 요청입니다.',true);
      if(body.decision_id!=null) {
        const go=button('최신 결정으로 이동',()=>latestDecision(body.decision_id));
        go.id='latestDecision';
        $('#taskAlert').append(go);
      }
    } else {
      taskMessage(body.decision_id!=null?'결정 #'+body.decision_id+' · '+statusName(body.action):
        '결과물 요청 #'+saved.followup_job_id+'을 기록했습니다.');
    }
  } catch {
    taskMessage('기록 여부를 확인할 수 없습니다. 새로고침하거나 다시 시도하세요.',true);
  } finally {
    posting=false;
    $('#taskReload').disabled=false;
    taskBody.disabled=locked;
  }
}
$('#briefBack').onclick=()=>{
  if(posting) return;
  openSection(section);
  taskPanel.scrollTop=sectionScroll;
};
$('#taskReload').onclick=reloadTask;
function markSelection() {
  for(const el of document.querySelectorAll('[data-brief],[data-task]')) {
    const current=el.dataset.brief!=null?el.dataset.brief===section:el.dataset.task===String(activeTask);
    el.setAttribute('aria-expanded',String(current && !taskPanel.hidden));
  }
}
function showPanel() {
  taskPanel.hidden=false;
  taskBody.disabled=false;
  taskPanel.scrollTop=0;
  renderTask();
  markSelection();
  const heading=$('#taskPanelTitle');
  heading.focus({preventScroll:true});
  if(heading.getBoundingClientRect().top<0) taskPanel.scrollIntoView({block:'start'});
}
function closePanel(restore=true) {
  if(taskPanel.hidden) return;
  taskPanel.hidden=true;
  taskBody.disabled=false;
  const origin=section?document.querySelector('[data-brief="'+section+'"]'):
    document.querySelector('[data-task="'+activeTask+'"]');
  activeTask=section=null;
  markSelection();
  if(restore) (origin && !origin.disabled?origin:$('#taskView')).focus({preventScroll:true});
}
$('#taskClose').onclick=()=>closePanel();
taskPanel.addEventListener('keydown',event=>{
  if(event.key==='Escape' && !posting) closePanel();
});
// Direct peers run only the jobs authorized by the paired computer.
const bootstrapUI=(()=>{
  const box=$('#bootstrap'), step=$('#pairStep'), message=$('#pairError');
  const actions=$('#pairActions'), badge=$('#peerBadge');
  const phases={idle:'',waiting:'초대 대기 중',joining:'연결 중…',pending:'승인 요청',
    confirming:'상대방 승인 대기 중',linked:'연결됨',rejected:'거절됨',expired:'초대 만료',error:'연결 끊김'};
  let environment=null,state={phase:'idle'},mode='',invitation='',sending=false;
  let revision=0,reading=false,signature='',historySig='',timer,unavailable=false;
  const active=()=>['waiting','joining','pending','confirming','linked'].includes(state.phase);
  const peerName=p=>p?.name ? [p.name,systemName(p),p.id?.slice(0,8)].filter(Boolean).join(' · ') : '상대 기기';
  const labelFor=(id,text)=>{const label=make('label','',text);label.htmlFor=id;return label;};
  const cancel=()=>button('취소',()=>{mode='';message.textContent='';render();},'pairAlt');
  const stop=text=>button(text,()=>post({action:'stop'}),'pairAlt');
  function row(...children){
    const el=make('div','pairRow');
    el.append(...children);
    step.append(el);
  }
  function drawTools(env) {
    $('#machineName').textContent=env ? '이 컴퓨터 · '+[machineName(env),systemName(env),env.arch].filter(Boolean).join(' · ') : '환경을 확인할 수 없습니다. 새로고침하세요.';
    const tools=env?.tools ?? [];
    const resources=env?.resources;
    const available=[resources?.logical_cpus?'논리 CPU '+resources.logical_cpus+'개':'',
      Number.isFinite(resources?.free_bytes)?'남은 공간 '+(resources.free_bytes/2**30).toFixed(1)+' GiB':''];
    $('#machineResources').textContent=available.filter(Boolean).join(' · ');
    $('#toolCount').textContent=tools.length?'설치된 도구 '+tools.filter(t=>t.installed).length+' / '+tools.length:'';
    $('#toolList').replaceChildren(...tools.map(t=>{
      const item=make('div','toolRow');
      item.append(make('strong','',t.name));
      if(t.installed) item.append(make('span','ready','설치됨'));
      else if(typeof t.url==='string' && t.url.startsWith('https://')){
        const link=make('a','','설치 안내 ↗');
        link.setAttribute('aria-label',t.name+' 설치 안내 (새 창)');
        link.href=t.url;link.target='_blank';link.rel='noreferrer noopener';
        item.append(link);
      } else item.append(make('span','','미설치'));
      return item;
    }));
  }
  async function readEnvironment(){
    try{
      const r=await fetch('/api/environment',{headers,cache:'no-store'});
      if(!r.ok) throw Error();
      environment=await r.json();
    }catch{environment=null;}
    drawTools(environment);
  }
  function drawHistory(){
    const list=(state.history ?? []).filter(d=>!cards.has(d.id)&&(state.phase!=='linked' || d.id!==state.peer?.id));
    const sig=JSON.stringify(list);
    if(sig===historySig)return;
    historySig=sig;
    $('#recentPeers').hidden=!list.length;
    $('#peerHistory').replaceChildren(...list.map(p=>{
      const item=make('div','toolRow');
      const remove=button('기록 삭제',()=>post({action:'forget',id:p.id}),'pairAlt');
      remove.setAttribute('aria-label',p.name+' 연결 기록 삭제');
      item.append(make('span','',peerName(p)+' · 연결 종료'),remove);
      return item;
    }));
  }
  const cards=new Map(),startup=make('input');
  startup.type='checkbox';startup.id='startupEnabled';
  $('#startupSetting').append(startup,helpHeading('로그인 시 자동 실행',
    '이 컴퓨터에 사용자로 로그인하면 PocketCrew가 시작되고 등록한 기기에만 다시 연결합니다. 시스템 서비스로 실행되지 않습니다.',startup.id));
  startup.onchange=()=>{
    const enabled=startup.checked;
    startup.checked=!enabled;
    post({action:'startup',enabled});
  };
  const jobStates={queued:'대기 중',running:'실행 중',done:'완료',failed:'실패',cancelled:'취소됨'};
  const jobName=driver=>driver==='diagnostic'?'환경 진단':driverName(driver);
  function drawJobs(card,id){
    const jobs=(state.jobs??[]).filter(job=>job.peer===id);
    const sig=JSON.stringify(jobs);
    if(card.jobsSig===sig)return;
    card.jobsSig=sig;
    const expanded=new Set([...card.jobs.querySelectorAll('details[open]')].map(d=>d.dataset.job));
    card.jobs.replaceChildren(...jobs.map(job=>{
      const item=make('details');
      item.dataset.job=job.id;
      item.open=expanded.has(String(job.id));
      item.append(make('summary','',jobName(job.driver)+' · '+(jobStates[job.state]??job.state)+' · '+String(job.id).slice(0,8)));
      item.append(make('pre','',job.output || (job.state==='queued'?'워커 대기 중':'결과 없음')));
      return item;
    }));
  }
  function peerCard(id){
    const root=make('details','savedPeer');
    const summary=make('summary'), status=make('span','peerStatus');
    summary.append(status,make('span'));
    const metrics=make('p'),worker=make('div'),jobs=make('div','peerJobs');
    const remove=make('div','pairRow');
    const reset=()=>remove.replaceChildren(button('등록 해제',()=>{
      remove.replaceChildren(make('span','','다시 연결하려면 새 초대가 필요합니다.'),
        button('해제 확인',()=>post({action:'revoke',id}),'pairAlt'),button('취소',reset,'pairAlt'));
    },'pairAlt'));
    reset();
    root.append(summary,metrics,worker,jobs,remove);
    const sessions=make('div','peerJobs');
    root.insertBefore(sessions,worker);
    return {root,summary,status,metrics,worker,jobs,remove,sessions};
  }
  function guestControls(id,allowed){
    const picker=make('select');picker.id='allow-'+id;
    picker.add(new Option('환경 진단만',''));
    for(const d of new Set([...(state.drivers??[]),allowed])){
      if(d)picker.add(new Option(driverName(d)+' · 기본 계정',d));
    }
    picker.value=allowed;
    const change=button('권한 저장',()=>post({action:'authorize',id,driver:picker.value}),'pairAction');
    change.hidden=true;
    picker.onchange=()=>{change.hidden=picker.value===allowed;};
    const row=make('div','pairRow');
    row.append(picker,change);
    const pane=make('div');
    pane.append(helpHeading('이 기기에서 허용할 워커',
      '허용한 상대가 기본 계정의 사용량을 소모하는 텍스트 작업을 요청할 수 있습니다. 도구는 사용하지 않고 잔량 20%를 남깁니다.',picker.id),row);
    const warning=make('p','','저장하면 상대가 이 계정의 사용량을 쓸 수 있습니다.');
    warning.hidden=true;
    picker.addEventListener('change',()=>{warning.hidden=!picker.value||picker.value===allowed;});
    pane.append(warning);
    return pane;
  }
  function leadControls(id,driver){
    const pane=make('div','peerDispatch');
    const controls=make('div','pairRow');
    controls.append(button('환경 진단',()=>post({action:'enqueue',id,driver:'diagnostic',prompt:''}),'pairAction'));
    if(driver && driver!=='diagnostic'){
      const field=make('textarea');field.rows=3;field.id='prompt-'+id;field.maxLength=8192;
      field.placeholder='작업 내용을 입력하세요';
      const run=button('워커 실행',async()=>{
        const prompt=field.value.trim();
        if(!prompt || new TextEncoder().encode(prompt).length>8192){
          message.textContent=prompt?'작업 내용은 8,192바이트까지 입력할 수 있습니다.':'작업 내용을 입력하세요.';
          field.focus();return;
        }
        if(await post({action:'enqueue',id,driver,prompt}))field.value='';
      },'primary');
      pane.append(labelFor(field.id,driverName(driver)+' · 텍스트 작업'),field);
      controls.prepend(run);
    }else pane.append(make('p','','텍스트 작업은 상대 기기에서 워커를 허용하면 사용할 수 있습니다.'));
    pane.append(controls);
    return pane;
  }
  function drawPeers(){
    const peers=state.peers??[], current=new Set(peers.map(p=>p.id));
    $('#startupSetting').hidden=typeof state.startup!=='boolean'||unavailable||!!state.secondary;
    startup.checked=state.startup===true;
    for(const [id,c] of cards){
      if(!current.has(id)){c.root.remove();cards.delete(id);}
    }
    for(const p of peers){
      const id=p.id;
      let c=cards.get(id);
      if(!c){
        c=peerCard(id);
        cards.set(id,c);
        $('#pairedDevices').append(c.root);
      }
      const lead=p.role==='lead', online=p.online&&!unavailable;
      c.status.textContent=unavailable?'확인 불가':online?'연결됨':'재연결 대기';
      c.status.classList.toggle('ready',online);
      c.summary.lastChild.textContent=peerName(p);
      const driver=lead?p.driver:(state.permissions?.[id]??'');
      const data=online?p.device:null;
      c.metrics.textContent=[lead?'상대 워커':'이 컴퓨터 공유 중',driver?jobName(driver):'환경 진단만',
        data?'활성 세션 '+(data.sessions??[]).filter(s=>s.state==='live').length+'개':'',
        p.updated?when(p.updated)+' 확인':''].filter(Boolean).join(' · ');
      c.remove.hidden=!!state.secondary;
      c.worker.hidden=!!state.secondary;
      const observation=p.observation;
      const latest=observation?.sessions?.filter(row=>row.state!=='history')??[];
      const sessionsSig=JSON.stringify([latest,observation?.stale,online]);
      if(c.sessionsSig!==sessionsSig){
        c.sessionsSig=sessionsSig;
        c.sessions.replaceChildren(...latest.map(row=>make('p','',[
          driverName(row.driver),row.session_ref?.slice(0,10),
          row.state==='live'?'활성 세션':'프로세스만 확인',
          observation.stale||!online?'이전 관측':''
        ].filter(Boolean).join(' · '))));
      }
      const sig=JSON.stringify([lead,driver,lead?null:state.drivers]);
      if(c.sig!==sig){
        c.worker.replaceChildren(lead?leadControls(id,driver):guestControls(id,driver));
        c.sig=sig;
      }
      c.worker.inert=unavailable || (lead&&!online);
      c.worker.classList.toggle('inactive',c.worker.inert);
      drawJobs(c,id);
    }
    if(peers.length){
      badge.hidden=false;
      badge.replaceChildren('직접 연결',make('strong','',unavailable?'상태 확인 불가':peers.filter(p=>p.online).length+' / '+peers.length+' 연결됨'));
    }
  }
  function drawLinked(){
    const metrics=$('#pairMetrics');
    if(!metrics)return;
    const d=state.device;
    if(!d) {
      metrics.textContent=state.role==='lead'?'기기 정보를 확인하고 있습니다.':'이 컴퓨터의 환경과 세션 현황을 공유 중입니다.';
      return;
    }
    const installed=d.providers ?? [],sessions=d.sessions ?? [];
    const providers=new Set(installed.map(p=>p.driver));
    const live=sessions.filter(s=>s.state==='live').length;
    const summary=make('b','','CLI '+providers.size+'개 · 활성 세션 '+live+'개 · 기록 '+sessions.filter(s=>s.state==='history').length+'개');
    const names=[...providers].map(driverName).join(' · ');
    metrics.replaceChildren(summary,make('small','',[names,state.updated?when(state.updated)+' 확인':''].filter(Boolean).join(' · ')));
  }
  function render(){
    const {phase,peer,role}=state;
    const phaseText=$('#pairPhase');
    $('#pairScope').textContent=state.secondary?'백그라운드 연결을 읽기 전용으로 표시합니다.':
      role==='peer' && active() || mode==='join'
      ?'승인되면 기기·도구·계정 식별값과 세션 현황을 공유합니다.'
      :phase==='linked'?'이번 연결에서만 상태를 확인합니다.':'';
    phaseText.dataset.phase=phase;
    phaseText.textContent=unavailable?'상태 확인 불가':phases[phase] ?? '';
    const linked=phase==='linked'&&!unavailable;
    badge.hidden=!linked;
    if(linked)badge.replaceChildren('직접 연결 · 읽기 전용',make('strong','',peerName(peer)));
    drawPeers();
    drawHistory();
    const sig=JSON.stringify([phase,role,peer?.id,state.request,state.remember,state.secondary,state.expires,mode,!!invitation,unavailable]);
    if(sig===signature){if(linked)drawLinked();return;}
    signature=sig;
    step.replaceChildren();
    actions.hidden=active()||!!mode||unavailable;
    step.hidden=!actions.hidden;
    if(unavailable) {
      step.append(make('p','','대시보드 연결을 확인하고 새로고침하세요.'));
    } else if(phase==='waiting'){
      if(invitation){
        const code=make('input');code.id='inviteCode';code.readOnly=true;code.value=invitation;
        code.onfocus=()=>code.select();
        const copy=button('초대 복사',async()=>{
          try{await navigator.clipboard.writeText(code.value);notify('초대를 복사했습니다.');}
          catch{code.focus();code.select();notify('선택된 초대를 복사하세요.');}
        },'pairAction');
        step.append(labelFor(code.id,'연결할 기기에만 전달하세요'),code);
        row(copy,stop('초대 취소'),make('small','',state.expires?when(state.expires)+' 만료':''));
      } else {
        step.append(make('p','','열린 초대가 있습니다. 코드를 잃어버렸다면 취소하고 새로 만드세요.'));
        row(stop('초대 취소'));
      }
    } else if(phase==='pending'){
      const request=state.request;
      step.append(make('strong','',peerName(peer)),make('p','',state.remember?'이 기기를 등록해 자동으로 다시 연결하고 환경 진단을 허용할까요?':'이번에만 기기 상태를 확인할까요?'));
      const decide=approve=>event=>{
        if(event.detail>1 || !request || request!==state.request || state.phase!=='pending')return;
        post({action:'decide',request,approve,remember:!!(approve&&state.remember)});
      };
      const approve=button(state.remember?'등록 승인':'연결 승인',decide(true),'primary');
      approve.disabled=!!(state.secondary&&state.remember);
      row(approve,button('거절',decide(false),'pairAlt'));
    } else if(phase==='joining'||phase==='confirming'){
      if(peer)step.append(make('strong','',peerName(peer)));
      row(stop('연결 취소'));
    } else if(linked){
      const metrics=make('div','pairMetrics');metrics.id='pairMetrics';
      step.append(make('strong','',peerName(peer)),metrics);
      drawLinked();
      row(stop('연결 해제'));
    } else if(mode==='join'){
      const field=make('input');field.id='joinCode';field.type='password';field.autocomplete='off';
      field.autocapitalize='off';field.spellcheck=false;field.maxLength=2048;field.placeholder='받은 초대를 붙여넣으세요';
      const remember=make('input');remember.type='checkbox';remember.id='rememberPeer';
      const consent=make('label','peerConsent');
      consent.append(remember,make('span','','기기 등록 · 자동 재연결 및 환경 진단 허용'));
      const join=()=>{
        const code=field.value.trim();
        if(!code){message.textContent='초대를 붙여넣으세요.';field.focus();return;}
        field.value='';
        post({action:'join',code,remember:remember.checked});
      };
      field.onkeydown=e=>{if(e.key==='Enter'&&!e.isComposing){e.preventDefault();join();}};
      step.append(labelFor(field.id,'초대 코드'),field);
      if(!state.secondary)step.append(consent);
      row(button('연결 요청',join,'primary'),cancel());
      field.focus();
    } else if(mode==='invite'){
      const ips=environment?.interfaces ?? [];
      const picker=make('select');picker.id='pairAddress';
      picker.replaceChildren(...ips.map(ip=>new Option(ip,ip)));
      step.append(labelFor(picker.id,'상대 기기와 같은 네트워크의 주소'),picker);
      row(button('초대 만들기',()=>post({action:'invite',ip:picker.value}),'primary'),cancel());
      picker.focus();
    }
  }
  function schedule(){
    clearTimeout(timer);
    timer=setTimeout(readState,!unavailable&&(active()||cards.size)?2000:9000);
  }
  async function readState(){
    if(reading || sending){schedule();return;}
    const n=revision;
    reading=true;
    try{
      const r=await fetch('/api/pair',{headers,cache:'no-store'});
      if(!r.ok)throw Error();
      const next=await r.json();
      if(n!==revision)return;
      if(!Object.hasOwn(phases,next.phase))throw Error();
      if(next.phase!=='waiting'||(state.phase==='waiting'&&state.expires!==next.expires))invitation='';
      if(next.phase!==state.phase){
        mode='';message.textContent='';
        if(next.phase==='pending' && view!=='devices')notify('기기 탭에 연결 요청이 있습니다.');
      }
      state=next;unavailable=false;
      render();
    }catch{
      if(n===revision){invitation='';unavailable=true;render();}
    }finally{reading=false;if(n!==revision && !sending)readState();else schedule();}
  }
  async function post(payload){
    if(sending)return;
    ++revision;sending=true;
    message.textContent='';
    const controls=box.querySelectorAll('button:enabled,input:enabled,select:enabled,textarea:enabled');
    controls.forEach(el=>el.disabled=true);
    try{
      const r=await fetch('/api/pair',{method:'POST',headers:{...headers,'Content-Type':'application/json'},body:JSON.stringify(payload)});
      const result=await r.json();
      if(!r.ok || !(result.ok || result.code || result.id || result.job))throw Error();
      if(['invite','join','stop','decide'].includes(payload.action)){invitation=result.code ?? '';mode='';}
      return true;
    }catch{
      message.textContent=payload.action==='join'?'초대 코드와 유효 시간을 확인하세요.':'처리할 수 없습니다. 연결 상태를 확인한 뒤 다시 시도하세요.';
    }finally{
      sending=false;
      controls.forEach(el=>el.disabled=false);
      await readState();
    }
  }
  $('#makeInvite').onclick=async()=>{
    message.textContent='';
    $('#makeInvite').disabled=true;
    await readEnvironment();
    $('#makeInvite').disabled=false;
    if(active()||sending)return;
    const ips=environment?.interfaces ?? [];
    if(mode==='join')return;
    if(!ips.length || ips.every(ip=>ip.startsWith('127.'))){
      message.textContent='다른 기기와 같은 네트워크에 연결한 뒤 다시 시도하세요.';
      return;
    }
    if(ips.length===1)return post({action:'invite',ip:ips[0]});
    mode='invite';render();
  };
  $('#acceptInvite').onclick=()=>{message.textContent='';mode='join';render();};
  document.addEventListener('visibilitychange',()=>{if(!document.hidden)readState();});
  readEnvironment();readState();
  return {sync(){readEnvironment();readState();}};
})();
$('#syncBtn').onclick=()=>{if(!working && !pending && !posting){bootstrapUI.sync();return taskPanel.hidden?refresh(true):reloadTask();}};
function refreshVisible() {
  if (!document.hidden && !selected && !working && !pending && !posting && !taskBody.contains(document.activeElement)) refresh();
}
document.addEventListener('visibilitychange',refreshVisible);
setInterval(refreshVisible,20000);
refresh();
