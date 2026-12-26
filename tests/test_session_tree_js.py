"""直接在 Node 中运行会话树模块，避免依赖 Web 服务与浏览器。"""

import shutil
import subprocess
from pathlib import Path

import pytest

JS = Path(__file__).resolve().parents[1] / "src/xsgent/web/static/js"


def run_node(script: str) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node.js")
    help_text = subprocess.check_output([node, "--help"], text=True)
    flags = (
        ["--experimental-default-type=module"] if "--experimental-default-type" in help_text else []
    )
    setup = """
        import assert from 'node:assert/strict';
        global.document = {addEventListener(){}};
        const {layoutSessionTree, renderSessionTree} = await import('./session_tree.js');
        let next = 0;
        const e = (kind, branch, extra={}) =>
          ({kind, branch, id:String(++next), title:branch, ...extra});
        const spawn = (branch, extra={}) => e('spawn',branch,{parent:'trunk',step:3,...extra});
        const join = (branch,...sources) => e('join',branch,{sources});
    """
    subprocess.run(
        [node, *flags, "--input-type=module"],
        input=setup + script,
        text=True,
        cwd=JS,
        check=True,
    )


def test_batch_nested_decision_and_real_join() -> None:
    run_node("""
        const {nodes, edges} = layoutSessionTree([
          e('turn','trunk'),spawn('a',{batch:1}),spawn('b',{batch:1,worktree:'wt'}),
          e('decision','d',{parent:'b'}),e('end','d'),join('b','d'),
          spawn('c',{parent:'b',batch:1}),e('end','c'),join('b','c'),
          e('end','a'),e('end','b'),join('trunk','a','b'),join('trunk','a'),
          spawn('x',{batch:2}),e('end','x')]);
        const forks = edges.filter(edge => edge.kind === 'fork');
        assert.deepEqual(forks[0].from, forks[1].from);
        assert.notDeepEqual(forks[0].from, forks[4].from);
        assert.equal(forks[2].from.lane, nodes[2].at.lane);
        assert.equal(forks[3].from.lane, nodes[2].at.lane);
        assert.equal(nodes[3].at.lane,nodes[6].at.lane);
        assert.deepEqual(forks.map(f=>f.run.type),['agent','worktree','decision','agent','agent']);
        const returns = edges.filter(edge => edge.kind === 'return');
        assert.deepEqual(returns.map(r => r.to), [5,8,11,11].map(i => nodes[i].at));
        assert.equal(nodes.length,14);
        assert.equal(nodes[11].sources.length,2);
    """)


def test_partial_join_resume_open_and_unreceived_end() -> None:
    run_node("""
        const {nodes,edges} = layoutSessionTree([
          spawn('a',{batch:'p',childId:'ca',worktreeOrigin:'reuse'}),spawn('b',{batch:'p'}),
          e('end','a'),join('trunk','a'),e('turn','trunk'),e('end','b'),join('trunk','b'),
          e('resume','a',{parent:'trunk',turn:2}),e('end','a'),join('trunk','a'),
          spawn('c'),e('end','c'),spawn('d')]);
        assert.deepEqual(nodes[0].run.group.map(r=>r.receivedAt),[3,6]);
        assert.equal(nodes[7].run.info.childId,'ca');
        assert.equal(nodes[7].run.type,'worktree');
        assert.equal(nodes[7].run.receivedAt,9);
        assert.deepEqual(edges.filter(e=>e.kind==='open').map(e=>e.run.info.branch),['d']);
        assert.equal(edges.filter(e=>e.kind==='return').length,3);
    """)


