"use strict";
const stores = {
  pasargo: {name:"PasarGo",file:"storefront-preview.html",items:[["Chilled harvest box",28],["Kampung eggs",8],["Cameron tomatoes",6]]},
  kek: {name:"Kek Studio",file:"kek-studio.html",items:[["Pandan cloud cake",78]]}
};
const escapeText = value => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"})[c]);
const money = value => "RM "+Number(value).toFixed(2);
const uid = () => crypto.randomUUID();
const merchantSessionKey = shop => "storefront.hosted.v1."+shop;
const checkoutApprovalKey = (shop,state) => "alamat.connect.checkout.v2."+shop+"."+state;
function read(store,key,fallback){
  const value=store.getItem(key);if(value===null)return fallback;
  try{return JSON.parse(value)}catch{return fallback}
}
function normalizeDemoWaypoint(value) {
  const { latitude, longitude, area } = value ?? {};
  if (!Number.isFinite(latitude) || Math.abs(latitude) > 90 ||
      !Number.isFinite(longitude) || Math.abs(longitude) > 180 ||
      typeof area !== "string" || !area.trim() || area.length > 80) return null;
  return { latitude, longitude, area: area.trim() };
}
function normalizeDemoStreetView(value) {
  const { image, source, houseNumber, width, height, centerX, centerY, zoom } = value ?? {};
  if (typeof image !== "string" || !/^[a-z0-9-]+\.png$/.test(image) ||
      typeof source !== "string" || !/^https:\/\/maps\.app\.goo\.gl\/[a-z0-9]+$/i.test(source) ||
      typeof houseNumber !== "string" || !/^\d{1,5}[A-Z]?$/.test(houseNumber) ||
      ![width, height].every(size => Number.isSafeInteger(size) && size > 0) ||
      ![centerX, centerY].every(center => Number.isFinite(center) && center >= 0 && center <= 100) ||
      !Number.isFinite(zoom) || zoom < 2 || zoom > 10) return null;
  return { image, source, houseNumber, width, height, centerX, centerY, zoom };
}
async function readLocalDemoJson(file, signal) {
  if (!["localhost", "127.0.0.1", "[::1]"].includes(location.hostname)) return null;
  try {
    const response = await fetch(`.addresses/${file}`, { cache: "no-store", signal });
    return response.ok ? await response.json() : null;
  } catch {
    return null;
  }
}
async function loadTemiangRiderDemo(signal) {
  const data = await readLocalDemoJson("temiang-rider.json", signal);
  const waypoint = normalizeDemoWaypoint(data?.waypoint);
  return waypoint ? { waypoint, streetView: normalizeDemoStreetView(data.streetView) } : null;
}
function button(label,action,css="primary",value=""){
  return '<button type="button" class="'+css+'" data-action="'+action+'" data-value="'+escapeText(value)+'">'+escapeText(label)+'</button>';
}
function input(label,name,options=""){
  return '<label class="field wide">'+label+'<input name="'+name+'" '+options+'></label>';
}
const states=["Johor","Kedah","Kelantan","Kuala Lumpur","Labuan","Melaka","Negeri Sembilan","Pahang","Penang","Perak","Perlis","Putrajaya","Sabah","Sarawak","Selangor","Terengganu"];
function addressText(a){
  return [a.street,a.unit,a.postcode+" "+a.city,a.state===a.city?"":a.state].filter(Boolean).join(", ");
}
function at(file,params){const url=new URL(file,location.href);url.search="";url.hash=new URLSearchParams(params).toString();return url.href}
function setFocus(){const h=document.querySelector("#flow:not([hidden]) h1, #screen h1, #catalogue:not([hidden]) h1");if(h){h.tabIndex=-1;h.focus({preventScroll:true})}window.scrollTo(0,0)}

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
