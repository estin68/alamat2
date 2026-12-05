"use strict";
const query=new URLSearchParams(location.hash.slice(1)), shopId=query.get("shop");
const source=Object.hasOwn(stores,shopId)?stores[shopId]:null;
const state=query.get("state"), root=document.querySelector("#screen"), back=document.querySelector("#back");
const seededEmail="aina@example.test";
const sampleAddress={label:"Home",street:"28A Jalan Laman Contoh 3, Taman Laman Contoh",unit:"",postcode:"43000",city:"Kajang",state:"Selangor",notes:"Approach gate 28A via Lorong Laman Contoh.",code:"ALM-28A"};
const accountsKey="alamat.connect.profiles.v1", sessionKey="alamat.connect.demo-session.v1";
let temiang;
let profiles=read(localStorage,accountsKey,[]);
if(!profiles.some(p=>p.email===seededEmail)){
 const old=read(localStorage,"alamat.preview.addressbook.aina.v1",[]);
 profiles.push({name:"Aina",email:seededEmail,addresses:[...(Array.isArray(old)?old:[]).filter(a=>a&&typeof a.street==="string"&&a.code!==sampleAddress.code),sampleAddress]});
 writeProfiles();
}
let activeEmail=read(localStorage,sessionKey,null), candidate=null, creating=false, selected=null;
function writeProfiles(){localStorage.setItem(accountsKey,JSON.stringify(profiles))}
function active(){return profiles.find(p=>p.email===activeEmail)}
function savedAddresses(person) {
 return temiang && person.email === seededEmail ? [temiang.address, ...person.addresses] : person.addresses;
}
function selectedWaypoint() {
 return temiang && selected === temiang.address && activeEmail === seededEmail ? temiang.waypoint : null;
}
async function loadTemiangDemo() {
 const [data, riderDemo] = await Promise.all([readLocalDemoJson("temiang-demo.json"), loadTemiangRiderDemo()]);
 const { street, postcode, city, state: region } = data?.address ?? {};
 if (!riderDemo || typeof street !== "string" || !street.trim() ||
     typeof city !== "string" || !city.trim() || typeof postcode !== "string" ||
     !/^\d{5}$/.test(postcode) || !states.includes(region)) return null;
 return {
   address: { label: "Temiang demo", street, unit: "", postcode, city, state: region, code: "ALM-TEMIANG" },
   ...riderDemo
 };
}
function screen(title,body){
 root.innerHTML='<article class="panel"><h1>'+escapeText(title)+'</h1>'+body+'</article>';document.title=title+" · Alamat";setFocus();
}
function returnToShop(result,more={}){
 location.replace(at(source.file,{state,result,...more}));
}
function error(message){document.querySelector("#error").textContent=message}
function entry(){
 const resident=active();
 if(resident){
  screen("Use your Alamat account",'<p>Choose a delivery address for '+source.name+'.</p><div class="state"><strong>'+escapeText(resident.name)+'</strong><br>'+escapeText(resident.email)+'</div>'+button("Continue as "+resident.name,"addresses","primary")+button("Use another account","switch","secondary full"));return;
 }
 screen("Continue with Alamat",'<p>Sign in to choose a delivery address for <strong>'+source.name+'</strong>, or create an Alamat account.</p>'+button("Sign in","signin")+button("Create an account","register","secondary full"));
}
function accountForm(isNew){
 creating=isNew;
 screen(isNew?"Create your Alamat account":"Sign in to Alamat",'<p>'+(isNew?'Save addresses for future deliveries.':'Use your Alamat email for this checkout.')+'</p><form id="identity" class="form">'+
   (isNew?input("Name","name",'required maxlength="55" autocomplete="given-name"'):'')+
   input("Email address","email",'required type="email" maxlength="120" autocomplete="email" '+(isNew?'placeholder="you@example.test"':'value="aina@example.test"'))+
   '<p class="help wide">Use fictional details in this preview.</p><div role="alert" id="error" class="error wide"></div><button class="primary wide">Continue</button></form>'+
   button(isNew?"Already have an account? Sign in":"Create an account",isNew?"signin":"register","textbutton"));
}
function verification(){
 screen("Verify your email",'<p>Continue as <strong>'+escapeText(candidate.email)+'</strong>.</p><form id="verify" class="form">'+input("Verification code","code",'inputmode="numeric" required maxlength="6" autocomplete="one-time-code"')+
   '<p class="help wide">Planning preview · use <strong>123456</strong>.</p><div role="alert" id="error" class="error wide"></div><button class="primary wide">'+(creating?'Create account':'Sign in')+'</button></form>'+button("Back","back-identity","textbutton"));
}
function addresses(msg=""){
 const person=active();if(!person){entry();return}
 const list=savedAddresses(person).map((a,i)=>'<button type="button" class="choice" data-action="select" data-value="'+i+'"><span class="address"><b>'+escapeText(a.label)+'</b><small>'+escapeText(addressText(a))+'</small></span><b aria-hidden="true">›</b></button>').join("");
 screen("Choose a delivery address",'<p>For your order at <strong>'+source.name+'</strong>.</p>'+(msg?'<div class="state" role="status">'+escapeText(msg)+'</div>':'')+
   (list||'<p>Your address book is empty. Add your first delivery address below.</p>')+
   button("Add a new address","new",list?"secondary full":"primary")+button("Use an Alamat Code","lookup","textbutton"));
}
function formAddress(){
 screen("Add a new address",'<p>Save this address in your Alamat account.</p><form id="address" class="form">'+
   input("Address label","label",'required maxlength="40" placeholder="Home or Office"')+
   input("Street address","street",'required maxlength="180" autocomplete="address-line1"')+
   input("Unit or floor (optional)","unit",'maxlength="60" autocomplete="address-line2"')+
   '<label class="field">Postcode<input name="postcode" required pattern="[0-9]{5}" maxlength="5" title="Enter a five-digit postcode" inputmode="numeric" autocomplete="postal-code"></label>'+
   '<label class="field">City<input name="city" required maxlength="70" autocomplete="address-level2"></label>'+
   '<label class="field wide">State or federal territory<select name="state" required autocomplete="address-level1"><option value="">Choose a state or territory</option>'+states.map(s=>'<option>'+s+'</option>').join("")+'</select></label>'+
   '<label class="field wide">Rider directions (optional)<textarea name="notes" maxlength="240" rows="2" placeholder="Which gate should the rider use?"></textarea></label><div id="error" role="alert" class="error wide"></div><button class="primary wide">Save to Alamat</button></form>'+button("Back to addresses","addresses","textbutton"));
}
function lookup(){
 screen("Use an Alamat Code",'<p>Select a saved address in your account by its code.</p><form id="code-search" class="form">'+input("Alamat Code","code",'required placeholder="ALM-28A"')+'<div id="error" role="alert" class="error wide"></div><button class="primary wide">Find address</button></form>'+button("Back to addresses","addresses","textbutton"));
}
function isGateFixture(){
 return activeEmail===seededEmail && selected &&
   Object.keys(sampleAddress).every(field=>selected[field]===sampleAddress[field]);
}
function checkoutIsPending(){
 return source && state && state===read(sessionStorage,merchantSessionKey(shopId),{})?.pending;
}
function consent(){
 if(!selected||!active()){addresses();return}
 const waypoint = selectedWaypoint();
 const streetView = waypoint ? temiang.streetView : null;
 const gate=isGateFixture();
 const choices = waypoint ? `
   <label class="scope"><input id="entrance" type="checkbox"><span><b>Share demo map pin</b><small>${escapeText(waypoint.area)}. The rider can open this waypoint in Google Maps.</small></span></label>
   ${streetView ? `<label class="scope"><input id="photo" type="checkbox" disabled><span><b>Share Street View photo</b><small>Include the Google Street View capture of house ${escapeText(streetView.houseNumber)}.</small></span></label>` : ""}` : gate ? `
   <label class="scope"><input id="entrance" type="checkbox" checked><span><b>Entrance and directions</b><small>Gate 28A and the approach from Lorong Laman Contoh.</small></span></label>` :
   '<p class="help">This address has no verified entrance or photo in the demo.</p>';
 screen("Share for this order?", `<p>Choose what the rider can see for your <strong>${source.name}</strong> delivery.</p>
   <section class="private-card" aria-label="Your saved address">
     <div class="private-card-head"><strong>Saved address</strong><button type="button" class="private-toggle" data-action="private" aria-expanded="false" aria-controls="private-address">Show personal details</button></div>
     <div id="private-address" class="address" hidden></div>
     <small>Your full address, phone number and Alamat Code stay private.</small>
   </section>
   <fieldset class="rider-permissions"><legend>Share with the rider</legend>${choices}</fieldset>
   <div class="rider-summary" role="status"><strong>Rider preview</strong><p id="rider-summary-text"></p></div>` +
   button("Approve and return to "+source.name,"approve")+button("Choose another address","addresses","textbutton"));
 updateRiderSummary();
}
function togglePrivateDetails(control){
 const details=document.querySelector("#private-address");
 const opening=details.hidden;
 details.replaceChildren();
 if(opening){
   for(const text of [selected.label,addressText(selected),selected.notes,selected.code].filter(Boolean)){
     const row=document.createElement("p");
     row.textContent=text;
     details.append(row);
   }
 }
 details.hidden=!opening;
 control.setAttribute("aria-expanded",String(opening));
 control.textContent=opening?"Hide personal details":"Show personal details";
}
function updateRiderSummary(){
 const entrance=document.querySelector("#entrance");
 const photo=document.querySelector("#photo");
 if(photo){
   photo.disabled=!entrance.checked;
   if(photo.disabled)photo.checked=false;
 }
 let summary="The rider can see the pass status. Your location stays private.";
 if(entrance?.checked){
   const waypoint = selectedWaypoint();
   if (waypoint) summary = `The rider can open the approved map pin in ${waypoint.area}.${photo?.checked ? " The Street View photo is included." : ""}`;
   else summary = "Gate 28A and approach directions.";
 }
 document.querySelector("#rider-summary-text").textContent=summary;
}
document.addEventListener("change",event=>{
 if(event.target.closest(".rider-permissions"))updateRiderSummary();
});
function approve(){
 if(!selected||!active()||!checkoutIsPending())return;
 const ref=uid();
 const entranceApproved = document.querySelector("#entrance")?.checked === true;
 const gateFixture = entranceApproved && isGateFixture();
 const waypoint = entranceApproved ? selectedWaypoint() : null;
 const streetView = waypoint && document.querySelector("#photo")?.checked ? temiang.streetView : null;
 const approval={
   ref, gateFixture, photoAllowed: Boolean(streetView),
   ...(waypoint ? { waypoint } : {}),
   ...(streetView ? { streetView } : {})
 };
 localStorage.setItem(checkoutApprovalKey(shopId,state),JSON.stringify(approval));
 returnToShop("approved",{ref,label:selected.label});
}
document.addEventListener("click",e=>{
 const b=e.target.closest("[data-action]");if(!b)return;
 switch(b.dataset.action){
  case "signin":accountForm(false);break;
  case "register":accountForm(true);break;
  case "back-identity":accountForm(creating);break;
  case "switch":activeEmail=null;localStorage.removeItem(sessionKey);entry();break;
  case "addresses":addresses();break;
  case "new":formAddress();break;
  case "select": {
   const person = active();
   selected = person ? savedAddresses(person)[Number(b.dataset.value)] : null;
   consent();
   break;
  }
  case "lookup":lookup();break;
  case "private":togglePrivateDetails(b);break;
  case "approve":approve();break;
 }
});
document.addEventListener("submit",e=>{
 e.preventDefault();const form=e.target,fd=new FormData(form);
 const values=Object.fromEntries([...fd].map(([k,v])=>[k,String(v).trim()]));
 if(form.id==="identity"){
   const email=values.email.toLowerCase();const found=profiles.find(p=>p.email===email);
   if(creating&&found){error("This email already has a demo account. Choose Sign in.");return}
   if(!creating&&!found){error("This email has no demo account yet. Choose Create an account.");return}
   if(creating&&!values.name){error("Enter your name.");return}
   candidate=found||{name:values.name,email,addresses:[]};verification();return;
 }
 if(form.id==="verify"){
   if(values.code!=="123456"){error("Enter the six-digit preview code shown above.");return}
   if(creating){profiles.push(candidate);writeProfiles()}
   activeEmail=candidate.email;localStorage.setItem(sessionKey,JSON.stringify(activeEmail));addresses();return;
 }
 if(!active()){entry();return}
 if(form.id==="address"){
   if(!values.label||!values.street||!values.city){error("Enter an address label, street and city.");return}
   values.code="ALM-"+uid().slice(0,8).toUpperCase();active().addresses.unshift(values);writeProfiles();addresses("Address saved to your Alamat account.");return;
 }
 if(form.id==="code-search"){
   selected=savedAddresses(active()).find(a=>a.code.toUpperCase()===values.code.toUpperCase());
   if(!selected){error("That code is unavailable in this address book.");return}
   consent();
 }
});
if(query.has("view")||!checkoutIsPending()){
 back.hidden=true;screen("Open Alamat at checkout","<p>Choose Use Alamat from either shop’s delivery address options.</p>");
}else{
 back.textContent="Cancel and return to "+source.name;back.href=at(source.file,{state,result:"cancelled"});
 loadTemiangDemo().then(scenario => { temiang = scenario; entry(); });
}
