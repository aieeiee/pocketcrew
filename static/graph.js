/* ===== Graph view (lightweight force layout, no external lib) ===== */
let graphData=null, graphRaw=null, graphScale=1, graphPan={x:0,y:0};
let graphQuery="";
function graphToggle(){applyGraphFilter();drawGraph();}
function applyGraphFilter(){
  if(!graphRaw){graphData=null;return;}
  const showTasks=document.getElementById("graph-tasks")?.checked;
  const hideDone=document.getElementById("graph-hidedone")?.checked;
  let nodes=graphRaw.nodes.filter(n=>{
    if(n.type==="job"&&n.kind==="task"&&!showTasks)return false;
    if(n.type==="job"&&n.status==="cancelled")return false;
    if(n.type==="job"&&hideDone&&n.status==="done")return false;
    return true;});
  const jobIds=new Set(nodes.filter(n=>n.type==="job").map(n=>n.job_id));
  nodes=nodes.filter(n=>n.type!=="file"||jobIds.has(n.job_id));
  let ids=new Set(nodes.map(n=>n.id));
  let edges=graphRaw.edges.filter(e=>ids.has(e.source)&&ids.has(e.target));
  const connected=new Set();edges.forEach(e=>{connected.add(e.source);connected.add(e.target);});
  nodes=nodes.filter(n=>n.type!=="agent"||connected.has(n.id));
  ids=new Set(nodes.map(n=>n.id));
  edges=edges.filter(e=>ids.has(e.source)&&ids.has(e.target));
  const prev=(graphData&&graphData._pos)||{};
  graphData={nodes,edges,_pos:Object.fromEntries(
    Object.entries(prev).filter(([k])=>ids.has(k)))};
  if(!Object.keys(graphData._pos).length)delete graphData._pos;
}
function graphSearch(q){graphQuery=(q||"").trim().toLowerCase();drawGraph(true);}
function graphCenterFirst(){
  if(!graphData||!graphQuery)return;
  const n=graphData.nodes.find(x=>x.label.toLowerCase().includes(graphQuery));
  const svg=document.getElementById("graph-svg");if(!n||!svg)return;
  const p=(graphData._pos||{})[n.id];if(!p)return;
  graphScale=Math.max(graphScale,1.1);
  graphPan={x:svg.clientWidth/2-p.x*graphScale,y:svg.clientHeight/2-p.y*graphScale};
  drawGraph(true);
}
function graphHoverNode(id){
  const svg=document.getElementById("graph-svg");if(!svg||!graphData)return;
  if(!id){svg.querySelectorAll(".gnode,.gedge").forEach(el=>el.style.opacity="");return;}
  const keep=new Set([id]);
  for(const e of graphData.edges){
    if(e.source===id)keep.add(e.target);
    if(e.target===id)keep.add(e.source);}
  svg.querySelectorAll(".gnode").forEach(el=>{
    el.style.opacity=keep.has(el.dataset.id)?"":"0.15";});
  svg.querySelectorAll(".gedge").forEach(el=>{
    el.style.opacity=(el.dataset.s===id||el.dataset.t===id)?"":"0.05";});
}
function openJobRoot(id){
  const j=state.jobs.find(x=>x.id===id);
  if(j&&j.kind==="goal")openGoal(id);else openJob(id);
}
function openAgentRoot(id){switchView("org");}
const GRAPH_DEFAULTS={repel:2600,link:110,gravity:0.004,damping:0.82,labels:"auto",cluster:0};
const GRAPH_PRESETS={
  default:{...GRAPH_DEFAULTS},
  compact:{repel:1100,link:68,gravity:0.011,damping:0.76,cluster:0},
  wide:{repel:5600,link:175,gravity:0.0015,damping:0.87,cluster:0},
  cluster:{repel:3400,link:92,gravity:0.006,damping:0.84,cluster:1}
};
let graphCfg={...GRAPH_DEFAULTS};
try{const saved=JSON.parse(localStorage.getItem("gw-graph-cfg")||"null");
  if(saved&&typeof saved==="object")graphCfg={...GRAPH_DEFAULTS,...saved};}catch(e){}
