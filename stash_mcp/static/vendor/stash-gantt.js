/**
 * Stash Gantt – interactive Gantt chart renderer (Catppuccin dark theme).
 *
 * Input: pre-parsed JS object {title, sections: [{name, tasks: [{id, title, start, duration|end, depends?}]}]}
 * Features: SVG rendering, hover tooltips, click-to-select, drag to reschedule, scroll zoom, pan.
 */
(function(){
'use strict';

/* ── colour palette (Catppuccin Mocha) ── */
var C={
  base:'#1e1e2e', mantle:'#181825', crust:'#11111b',
  surface0:'#313244', surface1:'#45475a', surface2:'#585b70',
  overlay0:'#6c7086', overlay1:'#7f849c', overlay2:'#9399b2',
  text:'#cdd6f4', subtext0:'#a6adc8', subtext1:'#bac2de',
  teal:'#94e2d5', green:'#a6e3a1', blue:'#89b4fa', mauve:'#cba6f7',
  peach:'#fab387', yellow:'#f9e2af', red:'#f38ba8', pink:'#f5c2e7',
  flamingo:'#f2cdcd', rosewater:'#f5e0dc', sky:'#89dceb', lavender:'#b4befe',
};
var BAR_COLORS=[C.teal,C.blue,C.mauve,C.peach,C.green,C.pink,C.sky,C.lavender,C.yellow,C.flamingo];

/* ── date helpers ── */
function parseDate(s){
  if(!s) throw new Error('Each task needs a start date');
  var d=new Date(String(s).trim());
  if(isNaN(d.getTime())) throw new Error('Invalid date: '+s);
  return d;
}
function addDays(d,n){var r=new Date(d);r.setUTCDate(r.getUTCDate()+n);return r;}
function diffDays(a,b){return Math.round((b-a)/(864e5));}
function fmtDate(d){
  var mon=['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
  return mon[d.getUTCMonth()]+' '+d.getUTCDate()+', '+d.getUTCFullYear();
}
function fmtShort(d){
  var mon=['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
  return mon[d.getUTCMonth()]+' '+d.getUTCDate();
}
function parseDuration(s){
  if(typeof s==='number') return s;
  var m=String(s).match(/^(\d+)\s*d$/i);
  return m?parseInt(m[1],10):parseInt(s,10)||1;
}
function toYAMLDate(d){
  var y=d.getUTCFullYear(), m=String(d.getUTCMonth()+1).padStart(2,'0'), dd=String(d.getUTCDate()).padStart(2,'0');
  return y+'-'+m+'-'+dd;
}

function htmlText(tag,text,className){
  var node=document.createElement(tag);
  if(className)node.className=className;
  node.textContent=text;
  return node;
}

/* ── resolve tasks from parsed data ── */
function resolveTasks(data){
  var sections=data.sections||[];
  var taskMap=Object.create(null);var allTasks=[];var minD=null,maxD=null;
  var explicitIds=new Set();
  sections.forEach(function(section){
    (section.tasks||[]).forEach(function(task){
      if(!task.id)return;
      if(explicitIds.has(task.id))throw new Error('Duplicate task id: '+task.id);
      explicitIds.add(task.id);
    });
  });
  var rows=sections.map(function(sec,si){
    var tasks=sec.tasks||[];
    var rowTasks=tasks.map(function(t,ti){
      var start=parseDate(t.start);
      var end;
      if(t.end){end=parseDate(t.end);}
      else if(t.duration){end=addDays(start,parseDuration(t.duration));}
      else{end=addDays(start,7);}
      if(!Number.isFinite(end.getTime()) || end<start) throw new Error('Invalid task end date');
      var key=t.id||'t'+allTasks.length;
      while(!t.id && (explicitIds.has(key)||Object.hasOwn(taskMap,key)))key+='-';
      var resolved={id:key,title:t.title||'Untitled',taskIndex:ti,
        _start:start,_end:end,section:sec.name||'',sectionIdx:si,
        depends:t.depends||null,color:BAR_COLORS[si%BAR_COLORS.length]};
      taskMap[key]=resolved;
      allTasks.push(resolved);
      if(!minD||start<minD)minD=start;
      if(!maxD||end>maxD)maxD=end;
      return resolved;
    });
    return {name:sec.name||'',tasks:rowTasks};
  });
  if(!minD){minD=new Date();maxD=addDays(minD,30);}
  return {sections:rows,tasks:allTasks,taskMap:taskMap,minDate:addDays(minD,-3),maxDate:addDays(maxD,3)};
}

/* ── main render ── */
window.StashGantt={
  render:function(container,data,opts){
    opts=opts||{};
    var savePath=opts.savePath||null;
    var readOnly=opts.readOnly!==false || !savePath;
    var resolved;
    try{
      if(!data || !Array.isArray(data.sections))throw new Error('Missing sections');
      resolved=resolveTasks(data);
    }catch(error){
      container.replaceChildren(htmlText('div','Invalid Gantt chart: '+error.message,'error-msg'));
      return;
    }
    var revision=opts.revision;
    var changed=new Set();
    var saving=false;
    var state={
      data:data, resolved:resolved,
      viewMin:resolved.minDate, viewMax:resolved.maxDate,
      selected:null, dragging:null, dragStartX:0, dragOrigStart:null,
      panning:false, panStartX:0, panViewMin:null, panViewMax:null,
      dirty:false
    };

    var ROW_H=40, HEADER_H=60, SECTION_H=28, LABEL_W=180, PAD=16;
    var totalRows=0;
    resolved.sections.forEach(function(sec){totalRows++;totalRows+=(sec.tasks||[]).length;});
    var chartH=HEADER_H+totalRows*ROW_H+PAD;

    container.replaceChildren();
    container.style.position='relative';

    /* toolbar */
    var toolbar=document.createElement('div');
    toolbar.className='gantt-toolbar';
    toolbar.append(
      htmlText('span',data.title||'Gantt Chart','gantt-title'),
      htmlText('span','Pinch to zoom • Drag to pan'+
        (readOnly?'':' • Shift-drag a bar to reschedule'),'gantt-hint')
    );
    var saveBtn=null, status=null;
    if(!readOnly){
      saveBtn=htmlText('button','Save changes','gantt-save-btn');
      saveBtn.type='button';
      saveBtn.disabled=true;
      status=htmlText('span','','gantt-save-status');
      status.setAttribute('role','status');
      toolbar.append(saveBtn,status);
    }
    container.appendChild(toolbar);

    /* svg container for scroll */
    var wrap=document.createElement('div');
    wrap.className='gantt-scroll-wrap';
    container.appendChild(wrap);

    var svg=document.createElementNS('http://www.w3.org/2000/svg','svg');
    wrap.appendChild(svg);

    /* tooltip */
    var tip=document.createElement('div');
    tip.className='gantt-tooltip';
    tip.style.display='none';
    container.appendChild(tip);

    function draw(){
      var W=wrap.offsetWidth||800;
      var chartW=W;
      svg.setAttribute('width',chartW);
      svg.setAttribute('height',chartH);
      svg.setAttribute('viewBox','0 0 '+chartW+' '+chartH);
      svg.replaceChildren();

      var timeW=chartW-LABEL_W-PAD;
      var viewSpan=state.viewMax-state.viewMin;
      function xForDate(d){return LABEL_W+((d-state.viewMin)/viewSpan)*timeW;}
      state._xForDate=xForDate;
      state._dateForX=function(x){return new Date(state.viewMin.getTime()+((x-LABEL_W)/timeW)*viewSpan);};
      state._timeW=timeW;

      /* background */
      var bg=el('rect',{x:0,y:0,width:chartW,height:chartH,fill:C.mantle,rx:6});
      svg.appendChild(bg);

      /* clip path keeping bars/arrows out of the label column.
         A fresh id per draw avoids stale refs across redraws. */
      var defs=document.createElementNS('http://www.w3.org/2000/svg','defs');
      var clipId='gantt-clip-'+Math.random().toString(36).slice(2,10);
      var clipPath=document.createElementNS('http://www.w3.org/2000/svg','clipPath');
      clipPath.setAttribute('id',clipId);
      clipPath.appendChild(el('rect',{x:LABEL_W,y:HEADER_H,width:chartW-LABEL_W,height:chartH-HEADER_H}));
      defs.appendChild(clipPath);
      svg.appendChild(defs);
      var chartArea=elG({'clip-path':'url(#'+clipId+')'});

      /* time axis */
      var daySpan=diffDays(state.viewMin,state.viewMax);
      var tickDays=daySpan<=30?7:daySpan<=90?14:Math.max(30,Math.ceil(daySpan/60));
      var axisY=HEADER_H-10;
      var d=new Date(state.viewMin);
      d.setUTCDate(d.getUTCDate()-(d.getUTCDay()||7)+1);
      while(d<=state.viewMax){
        var x=xForDate(d);
        if(x>=LABEL_W&&x<=chartW){
          svg.appendChild(el('line',{x1:x,y1:HEADER_H,x2:x,y2:chartH,stroke:C.surface0,'stroke-width':1,'stroke-dasharray':'2,4'}));
          svg.appendChild(elText(fmtShort(d),x,axisY,{fill:C.overlay1,'font-size':'11px','text-anchor':'middle'}));
        }
        d=addDays(d,tickDays);
      }

      /* today marker */
      var today=new Date();today.setUTCHours(0,0,0,0);
      var todayX=xForDate(today);
      if(todayX>=LABEL_W&&todayX<=chartW){
        svg.appendChild(el('line',{x1:todayX,y1:HEADER_H,x2:todayX,y2:chartH,stroke:C.red,'stroke-width':1.5,opacity:0.6}));
        svg.appendChild(elText('Today',todayX,HEADER_H-22,{fill:C.red,'font-size':'10px','text-anchor':'middle','font-weight':'600'}));
      }

      /* rows */
      var y=HEADER_H;
      resolved.sections.forEach(function(sec,si){
        /* section header row */
        svg.appendChild(el('rect',{x:0,y:y,width:chartW,height:SECTION_H,fill:C.surface0,opacity:0.5}));
        svg.appendChild(elText(sec.name,12,y+SECTION_H/2+4,{fill:C.subtext1,'font-size':'12px','font-weight':'600','text-transform':'uppercase','letter-spacing':'0.5px'}));
        y+=SECTION_H;

        sec.tasks.forEach(function(task){

          /* row stripe */
          var rowIdx=Math.floor((y-HEADER_H)/ROW_H);
          if(rowIdx%2===0){
            svg.appendChild(el('rect',{x:0,y:y,width:chartW,height:ROW_H,fill:C.surface0,opacity:0.15}));
          }

          /* label */
          svg.appendChild(elText(task.title,PAD,y+ROW_H/2+4,{fill:C.text,'font-size':'13px',class:'gantt-label'}));

          /* bar */
          var x1=xForDate(task._start), x2=xForDate(task._end);
          var barW=Math.max(x2-x1,4);
          var barY=y+8, barH=ROW_H-16;
          task.rowCenter=y+ROW_H/2;
          var isSelected=state.selected===task.id;

          var barG=elG({class:'gantt-bar','data-id':task.id,cursor:readOnly?'pointer':'grab'});

          /* bar shadow */
          barG.appendChild(el('rect',{x:x1+1,y:barY+2,width:barW,height:barH,rx:4,fill:'#000',opacity:0.2}));
          /* bar fill */
          barG.appendChild(el('rect',{x:x1,y:barY,width:barW,height:barH,rx:4,fill:task.color,opacity:isSelected?1:0.85,stroke:isSelected?C.text:'none','stroke-width':isSelected?2:0}));
          /* bar text */
          if(barW>50){
            barG.appendChild(elText(task.title,x1+8,barY+barH/2+4,{fill:C.crust,'font-size':'12px','font-weight':'600',class:'gantt-bar-text'}));
          }
          /* progress indicator: date range on bar */
          if(barW>100){
            var dStr=diffDays(task._start,task._end)+'d';
            barG.appendChild(elText(dStr,x2-8,barY+barH/2+4,{fill:C.crust,'font-size':'10px','text-anchor':'end',opacity:0.7}));
          }

          chartArea.appendChild(barG);
          y+=ROW_H;
        });
      });

      /* dependency arrows */
      resolved.tasks.forEach(function(task){
        if(!task.depends)return;
        var dep=state.resolved.taskMap[task.depends];
        if(!dep)return;
        var fromX=xForDate(dep._end), fromY=dep.rowCenter;
        var toX=xForDate(task._start), toY=task.rowCenter;
        if(fromY&&toY){
          var midX=fromX+(toX-fromX)/2;
          var path='M'+fromX+' '+fromY+' C'+midX+' '+fromY+' '+midX+' '+toY+' '+toX+' '+toY;
          chartArea.appendChild(el('path',{d:path,fill:'none',stroke:C.overlay0,'stroke-width':1.5,'marker-end':'url(#'+clipId+'-arrow)'}));
        }
      });

      /* arrow marker def */
      var markerDefs=document.createElementNS('http://www.w3.org/2000/svg','defs');
      var marker=el('marker',{id:clipId+'-arrow',viewBox:'0 0 10 10',refX:10,refY:5,
        markerWidth:6,markerHeight:6,orient:'auto-start-reverse'});
      marker.appendChild(el('path',{d:'M 0 0 L 10 5 L 0 10 z',fill:C.overlay0}));
      markerDefs.appendChild(marker);
      svg.appendChild(markerDefs);

      /* Append the clipped chart-area group last so its content (bars + dep
         arrows) renders above the row stripes and section bands, while the
         clip path keeps every bar pixel out of the left-hand label column. */
      svg.appendChild(chartArea);
    }

    /* ── events ── */

    /* hover tooltip */
    svg.addEventListener('mousemove',function(e){
      var bar=e.target.closest('.gantt-bar');
      if(!bar){tip.style.display='none';return;}
      var id=bar.getAttribute('data-id');
      var task=state.resolved.taskMap[id];
      if(!task){tip.style.display='none';return;}
      var days=diffDays(task._start,task._end);
      tip.replaceChildren(
        htmlText('strong',task.title),document.createElement('br'),
        htmlText('span',task.section,'gantt-tip-section'),document.createElement('br'),
        document.createTextNode(fmtDate(task._start)+' → '+fmtDate(task._end)),
        document.createElement('br'),htmlText('span',days+' day'+(days!==1?'s':''),'gantt-tip-dur')
      );
      tip.style.display='block';
      var rect=container.getBoundingClientRect();
      var tx=e.clientX-rect.left+12, ty=e.clientY-rect.top-10;
      if(tx+200>rect.width)tx=e.clientX-rect.left-210;
      tip.style.left=tx+'px';tip.style.top=ty+'px';
    });
    svg.addEventListener('mouseleave',function(){tip.style.display='none';});

    /* click to select */
    svg.addEventListener('click',function(e){
      var bar=e.target.closest('.gantt-bar');
      if(bar){
        state.selected=bar.getAttribute('data-id');
      }else{
        state.selected=null;
      }
      draw();
    });

    /* default cursor signals draggability, matching mermaid's grab/grabbing UX. */
    wrap.style.cursor='grab';

    /* mousedown:
     *   default → pan anywhere on the chart (matches mermaid pan UX).
     *   shift+mousedown on a bar (non-readonly) → reschedule that bar.
     *   click without drag still selects the bar (handled by the click listener
     *   above; mousedown that doesn't move beyond a few pixels stays a click). */
    svg.addEventListener('mousedown',function(e){
      var bar=e.target.closest('.gantt-bar');
      if(!readOnly && !saving && bar && e.shiftKey){
        e.preventDefault();
        var id=bar.getAttribute('data-id');
        var task=state.resolved.taskMap[id];
        if(!task)return;
        state.dragging=id;
        state.dragStartX=e.clientX;
        state.dragOrigStart=new Date(task._start);
        state.dragOrigEnd=new Date(task._end);
        state.selected=id;
        svg.style.cursor='grabbing';
        draw();
        return;
      }
      state.panning=true;
      state.panStartX=e.clientX;
      state.panViewMin=new Date(state.viewMin);
      state.panViewMax=new Date(state.viewMax);
      svg.style.cursor='grabbing';
      e.preventDefault();
    });

    document.addEventListener('mousemove',function(e){
      if(state.dragging){
        var dx=e.clientX-state.dragStartX;
        var msPerPx=(state.viewMax-state.viewMin)/state._timeW;
        var dayShift=Math.round((dx*msPerPx)/864e5);
        var task=state.resolved.taskMap[state.dragging];
        if(task){
          task._start=addDays(state.dragOrigStart,dayShift);
          task._end=addDays(state.dragOrigEnd,dayShift);
          draw();
        }
      }
      if(state.panning){
        var dx2=e.clientX-state.panStartX;
        var msPerPx2=(state.panViewMax-state.panViewMin)/state._timeW;
        var shift=dx2*msPerPx2;
        state.viewMin=new Date(state.panViewMin.getTime()-shift);
        state.viewMax=new Date(state.panViewMax.getTime()-shift);
        draw();
      }
    });

    document.addEventListener('mouseup',function(){
      if(state.dragging){
        if(state.resolved.taskMap[state.dragging]._start.getTime()!==state.dragOrigStart.getTime()){
          changed.add(state.dragging);
          state.dirty=true;
          saveBtn.disabled=false;
          status.textContent='';
        }
        state.dragging=null;
        svg.style.cursor='grab';
      }
      if(state.panning){
        state.panning=false;
        svg.style.cursor='grab';
      }
    });

    /* wheel handler:
     *   ctrlKey set → trackpad pinch (browser convention) or ctrl+wheel: zoom
     *     the time range around the cursor using a smooth exponential curve.
     *   otherwise → do nothing; let the wheel scroll the surrounding page.
     *     Panning is mouse-drag only, matching mermaid's wheel UX. */
    wrap.addEventListener('wheel',function(e){
      if(!e.ctrlKey)return;
      e.preventDefault();
      var rect=wrap.getBoundingClientRect();
      var span=state.viewMax-state.viewMin;
      var minSpan=7*864e5,maxSpan=365*3*864e5;
      var zoomFactor=Math.exp(e.deltaY*0.01);
      var mouseX=e.clientX-rect.left;
      var ratio=(mouseX-LABEL_W)/state._timeW;
      if(ratio<0)ratio=0;if(ratio>1)ratio=1;
      var newSpan=span*zoomFactor;
      if(newSpan<minSpan)newSpan=minSpan;
      if(newSpan>maxSpan)newSpan=maxSpan;
      var pivot=state.viewMin.getTime()+span*ratio;
      state.viewMin=new Date(pivot-newSpan*ratio);
      state.viewMax=new Date(pivot+newSpan*(1-ratio));
      draw();
    },{passive:false});

    /* Safari trackpad pinch */
    var gestureSpan=0,gestureRatio=0,gestureViewMin=null;
    wrap.addEventListener('gesturestart',function(e){
      e.preventDefault();
      gestureSpan=state.viewMax-state.viewMin;
      var rect=wrap.getBoundingClientRect();
      var mouseX=e.clientX-rect.left;
      gestureRatio=Math.min(Math.max((mouseX-LABEL_W)/state._timeW,0),1);
      gestureViewMin=new Date(state.viewMin);
    });
    wrap.addEventListener('gesturechange',function(e){
      e.preventDefault();
      var minSpan=7*864e5,maxSpan=365*3*864e5;
      var newSpan=gestureSpan/e.scale;
      if(newSpan<minSpan)newSpan=minSpan;
      if(newSpan>maxSpan)newSpan=maxSpan;
      var pivot=gestureViewMin.getTime()+gestureSpan*gestureRatio;
      state.viewMin=new Date(pivot-newSpan*gestureRatio);
      state.viewMax=new Date(pivot+newSpan*(1-gestureRatio));
      draw();
    });
    wrap.addEventListener('gestureend',function(e){e.preventDefault();});

    /* save button */
    if(saveBtn&&savePath){
      saveBtn.addEventListener('click',async function(){
        if(saving || !changed.size)return;
        var changes=Array.from(changed,function(key){
          var task=resolved.taskMap[key];
          return {section:task.sectionIdx,task:task.taskIndex,
            start:toYAMLDate(task._start),end:toYAMLDate(task._end)};
        });
        saving=true;
        saveBtn.disabled=true;
        status.textContent='Saving…';
        try{
          var path=savePath.split('/').map(encodeURIComponent).join('/');
          var response=await fetch('/ui/gantt-schedule/'+path,{method:'PUT',
            headers:{'Content-Type':'application/json'},redirect:'error',
            body:JSON.stringify({revision:revision,changes:changes})});
          var result=await response.json();
          if(!response.ok || typeof result.revision!=='string'){
            throw new Error(typeof result.detail==='string'?result.detail:'Unable to save');
          }
          revision=result.revision;
          changed.clear();
          state.dirty=false;
          status.textContent='Saved';
        }catch(error){
          status.textContent='Save failed: '+error.message;
        }finally{
          saving=false;
          saveBtn.disabled=!state.dirty;
        }
      });
    }

    /* ── SVG helpers ── */
    function el(tag,attrs){
      var e=document.createElementNS('http://www.w3.org/2000/svg',tag);
      for(var k in attrs)e.setAttribute(k,attrs[k]);
      return e;
    }
    function elG(attrs){return el('g',attrs);}
    function elText(str,x,y,attrs){
      var t=el('text',Object.assign({x:x,y:y,'font-family':'-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif'},attrs));
      t.textContent=str;
      return t;
    }

    /* initial draw + resize */
    draw();
    var resizeTimer;
    window.addEventListener('resize',function(){
      clearTimeout(resizeTimer);
      resizeTimer=setTimeout(draw,100);
    });

    return {getState:function(){return state;},redraw:draw};
  }
};
})();