def test_history_run_selection_and_single_row_highlight() -> None:
    run_node("""
        class Element {
          children=[]; dataset={}; attrs={};
          append(...items){ this.children.push(...items); }
          replaceChildren(...items){ this.children=items; }
          remove(){ container.children=[]; }
          setAttribute(k,v){
            this.attrs[k]=String(v);
            if(k==='data-key') this.dataset.key=String(v);
          }
          getAttribute(k){ return this.attrs[k] ?? null; }
          contains(){ return false; }
          querySelector(sel){
            return sel === '.st-detail'
              ? this.children.find((el) => el.className === 'st-detail')
              : null;
          }
          get firstElementChild(){ return this.children[0]; }
        }
        document.createElement=document.createElementNS=()=>new Element();
        const container=new Element(), timers=new Set(), requests=[], calls=[];
        global.setTimeout=fn=>timers.add(fn) && fn;
        global.clearTimeout=fn=>timers.delete(fn);
        function tick(){ const [fn]=timers; timers.delete(fn); return fn(); }
        const {api}=await import('./api.js');
        api.call=(name,args)=>new Promise(resolve=>requests.push({name,args,resolve}));
        let state={selectedId:null,selectedRun:null};
        const render=()=>renderSessionTree(container,{session:'s',selectedId:state.selectedId,
          selectedRun:state.selectedRun,rows:[],
          onClear:()=>{ state={selectedId:null,selectedRun:null}; render(); },
          onSelect:(id,history)=>{
            calls.push([id,history]);
            state={selectedId:id,selectedRun:history?.id ?? null};
            render();
          }});
        render();
        const events=[
          spawn('a',{childId:'child-a',modelLabel:'执行模型 · old',run:1,step:3}),
          e('end','a',{status:'completed',modelLabel:'执行模型 · old'}),
          e('join','trunk',{sources:['a'],step:8}),
          e('resume','a',{parent:'trunk',turn:2,run:2,
            modelLabel:'执行模型 · new',step:0,childId:'child-a'}),
          e('end','a',{status:'completed',modelLabel:'执行模型 · new'}),
          e('join','trunk',{sources:['a'],step:2,method:'branch_wait'})];
        const fresh=tick(); requests[0].resolve({events}); await fresh;
        const root=container.firstElementChild;
        const find=(node,cls)=>{
          for (const child of node.children||[]) {
            if (typeof child!=='object'||!child) continue;
            if (String(child.className||'').split(' ').includes(cls)) return child;
            const hit=find(child,cls);
            if (hit) return hit;
          }
        };
        const rows=()=>find(root,'st-labels').children;
        assert.ok(find(root,'st-legend'));
        rows()[0].onclick();
        assert.equal(calls[0][0],'child-a');
        assert.equal(calls[0][1].modelLabel,'执行模型 · old');
        assert.equal(calls[0][1].receivedStep,8);
        assert.equal(calls[0][1].runCount,1);
        assert.equal(rows()[0].getAttribute('aria-pressed'),'true');
        assert.equal(rows()[1].getAttribute('aria-pressed'),'false');
        assert.equal(rows()[3].getAttribute('aria-pressed'),'false');
        rows()[3].onclick();
        assert.equal(calls[1][0],'child-a');
        assert.equal(calls[1][1],null);
        assert.equal(rows()[0].getAttribute('aria-pressed'),'false');
        assert.equal(rows()[3].getAttribute('aria-pressed'),'true');
        assert.equal(rows()[4].getAttribute('aria-pressed'),'false');
    """)


def test_selection_reentry_late_response_and_cleanup() -> None:
    run_node("""
        class Element {
          children=[]; dataset={};
          append(...items){ this.children.push(...items); }
          replaceChildren(...items){ this.children=items; }
          remove(){ container.children=[]; }
          setAttribute(k,v){ if(k==='data-key') this.dataset.key=v; }
          contains(){ return false; }
          querySelector(){ return this.children.find(el=>el.className==='st-detail'); }
          get firstElementChild(){ return this.children[0]; }
        }
        document.createElement=document.createElementNS=()=>new Element();
        const container=new Element(), timers=new Set(), requests=[];
        global.setTimeout=fn=>timers.add(fn) && fn;
        global.clearTimeout=fn=>timers.delete(fn);
        function tick(){ const [fn]=timers; timers.delete(fn); return fn(); }
        const {api}=await import('./api.js');
        api.call=(name,args)=>new Promise(resolve=>requests.push({name,args,resolve}));
        const render=(session,selectedId=null)=>renderSessionTree(container,{session,selectedId,
          rows:[],onClear:()=>render(session),onSelect:id=>render(session,id)});
        render('old'); render('old'); assert.equal(timers.size,1);
        const old=tick(); render('old'); assert.equal(timers.size,0);
        render('new'); const fresh=tick();
        assert.equal(requests[1].name,'session.tree');
        assert.deepEqual(requests[1].args,{session:'new'});
        requests[1].resolve({events:[spawn('a',{childId:'child'}),join('trunk','a')]});
        await fresh; requests[0].resolve({events:[]}); await old;
        const root=container.firstElementChild;
        const find=(node,cls)=>{
          for (const child of node.children||[]) {
            if (typeof child!=='object'||!child) continue;
            if (String(child.className||'').split(' ').includes(cls)) return child;
            const hit=find(child,cls);
            if (hit) return hit;
          }
        };
        const scroll=()=>find(root,'st-scroll');
        const rows=()=>find(root,'st-labels').children;
        const detail=()=>find(root,'st-detail');
        const back=()=>find(root,'st-back');
        assert.ok(find(root,'st-legend'));
        scroll().scrollTop=18;
        rows()[0].onclick(); assert.ok(!detail());
        rows()[1].onclick(); assert.ok(detail());
        assert.equal(scroll().scrollTop,18);
        detail().children.find(el=>el.className==='st-source').onclick();
        assert.ok(back()); assert.ok(!detail());
        back().onclick(); assert.ok(detail()); assert.ok(!back());
        rows()[1].onclick(); assert.ok(!detail());
        rows()[1].onclick(); render('new','child'); assert.ok(!detail());
        renderSessionTree(container,null);
        assert.equal(container.children.length,0); assert.equal(timers.size,0);
    """)
