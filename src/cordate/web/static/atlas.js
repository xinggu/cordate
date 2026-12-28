'use strict';

const atlas=(()=>{
  const keyOf=ref=>JSON.stringify([ref.material,ref.id]);
  const shortId=id=>id.replace(/^record_/,'').slice(0,8);
  const labelOf=n=>titleOf(n.record,n.material);
  const short=(s,max)=>Array.from(s).length>max?Array.from(s).slice(0,max).join('')+'…':s;
  const ordered=(a,b)=>a.key.localeCompare(b.key);
  let graph, material='', selected=null, layout='network', search='';
  let picture, camera, searchResults=[], searchPage=0;
  let incomingPage=0,outgoingPage=0;
  const neighborLimit=6, searchLimit=12;
  const keys=['zoom-in','zoom-out','graph-reset','atlas-network','atlas-layers','atlas-search'];

  function model(rows,collection){
    const nodes=new Map(), paths=new Map();
    const spec=schemas.find(s=>s.material===collection);
    if(spec?.kind!=='graph')throw Error(cordateText("请选择图类型材料"));
    const linksByField=Object.entries(spec.graph_links||{});
    function endpoint(ref){return ref && nodes.get(keyOf(ref));}
    function link(a,b,label){
      if(!a||!b)return;
      const key=JSON.stringify([a.key,b.key]);
      let edge=paths.get(key);
      if(!edge){
        edge={a,b,labels:new Set()};
        paths.set(key,edge);a.outgoing.push(edge);b.incoming.push(edge);
      }
      edge.labels.add(label);
    }
    // A page may return an edge or a dependent before its premise.
    for(const row of rows){
      if(row.record_type!=='node'||row.record_state==='void')continue;
      const key=keyOf({material:collection,id:row.id});
      nodes.set(key,{key,id:row.id,material:collection,record:row,incoming:[],outgoing:[],depth:0});
    }
    for(const row of rows){
      if(row.record_state==='void')continue;
      if(row.record_type==='edge'){
        link(endpoint(row.relation?.from),endpoint(row.relation?.to),row.relation?.type||cordateText("关系"));
        continue;
      }
      const owner=nodes.get(keyOf({material:collection,id:row.id}));
      if(!owner)continue;
      for(const [field,direction] of linksByField){
        const value=row.domain?.[field];
        for(const ref of Array.isArray(value)?value:[value]){
          if(direction==='incoming')link(endpoint(ref),owner,field);
          else if(direction==='outgoing')link(owner,endpoint(ref),field);
        }
      }
    }
    const all=[...nodes.values()].sort(ordered), links=[...paths.values()];
    rank(all);
    for(const n of all)n.degree=n.incoming.length+n.outgoing.length;
    return {nodes:all,links,byKey:nodes,maxDepth:all.reduce((v,n)=>Math.max(v,n.depth),0)};
  }

  // Collapse strongly connected components before ranking. Cyclic references
  // in research data share a layer and do not create artificial depth.
  function rank(nodes){
    const seen=new Set(),finish=[];
    for(const start of nodes){
      if(seen.has(start))continue;
      seen.add(start);
      const stack=[{n:start,i:0}];
      while(stack.length){
        const f=stack.at(-1), next=f.n.outgoing[f.i++];
        if(!next){finish.push(f.n);stack.pop();continue;}
        if(!seen.has(next.b)){seen.add(next.b);stack.push({n:next.b,i:0});}
      }
    }
    const groups=[];
    for(const root of finish.reverse()){
      if(root.component)continue;
      const group={depth:0,next:new Set(),pending:0}, stack=[root];groups.push(group);root.component=group;
      while(stack.length){
        for(const {a} of stack.pop().incoming)if(!a.component){a.component=group;stack.push(a);}
      }
    }
    for(const n of nodes)for(const {b} of n.outgoing){
      const a=n.component,c=b.component;
      if(a!==c&&!a.next.has(c)){a.next.add(c);c.pending++;}
    }
    const queue=groups.filter(g=>!g.pending);
    for(let i=0;i<queue.length;i++){
      const g=queue[i];
      for(const c of g.next){c.depth=Math.max(c.depth,g.depth+1);if(!--c.pending)queue.push(c);}
    }
    for(const n of nodes){n.depth=n.component.depth;delete n.component;}
  }

  function positions(g){
    if(g.nodes.length>240)return packedPositions(g);
    const loc=new Map();
    // Deterministic starting points; bounded local repulsion and edge springs
    // run once per snapshot, never as an idle animation.
    const index=new Map(), points=g.nodes.map((n,i)=>{
      const radius=27*Math.sqrt(i+.5), theta=i*2.399963;
      const p={x:radius*Math.cos(theta)*1.28,y:radius*Math.sin(theta),dx:0,dy:0};
      index.set(n,p);loc.set(n.key,p);return p;
    });
    const springs=g.links.filter(e=>e.a!==e.b).map(e=>[index.get(e.a),index.get(e.b)]);
    const cell=78, steps=75;
    for(let k=0;k<steps;k++){
      const grid=new Map(), speed=1-.7*k/steps;
      for(const p of points){
        p.gx=Math.floor(p.x/cell);p.gy=Math.floor(p.y/cell);
        const key=p.gx+','+p.gy;
        if(!grid.has(key))grid.set(key,[]);grid.get(key).push(p);
        p.dx=-p.x*.009;p.dy=-p.y*.014;
      }
      for(const p of points){
        for(let x=p.gx-1;x<=p.gx+1;x++)for(let y=p.gy-1;y<=p.gy+1;y++){
          for(const q of grid.get(x+','+y)||[]){
            if(q===p)continue;
            const dx=p.x-q.x,dy=p.y-q.y,d2=Math.max(1,dx*dx+dy*dy);
            if(d2>=cell*cell)continue;
            const force=(cell/Math.sqrt(d2)-1)*.21;
            p.dx+=dx*force;p.dy+=dy*force;
          }
        }
      }
      for(const [p,q] of springs){
        const dx=q.x-p.x,dy=q.y-p.y,len=Math.max(1,Math.hypot(dx,dy));
        const force=(len-69)*.055/len;
        p.dx+=dx*force;p.dy+=dy*force;q.dx-=dx*force;q.dy-=dy*force;
      }
      for(const p of points){p.x+=Math.max(-8,Math.min(8,p.dx))*speed;p.y+=Math.max(-8,Math.min(8,p.dy))*speed;}
    }
    return loc;
  }

  // Lay out a bounded graph of groups first. Each group grows from nearby
  // references in traversal order; disconnected records never create links.
  function packedPositions(g){
    const capacity=Math.ceil(g.nodes.length/90),groups=[],owner=new Map();
    const seen=new Set(),orderedNodes=g.nodes.slice().sort((a,b)=>a.degree-b.degree||ordered(a,b));
    let group;
    for(const start of orderedNodes){
      if(seen.has(start))continue;
      const stack=[start];seen.add(start);
      while(stack.length){
        const n=stack.pop();
        if(!group||group.members.length===capacity){
          group={key:String(groups.length),members:[],targets:new Set()};
          groups.push(group);
        }
        owner.set(n,group);group.members.push(n);
        for(const edges of [n.incoming,n.outgoing])for(const e of edges){
          const next=e.a===n?e.b:e.a;
          if(!seen.has(next)){seen.add(next);stack.push(next);}
        }
      }
    }
    const bridges=[];
    for(const e of g.links){
      let a=owner.get(e.a),b=owner.get(e.b);
      if(a===b)continue;
      if(a.key>b.key)[a,b]=[b,a];
      if(!a.targets.has(b)){a.targets.add(b);bridges.push({a,b});}
    }
    const centers=positions({nodes:groups,links:bridges}),loc=new Map();
    const spread=Math.sqrt(capacity)*1.15;
    for(const group of groups){
      const center=centers.get(group.key),phase=Number(group.key)*1.68;
      group.members.forEach((n,i)=>{
        const angle=phase+i*2.399963,r=13*Math.sqrt(i+.5);
        loc.set(n.key,{x:center.x*spread+r*Math.cos(angle),y:center.y*spread+r*Math.sin(angle)});
      });
    }
    return loc;
  }

  // A spatial pyramid with fixed cells prevents groups jumping when panning.
  // The total size of its levels is bounded by a geometric series.
  function spatialIndex(g){
    const loc=positions(g);
    let minX=Infinity,minY=Infinity,maxX=-Infinity,maxY=-Infinity;
    for(const {x,y} of loc.values()){
      minX=Math.min(minX,x);minY=Math.min(minY,y);
      maxX=Math.max(maxX,x);maxY=Math.max(maxY,y);
    }
    const extent=Math.max(maxX-minX,maxY-minY,1);
    const leaves=new Map();
    const build=(members,x,y,size,depth,parent=null)=>{
      let cx=0,cy=0;
      for(const n of members){const pos=loc.get(n.key);cx+=pos.x;cy+=pos.y;}
      const cell={x,y,size,cx:cx/members.length,cy:cy/members.length,count:members.length,parent,depth};
      if(members.length===1){cell.node=members[0];leaves.set(cell.node.key,cell);return cell;}
      if(depth>=24){cell.members=members;for(const n of members)leaves.set(n.key,cell);return cell;}
      const half=size/2,parts=[[],[],[],[]];
      for(const n of members){
        const pos=loc.get(n.key);parts[Number(pos.x>=x+half)+2*Number(pos.y>=y+half)].push(n);
      }
      cell.children=parts.flatMap((part,i)=>part.length?[build(part,x+i%2*half,y+Math.floor(i/2)*half,half,depth+1,cell)]:[]);
      return cell;
    };
    return {root:build(g.nodes,minX,minY,extent+.01,0),loc,leaves,
      frame:{cx:(maxX+minX)/2,cy:(maxY+minY)/2,w:Math.max(160,(maxX-minX)*1.13+50),h:Math.max(130,(maxY-minY)*1.13+50)}};
  }

  function layerNodes(n){
    const incoming=n.incoming.slice(incomingPage*neighborLimit,(incomingPage+1)*neighborLimit);
    const outgoing=n.outgoing.slice(outgoingPage*neighborLimit,(outgoingPage+1)*neighborLimit);
    const loc=new Map([[n.key,{x:0,y:0}]]);
    const seen=new Set([n.key]);
    for(const [edges,side] of [[incoming,-1],[outgoing,1]]){
      const nodes=edges.map(e=>side<0?e.a:e.b).filter(v=>!seen.has(v.key));
      nodes.forEach((v,i)=>{seen.add(v.key);loc.set(v.key,{x:side*98,y:(i-(nodes.length-1)/2)*30});});
    }
    return {loc,edges:[...new Set([...incoming,...outgoing])],frame:{cx:0,cy:0,w:255,h:Math.max(115,(Math.max(incoming.length,outgoing.length)-1)*30+62)}};
  }

  function makeScene(g,box,mode,preview=false){
    const index=mode==='network'?(g.index ||= spatialIndex(g)):layerNodes(g.byKey.get(selected));
    const f=index.frame;
    const figure=svg('svg',{class:'atlas-figure',role:'group','aria-label':mode==='layers'?cordateText("所选节点的上下游"):cordateText("可缩放的节点分布")});
    const edgeLayer=svg('g',{'aria-hidden':'true'}),dotLayer=svg('g');
    const id=preview?'preview-tip':'atlas-tip';
    const defs=svg('defs'),marker=svg('marker',{id,viewBox:'0 0 8 8',refX:7,refY:4,markerWidth:6,markerHeight:6,orient:'auto',markerUnits:'userSpaceOnUse'});
    marker.append(svg('path',{d:'M0 0L8 4L0 8Z',fill:'var(--accent)'}));defs.append(marker);
    figure.append(defs,edgeLayer,dotLayer);box.replaceChildren(figure);
    return {g,figure,edgeLayer,dotLayer,marker,markerId:id,index,frame:f,mode,preview,symbols:new Map(),raf:0};
  }

  const initialCamera=f=>({cx:f.cx,cy:f.cy,zoom:1});
  function viewport(scene,cam){
    const rect=scene.figure.getBoundingClientRect(),w=Math.max(1,rect.width),h=Math.max(1,rect.height);
    const scale=Math.min(w/scene.frame.w,h/scene.frame.h)*cam.zoom;
    const width=w/scale,height=h/scale,x=cam.cx-width/2,y=cam.cy-height/2;
    return {x,y,width,height,scale};
  }
  function cellsInView(index,v,spacing){
    const result=[];
    function visit(c){
      if(c.x+c.size<v.x||c.y+c.size<v.y||c.x>v.x+v.width||c.y>v.y+v.height)return;
      if(c.node||!c.children||c.size*v.scale<=spacing){result.push(c);return;}
      c.children.forEach(visit);
    }
    visit(index.root);return result;
  }
  // Summarize actual undirected connectivity between visible spatial groups.
  // Cache the strongest bridges at this resolution, then cull offscreen pairs.
  function overviewBridges(scene,depth){
    if(scene.bridgeCache?.depth===depth)return scene.bridgeCache.links;
    const {index,g}=scene,owners=new Map(),counts=new Map();
    for(const n of g.nodes){
      let cell=index.leaves.get(n.key);
      while(cell.depth>depth)cell=cell.parent;
      owners.set(n.key,cell);
    }
    for(const e of g.links){
      let a=owners.get(e.a.key),b=owners.get(e.b.key);
      if(a===b||a.count===1&&b.count===1)continue;
      if(a.x>b.x||a.x===b.x&&a.y>b.y)[a,b]=[b,a];
      let targets=counts.get(a);
      if(!targets)counts.set(a,targets=new Map());
      targets.set(b,(targets.get(b)||0)+1);
    }
    const links=[];
    for(const [a,targets] of counts)for(const [b,count] of targets)links.push({a,b,count});
    links.sort((a,b)=>b.count-a.count);
    scene.bridgeCache={depth,links};
    return links;
  }
  function maxZoom(scene){
    return Math.max(8,Math.max(scene.frame.w,scene.frame.h)/38);
  }
  function schedule(){
    if(!picture||picture.raf)return;
    const current=picture;
    current.raf=requestAnimationFrame(()=>{current.raf=0;if(current===picture)paint(current,camera);});
  }

  function paint(scene,cam){
    const v=viewport(scene,cam), {g,index,mode,preview}=scene;
    scene.figure.setAttribute('viewBox',[v.x,v.y,v.width,v.height].join(' '));
    scene.marker.setAttribute('markerWidth',6/v.scale);
    scene.marker.setAttribute('markerHeight',6/v.scale);
    let cells;
    if(mode==='network'){
      // Coarser cells on a phone or a dashboard thumbnail keep targets separable.
      cells=cellsInView(index,v,preview?82:(scene.figure.clientWidth<500?108:116));
    }else{
      cells=[...index.loc].map(([key,p])=>({node:g.byKey.get(key),cx:p.x,cy:p.y,count:1}));
    }
    const placed=new Map(), kept=new Set(), labels=[];
    for(const c of cells){
      const n=c.node;
      const key=n?n.key:'cell:'+c.x+','+c.y+','+c.size;
      kept.add(key);
      let symbol=scene.symbols.get(key);
      if(!symbol){
        const dot=svg('g',{class:'atlas-dot'+(n?'':' atlas-cluster'),role:'button',tabindex:preview?-1:0});
        const hit=svg('circle',{class:'atlas-hit'}),halo=svg('circle',{class:'atlas-halo'});
        const core=svg('circle',{class:'atlas-core'});
        dot.append(hit,halo,core);
        if(!n)dot.append(svg('circle',{class:'atlas-density-ring',fill:'none'}));
        let label;
        if(n && g.nodes.length<=(preview?4:10)){
          label=svg('text',{class:'atlas-node-label','text-anchor':'middle','aria-hidden':'true'});
          label.textContent=short(labelOf(n),preview?10:16);dot.append(label);
        }
        // Deeper nodes and denser clusters share the leaf-to-forest scale.
        const shade=n?30+70*n.depth/Math.max(1,g.maxDepth):Math.min(85,8*Math.log2(c.count));
        dot.style.setProperty('--node-color',`color-mix(in srgb, var(--accent-hover) ${shade}%, var(--leaf))`);
        dot.setAttribute('aria-label',n?short(labelOf(n),80):cordateText('放大查看附近 {count} 个节点',{count:number(c.count)}));
        const activate=()=>{
          if(preview){
            resetGraphWindow();graphQuery='';$('atlas-search').value='';if(n)graphFocus=n.id;navigate('graph');
          }else if(n)choose(n.key);
          else expandCell(c);
        };
        dot.onclick=activate;
        dot.onkeydown=e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();activate();}};
        scene.dotLayer.append(dot);symbol={dot,hit,halo,core,label};scene.symbols.set(key,symbol);
      }
      const {dot,hit,halo,core}=symbol;
      const x=c.cx,y=c.cy,r=n?Math.min(7,4+n.depth*.55):Math.min(22,7+Math.log2(c.count)*1.8);
      dot.setAttribute('transform','translate('+x+' '+y+') scale('+1/v.scale+')');
      hit.setAttribute('r',Math.max(10,r+4));halo.setAttribute('r',r+3);
      core.setAttribute('r',r);
      if(!n)dot.lastChild.setAttribute('r',r-3.5);
      const chosen=!!n&&!preview&&n.key===selected;
      dot.classList.toggle('is-selected',chosen);dot.setAttribute('aria-pressed',String(chosen));
      if(symbol.label){
        const label=symbol.label, half=label.textContent.length*6.5, px=(x-v.x)*v.scale, py=(y-v.y)*v.scale;
        const width=v.width*v.scale,height=v.height*v.scale;
        const cx=Math.max(half+4,Math.min(width-half-4,px)),bottom=py+r+18;
        const baseline=bottom<height-3?bottom:py-r-6;
        const bounds={left:cx-half,right:cx+half,top:baseline-13,bottom:baseline+3};
        const fits=bounds.left>=0&&bounds.right<=width&&bounds.top>=0&&bounds.bottom<=height&&
          !labels.some(b=>b.left<bounds.right&&b.right>bounds.left&&b.top<bounds.bottom&&b.bottom>bounds.top);
        label.setAttribute('visibility',fits?'visible':'hidden');
        if(fits){label.setAttribute('x',cx-px);label.setAttribute('y',baseline-py);labels.push(bounds);}
      }
      if(n)placed.set(n.key,{x,y,r:(r+4)/v.scale});
    }
    for(const [key,symbol] of scene.symbols)if(!kept.has(key)){symbol.dot.remove();scene.symbols.delete(key);}
    scene.edgeLayer.replaceChildren();
    const focus=!preview&&g.byKey.get(selected);
    if(mode==='network'&&!focus&&cells.some(c=>c.count>1)){
      const visible=new Set(cells), degree=new Map(),depth=cells.reduce((max,c)=>Math.max(max,c.depth),0);
      const limit=preview||scene.figure.clientWidth<500?6:16;
      let shown=0;
      for(const {a,b,count} of overviewBridges(scene,depth)){
        if(!visible.has(a)||!visible.has(b)||(degree.get(a)||0)>=3||(degree.get(b)||0)>=3)continue;
        const line=svg('line',{class:'atlas-bridge',x1:a.cx,y1:a.cy,x2:b.cx,y2:b.cy,
          'stroke-width':Math.min(2.3,.7+.25*Math.log2(count+1)),'vector-effect':'non-scaling-stroke'});
        scene.edgeLayer.append(line);
        degree.set(a,(degree.get(a)||0)+1);degree.set(b,(degree.get(b)||0)+1);
        if(++shown===limit)break;
      }
    }
    const edges=mode==='layers'?index.edges:focus&&!search?
      [...new Set([...focus.incoming.slice(incomingPage*neighborLimit,(incomingPage+1)*neighborLimit),...focus.outgoing.slice(outgoingPage*neighborLimit,(outgoingPage+1)*neighborLimit)])]:[];
    for(const edge of edges){
      const a=placed.get(edge.a.key),b=placed.get(edge.b.key);
      if(!a||!b)continue;
      let d;
      if(a===b){
        const r=a.r;d='M '+(a.x-r)+' '+a.y+' c '+[-2*r,-3*r,3*r,-3*r,2*r,0].join(' ');
      }else{
        const dx=b.x-a.x,dy=b.y-a.y,len=Math.hypot(dx,dy);
        if(len<=a.r+b.r)continue;
        const nx=dx/len,ny=dy/len;
        d='M '+(a.x+nx*a.r)+' '+(a.y+ny*a.r)+' Q '+((a.x+b.x)/2-ny*len*.07)+' '+((a.y+b.y)/2+nx*len*.07)+' '+(b.x-nx*b.r)+' '+(b.y-ny*b.r);
      }
      scene.edgeLayer.append(svg('path',{class:'atlas-edge on',d,'marker-end':'url(#'+scene.markerId+')','vector-effect':'non-scaling-stroke'}));
    }
    if(!preview){
      $('zoom-value').textContent=Math.round(cam.zoom*100)+'%';
      $('zoom-in').disabled=cam.zoom>=maxZoom(scene);$('zoom-out').disabled=cam.zoom<=.45;
    }
  }

  function fit(){camera=initialCamera(picture.frame);schedule();}
  function magnify(factor,point){
    const old=camera.zoom;
    camera.zoom=Math.max(.45,Math.min(maxZoom(picture),old*factor));
    if(point){camera.cx=point.x+(camera.cx-point.x)*old/camera.zoom;camera.cy=point.y+(camera.cy-point.y)*old/camera.zoom;}
    schedule();
  }
  function expandCell(cell){
    if(cell.members){searchPage=0;showResults(cell.members,cordateText("重合位置的节点"));return;}
    camera.cx=cell.cx;camera.cy=cell.cy;
    const v=viewport(picture,camera);
    magnify(Math.max(2.2,1.2*116/(cell.size*v.scale)));
  }
  function gestures(figure){
    const at=(x,y)=>new DOMPoint(x,y).matrixTransform(figure.getScreenCTM().inverse());
    let last=null;
    figure.onpointerdown=e=>{
      if(!e.isPrimary||e.button!==0||e.target.closest('.atlas-dot'))return;
      last={x:e.clientX,y:e.clientY};figure.setPointerCapture(e.pointerId);figure.classList.add('panning');
    };
    figure.onpointermove=e=>{
      if(!last||!e.isPrimary)return;
      const scale=viewport(picture,camera).scale;
      camera.cx-=(e.clientX-last.x)/scale;camera.cy-=(e.clientY-last.y)/scale;last={x:e.clientX,y:e.clientY};schedule();
    };
    figure.onlostpointercapture=()=>{last=null;figure.classList.remove('panning');};
    figure.addEventListener('wheel',e=>{
      e.preventDefault();magnify(Math.exp(Math.max(-.4,Math.min(.4,-e.deltaY*.002))),at(e.clientX,e.clientY));
    },{passive:false});
    figure.onkeydown=e=>{
      const dirs={ArrowLeft:[-1,0],ArrowRight:[1,0],ArrowUp:[0,-1],ArrowDown:[0,1]};
      if(!dirs[e.key])return;
      e.preventDefault();const [x,y]=dirs[e.key],v=viewport(picture,camera);
      camera.cx+=x*v.width*.08;camera.cy+=y*v.height*.08;schedule();
    };
    figure.setAttribute('tabindex','0');
  }

  function mount(){
    if(!graph?.nodes.length)return;
    const mode=layout==='layers'&&graph.byKey.has(selected)?'layers':'network';
    picture=makeScene(graph,$('map-full'),mode);camera=initialCamera(picture.frame);
    gestures(picture.figure);paint(picture,camera);
    $('atlas-scope').textContent=mode==='layers'?cordateText("当前节点与直接上下游"):cordateText("节点分布");
    for(const id of ['network','layers'])$('atlas-'+id).setAttribute('aria-pressed',String(layout===id));
  }
  function choose(key,local=false){
    const n=graph?.byKey.get(key);if(!n)return;
    const changed=selected!==key, wasLayers=picture?.mode==='layers';
    selected=key;
    if(changed){incomingPage=0;outgoingPage=0;}
    if(local)layout='layers';
    if(layout==='layers'||wasLayers)mount();else schedule();
    inspect(n);
  }
  function nodeButton(n,detail){
    const button=el('button','atlas-neighbor');button.type='button';
    const text=el('span');text.append(el('strong','',short(labelOf(n),58)),el('small','',detail));
    button.append(text,icon('chevron'));button.onclick=()=>openNeighborhood(n.id);
    const mark=on=>picture?.symbols.get(n.key)?.dot.classList.toggle('matched',on);
    button.onpointerenter=button.onfocus=()=>mark(true);
    button.onpointerleave=button.onblur=()=>mark(false);
    return button;
  }
  function pager(host,total,page,limit,change){
    if(total<=limit)return;
    const nav=el('div','atlas-pager');
    const previous=el('button','quiet',cordateText("上一页")), next=el('button','quiet',cordateText("下一页"));
    previous.disabled=page===0;next.disabled=(page+1)*limit>=total;
    previous.onclick=()=>change(page-1);next.onclick=()=>change(page+1);
    nav.append(previous,el('span','',page*limit+1+'–'+Math.min(total,(page+1)*limit)+' / '+total),next);
    host.append(nav);
  }
  function connections(panel,title,edges,inbound){
    if(!edges.length)return;
    const group=el('section','atlas-links');
    const head=el('h4','',title);head.append(el('span','',edges.length));group.append(head);
    const page=inbound?incomingPage:outgoingPage;
    for(const edge of edges.slice(page*neighborLimit,(page+1)*neighborLimit)){
      const n=inbound?edge.a:edge.b;
      group.append(nodeButton(n,[...edge.labels].join(' · ')));
    }
    pager(group,edges.length,page,neighborLimit,newPage=>{
      if(inbound)incomingPage=newPage;else outgoingPage=newPage;
      if(layout==='layers')mount();else schedule();
      inspect(graph.byKey.get(selected));
    });
    panel.append(group);
  }
  function inspector(open){$('atlas-inspector').hidden=!open;$('atlas-inspector').parentElement.classList.toggle('inspecting',open);}
  function inspect(n){
    inspector(true);
    const panel=$('atlas-inspector');panel.replaceChildren();
    const meta=el('div','atlas-meta');meta.append(el('span','atlas-material-name',matName(n.material)));
    const status=statusOf(n.record);
    if(status)meta.append(stateTag(status));panel.append(meta);
    const heading=el('h3','atlas-statement');panel.append(heading);
    renderText(heading,short(labelOf(n),220));
    const open=el('button','atlas-open',cordateText("打开完整记录"));open.type='button';open.append(icon('arrow'));open.onclick=()=>act(()=>openRecord(n.material,n.id));
    const actions=el('div','atlas-actions');const neighbors=el('button','quiet',cordateText("查看相邻节点"));neighbors.onclick=()=>openNeighborhood(n.id);actions.append(open,neighbors,el('span','atlas-depth',cordateText('可见层级 L{level}',{level:number(n.depth)})));panel.append(actions);
    connections(panel,cordateText("本页上游节点"),n.incoming,true);
    connections(panel,cordateText("本页下游节点"),n.outgoing,false);
    if(!n.incoming.length&&!n.outgoing.length)panel.append(el('p','atlas-muted',cordateText("已加载记录中没有与此节点相连的关系。")));

  }
  function showResults(results,title){
    inspector(true);
    
    const panel=$('atlas-inspector');panel.replaceChildren(el('h3','atlas-results-title',title));
    const page=searchPage;
    for(const n of results.slice(page*searchLimit,(page+1)*searchLimit))panel.append(nodeButton(n,matName(n.material)+' · '+shortId(n.id)));
    if(!results.length)panel.append(el('p','atlas-muted',cordateText("试试其他关键词或记录编号。")));
    pager(panel,results.length,page,searchLimit,i=>{searchPage=i;showResults(results,title);panel.scrollTop=0;});
  }
  function browse(){
    if(!graph?.nodes.length)return;
    if(selected)inspect(graph.byKey.get(selected));
    else if(search)showResults(searchResults,cordateText('本页匹配 {count} 个节点',{count:number(searchResults.length)}));
    else inspector(false);
    schedule();
  }
  function show(rows,collection,options){
    const changed=material!==collection;
    material=collection;graph=model(rows,material);
    graph.directory=graph.nodes.slice().sort((a,b)=>b.degree-a.degree||ordered(a,b));
    if(changed){selected=null;layout='network';}
    search=options.query;
    searchResults=options.matches.map(id=>graph.byKey.get(keyOf({material,id}))).filter(Boolean);
    if(options.focus){selected=keyOf({material,id:options.focus});layout='layers';}
    incomingPage=0;outgoingPage=0;searchPage=0;
    if(!graph.byKey.has(selected))selected=null;
    const empty=!graph.nodes.length;
    keys.filter(key=>key!=='atlas-search').forEach(key=>$(key).disabled=empty);
    $('graph-reset').closest('.atlas-camera').hidden=empty;
    $('map-full').closest('.atlas-stage').classList.toggle('atlas-empty',empty);
    $('full-caption').textContent=cordateText('全图 {total} 个节点 · 当前视图 {visible} 个节点、{links} 组关系',{
      total:number(options.total),visible:number(graph.nodes.length),links:number(graph.links.length),
    })+(options.sampled?cordateText("（节选）"):'');
    if(empty){
      inspector(false);$('map-full').replaceChildren(el('p','empty',search?cordateText("没有找到匹配的节点。"):cordateText("这份材料还没有可见节点。")));
      $('atlas-inspector').replaceChildren(el('p','atlas-muted',cordateText("选择其他材料，或在项目产生记录后查看关系。")));
      $('atlas-scope').textContent='';$('zoom-value').textContent='—';picture=null;return;
    }
    if(!selected)layout='network';mount();browse();
  }
  let previewScene=null;
  function preview(rows,collection){
    const g=model(rows,collection),box=$('map-preview');
    box.replaceChildren();previewScene=null;
    $('map-caption').textContent=g.nodes.length?cordateText('{count} 个可见节点 · {links} 组图内关系',{
      count:number(g.nodes.length),links:number(g.links.length),
    }):'';
    if(!g.nodes.length){addEmpty(box,cordateText("尚无图谱记录。"));return;}
    previewScene=makeScene(g,box,'network',true);paint(previewScene,initialCamera(previewScene.frame));
  }
  const resize=new ResizeObserver(entries=>{
    for(const {target} of entries){
      if(!target.clientWidth)continue;
      if(target.id==='map-full')schedule();
      else if(previewScene)paint(previewScene,initialCamera(previewScene.frame));
    }
  });
  resize.observe($('map-full'));resize.observe($('map-preview'));

  $('atlas-search').onkeydown=e=>{if(e.key==='Enter'&&search&&searchResults.length)choose(searchResults[searchPage*searchLimit].key,true);};
  for(const mode of ['network','layers'])$('atlas-'+mode).onclick=()=>{
    if(layout===mode||!graph?.nodes.length)return;
    layout=mode;searchPage=0;
    if(mode==='layers'&&!selected)selected=graph.directory[0].key;
    if(mode==='network')selected=null;
    incomingPage=0;outgoingPage=0;mount();browse();
  };
  $('graph-reset').onclick=fit;
  $('zoom-in').onclick=()=>magnify(1.25);$('zoom-out').onclick=()=>magnify(.8);
  return {show,preview};
})();
