(()=>{"use strict";
const panel=document.querySelector("[data-fresh-chat-host]");if(!panel)return;
const button=document.querySelector("[data-fresh-chat-open]"),backdrop=document.querySelector("[data-fresh-chat-backdrop]"),closeButton=panel.querySelector("[data-fresh-chat-close]"),container=panel.querySelector("[data-fresh-chat-container]");
let active=null;
const handle=panel.querySelector("[data-fresh-chat-resize]");
const mobile=window.matchMedia("(max-width:760px)");
const DEFAULT_WIDTH=520,MIN_WIDTH=360,MAX_WIDTH=1000,STORAGE_KEY="ema.fresh-chat.width.v1";
let preferred=DEFAULT_WIDTH,drag=null;
try{const saved=Number(localStorage.getItem(STORAGE_KEY));if(saved>=MIN_WIDTH&&saved<=MAX_WIDTH)preferred=saved;}catch{}
function maxWidth(){return Math.max(MIN_WIDTH,Math.min(MAX_WIDTH,window.innerWidth-80));}
function actualWidth(value){return Math.max(MIN_WIDTH,Math.min(maxWidth(),Math.round(value)));}
function renderWidth(){
  const width=actualWidth(preferred);
  panel.style.setProperty("--ema-chat-width",width+"px");
  handle.setAttribute("aria-valuemax",String(maxWidth()));
  handle.setAttribute("aria-valuenow",String(width));
  handle.setAttribute("aria-valuetext",width+" pixelů");
}
function saveWidth(value){
  preferred=actualWidth(value);renderWidth();
  try{localStorage.setItem(STORAGE_KEY,String(preferred));}catch{}
}
function endDrag(save=true){
  if(!drag)return;
  const {id,width}=drag;drag=null;
  panel.classList.remove("resizing");
  if(handle.hasPointerCapture(id))handle.releasePointerCapture(id);
  if(save)saveWidth(width);else renderWidth();
}
handle.addEventListener("pointerdown",e=>{
  if(mobile.matches||drag||e.button!==0||!e.isPrimary)return;
  e.preventDefault();
  handle.focus({preventScroll:true});
  const width=panel.getBoundingClientRect().width;
  drag={id:e.pointerId,x:e.clientX,start:width,width};
  panel.classList.add("resizing");
  try{handle.setPointerCapture(e.pointerId);}catch{endDrag(false);}
});
handle.addEventListener("pointermove",e=>{
  if(!drag||drag.id!==e.pointerId)return;
  drag.width=actualWidth(drag.start+drag.x-e.clientX);
  panel.style.setProperty("--ema-chat-width",drag.width+"px");
  handle.setAttribute("aria-valuenow",String(drag.width));
  handle.setAttribute("aria-valuetext",drag.width+" pixelů");
});
handle.addEventListener("pointerup",e=>{if(drag?.id===e.pointerId)endDrag();});
handle.addEventListener("pointercancel",e=>{if(drag?.id===e.pointerId)endDrag(false);});
handle.addEventListener("lostpointercapture",()=>endDrag(false));
handle.addEventListener("dblclick",()=>{if(!mobile.matches)saveWidth(DEFAULT_WIDTH);});
handle.addEventListener("keydown",e=>{
  if(mobile.matches)return;
  const current=actualWidth(preferred);
  const next={ArrowLeft:current+20,ArrowRight:current-20,Home:MIN_WIDTH,End:maxWidth(),Enter:DEFAULT_WIDTH}[e.key];
  if(next===undefined)return;
  e.preventDefault();saveWidth(next);
});
window.addEventListener("resize",()=>{endDrag(false);renderWidth();});
renderWidth();
function close(){endDrag(false);if(active){active.destroy();active=null;}panel.classList.remove("open");panel.setAttribute("aria-hidden","true");button.setAttribute("aria-expanded","false");backdrop.hidden=true;document.body.classList.remove("ema-chat-drawer-open");button.focus();}
function open(){renderWidth();panel.classList.add("open");panel.setAttribute("aria-hidden","false");button.setAttribute("aria-expanded","true");backdrop.hidden=false;document.body.classList.add("ema-chat-drawer-open");
try{active=window.FreshChatConnector.mount({container,appCode:"ema",grantUrl:"/chat/bootstrap",mode:"drawer",csrfHeaders:{"X-CSRF-Token":panel.dataset.csrf},context:{project_id:panel.dataset.project||null,module:panel.dataset.page||"home"}});}catch{container.textContent="Fresh Chat není dostupný."}closeButton.focus();}
button.addEventListener("click",()=>panel.classList.contains("open")?close():open());closeButton.addEventListener("click",close);backdrop.addEventListener("click",close);document.addEventListener("keydown",event=>{if(event.key==="Escape"&&panel.classList.contains("open"))close();});window.addEventListener("pagehide",()=>{endDrag(false);if(active)active.destroy();});
})();
