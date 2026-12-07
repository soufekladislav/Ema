(()=>{"use strict";
const panel=document.querySelector("[data-fresh-chat-host]");if(!panel)return;
const button=document.querySelector("[data-fresh-chat-open]"),backdrop=document.querySelector("[data-fresh-chat-backdrop]"),closeButton=panel.querySelector("[data-fresh-chat-close]"),container=panel.querySelector("[data-fresh-chat-container]");
let active=null;
function close(){if(active){active.destroy();active=null;}panel.classList.remove("open");panel.setAttribute("aria-hidden","true");button.setAttribute("aria-expanded","false");backdrop.hidden=true;document.body.classList.remove("ema-chat-drawer-open");button.focus();}
function open(){panel.classList.add("open");panel.setAttribute("aria-hidden","false");button.setAttribute("aria-expanded","true");backdrop.hidden=false;document.body.classList.add("ema-chat-drawer-open");
try{active=window.FreshChatConnector.mount({container,appCode:"ema",grantUrl:"/chat/bootstrap",mode:"drawer",csrfHeaders:{"X-CSRF-Token":panel.dataset.csrf},context:{project_id:panel.dataset.project||null,module:panel.dataset.page||"home"}});}catch{container.textContent="Fresh Chat není dostupný."}closeButton.focus();}
button.addEventListener("click",()=>panel.classList.contains("open")?close():open());closeButton.addEventListener("click",close);backdrop.addEventListener("click",close);document.addEventListener("keydown",event=>{if(event.key==="Escape"&&panel.classList.contains("open"))close();});window.addEventListener("pagehide",()=>{if(active)active.destroy();});
})();