function graphCfgSave(){try{localStorage.setItem("gw-graph-cfg",JSON.stringify(graphCfg))}catch(e){}}
function graphCfgSyncUI(){
  const set=(id,v)=>{const el=document.getElementById(id);if(el)el.value=v};
  const out=(id,v)=>{const el=document.getElementById(id);if(el)el.textContent=v};
  set("gc-repel",graphCfg.repel);out("gc-repel-v",Math.round(graphCfg.repel));
  set("gc-link",graphCfg.link);out("gc-link-v",Math.round(graphCfg.link)+"px");
  set("gc-gravity",graphCfg.gravity);out("gc-gravity-v",(graphCfg.gravity*1000).toFixed(1));
  set("gc-damping",graphCfg.damping);out("gc-damping-v",Number(graphCfg.damping).toFixed(2));
  set("gc-labels",graphCfg.labels);
}
let graphLayoutRaf=0;
function scheduleGraphLayout(iter){
  if(graphLayoutRaf)cancelAnimationFrame(graphLayoutRaf);
  graphLayoutRaf=requestAnimationFrame(()=>{graphLayoutRaf=0;
    if(!graphData)return;runGraphLayout(iter||55,false);drawGraph(true);});
}
function graphCfgInput(key,val){
  graphCfg[key]=(key==="labels")?val:parseFloat(val);
  if(key!=="labels"&&key!=="cluster")graphCfg.cluster=graphCfg.cluster||0;
  graphCfgSave();graphCfgSyncUI();
  if(key==="labels"){drawGraph(true);return;}
  scheduleGraphLayout(55);
}
function graphPreset(name){
  const preset=GRAPH_PRESETS[name];if(!preset)return;
  graphCfg={...graphCfg,...preset};
  graphCfgSave();graphCfgSyncUI();
  scheduleGraphLayout(170);
}
async function loadGraph(){
  graphCfgSyncUI();
  const goalSel=document.getElementById("graph-goal"),
        agentSel=document.getElementById("graph-agent");
  const goals=state.jobs.filter(j=>j.kind==="goal"&&j.status!=="cancelled");
  const curGoal=goalSel.value, curAgent=agentSel.value;
  goalSel.innerHTML='<option value="">전체 목표</option>'+goals.map(g=>
    `<option value="${g.id}">🎯 ${esc(g.title)}</option>`).join("");
  goalSel.value=curGoal;
  agentSel.innerHTML='<option value="">전체 에이전트</option>'+state.agents.map(a=>
    `<option value="${a.id}">${agentIcon(a.id)} ${esc(a.name)}</option>`).join("");
  agentSel.value=curAgent;
  const qs=new URLSearchParams();
  if(goalSel.value)qs.set("goal_id",goalSel.value);
  if(agentSel.value)qs.set("agent",agentSel.value);
  try{
    graphRaw=await api("/graph"+(qs.toString()?"?"+qs.toString():""));
    applyGraphFilter();drawGraph();
  }catch(e){
    document.getElementById("graph-info").textContent="그래프를 불러오지 못했어요: "+e.message;
    const ge=document.getElementById("graph-empty");
    if(ge){ge.innerHTML=emptyCta("그래프를 불러오지 못했어요.","다시 불러오기","loadGraph()");ge.classList.remove("hidden");}
  }
}
function graphZoom(f,cx,cy){
  const svg=document.getElementById("graph-svg");
  const W=svg?svg.clientWidth||900:900, H=svg?svg.clientHeight||560:560;
  const px=(cx==null?W/2:cx), py=(cy==null?H/2:cy);
  const next=Math.max(.3,Math.min(3,graphScale*f)), k=next/graphScale;
  graphPan={x:px-(px-graphPan.x)*k,y:py-(py-graphPan.y)*k};
  graphScale=next;drawGraph(true);
}
/* ===== Hand (pan) tool: H toggles, V back to select ===== */
let graphTool="select";
const graphPointers=new Map();
let graphGesture=null, graphSuppressClick=false;
function setGraphTool(tool){
  graphTool=(tool==="hand")?"hand":"select";
  const svg=document.getElementById("graph-svg");
  if(svg)svg.classList.toggle("hand",graphTool==="hand");
  for(const t of ["select","hand"]){
    const b=document.getElementById("graph-tool-"+t);
    if(b){b.classList.toggle("active",graphTool===t);
      b.setAttribute("aria-pressed",graphTool===t?"true":"false");}
  }
}
function applyGraphTransform(){
  const g=document.getElementById("graph-viewport");
  if(g)g.setAttribute("transform",
    `translate(${graphPan.x},${graphPan.y}) scale(${graphScale})`);
}
function graphRel(svg,e){
  const r=svg.getBoundingClientRect();
  return {x:e.clientX-r.left,y:e.clientY-r.top};
}
function bindGraphPointer(){
  const svg=document.getElementById("graph-svg");
  if(!svg||svg.dataset.panBound)return;
  svg.dataset.panBound="1";
  svg.addEventListener("pointerdown",e=>{
    try{svg.setPointerCapture(e.pointerId)}catch(err){}
    graphPointers.set(e.pointerId,graphRel(svg,e));
    if(graphPointers.size===2){
      const [a,b]=[...graphPointers.values()];
      graphGesture={type:"pinch",
        dist:Math.hypot(a.x-b.x,a.y-b.y)||1,
        mid:{x:(a.x+b.x)/2,y:(a.y+b.y)/2},
        scale:graphScale,pan:{...graphPan},moved:true};
      svg.classList.add("panning");
      return;
    }
    const onNode=e.target.closest&&e.target.closest(".gnode");
    if(graphTool==="hand"||!onNode){
      const p=graphRel(svg,e);
      graphGesture={type:"pan",start:p,pan:{...graphPan},moved:false};
      svg.classList.add("panning");
    }else graphGesture=null;
  });
  svg.addEventListener("pointermove",e=>{
    if(!graphPointers.has(e.pointerId))return;
    graphPointers.set(e.pointerId,graphRel(svg,e));
    if(!graphGesture)return;
    if(graphGesture.type==="pinch"&&graphPointers.size>=2){
      const [a,b]=[...graphPointers.values()];
      const dist=Math.hypot(a.x-b.x,a.y-b.y)||1;
      const mid={x:(a.x+b.x)/2,y:(a.y+b.y)/2};
      const next=Math.max(.3,Math.min(3,graphGesture.scale*dist/graphGesture.dist));
      const k=next/graphGesture.scale;
      graphPan={x:mid.x-(graphGesture.mid.x-graphGesture.pan.x)*k,
                y:mid.y-(graphGesture.mid.y-graphGesture.pan.y)*k};
      graphScale=next;applyGraphTransform();
    }else if(graphGesture.type==="pan"){
      const p=graphRel(svg,e);
      const dx=p.x-graphGesture.start.x, dy=p.y-graphGesture.start.y;
      if(Math.hypot(dx,dy)>4)graphGesture.moved=true;
      graphPan={x:graphGesture.pan.x+dx,y:graphGesture.pan.y+dy};
      applyGraphTransform();
    }
  });
  const endPointer=e=>{
    const wasPinch=graphGesture&&graphGesture.type==="pinch";
    if(graphGesture&&graphGesture.moved)graphSuppressClick=true;
    graphPointers.delete(e.pointerId);
    if(graphPointers.size===1){
      // pinch -> one finger left: restart pan from here, no jump
      const p=[...graphPointers.values()][0];
      graphGesture={type:"pan",start:p,pan:{...graphPan},moved:true};
    }else if(graphPointers.size===0){
      graphGesture=null;svg.classList.remove("panning");
      if(wasPinch)drawGraph(true); // refresh labels for new zoom level
    }
  };
  svg.addEventListener("pointerup",endPointer);
  svg.addEventListener("pointercancel",endPointer);
  svg.addEventListener("click",e=>{
    if(graphSuppressClick){graphSuppressClick=false;
      e.preventDefault();e.stopPropagation();}
  },true);
  svg.addEventListener("wheel",e=>{
    e.preventDefault();
    const p=graphRel(svg,e);
    graphZoom(e.deltaY<0?1.1:0.9,p.x,p.y);
  },{passive:false});
}
document.addEventListener("keydown",e=>{
  if(e.metaKey||e.ctrlKey||e.altKey)return;
  const t=e.target;
  if(t&&(t.tagName==="INPUT"||t.tagName==="TEXTAREA"||
         t.tagName==="SELECT"||t.isContentEditable))return;
  const view=document.getElementById("view-graph");
  if(!view||view.classList.contains("hidden"))return;
  const k=(e.key||"").toLowerCase();
  if(k==="h"){e.preventDefault();
    setGraphTool(graphTool==="hand"?"select":"hand");}
  else if(k==="v"){e.preventDefault();setGraphTool("select");}
});
function runGraphLayout(iter,reset){
  const svg=document.getElementById("graph-svg");
  if(!svg||!graphData)return;
  const W=svg.clientWidth||900, H=svg.clientHeight||560;
  const nodes=graphData.nodes, edges=graphData.edges;
  const cx=W/2, cy=H/2;
  if(reset||!graphData._pos){
    const pos={}, R=Math.max(120,Math.min(W,H)/2-70);
    nodes.forEach((n,i)=>{
      const a=2*Math.PI*i/Math.max(nodes.length,1);
      const ring=n.type==="agent"?0.45:n.type==="file"?1.0:
        n.kind==="goal"?0.25:n.kind==="epic"?0.55:0.82;
      pos[n.id]={x:cx+R*ring*Math.cos(a),y:cy+R*ring*Math.sin(a),vx:0,vy:0};
    });
    graphData._pos=pos;
  }
  const pos=graphData._pos;
  nodes.forEach((n,i)=>{if(!pos[n.id]){const a=2*Math.PI*i/Math.max(nodes.length,1);
    pos[n.id]={x:cx+140*Math.cos(a),y:cy+140*Math.sin(a),vx:0,vy:0};}});
  const springK={parent:0.02,blocked_by:0.01,wiki:0.008,attachment:0.012,assigned:0.006};
  const restMul={parent:0.85,blocked_by:1.1,wiki:1.1,attachment:0.9,assigned:1.3};
  for(let it=0;it<iter;it++){
    for(let i=0;i<nodes.length;i++)for(let k=i+1;k<nodes.length;k++){
      const a=pos[nodes[i].id],b=pos[nodes[k].id];if(!a||!b)continue;
      let dx=a.x-b.x,dy=a.y-b.y;let d2=dx*dx+dy*dy;
      if(d2<1){dx=(i-k)||1;dy=1;d2=dx*dx+dy*dy;}
      const d=Math.sqrt(d2);
      const f=Math.min(graphCfg.repel/d2,2.5);
      a.vx+=dx/d*f;a.vy+=dy/d*f;b.vx-=dx/d*f;b.vy-=dy/d*f;
    }
    for(const e of edges){
      const a=pos[e.source],b=pos[e.target];if(!a||!b)continue;
      const dx=b.x-a.x,dy=b.y-a.y,d=Math.hypot(dx,dy)||1;
      let k=springK[e.kind]||0.008;
      if(graphCfg.cluster&&e.kind==="parent")k*=2.4;
      if(graphCfg.cluster&&e.kind==="assigned")k*=0.45;
      const f=Math.max(-2,Math.min(2,(d-graphCfg.link*(restMul[e.kind]||1))*k));
      a.vx+=dx/d*f;a.vy+=dy/d*f;b.vx-=dx/d*f;b.vy-=dy/d*f;
    }
    for(const n of nodes){const p=pos[n.id];if(!p)continue;
      const g=graphCfg.gravity*(n.kind==="goal"?1.6:n.type==="agent"?1.2:1);
      p.vx+=(cx-p.x)*g;p.vy+=(cy-p.y)*g;
      p.x+=Math.max(-10,Math.min(10,p.vx));p.y+=Math.max(-10,Math.min(10,p.vy));
      p.vx*=graphCfg.damping;p.vy*=graphCfg.damping;
      p.x=Math.max(-90,Math.min(W+90,p.x));p.y=Math.max(-60,Math.min(H+60,p.y));}
  }
}
function drawGraph(keepLayout){
  const svg=document.getElementById("graph-svg");
  if(!svg||!graphData)return;
  const W=svg.clientWidth||900, H=svg.clientHeight||560;
  const nodes=graphData.nodes, edges=graphData.edges;
  document.getElementById("graph-info").textContent=
    `노드 ${nodes.length} · 간선 ${edges.length}`;
  const ge=document.getElementById("graph-empty");
  if(ge){
    if(!nodes.length){
      const c=nextStepCta();
      ge.innerHTML=emptyCta("아직 그래프에 보여줄 일감이 없어요.",c.label,c.onclick);
      ge.classList.remove("hidden");
    }else ge.classList.add("hidden");
  }
  if(!keepLayout||!graphData._pos)runGraphLayout(220,true);
  else if(nodes.some(n=>!graphData._pos[n.id]))runGraphLayout(120,false);
  const pos=graphData._pos;
  const edgeColor={parent:"#4285f4",blocked_by:"#ea4335",wiki:"#7c6cff",
                   attachment:"#34a853",assigned:"#3a4152"};
  const edgeOpacity={parent:0.8,blocked_by:0.9,wiki:0.5,attachment:0.6,assigned:0.32};
  const edgeWidth={parent:1.8,blocked_by:1.6,wiki:1.2,attachment:1.3,assigned:1};
  const nodeFill=n=>n.type==="agent"?"#2b3a55":n.type==="file"?"#1f4029":
    n.kind==="goal"?"#8a6d1a":n.kind==="epic"?"#5b4bc4":
    n.status==="done"?"#1f4029":n.status==="running"?"#1c4ed8":"#333a45";
  const nodeR=n=>n.kind==="goal"?16:n.kind==="epic"?13:n.type==="agent"?13:
    n.kind==="story"?11:n.type==="file"?8:8.5;
  const labelSize=n=>n.kind==="goal"?13:n.kind==="epic"||n.type==="agent"?12:
    n.kind==="story"?11:10;
  const important=n=>n.kind==="goal"||n.kind==="epic"||n.type==="agent";
  const showLabel=n=>{
    if(graphCfg.labels==="all")return true;
    if(graphCfg.labels==="important")return important(n);
    if(graphScale<0.72)return important(n);
    if(graphScale<1.08)return important(n)||n.kind==="story";
    return true;
  };
  const short=t=>t.length>26?t.slice(0,25)+"…":t;
  const click=n=>n.type==="job"?`openJobRoot(${n.job_id})`:
    n.type==="agent"?`openAgentRoot(decodeURIComponent('${encodeURIComponent(n.agent_id)}'))`:
    `downloadFile(${n.update_id},decodeURIComponent('${encodeURIComponent(n.label.replace(/^📎 /,""))}'))`;
  svg.setAttribute("viewBox",`0 0 ${W} ${H}`);
  svg.innerHTML=`<g id="graph-viewport" transform="translate(${graphPan.x},${graphPan.y}) scale(${graphScale})">`+
    edges.map(e=>{const a=pos[e.source],b=pos[e.target];if(!a||!b)return "";
      return `<line class="gedge" data-s="${esc(e.source)}" data-t="${esc(e.target)}" x1="${a.x}" y1="${a.y}" x2="${b.x}" y2="${b.y}" stroke="${edgeColor[e.kind]||"#3a4152"}" stroke-width="${edgeWidth[e.kind]||1.2}" ${e.kind==="blocked_by"?'stroke-dasharray="5 4"':""} opacity="${edgeOpacity[e.kind]??0.6}"/>`}).join("")+
    nodes.map(n=>{const p=pos[n.id];if(!p)return "";
      const label=showLabel(n)?`<text x="${p.x}" y="${p.y+nodeR(n)+13}" text-anchor="middle" font-size="${labelSize(n)}">${esc(short(n.label))}</text>`:"";
      const hit=graphQuery&&n.label.toLowerCase().includes(graphQuery);
      return `<g class="gnode" data-id="${esc(n.id)}" opacity="${graphQuery&&!hit?0.25:1}" onmouseenter="graphHoverNode(this.dataset.id)" onmouseleave="graphHoverNode(null)" onclick="${click(n)}"><title>${esc(n.label)}</title>
        <circle cx="${p.x}" cy="${p.y}" r="${nodeR(n)}" fill="${nodeFill(n)}" stroke="${hit?"#f9ab00":n.type==="agent"?"#8ab4f8":"#0d0f12"}" stroke-width="${hit?3:important(n)?2:1.5}"/>
        ${label}</g>`}).join("")+
    `</g>`;
}
graphCfgSyncUI();bindGraphPointer();setGraphTool("select");
