(() => {
"use strict";
const configNode = document.getElementById("pr-config");
if (!configNode) return;
const cfg = JSON.parse(configNode.textContent);
const $ = id => document.getElementById(id);
const labels = {SOLICITADA:"Solicitada",EM_COMPRAS:"Em compras",CONCLUIDA:"Concluído",CANCELADA:"Cancelada"};
const referenceReviewLabels={VINCULADA:"Vinculada automaticamente",VINCULADA_PARCIAL:"Vinculada parcialmente; revisar",AMBIGUA:"Referência ambígua; revisar",SEM_MATCH:"Sem correspondência exata",SEM_REFERENCIA:"Sem referência anterior",REVISADA_MANUALMENTE:"Revisada manualmente"};
const date = value => !value ? "—" : /^\d{4}-\d{2}-\d{2}$/.test(value) ? value.split("-").reverse().join("/") : new Date(value).toLocaleString("pt-BR",{timeZone:"America/Sao_Paulo"});
const qty = value => Number(value).toLocaleString("pt-BR",{maximumFractionDigits:3});
const node = (tag,text,className) => {const n=document.createElement(tag);if(text!=null)n.textContent=text;if(className)n.className=className;return n;};
let page=1,total=0,rows=[],key=crypto.randomUUID(),loading=false,closingAnticipationRow=null;
let editingRow=null,editSkuTimer=null,allocatingRow=null,allocationOptions=[];
let loadSerial=0;
let requestDateEditDeadline=0,requestDateEditTimer;
const requestDatesEditable=()=>performance.now()<requestDateEditDeadline;
function syncRequestDateControls(){
 const editable=requestDatesEditable();
 const input=$("pr-edit-needed-at");
 if(!editable&&editingRow)input.value=editingRow.needed_at;
 input.disabled=!editable;
 if(editable)return;
 for(const action of document.querySelectorAll(".pr-request-date-action"))action.remove();
 if(requestDateDialog.open){requestDateDialog.close();requestDateEdit=null;}
}
function setRequestDateEditWindow(secondsRemaining){
 clearTimeout(requestDateEditTimer);
 const delay=Math.max(0,Number(secondsRemaining)||0)*1000;
 requestDateEditDeadline=performance.now()+delay;
 syncRequestDateControls();
 if(delay>0)requestDateEditTimer=setTimeout(syncRequestDateControls,Math.ceil(delay)+1);
}
let appliedFilters=null,exporting=false;
function message(text,error=false){$("pr-message").textContent=text;$("pr-message").classList.toggle("pr-error",error);}
async function api(path="",payload){
 const response=await fetch(cfg.api+path,{method:payload?"POST":"GET",headers:{"Accept":"application/json","Content-Type":"application/json","X-CSRF-Token":cfg.csrf},...(payload?{body:JSON.stringify(payload)}:{})});
 const data=await response.json().catch(()=>({}));
 if(!response.ok||!data.ok)throw new Error(data.error||"Não foi possível consultar o workflow. Recarregue e tente novamente.");
 return data;
}
const today=()=>new Date().toLocaleDateString("en-CA",{timeZone:"America/Sao_Paulo"});
function button(text,fn){const b=node("button",text);b.type="button";b.addEventListener("click",fn);return b;}
const closedOrderLabel=order=>"O.C. "+order.numero_oc+" · "+(order.fornecedor_nome||"Fornecedor não informado");
const closedOrderStatus=order=>order.technical_status==="CONCLUIDA"?"Tecnicamente concluída":
 ({RECEBIDA:"Recebida",CONCLUIDA:"Concluída",ENCERRADA_COM_SALDO:"Encerrada com saldo"}[order.status]||order.status);
let allocationInputs=[];
function renderAllocationInputs(row,orders){
 const container=$("pr-allocate-lines");container.replaceChildren();allocationInputs=[];
 const remaining=Number(row.remaining_quantity??row.quantity);
 $("pr-allocate-request").textContent="SOL-"+row.id.slice(0,8).toUpperCase()+" · "+row.sku_codigo+" · solicitado: "+qty(row.quantity)+" "+row.unidade+" · já alocado: "+qty(row.allocated_quantity||0)+" · restante: "+qty(remaining);
 for(const linkedOrder of row.purchase_orders||[])container.append(node("p","Já vinculado: O.C. "+linkedOrder.numero_oc+" · "+qty(linkedOrder.quantity)+" "+row.unidade));
 for(const order of orders){
  const label=node("label","O.C. "+order.numero_oc+" · "+(order.fornecedor_nome||"—")+(order.historical_only?" · vínculo histórico; limite já alocado ":" · saldo ")+qty(order.available_quantity)+" · entrega "+date(order.delivery_date));
  const input=node("input");input.type="number";input.min="0";input.max=String(order.available_quantity);input.step="0.001";input.value=String((row.purchase_orders||[]).find(o=>o.purchase_order_id===order.id)?.quantity||0);
  input.setAttribute("aria-label","Quantidade para O.C. "+order.numero_oc);
  label.append(input);container.append(label);allocationInputs.push({order,input});
  input.oninput=updateAllocationTotal;
 }
 updateAllocationTotal();
}
function updateAllocationTotal(){
 const total=allocationInputs.reduce((sum,{input})=>sum+Number(input.value||0),0);
 $("pr-allocate-details").textContent="Total distribuído entre pedidos: "+qty(total)+". Use zero nos pedidos não selecionados. Salvar substitui a distribuição anterior e mantém a alteração no histórico.";
}
function readAllocationInputs(row){
 if(!row)return null;
 const allocations=[];
 for(const {order,input}of allocationInputs){
  const value=Number(input.value||0);
  if(!Number.isFinite(value)||value<0||value>Number(order.available_quantity)||Math.abs(value*1000-Math.round(value*1000))>0.000001){
   message("Informe quantidades válidas, com até três decimais, respeitando o saldo de cada O.C.",true);return null;
  }
  if(value>0)allocations.push({purchase_order_id:order.id,quantity:value.toFixed(3)});
 }
 const total=allocations.reduce((sum,item)=>sum+Number(item.quantity),0);
 if(!allocations.length||total-Number(row.quantity)>0.000001){
  message("Informe uma quantidade em pelo menos uma O.C., sem exceder a quantidade solicitada.",true);return null;
 }
 return allocations;
}
function showDetails(row){
 const content=$("pr-details-content");content.replaceChildren();
 content.append(node("h3","SOL-"+row.id.slice(0,8).toUpperCase()+" · "+row.sku_codigo));
 const grid=node("dl",null,"pr-detail-grid");
 const fields=[
  ["Origem",row.origin==="ESTOQUE"?"Almoxarifado":"PCP"],["Status",labels[row.status]||row.status],
  ["Classificação",row.status==="CONCLUIDA"?"CONCLUÍDO":row.request_type==="ANTECIPACAO"?"ANTECIPAÇÃO":"NOVA COMPRA"],
  ["SKU",row.sku_codigo],["Descrição",row.descricao,true],["Quantidade",qty(row.quantity)+" "+row.unidade],
  ["Data de necessidade",date(row.needed_at)],["Setor",row.sector],
  ["Referências / O.S.",row.reference_display||row.reference,true],["Referência original",row.reference,true],
  ["Solicitante",row.requested_by],["Solicitada em",date(row.created_at)],["Comprador",row.buyer],
  ["Assumida em",date(row.assumed_at)],["Assumida por",row.assumed_by],
  ["Atualizada em",date(row.updated_at)],["Pedidos alocados",(row.purchase_orders||[]).map(o=>"O.C. "+o.numero_oc+" · "+qty(o.quantity)+" "+row.unidade+" · "+o.fornecedor_nome+" · "+(o.purchase_technical_status==="CONCLUIDA"?"Tecnicamente concluída · vínculo histórico":o.purchase_status)+" · "+date(o.linked_at)+" · "+o.linked_by).join("\n")||row.numero_oc||row.anticipation_numero_oc,true],
  ["Quantidade alocada",qty(row.allocated_quantity||0)],["Quantidade restante",qty(row.remaining_quantity??row.quantity)],
  ["O.C.s encerradas de referência",(row.closed_order_references||[]).map(closedOrderLabel).join("\n"),true],
  ["Fornecedor",row.fornecedor_nome||row.anticipation_fornecedor_nome],["Status do pedido",row.purchase_status||row.anticipation_purchase_status],
  ["Saldo pendente no pedido",row.anticipation_pending_quantity==null?"—":qty(row.anticipation_pending_quantity)],
  ["Previsão do pedido",date(row.anticipation_delivery_date)],["Nova data negociada",date(row.anticipation_confirmed_delivery_date)],
  ["Conclusão compras",date(row.completed_at)],["Concluída por",row.completed_by],
  ["Forma de conclusão",row.completion_mode==="MANUAL"?"Manual · atendimento comprovado":"Pedido de compra"],
  ["Motivo da conclusão manual",row.completion_reason,true],["Evidência do atendimento",row.completion_evidence,true],
  ["Observações",row.notes,true],["Revisão do vínculo histórico",referenceReviewLabels[row.reference_review_result]||row.reference_review_result],
  ["Referências históricas sem vínculo",(row.reference_review_tokens||[]).join(" / ")],
  ["ID da solicitação",row.id],["Versão",row.version]
 ];
 for(const [label,value,wide]of fields){const item=node("div",null,wide?"pr-detail-wide":null);item.append(node("dt",label),node("dd",value==null||value===""?"—":String(value)));grid.append(item);}
 content.append(grid);$("pr-details").showModal();
}
async function exportExcel(){
 if(!appliedFilters||exporting)return;
 exporting=true;$("pr-export").disabled=true;
 try{
  const response=await fetch(cfg.api+"/export.xlsx?"+appliedFilters,{headers:{Accept:"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}});
  if(!response.ok||!response.headers.get("Content-Type")?.includes("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")){
   const data=await response.json().catch(()=>({}));throw new Error(data.error||"Não foi possível exportar. Confira sua sessão e tente novamente.");
  }
  const blob=await response.blob(),url=URL.createObjectURL(blob),link=node("a");
  link.href=url;link.download="Solicitacoes_de_compra_"+today()+".xlsx";document.body.append(link);link.click();link.remove();setTimeout(()=>URL.revokeObjectURL(url),1000);
  message("Excel exportado com todas as solicitações dos filtros aplicados e seu histórico.");
 }catch(error){message(error.message,true);}
 finally{exporting=false;$("pr-export").disabled=!appliedFilters;}
}
function render(){
 const body=$("pr-rows");body.replaceChildren();
 for(const row of rows){
  const tr=node("tr");const pending=["SOLICITADA","EM_COMPRAS"].includes(row.status);
  const anticipation=row.request_type==="ANTECIPACAO";
  if(cfg.can_manage){const cell=node("td",null,"pr-select-cell"),check=node("input");cell.dataset.label="Selecionar";check.type="checkbox";check.setAttribute("aria-label","Selecionar solicitação "+row.sku_codigo);check.value=row.id;check.className="pr-select";check.disabled=!pending||anticipation;check.title=anticipation?"Esta solicitação deve ser tratada como antecipação do pedido vigente.":"";cell.append(check);tr.append(cell);}
  const orderNumber=row.numero_oc||row.anticipation_numero_oc;
  const supplier=row.fornecedor_nome||row.anticipation_fornecedor_nome;
  const orderStatus=row.purchase_status||row.anticipation_purchase_status;
  const cell=(label,className)=>{const td=node("td",null,className);td.dataset.label=label;tr.append(td);return td;};
  const line=(td,value,muted=false)=>td.append(node("span",value==null||value===""?"—":String(value),"pr-cell-line"+(muted?" pr-cell-muted":"")));
  const identity=cell("Solicitação / origem");identity.append(node("strong","SOL-"+row.id.slice(0,8).toUpperCase()));
  line(identity,row.origin==="ESTOQUE"?"Almoxarifado":"PCP");line(identity,row.requested_by,true);line(identity,"Solicitada: "+date(row.created_at),true);
  const material=cell("Material","pr-material-cell");material.append(node("strong",row.sku_codigo));line(material,row.descricao);
  const quantity=cell("Qtd. / necessidade");quantity.append(node("strong",qty(row.quantity)+" "+row.unidade));line(quantity,date(row.needed_at));
  if(pending&&row.needed_at<today())quantity.classList.add("pr-overdue");
  const reference=cell("Referências","pr-reference-cell");line(reference,row.sector||"GERAL");
  const linked=row.work_orders||[];
  if(linked.length){for(const item of linked.slice(0,2))line(reference,item.label||item.numero_os||item.id);if(linked.length>2)line(reference,"+ "+(linked.length-2)+" O.S. em Detalhes");}
  else line(reference,row.reference_display||row.reference);
  reference.title=row.reference_display||row.reference||"";
  if(linked.length&&["VINCULADA_PARCIAL","AMBIGUA","SEM_MATCH"].includes(row.reference_review_result))reference.append(node("span","Revisar vínculo histórico","pr-cell-line pr-overdue"));
  const situation=cell("Situação","pr-situation-cell");
  const typeLabel=anticipation?"ANTECIPAÇÃO":"NOVA COMPRA";
  const typeClass=anticipation?"ANTECIPACAO":"COMPRA_NOVA";
  situation.append(node("span",row.status==="CONCLUIDA"?"CONCLUÍDO":typeLabel,
   "pr-badge pr-kind-badge "+(row.status==="CONCLUIDA"?"CONCLUIDA":typeClass)));
  if(row.status==="CONCLUIDA")line(situation,typeLabel,true);
  else situation.append(node("span",labels[row.status]||row.status,"pr-badge pr-status-badge "+row.status));
  if(row.buyer)line(situation,"Comprador: "+row.buyer,true);
  const milestones=node("div",null,"pr-milestones");
  line(milestones,row.assumed_at?"Assumida: "+date(row.assumed_at):
   row.status==="SOLICITADA"?"Ainda não assumida":"Sem registro de assunção",!row.assumed_at);
  if(row.completed_at)line(milestones,"Concluída: "+date(row.completed_at));
  situation.append(milestones);
  const order=cell("Pedido / fornecedor","pr-order-cell");order.append(node("strong",orderNumber?"O.C. "+orderNumber:"Sem pedido"));
  if((row.purchase_orders||[]).length){
   order.replaceChildren();
   for(const linkedOrder of row.purchase_orders){
    order.append(node("strong","O.C. "+linkedOrder.numero_oc+" · "+qty(linkedOrder.quantity)+" "+row.unidade));
    line(order,linkedOrder.fornecedor_nome);line(order,linkedOrder.purchase_technical_status==="CONCLUIDA"?"Tecnicamente concluída · vínculo histórico":linkedOrder.purchase_status,true);
   }
   if(pending)line(order,"Falta alocar: "+qty(row.remaining_quantity)+" "+row.unidade);
  }
  if(!(row.purchase_orders||[]).length){if(supplier)line(order,supplier);if(orderStatus)line(order,orderStatus,true);}
  if(anticipation){line(order,"Saldo: "+qty(row.anticipation_pending_quantity||0)+" "+row.unidade);line(order,"Previsão: "+date(row.anticipation_delivery_date));}
  if(row.anticipation_confirmed_delivery_date)line(order,"Negociada: "+date(row.anticipation_confirmed_delivery_date));
  for(const reference of row.closed_order_references||[])line(order,closedOrderLabel(reference)+" · referência",true);
  const actionCell=cell("Ações","pr-actions-cell");actionCell.append(button("Detalhes",()=>showDetails(row)));
  const menu=node("details",null,"pr-row-menu");menu.append(node("summary","Ações"));
  const actions=node("div",null,"pr-row-actions");actions.append(button("Histórico",()=>showHistory(row.id)));
  if(cfg.can_link_closed_orders)actions.append(button("Vincular O.C. encerrada",()=>openClosedOrderLink(row)));
  const isOwner=String(row.requested_by_id)===String(cfg.user_id);
  const canEditOrigin=cfg.can_edit_origin&&row.origin===cfg.origin&&row.status==="SOLICITADA";
  const canEditRequest=pending&&(cfg.can_manage||canEditOrigin||(isOwner&&row.status==="SOLICITADA"));
  if(requestDatesEditable()&&(cfg.can_change_request_dates||(canEditOrigin&&!row.purchase_order_id))){
   const dateActions=[
    button("Alterar data de necessidade",()=>openRequestDate(row,"needed_at")),
    button("Alterar data da solicitação",()=>openRequestDate(row,"requested_on"))
   ];
   for(const action of dateActions)action.classList.add("pr-request-date-action");
   actionCell.append(...dateActions);
  }
  if(canEditRequest){actions.append(button("Editar",()=>openEdit(row)));actions.append(button("Excluir",()=>excludeRequest(row)));}
  if(cfg.can_admin){
   actions.append(button("Alterar quantidade (ADMIN)",()=>openAdminRequest(row,false)));
   actions.append(button("Excluir definitivamente",()=>openAdminRequest(row,true)));
  }
  if(pending&&(cfg.can_manage||cfg.can_admin))actions.append(button("Concluir manualmente",()=>completeManually(row)));
  if(row.status==="CONCLUIDA"&&row.completion_mode==="MANUAL"&&(cfg.can_manage||cfg.can_admin))actions.append(button("Reabrir conclusão manual",()=>act(row,"REABRIR")));
  if(cfg.can_manage){
   if(row.status==="SOLICITADA")actions.append(button(anticipation?"Registrar solicitação ao fornecedor":"Assumir",()=>act(row,anticipation?"SOLICITAR_ANTECIPACAO":"ASSUMIR")));
   if(pending||row.status==="CONCLUIDA")actions.append(button("Gerenciar pedidos",()=>openAllocateOrder(row)));
   if(anticipation&&row.status==="EM_COMPRAS")actions.append(button("Confirmar data negociada",()=>openAnticipationConfirmation(row)));
   if(anticipation&&pending)actions.append(button("Converter em nova O.C.",()=>act(row,"CONVERTER_NOVA_COMPRA")));
   if(row.status==="CANCELADA")actions.append(button("Reabrir",()=>act(row,"REABRIR")));
   actions.append(button("Observação",()=>act(row,"OBSERVACAO")));
  }
  menu.append(actions);actionCell.append(menu);body.append(tr);
 }
 if(!rows.length){const tr=node("tr"),td=node("td","Nenhuma solicitação para os filtros selecionados.","pr-empty-cell");td.colSpan=cfg.can_manage?8:7;tr.append(td);body.append(tr);}
 $("pr-page").textContent=total+" solicitações · página "+page+" de "+Math.max(1,Math.ceil(total/100));
 $("pr-prev").disabled=page<=1;$("pr-next").disabled=page*100>=total;
}
async function load(){
 const serial=++loadSerial;
 try{
  const params=new URLSearchParams({page,q:$("pr-search").value,status:$("pr-status").value,origin:$("pr-origin").value,from:$("pr-from").value,to:$("pr-to").value});
  const data=await api("?"+params);if(serial!==loadSerial)return;
  setRequestDateEditWindow(data.date_edit_seconds_remaining);
  rows=data.items;total=data.total;page=data.page;render();
  appliedFilters=new URLSearchParams(params);appliedFilters.delete("page");$("pr-export").disabled=exporting;
  $("pr-metrics").replaceChildren();
  for(const [code,label]of Object.entries(labels)){const box=node("div",label,"pr-metric");box.append(node("strong",data.counts[code]||0));$("pr-metrics").append(box);}
  const overdue=node("div","Necessidade vencida","pr-metric pr-overdue");overdue.append(node("strong",data.overdue));$("pr-metrics").append(overdue);
 }catch(e){message(e.message,true);}
}
async function fillSkuOptions(select,query,selectedCode=""){
 const data=await api("/options?q="+encodeURIComponent(query||""));
 select.replaceChildren(node("option","Selecione um SKU ativo"));select.firstChild.value="";
 const items=data.items||[];
 if(selectedCode&&!items.some(item=>item.sku_codigo===selectedCode))items.unshift({sku_codigo:selectedCode,descricao:"SKU atual",unidade:""});
 for(const item of items){const option=node("option",item.sku_codigo+" · "+item.descricao+(item.unidade?" ("+item.unidade+")":""));option.value=item.sku_codigo;select.append(option);}
}
function initWorkOrderPicker(form){
 const root=form?.querySelector("[data-pr-reference-picker]");
 if(!root)return null;
 const search=root.querySelector("[data-pr-work-order-search]");
 const results=root.querySelector("[data-pr-work-order-results]");
 const selected=root.querySelector("[data-pr-work-order-selected]");
 const choices=new Map();let available=[];let timer=null;let serial=0;
 function draw(){
  selected.replaceChildren();
  if(!choices.size){selected.append(node("span","Nenhuma O.S. vinculada.","pr-reference-empty"));return;}
  for(const [id,item] of choices){
   const chip=node("span",null,"pr-reference-chip");chip.append(node("span",item.label||("O.S. "+(item.numero_os||item.item_number||id))));
   const remove=button("×",()=>{choices.delete(id);draw();drawResults();});remove.title="Remover vínculo";chip.append(remove);selected.append(chip);
  }
 }
 function drawResults(){
  results.replaceChildren();
  if(!available.length){results.append(node("span","Nenhuma O.S. aberta encontrada. Ajuste a busca.","pr-reference-empty"));return;}
  for(const item of available){
   const id=String(item.id);const label=node("label",null,"pr-reference-option");const check=node("input");check.type="checkbox";check.checked=choices.has(id);
   check.addEventListener("change",()=>{if(check.checked)choices.set(id,item);else choices.delete(id);draw();});
   label.append(check,node("span",item.label||("O.S. "+(item.numero_os||item.item_number||id))));results.append(label);
  }
 }
 async function load(query=""){
  const request=++serial;
  try{const data=await api("/work-orders?q="+encodeURIComponent(query));if(request!==serial)return;available=data.items||[];drawResults();}
  catch(error){if(request===serial){available=[];results.replaceChildren(node("span",error.message,"pr-reference-empty"));}}
 }
 search.addEventListener("input",()=>{clearTimeout(timer);timer=setTimeout(()=>load(search.value.trim()),250);});
 draw();load("");
 return {
  ids:()=>Array.from(choices.keys()),
  setSelected(items){choices.clear();for(const item of items||[])if(item?.id)choices.set(String(item.id),item);draw();drawResults();},
  clear(){choices.clear();draw();drawResults();search.value="";load("");}
 };
}
const createReferencePicker=$("pr-form")?initWorkOrderPicker($("pr-form")):null;
const editReferencePicker=$("pr-edit-form")&&(cfg.can_submit||cfg.can_edit_origin||cfg.can_manage)
 ?initWorkOrderPicker($("pr-edit-form")):null;
async function openEdit(row){
 editingRow=row;
 const form=$("pr-edit-form");form.elements.quantity.value=row.quantity;form.elements.needed_at.value=row.needed_at;
 form.elements.sector.value=row.sector||"GERAL";form.elements.notes.value=row.notes||"";form.elements.reason.value="";
 editReferencePicker?.setSelected(row.work_orders||[]);
 $("pr-edit-sku-search").value=row.sku_codigo;
 try{await fillSkuOptions($("pr-edit-sku"),row.sku_codigo,row.sku_codigo);form.elements.sku_codigo.value=row.sku_codigo;$("pr-edit-request").showModal();}
 catch(e){message(e.message,true);}
}
let adminRequest=null;
function openAdminRequest(row,permanent){
 if(!cfg.can_admin)return;
 adminRequest={row,permanent};
 $("pr-admin-form").reset();
 $("pr-admin-title").textContent=permanent?"Excluir definitivamente":"Alterar quantidade solicitada";
 $("pr-admin-identity").textContent="SOL-"+row.id.slice(0,8).toUpperCase()+" · "+row.sku_codigo+" · "+row.descricao+" · "+qty(row.quantity)+" "+row.unidade;
 $("pr-admin-quantity").value=row.quantity;
 $("pr-admin-quantity").required=!permanent;
 $("pr-admin-quantity-label").hidden=permanent;
 $("pr-admin-reason").required=!permanent;
 $("pr-admin-reason-label").hidden=permanent;
 $("pr-admin-confirm").required=permanent;
 $("pr-admin-confirm-label").hidden=!permanent;
 $("pr-admin-warning").textContent=permanent
  ?"A solicitação, TODOS os seus eventos e vínculos próprios serão apagados definitivamente do sistema e de futuras exportações. Não é cancelamento e não poderá ser reaberta. Pedidos, O.S. e estoque não serão excluídos."
  :"A correção altera somente a quantidade da solicitação, com motivo registrado no histórico. Status, datas de conclusão, pedidos, O.S. e estoque serão preservados; pedidos emitidos não terão suas quantidades ajustadas.";
 $("pr-admin-error").textContent="";
 $("pr-admin-save").textContent=permanent?"Apagar definitivamente":"Salvar quantidade";
 $("pr-admin-save").dataset.permanent=String(permanent);
 $("pr-admin-dialog").showModal();
}
if($("pr-admin-form")){
 $("pr-admin-cancel").onclick=()=>{$("pr-admin-dialog").close();adminRequest=null;};
 $("pr-admin-dialog").addEventListener("cancel",()=>{adminRequest=null;});
 $("pr-admin-form").onsubmit=async event=>{
  event.preventDefault();
  if(!cfg.can_admin||!adminRequest)return;
  const {row,permanent}=adminRequest;
  if(permanent&&!$("pr-admin-confirm").checked)return;
  const payload=permanent
   ?{action:"EXCLUIR_DEFINITIVO",version:row.version,confirmation:row.id}
   :{action:"EDITAR_QUANTIDADE_ADMIN",version:row.version,quantity:$("pr-admin-quantity").value,reason:$("pr-admin-reason").value.trim()};
  $("pr-admin-save").disabled=true;$("pr-admin-cancel").disabled=true;
  try{
   await api("/"+encodeURIComponent(row.id)+"/action",payload);
   $("pr-admin-dialog").close();adminRequest=null;
   message(permanent?"Solicitação e histórico apagados definitivamente.":"Quantidade corrigida e registrada no histórico.");
   if(permanent)page=1;
   await load();
  }catch(error){$("pr-admin-error").textContent=error.message;}
  finally{$("pr-admin-save").disabled=false;$("pr-admin-cancel").disabled=false;}
 };
}
async function completeManually(row){
 const reason=prompt("Motivo da conclusão manual (ao menos 10 caracteres):");if(!reason)return;
 const evidence=prompt("Evidência de atendimento: informe recebimento, estoque e/ou conferência da necessidade (ao menos 10 caracteres):");if(!evidence)return;
 if(!confirm("Concluir SOL-"+row.id.slice(0,8).toUpperCase()+" sem criar pedido ou movimentar estoque? Motivo e evidência ficarão auditados."))return;
 try{await api("/"+encodeURIComponent(row.id)+"/action",{action:"CONCLUIR_MANUAL",version:row.version,reason:reason.trim(),evidence:evidence.trim(),confirmation:row.id});message("Conclusão manual registrada com evidência e rastreabilidade.");await load();}
 catch(e){message(e.message,true);}
}
async function excludeRequest(row){
 if(!confirm("Excluir esta solicitação? Ela será cancelada e mantida no histórico de rastreabilidade."))return;
 const reason=prompt("Informe o motivo da exclusão/cancelamento:");if(!reason||!reason.trim())return;
 try{await api("/"+encodeURIComponent(row.id)+"/action",{action:"EXCLUIR",reason:reason.trim(),version:row.version});message("Solicitação excluída e preservada no histórico.");await load();}
 catch(e){message(e.message,true);}
}
async function showHistory(id){
 try{
  const data=await api("/"+encodeURIComponent(id)+"/history"),content=$("pr-history-content");content.replaceChildren();
  content.append(node("h3",data.request.sku_codigo+" · "+data.request.descricao));
  content.append(node("p",qty(data.request.quantity)+" "+data.request.unidade+" · Necessidade: "+date(data.request.needed_at)+" · Solicitante: "+data.request.requested_by));
  for(const event of data.events){
   const box=node("section",null,"pr-event");
   const title=event.action==="VINCULAR_OC_ENCERRADA"?"Vínculo com O.C. encerrada":
    event.action==="NORMALIZACAO_REFERENCIAS"?"Padronização de referências históricas":event.action.replaceAll("_"," ");
   box.append(node("strong",title),node("p",event.created_at?event.actor+" · "+date(event.created_at):event.actor));
   const before=event.before_data||{},after=event.after_data||{};
   if(after.closed_order)box.append(node("p",closedOrderLabel(after.closed_order)+" · "+closedOrderStatus(after.closed_order)));
   if(before.status!==after.status)box.append(node("p",(labels[before.status]||"Nova solicitação")+" → "+(labels[after.status]||after.status)));
   if(event.action==="CONCLUIR_MANUAL")box.append(node("p","Evidência: "+(after.completion_evidence||"—")));
   if(event.action==="EDITAR"||event.action==="EDITAR_QUANTIDADE_ADMIN"){
    const fields={sku_codigo:"SKU",descricao:"Descrição",unidade:"Unidade",quantity:"Quantidade",sector:"Setor",reference:"Referência",notes:"Observações",request_type:"Classificação"};
    for(const [key,label] of Object.entries(fields))if(String(before[key]??"")!==String(after[key]??""))box.append(node("p",label+": "+(before[key]||"—")+" → "+(after[key]||"—")));
    const beforeOrders=(before.work_orders||[]).map(item=>item.label||item.numero_os||item.id).join(", ");
    const afterOrders=(after.work_orders||[]).map(item=>item.label||item.numero_os||item.id).join(", ");
    if(beforeOrders!==afterOrders)box.append(node("p","O.S. vinculadas: "+(beforeOrders||"—")+" → "+(afterOrders||"—")));
   }
   if(event.action==="NORMALIZACAO_REFERENCIAS"){
    const result=after.reference_backfill_result||"—";
    box.append(node("p",result==="REVISADA_MANUALMENTE"?"Vínculos históricos revisados manualmente.":"Resultado da vinculação: "+(referenceReviewLabels[result]||result)));
    box.append(node("p","Setor padronizado: "+(after.sector||"GERAL")));
    const linked=(after.work_orders||[]).map(item=>item.label||item.numero_os||item.id).join(", ");
    box.append(node("p","O.S. vinculadas: "+(linked||"nenhuma correspondência exata encontrada")));
    if((after.unresolved_tokens||[]).length)box.append(node("p","Tokens sem correspondência automática: "+after.unresolved_tokens.join(", ")));
   }
   if(after.buyer&&before.buyer!==after.buyer)box.append(node("p","Comprador: "+after.buyer));
   if(after.purchase_order)box.append(node("p","Pedido: "+after.purchase_order.numero_oc+" · Fornecedor: "+after.purchase_order.fornecedor_nome+" · "+after.purchase_order.status));
   if(after.purchase_order_id)box.append(node("p","Pedido vinculado (ID): "+after.purchase_order_id));
   if(after.purchase_orders)for(const linkedOrder of after.purchase_orders)box.append(node("p","O.C. "+linkedOrder.numero_oc+" · "+qty(linkedOrder.quantity)+" · "+linkedOrder.fornecedor_nome+" · "+date(linkedOrder.linked_at)+" · "+linkedOrder.linked_by));
   if(after.anticipation_confirmed_delivery_date&&before.anticipation_confirmed_delivery_date!==after.anticipation_confirmed_delivery_date)box.append(node("p","Nova data de entrega negociada: "+date(after.anticipation_confirmed_delivery_date)));
   if(before.purchase_order_id&&!after.purchase_order_id)box.append(node("p","Pedido anterior: "+before.purchase_order_id+" · solicitação reaberta"));
   if(event.reason)box.append(node("p",event.reason));
   content.append(box);
  }
  $("pr-history").showModal();
 }catch(e){message(e.message,true);}
}
function openAnticipationConfirmation(row){
 closingAnticipationRow=row;
 $("pr-confirm-anticipation-order").textContent="O.C. "+(row.anticipation_numero_oc||"—")+" · "+(row.anticipation_fornecedor_nome||"Fornecedor não informado")+" · "+row.sku_codigo;
 $("pr-confirm-anticipation-date").value="";
 $("pr-confirm-anticipation-reason").value="";
 $("pr-confirm-anticipation").showModal();
}
async function openAllocateOrder(row){
 allocatingRow=row;
 const details=$("pr-allocate-details");
 details.textContent="";$("pr-allocate-reason").value="";
 $("pr-allocate-request").textContent="SOL-"+row.id.slice(0,8).toUpperCase()+" · "+row.sku_codigo+" · "+qty(row.quantity)+" "+row.unidade;
 try{
  const data=await api("/"+encodeURIComponent(row.id)+"/orders");allocationOptions=data.items||[];
  if(!allocationOptions.length){allocatingRow=null;return message("Não há O.C. vigente com saldo disponível deste material.",true);}
  allocatingRow=data.request||row;
  renderAllocationInputs(allocatingRow,allocationOptions);
  $("pr-allocate-order").showModal();
 }catch(error){allocatingRow=null;message(error.message,true);}
}
async function allocateExistingOrder(){
 const row=allocatingRow,reason=$("pr-allocate-reason").value.trim();
 const allocations=readAllocationInputs(row);if(!allocations)return;
 if(!row||!reason)return message("Informe as quantidades por O.C. e registre a confirmação/justificativa.",true);
 const save=$("pr-allocate-save");save.disabled=true;
 try{
  const result=await api("/"+encodeURIComponent(row.id)+"/action",{action:"ALOCAR_PEDIDO",allocations,replace_allocations:true,version:row.version,reason});
  $("pr-allocate-order").close();allocatingRow=null;allocationOptions=[];
  message(result.request?.status==="CONCLUIDA"?"Pedidos vinculados; solicitação concluída.":"Alocação parcial registrada. A solicitação continua em compras.");await load();
 }catch(error){message(error.message,true);}
 finally{save.disabled=false;}
}
async function confirmAnticipation(){
 const row=closingAnticipationRow,confirmedDate=$("pr-confirm-anticipation-date").value,reason=$("pr-confirm-anticipation-reason").value.trim();
 if(!row)return;
 if(!confirmedDate||!reason)return message("Informe a nova data negociada e o retorno/protocolo do fornecedor.",true);
 $("pr-confirm-anticipation-save").disabled=true;
 try{
  await api("/"+encodeURIComponent(row.id)+"/action",{action:"CONFIRMAR_ANTECIPACAO",version:row.version,confirmed_delivery_date:confirmedDate,reason});
  $("pr-confirm-anticipation").close();closingAnticipationRow=null;
  message("Nova data negociada registrada; solicitação encerrada e vinculada à O.C. existente.");await load();
 }catch(e){message(e.message,true);}
 finally{$("pr-confirm-anticipation-save").disabled=false;}
}
async function act(row,action){
 const reason=prompt(action==="OBSERVACAO"?"Observação/retorno do fornecedor para a linha do tempo:":action==="SOLICITAR_ANTECIPACAO"?"Após contatar o fornecedor sobre a antecipação da OC indicada, informe o protocolo ou retorno. O sistema registra o contato, mas não envia mensagem ao fornecedor:":action==="CONVERTER_NOVA_COMPRA"?"Justifique por que a antecipação não atende e esta solicitação precisa virar uma nova O.C.:":"Informe o motivo para "+action.toLowerCase()+":");
 if(!reason||!reason.trim())return;
 try{await api("/"+encodeURIComponent(row.id)+"/action",{action,reason,version:row.version});message("Atualização registrada no histórico.");await load();}catch(e){message(e.message,true);}
}
let requestDateEdit=null;
const requestDateDialog=$("pr-request-date-dialog"),requestDateForm=$("pr-request-date-form");
const requestDateSave=$("pr-request-date-save"),requestDateCancel=$("pr-request-date-cancel");
const brasiliaDay=new Intl.DateTimeFormat("pt-BR",{
 timeZone:"America/Sao_Paulo",year:"numeric",month:"2-digit",day:"2-digit"
});
function openRequestDate(row,field){
 if(!requestDatesEditable())return;
 const isRequestDate=field==="requested_on";
 const label=isRequestDate?"data da solicitação":"data de necessidade";
 const action=isRequestDate?"ALTERAR_DATA_SOLICITACAO":"ALTERAR_DATA_NECESSIDADE";
 const currentValue=isRequestDate?row.created_at:row.needed_at;
 let currentDay=currentValue||"";
 if(isRequestDate&&currentValue){
  const parts=Object.fromEntries(brasiliaDay.formatToParts(new Date(currentValue)).map(({type,value})=>[type,value]));
  currentDay=parts.year.padStart(4,"0")+"-"+parts.month+"-"+parts.day;
 }
 requestDateEdit={row,field,label,action,currentDay};
 $("pr-request-date-title").textContent="Alterar "+label;
 $("pr-request-date-label").textContent="Nova "+label;
 $("pr-request-date-context").textContent="SOL-"+row.id.slice(0,8).toUpperCase()+" · "+row.sku_codigo+" · Data atual: "+date(currentValue);
 $("pr-request-date-value").value=currentDay;
 $("pr-request-date-reason").value="";
 $("pr-request-date-error").textContent="";
 requestDateDialog.showModal();
}
requestDateCancel.onclick=()=>requestDateDialog.close();
requestDateDialog.addEventListener("cancel",event=>{if(requestDateSave.disabled)event.preventDefault();});
requestDateForm.onsubmit=async event=>{
 event.preventDefault();
 if(!requestDateEdit||requestDateSave.disabled||!requestDatesEditable())return;
 const {row,field,label,action,currentDay}=requestDateEdit;
 const newDay=$("pr-request-date-value").value,error=$("pr-request-date-error");
 error.textContent="";
 if(newDay===currentDay){error.textContent="Selecione uma data diferente da atual.";return;}
 requestDateSave.disabled=requestDateCancel.disabled=true;
 try{
  await api("/"+encodeURIComponent(row.id)+"/action",{
   action,version:row.version,[field]:newDay,
   reason:$("pr-request-date-reason").value.trim()
  });
  requestDateDialog.close();requestDateEdit=null;
  message(label[0].toUpperCase()+label.slice(1)+" atualizada.");
  await load();
 }catch(e){error.textContent=e.message;}
 finally{requestDateSave.disabled=requestDateCancel.disabled=false;}
};
let closedOrderRow=null,closedOrderSearch=0;
const closedDialog=$("pr-closed-order-dialog"),closedQuery=$("pr-closed-order-search");
const closedChoices=$("pr-closed-order-select"),closedSave=$("pr-closed-order-save");
const closedCancel=$("pr-closed-order-cancel"),closedSearchButton=$("pr-closed-order-find");
const closedMessage=$("pr-closed-order-message");
function resetClosedOrderChoices(){
 const empty=node("option","Selecione uma O.C.");empty.value="";
 closedChoices.replaceChildren(empty);closedChoices.disabled=true;closedSave.disabled=true;
}
function openClosedOrderLink(row){
 closedOrderRow=row;closedOrderSearch++;
 $("pr-closed-order-request").textContent="SOL-"+row.id.slice(0,8).toUpperCase()+" · "+row.sku_codigo;
 closedQuery.value="";$("pr-closed-order-reason").value="";closedMessage.textContent="";
 resetClosedOrderChoices();closedDialog.showModal();
}
async function findClosedOrders(){
 const query=closedQuery.value.trim();
 if(!query){closedMessage.textContent="Informe o número da O.C.";return;}
 const search=++closedOrderSearch;
 resetClosedOrderChoices();closedMessage.textContent="Buscando O.C.s encerradas…";
 try{
  const result=await api("/closed-orders?q="+encodeURIComponent(query));
  if(search!==closedOrderSearch||!closedDialog.open)return;
  const items=result.items||[];
  for(const order of items){
   const option=node("option",closedOrderLabel(order)+" · "+closedOrderStatus(order));
   option.value=order.id;closedChoices.append(option);
  }
  closedChoices.disabled=!items.length;
  closedMessage.textContent=items.length?"Selecione a O.C. correspondente.":"Nenhuma O.C. encerrada encontrada.";
 }catch(e){if(search===closedOrderSearch&&closedDialog.open)closedMessage.textContent=e.message;}
}
closedSearchButton.onclick=findClosedOrders;
closedQuery.oninput=()=>{closedOrderSearch++;resetClosedOrderChoices();closedMessage.textContent="";};
closedQuery.onkeydown=event=>{if(event.key==="Enter"){event.preventDefault();findClosedOrders();}};
closedChoices.onchange=()=>{closedSave.disabled=!closedChoices.value;};
closedCancel.onclick=()=>closedDialog.close();
closedDialog.addEventListener("cancel",event=>{if(closedCancel.disabled)event.preventDefault();});
$("pr-closed-order-form").onsubmit=async event=>{
 event.preventDefault();
 const row=closedOrderRow,orderId=closedChoices.value,reason=$("pr-closed-order-reason").value.trim();
 if(!row||!orderId||closedSave.disabled)return;
 if(!reason){closedMessage.textContent="Informe o motivo do vínculo.";return;}
 closedSave.disabled=closedCancel.disabled=closedSearchButton.disabled=closedQuery.disabled=closedChoices.disabled=true;
 try{
  await api("/"+encodeURIComponent(row.id)+"/action",{
   action:"VINCULAR_OC_ENCERRADA",version:row.version,purchase_order_id:orderId,reason,
  });
  closedDialog.close();closedOrderRow=null;
  message("O.C. encerrada vinculada como referência.");await load();
 }catch(e){closedMessage.textContent=e.message;}
 finally{closedSave.disabled=closedCancel.disabled=closedSearchButton.disabled=closedQuery.disabled=closedChoices.disabled=false;}
};
$("pr-close-history").onclick=()=>$("pr-history").close();
$("pr-confirm-anticipation-cancel").onclick=()=>{$("pr-confirm-anticipation").close();closingAnticipationRow=null;};
$("pr-confirm-anticipation-save").onclick=confirmAnticipation;
$("pr-allocate-cancel").onclick=()=>{$("pr-allocate-order").close();allocatingRow=null;allocationOptions=[];};
$("pr-allocate-save").onclick=allocateExistingOrder;
$("pr-edit-cancel").onclick=()=>{$("pr-edit-request").close();editingRow=null;};
$("pr-edit-sku-search").oninput=()=>{clearTimeout(editSkuTimer);editSkuTimer=setTimeout(()=>fillSkuOptions($("pr-edit-sku"),$("pr-edit-sku-search").value).catch(e=>message(e.message,true)),250);};
$("pr-edit-form").onsubmit=async event=>{
 event.preventDefault();if(!editingRow)return;
 const payload=Object.fromEntries(new FormData(event.target));payload.work_order_ids=editReferencePicker?editReferencePicker.ids():(editingRow.work_order_ids||[]);payload.action="EDITAR";payload.version=editingRow.version;
 $("pr-edit-save").disabled=true;
 try{await api("/"+encodeURIComponent(editingRow.id)+"/action",payload);$("pr-edit-request").close();editingRow=null;message("Solicitação editada e registrada no histórico.");await load();}
 catch(e){message(e.message,true);}
 finally{$("pr-edit-save").disabled=false;}
};
$("pr-reload").onclick=()=>load();
$("pr-export").onclick=()=>exportExcel();
$("pr-close-details").onclick=()=>$("pr-details").close();
$("pr-filter").onclick=()=>{page=1;load();};
$("pr-prev").onclick=()=>{page--;load();};
$("pr-next").onclick=()=>{page++;load();};
if($("pr-convert"))$("pr-convert").onclick=()=>{
 const ids=Array.from(document.querySelectorAll(".pr-select:checked")).map(n=>n.value);
 if(!ids.length)return message("Selecione ao menos uma solicitação pendente.",true);
 location.href="/?tab=oc&purchase_requests="+encodeURIComponent(ids.join(","));
};
if($("pr-form")){
 let timer,optionsSerial=0;
 async function options(){
  const serial=++optionsSerial;
  try{const data=await api("/options?q="+encodeURIComponent($("pr-sku-search").value));
   if(serial!==optionsSerial)return;
   $("pr-sku").replaceChildren(node("option","Selecione um SKU ativo"));$("pr-sku").firstChild.value="";
   for(const item of data.items){const option=node("option",item.sku_codigo+" · "+item.descricao+" ("+item.unidade+")");option.value=item.sku_codigo;$("pr-sku").append(option);}
  }catch(e){message(e.message,true);}
 }
 $("pr-sku-search").oninput=()=>{clearTimeout(timer);timer=setTimeout(options,300);};
 $("pr-form").onsubmit=async event=>{
  event.preventDefault();if(loading)return;
  const payload=Object.fromEntries(new FormData(event.target));payload.sku_codigo=$("pr-sku").value;payload.work_order_ids=createReferencePicker?.ids()||[];payload.idempotency_key=key;
  loading=true;$("pr-submit").disabled=true;
  try{const data=await api("",payload);key=crypto.randomUUID();event.target.reset();createReferencePicker?.clear();message(data.request.request_type==="ANTECIPACAO"?"Solicitação SOL-"+data.request.id.slice(0,8).toUpperCase()+" identificada como ANTECIPAÇÃO do pedido "+(data.anticipation_order?.numero_oc||"já vigente")+" e encaminhada à fila do comprador.":"Solicitação SOL-"+data.request.id.slice(0,8).toUpperCase()+" enviada e registrada no histórico.");page=1;await load();}
  catch(e){message(e.message,true);}
  finally{loading=false;$("pr-submit").disabled=false;}
 };
 options();
}
load();
})();
