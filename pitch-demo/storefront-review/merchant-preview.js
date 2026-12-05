"use strict";
const shopId=document.body.dataset.shop;
const store=stores[shopId];
const key=merchantSessionKey(shopId);
const passLifetimeMs=30*60*1000;
const passPrefix="alamat.rider.mock.v1.";
const blank=()=>({cart:store.items.map(()=>0),shipping:null,pending:null,receipt:null});
let data=read(sessionStorage,key,blank());
const save=()=>sessionStorage.setItem(key,JSON.stringify(data));
const count=()=>data.cart.reduce((sum,n)=>sum+n,0);
const total=()=>store.items.reduce((sum,item,i)=>sum+item[1]*data.cart[i],0);
const catalogue=document.querySelector("#catalogue"),flow=document.querySelector("#flow");
const marketProducts = [...document.querySelectorAll("[data-product]")];
const marketSearch = document.querySelector("#grocery-search");
function updateBasketCount(){
  const quantity=count();
  document.querySelector("#bag-count").textContent=quantity;
  if(!marketSearch)return;
  const label=quantity+(quantity===1?" item":" items");
  document.querySelector(".pg-cart").setAttribute("aria-label","View basket, "+label);
  document.querySelector("#basket-quantity").textContent=label;
}
function updateMarketBasket(){
  if(!marketSearch)return;
  document.querySelector("#basket-total").textContent="RM "+total();
  for(const row of marketProducts){
    const units=data.cart[Number(row.dataset.product)];
    row.querySelector(".pg-add").hidden=units>0;
    row.querySelector(".pg-stepper").hidden=units===0;
    row.querySelector("output").textContent=units;
  }
}
if(marketSearch){
  marketSearch.addEventListener("input",()=>{
    const search=marketSearch.value.trim().toLocaleLowerCase();
    let matches=0;
    for(const row of marketProducts){
      const description=row.querySelector(".pg-product-copy").textContent;
      const price=row.querySelector(".pg-price").textContent;
      const searchableText=(description+" "+price).replace(/\s+/g," ").toLocaleLowerCase();
      row.hidden=!searchableText.includes(search);
      if(!row.hidden)matches++;
    }
    document.querySelector("#empty-search").hidden=matches>0;
    document.querySelector("#feedback").textContent=matches+" matching "+(matches===1?"product.":"products.");
  });
}
function home(){
 if(location.hash.startsWith("#receipt="))history.replaceState(null,"",location.pathname+location.search);
 catalogue.hidden=false;flow.hidden=true;
 updateBasketCount();
 document.title=store.name+" · Shop";
 updateMarketBasket();
}
function show(title,html){
 catalogue.hidden=true;flow.hidden=false;
 flow.innerHTML='<h1>'+title+'</h1>'+html;
 updateBasketCount();
 document.title=title+" · "+store.name;setFocus();
}
function summary(){
 const lines = store.items.map(([name, price], index) => {
   const quantity = data.cart[index];
   if (!quantity) return "";
   return `<div class="line"><span>${name} × ${quantity}</span><strong>${money(price * quantity)}</strong></div>`;
 }).join("");
 return `<aside class="panel checkout-summary" aria-labelledby="checkout-summary-title">
   <h2 id="checkout-summary-title">Order summary</h2>
   ${lines}
   <div class="line checkout-total"><strong>Total</strong><strong>${money(total())}</strong></div>
 </aside>`;
}
function checkout(message="", { editingManualAddress=false }={}){
 if(location.hash.startsWith("#receipt="))history.replaceState(null,"",location.pathname+location.search);
 if(!count()){show("Your bag",'<div class="panel"><p>Your bag is empty.</p>'+button("Continue shopping","home")+(data.receipt?button("View last receipt","receipt","textbutton"):'')+'</div>');return}
 let delivery;
 if(data.shipping && !editingManualAddress){
   const a=data.shipping;
   delivery='<div class="state"><b>'+escapeText(a.label)+'</b><br>'+escapeText(a.ref?"Delivery address connected with Alamat.":a.line)+'</div>'+
     (a.manual?button("Edit address","manual","secondary"):"")+
     button("Change delivery address","change","secondary")+
     button("Place order · "+money(total()),"place","primary spaced full");
 }else if(shopId==="pasargo"){
   delivery = `<div class="pg-address-options">
     <p id="checkout-alamat-help">Choose a saved address or add a new one in Alamat.</p>
     <button type="button" class="pg-alamat-button" data-action="connect" aria-label="Use Alamat" aria-describedby="checkout-alamat-help">
       Use <span class="pg-alamat-wordmark">alamat.</span>
     </button>
     <div class="pg-address-divider">Or enter your address</div>
     ${manualAddressForm()}
   </div>`;
 }else{
   delivery='<button class="choice" data-action="connect"><span><strong>Use Alamat</strong><small>Choose a saved address or add a new one.</small></span><b aria-hidden="true">↗</b></button>'+
     '<button class="choice" data-action="manual"><span><strong>Enter address manually</strong><small>For this order only.</small></span><b aria-hidden="true">›</b></button>';
 }
 show("Checkout", `<div class="checkoutgrid checkout-address-grid">
   <section class="panel checkout-address" aria-labelledby="checkout-address-title">
     <h2 id="checkout-address-title">Delivery address</h2>
     ${message ? `<p class="checkout-status" role="status">${escapeText(message)}</p>` : ""}
     ${delivery}
   </section>
   ${summary()}
 </div>${button("Continue shopping", "home", "textbutton checkout-back")}`);
}
function changeCart(index,delta=1){
 const next=data.cart[index]+delta;
 if(!Number.isSafeInteger(next)||next<0)return;
 data.cart[index]=next;
 clearDelivery();save();home();
 document.querySelector("#feedback").textContent=store.items[index][0]+" quantity "+next+".";
}
function startConnect(){
 clearDelivery();
 data.pending=uid();save();
 location.assign(at("alamat-connect.html",{shop:shopId,state:data.pending}));
}
function clearDelivery(){
 const state=data.shipping?.state || data.pending;
 if(state)localStorage.removeItem(checkoutApprovalKey(shopId,state));
 data.shipping=null;
 data.pending=null;
}
function approvalFor(shipping){
 if(!shipping?.state||!shipping.ref)return null;
 const approval=read(localStorage,checkoutApprovalKey(shopId,shipping.state),null);
 return approval?.ref===shipping.ref?approval:null;
}
function receive(){
 if(shopId==="pasargo"&&location.hash==="#kek-studio"){location.replace("kek-studio.html");return}
 const params=new URLSearchParams(location.hash.slice(1));
 if(data.receipt && params.get("receipt")===data.receipt.order){showReceipt();return}
 if(!params.has("result")){home();return}
 const matches=data.pending&&params.get("state")===data.pending;
 const clean=new URL(location.href);clean.hash="";history.replaceState(null,"",clean.href);
 if(!matches){checkout("This return is no longer active. Choose a delivery address to continue.");return}
 const state=data.pending;
 data.pending=null;
 if(params.get("result")==="approved"&&params.get("ref")){
   const shipping={state,ref:params.get("ref"),label:params.get("label")||"Selected address"};
   if(!approvalFor(shipping)){save();checkout("Approval unavailable. Choose a delivery address again.");return}
   data.shipping=shipping;
   save();checkout("Address confirmed. Review your order before placing it.");return;
 }
 localStorage.removeItem(checkoutApprovalKey(shopId,state));
 save();checkout("You returned from Alamat. Your bag is saved.");
}
function manual(){
 if(shopId==="pasargo"){
   checkout("", { editingManualAddress:true });
   return;
 }
 show("Delivery address", manualAddressForm());
}
function manualAddressForm(){
 const inline=shopId==="pasargo";
 const saved=data.shipping?.manual;
 const value=name=>escapeText(saved?.[name] || "");
 const label=saved?.label || "Home";
 const labelChoices=["Home","Work","Other"];
 const tag=labelChoices.includes(label)?label:"Other";
 const back=!inline || saved ? button("Back to checkout","checkout","textbutton") : "";
 return `<form id="manual-form" class="${inline ? "manual-address" : "panel manual-address"}">
   <fieldset class="address-section"><legend>Contact</legend>
     <div class="address-fields">
       <label class="field">Recipient name (optional)<input name="recipient" autocomplete="name" maxlength="70" value="${value("recipient")}"></label>
       <label class="field">Phone number (optional)<input type="tel" name="phone" autocomplete="tel" maxlength="24" placeholder="+60" value="${value("phone")}"></label>
     </div>
     <p class="help">For this merchant checkout only. Manual orders do not create a rider pass.</p>
   </fieldset>
   <fieldset class="address-section"><legend>Address details</legend>
     <div class="address-fields">
       <label class="field wide">House number, building and street<input name="street" required autocomplete="address-line1" maxlength="180" placeholder="e.g. 28A, Jalan Laman Contoh 3" value="${value("street")}"></label>
       <label class="field wide">Unit or floor (optional)<input name="unit" autocomplete="address-line2" maxlength="60" placeholder="e.g. Unit 2-03" value="${value("unit")}"></label>
       <label class="field">Postcode<input name="postcode" required inputmode="numeric" pattern="[0-9]{5}" title="Enter a five-digit postcode" maxlength="5" autocomplete="postal-code" placeholder="43000" value="${value("postcode")}"></label>
       <label class="field">City or town<input name="city" required maxlength="70" autocomplete="address-level2" placeholder="Kajang" value="${value("city")}"></label>
       <label class="field wide">State or federal territory<select name="state" required autocomplete="address-level1"><option value="">Select state or territory</option>${states.map(s=>`<option${s===saved?.state?" selected":""}>${s}</option>`).join("")}</select></label>
     </div>
   </fieldset>
   <fieldset class="address-section address-labels"><legend>Address label</legend>
     <div class="label-options">${labelChoices.map(choice=>`<label><input type="radio" name="label" value="${choice}"${choice===tag?" checked":""}><span>${choice}</span></label>`).join("")}</div>
     <label class="field custom-label"${tag==="Other"?"":" hidden"}>Custom label<input name="customLabel" maxlength="40" placeholder="e.g. Parents’ home" value="${tag==="Other"?escapeText(label):""}"${tag==="Other"?"":" disabled"}></label>
   </fieldset>
   <div class="address-actions">${back}<button class="primary" type="submit">Use this address</button></div>
 </form>`;
}
document.addEventListener("change",event=>{
 if(!event.target.matches('#manual-form [name="label"]'))return;
 const custom=document.querySelector("#manual-form .custom-label");
 custom.hidden=event.target.value!=="Other";
 custom.querySelector("input").disabled=custom.hidden;
});
function passPanel(receipt){
 let image='<p>Open the rider demo to scan this waybill.</p>';
 if(typeof qrcode==="function"){
   const qr=qrcode(0,"M");
   qr.addData(receipt.token,"Byte");
   qr.make();
   image=qr.createSvgTag({cellSize:6,margin:24,title:"Scan this order’s rider pass"});
 }
 const expiry=new Date(receipt.expiresAt).toLocaleTimeString([], {hour:"numeric",minute:"2-digit"});
 const riderUrl = at("rider-preview.html", { shop: shopId, receipt: receipt.order });
 return `<section class="panel pass-panel"><h2>Rider delivery pass</h2>
   <p>One-time waybill · Expires at ${escapeText(expiry)}</p>${image}
   <div class="pass-actions"><a class="primary" href="${escapeText(riderUrl)}">Open rider demo</a></div>
 </section>`;
}
function showReceipt(){
 const receipt=data.receipt;
 if(!receipt){home();return}
 history.replaceState(null,"",at(store.file,{receipt:receipt.order}));
 show("Order placed",'<div class="checkoutgrid"><section class="panel"><h2>'+store.name+' · '+escapeText(receipt.order)+'</h2><div class="line"><span>Delivery address</span><strong>'+escapeText(receipt.label??receipt.shipping?.label)+'</strong></div><div class="line"><span>Total</span><strong>'+money(receipt.total)+'</strong></div>'+
   '<p class="receipt-note">Demo order placed. No payment taken.</p></section>'+
   (receipt.token?passPanel(receipt):'')+'</div>'+button("Continue shopping","home","secondary spaced"));
}
function placeOrder(){
 if(!count()||!data.shipping)return;
 const shipping=data.shipping;
 const approval=approvalFor(shipping);
 if(shipping.ref && !approval){
   clearDelivery();save();checkout("This approval is no longer available. Choose your delivery address again.");return;
 }
 const receipt={order:(shopId==="pasargo"?"PG-":"KS-")+uid().slice(0,8).toUpperCase(),label:shipping.label,total:total()};
 if(approval){
   receipt.token=crypto.randomUUID();
   receipt.expiresAt=Date.now()+passLifetimeMs;
   const waypoint = normalizeDemoWaypoint(approval.waypoint);
   const streetView = waypoint && approval.photoAllowed === true ? normalizeDemoStreetView(approval.streetView) : null;
   localStorage.setItem(passPrefix+receipt.token,JSON.stringify({
     status:"issued",expiresAt:receipt.expiresAt,gateFixture:approval.gateFixture===true,
     photoAllowed:Boolean(streetView),
     ...(waypoint ? { waypoint } : {}),
     ...(streetView ? { streetView } : {})
   }));
 }
 const placed={...blank(),receipt};
 try{
   sessionStorage.setItem(key,JSON.stringify(placed));
 }catch(error){
   if(receipt.token)localStorage.removeItem(passPrefix+receipt.token);
   throw error;
 }
 data=placed;
 if(approval)localStorage.removeItem(checkoutApprovalKey(shopId,shipping.state));
 showReceipt();
}
async function confirm(control){
 control.disabled=true;
 try{
   if(data.shipping?.ref && navigator.locks){
     // Duplicated tabs can carry the same checkout approval. Consume it once.
     await navigator.locks.request(checkoutApprovalKey(shopId,data.shipping.state),placeOrder);
   }else{
     placeOrder();
   }
 }catch(error){
   if(data.receipt && !count())throw error;
   checkout("Order could not be saved. Allow browser storage and try again.");
 }
}
document.querySelector(".pitch-back-link")?.addEventListener("click", event => {
 if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
 const frame = window.frameElement;
 const walkthrough = frame?.closest("details.pitch-delivery-walkthrough");
 if (!walkthrough) return;
 event.preventDefault();
 walkthrough.open = false;
 walkthrough.querySelector("summary")?.focus();
 // Reopen the walkthrough at its launcher on the next visit.
 frame.replaceWith(frame.cloneNode());
});
document.addEventListener("click",e=>{
 const b=e.target.closest("[data-action]");if(!b)return;
 document.querySelector("#pg-menu")?.removeAttribute("open");
 switch(b.dataset.action){
  case "home":home();break;
  case "add":
  case "remove":{
    const index=Number(b.dataset.value);
    changeCart(index,b.dataset.action==="remove"?-1:1);
    const row=b.closest("[data-product]");
    if(row && (b.hidden || b.parentElement.hidden))row.querySelector(data.cart[index]?'.pg-stepper [data-action="add"]':".pg-add").focus({preventScroll:true});
    break;
  }
  case "buy":if(!data.cart[0])changeCart(0);checkout();break;
  case "checkout":checkout();break;
  case "change":clearDelivery();save();checkout();break;
  case "connect":startConnect();break;
  case "manual":manual();break;
  case "place":confirm(b);break;
  case "receipt":showReceipt();break;
 }
});
document.addEventListener("submit",e=>{
 if(e.target.id!=="manual-form")return;e.preventDefault();
 const form=e.target;
 const address=Object.fromEntries(Array.from(new FormData(form),([name,value])=>[name,value.trim()]));
 for(const name of ["street","city"]){
   const field=form.elements.namedItem(name);
   if(!address[name]){field.value="";field.reportValidity();return;}
 }
 if(address.label==="Other")address.label=address.customLabel || "Other";
 delete address.customLabel;
 data.shipping={label:address.label,line:addressText(address),manual:address};
 save();checkout();
});
window.addEventListener("pageshow",event=>{if(event.persisted){data=read(sessionStorage,key,blank());if(count())checkout();else receive()}});
receive();
