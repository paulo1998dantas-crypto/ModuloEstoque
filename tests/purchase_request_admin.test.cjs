const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const source=fs.readFileSync(path.join(__dirname,'../estoque_app/static/purchase_requests.js'),'utf8');
const section=(a,b)=>source.slice(source.indexOf(a),source.indexOf(b));
class Element{
 constructor(tag,text){this.tag=tag;this.textContent=text;this.children=[];this.dataset={};this.value='';this.checked=false;this.classList={add(){}};}
 append(...nodes){this.children.push(...nodes);}
 replaceChildren(...nodes){this.children=nodes;}
 setAttribute(){}
 addEventListener(){}
 reset(){}
 showModal(){this.open=true;}
 close(){this.open=false;}
}
const row=(status='CONCLUIDA')=>({id:'12341234-1234-1234-1234-123412341234',sku_codigo:'MAT-001',descricao:'Material',quantity:'2.000',unidade:'PC',version:4,status,request_type:'COMPRA_NOVA'});
function context(admin=true){
 const elements=new Map(),calls=[];
 const ctx=vm.createContext({cfg:{can_admin:admin,can_manage:false},page:1,total:1,rows:[],labels:{},calls,
  $:id=>{if(!elements.has(id))elements.set(id,new Element('div'));return elements.get(id);},
  node:(tag,text)=>new Element(tag,text),button:(text,fn)=>Object.assign(new Element('button',text),{onclick:fn}),
  qty:String,date:String,today:()=> '2026-10-21',requestDatesEditable:()=>true,encodeURIComponent,
  showDetails(){},showHistory(){},openEdit(){},excludeRequest(){},message:(...a)=>calls.push(['message',...a]),
  api:async(...a)=>{calls.push(['api',...a]);return{ok:true};},load:async()=>calls.push(['load'])});
 vm.runInContext(section('let adminRequest=null;','async function excludeRequest(row){'),ctx);
 return ctx;
}
const buttons=e=>e.children.flatMap(c=>[c,...buttons(c)]).filter(c=>c.tag==='button');
test('comprador pode alterar as duas datas em qualquer situação, inclusive com O.C. vinculada',()=>{
 for(const canChangeAnyDate of [true,false]){
  for(const status of ['SOLICITADA','EM_COMPRAS','CONCLUIDA','CANCELADA']){
   const ctx=context(false);
   ctx.cfg.can_change_request_dates=canChangeAnyDate;
   ctx.cfg.can_edit_origin=true;
   ctx.cfg.origin='ESTOQUE';
   ctx.rows=[{...row(status),origin:'ESTOQUE',purchase_order_id:status==='CONCLUIDA'?'oc-1':null}];
   vm.runInContext(section('function render(){','async function load(){'),ctx);ctx.render();
   const actions=buttons(ctx.$('pr-rows')).map(button=>button.textContent);
   assert.equal(actions.includes('Alterar data de necessidade'),canChangeAnyDate||status==='SOLICITADA');
   assert.equal(actions.includes('Alterar data da solicitação'),canChangeAnyDate||status==='SOLICITADA');
  }
 }
});
test('prazo informado pela API oculta botões e bloqueia o campo em uma tela já aberta',()=>{
 const ctx=context(false);
 let time=1000,next,removed=0;
 ctx.performance={now:()=>time};
 ctx.setTimeout=(callback,delay)=>{next={callback,delay};return 1;};
 ctx.clearTimeout=()=>{};
 ctx.editingRow={needed_at:'2026-10-20'};
 ctx.requestDateDialog=ctx.$('pr-request-date-dialog');
 ctx.document={querySelectorAll:()=>[{remove(){removed++;}},{remove(){removed++;}}]};
 vm.runInContext(section('let requestDateEditDeadline=','let appliedFilters='),ctx);
 vm.runInContext('setRequestDateEditWindow(0.5)',ctx);
 assert.equal(ctx.$('pr-edit-needed-at').disabled,false);
 assert.equal(next.delay,501);
 ctx.$('pr-edit-needed-at').value='2026-11-22';
 ctx.requestDateDialog.showModal();
 time+=next.delay;next.callback();
 assert.equal(ctx.$('pr-edit-needed-at').disabled,true);
 assert.equal(ctx.$('pr-edit-needed-at').value,'2026-10-20');
 assert.equal(ctx.requestDateDialog.open,false);
 assert.equal(removed,2);
});
test('ação de vínculo com O.C. encerrada fica disponível ao comprador inclusive em solicitações concluídas',()=>{
 for(const canLink of [true,false]){
  const ctx=context(false);ctx.cfg.can_link_closed_orders=canLink;ctx.rows=[row('CONCLUIDA')];
  vm.runInContext(section('function render(){','async function load(){'),ctx);ctx.render();
  const actions=buttons(ctx.$('pr-rows')).map(button=>button.textContent);
  assert.equal(actions.includes('Vincular O.C. encerrada'),canLink);
 }
});
test('busca e vínculo da O.C. encerrada enviam somente o pedido escolhido e o motivo',async()=>{
 const ctx=context(false);
 ctx.api=async(path,payload)=>{
  ctx.calls.push(['api',path,payload]);
  return {ok:true,items:[{id:'oc-1',numero_oc:'103',status:'RECEBIDA'}]};
 };
 vm.runInContext(section('const closedOrderLabel=','let allocationInputs='),ctx);
 vm.runInContext(section('let closedOrderRow=', '$("pr-close-history").onclick'),ctx);
 ctx.openClosedOrderLink(row('CONCLUIDA'));
 ctx.$('pr-closed-order-search').value='103';
 await ctx.$('pr-closed-order-find').onclick();
 assert.equal(ctx.calls[0][1],'/closed-orders?q=103');
 ctx.$('pr-closed-order-select').value='oc-1';ctx.$('pr-closed-order-select').onchange();
 await ctx.$('pr-closed-order-form').onsubmit({preventDefault(){}});
 assert.equal(ctx.calls.length,1);
 ctx.$('pr-closed-order-reason').value='Pedido histórico';
 await ctx.$('pr-closed-order-form').onsubmit({preventDefault(){}});
 const payload=ctx.calls.filter(call=>call[0]==='api')[1][2];
 assert.deepEqual(JSON.parse(JSON.stringify(payload)),{
  action:'VINCULAR_OC_ENCERRADA',version:4,purchase_order_id:'oc-1',reason:'Pedido histórico',
 });
 assert.equal(ctx.$('pr-closed-order-dialog').open,false);
});
test('somente ADMIN vê ambas ações em todos status inclusive concluído/cancelado',()=>{
 for(const admin of [true,false])for(const status of ['SOLICITADA','EM_COMPRAS','CONCLUIDA','CANCELADA']){
  const ctx=context(admin);ctx.rows=[row(status)];
  vm.runInContext(section('function render(){','async function load(){'),ctx);ctx.render();
  const texts=buttons(ctx.$('pr-rows')).map(b=>b.textContent);
  assert.equal(texts.includes('Excluir definitivamente'),admin);
  assert.equal(texts.includes('Alterar quantidade (ADMIN)'),admin);
 }
});
test('abrir/cancelar não grava; exclusão exige confirmação e envia ID e versão',async()=>{
 const ctx=context();ctx.openAdminRequest(row(),true);
 assert.equal(ctx.calls.length,0);assert.equal(ctx.$('pr-admin-dialog').open,true);
 assert.match(ctx.$('pr-admin-warning').textContent,/TODOS/);
 await ctx.$('pr-admin-form').onsubmit({preventDefault(){}});
 assert.equal(ctx.calls.length,0);
 ctx.$('pr-admin-confirm').checked=true;
 await ctx.$('pr-admin-form').onsubmit({preventDefault(){}});
 const payload=ctx.calls.find(c=>c[0]==='api')[2];
 assert.deepEqual(JSON.parse(JSON.stringify(payload)),{action:'EXCLUIR_DEFINITIVO',version:4,confirmation:row().id});
 assert.equal(ctx.$('pr-admin-dialog').open,false);assert.equal(ctx.page,1);
 const cancelled=context();cancelled.openAdminRequest(row(),true);cancelled.$('pr-admin-cancel').onclick();
 assert.equal(cancelled.calls.length,0);
});
test('diálogo corrige cada data separadamente e usa o dia de Brasília',async()=>{
 const ctx=context(false);
 vm.runInContext(section('let requestDateEdit=null;', '$("pr-close-history").onclick'),ctx);
 const request={...row(),created_at:'2026-10-16T01:35:00Z',needed_at:'2026-10-20'};
 for(const [field,original,action] of [
  ['requested_on','2026-10-15','ALTERAR_DATA_SOLICITACAO'],
  ['needed_at','2026-10-20','ALTERAR_DATA_NECESSIDADE'],
 ]){
  ctx.calls.length=0;
  ctx.openRequestDate(request,field);
  assert.equal(ctx.$('pr-request-date-value').value,original);
  await ctx.$('pr-request-date-form').onsubmit({preventDefault(){}});
  assert.equal(ctx.calls.length,0);
  ctx.$('pr-request-date-value').value='2026-10-05';
  await ctx.$('pr-request-date-form').onsubmit({preventDefault(){}});
  const payload=ctx.calls.find(call=>call[0]==='api')[2];
  assert.deepEqual(JSON.parse(JSON.stringify(payload)),{action,version:4,[field]:'2026-10-05',reason:''});
  assert.equal(ctx.$('pr-request-date-dialog').open,false);
 }
});
test('correção envia só quantidade e motivo sem mudar status/pedido',async()=>{
 const ctx=context();ctx.openAdminRequest(row(),false);
 ctx.$('pr-admin-quantity').value='3.5';ctx.$('pr-admin-reason').value='Correção';
 await ctx.$('pr-admin-form').onsubmit({preventDefault(){}});
 const payload=ctx.calls.find(c=>c[0]==='api')[2];
 assert.deepEqual(JSON.parse(JSON.stringify(payload)),{action:'EDITAR_QUANTIDADE_ADMIN',version:4,quantity:'3.5',reason:'Correção'});
});
test('falha mantém diálogo com erro; não confirma exclusão nem atualiza tabela',async()=>{
 const ctx=context();ctx.openAdminRequest(row(),true);ctx.$('pr-admin-confirm').checked=true;
 ctx.api=async()=>{throw Error('Registro alterado por outro usuário');};
 await ctx.$('pr-admin-form').onsubmit({preventDefault(){}});
 assert.equal(ctx.$('pr-admin-dialog').open,true);
 assert.match(ctx.$('pr-admin-error').textContent,/outro usuário/);
 assert.equal(ctx.calls.length,0);assert.equal(ctx.$('pr-admin-save').disabled,false);
});
