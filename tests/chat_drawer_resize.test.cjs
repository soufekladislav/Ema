const test=require("node:test");
const assert=require("node:assert/strict");
const vm=require("node:vm");
const fs=require("node:fs");
const code=fs.readFileSync("static/ema-fresh-chat.js","utf8");
function fixture(saved=null,mobile=false){
  function el(){
    const listeners={},attrs={},classes=new Set(),styles={};
    return {attrs,styles,dataset:{},hidden:false,classList:{add:k=>classes.add(k),remove:k=>classes.delete(k),contains:k=>classes.has(k)},
      style:{setProperty:(k,v)=>styles[k]=v},setAttribute:(k,v)=>attrs[k]=v,
      addEventListener:(k,fn)=>listeners[k]=fn,emit:(k,e={})=>listeners[k]?.({preventDefault(){},...e}),focus(){},
      setPointerCapture(id){this.captured=id;},hasPointerCapture(id){return this.captured===id;},
      releasePointerCapture(){this.captured=null;this.emit("lostpointercapture");}};
  }
  const panel=el(),handle=el(),button=el(),backdrop=el(),close=el(),container=el(),body=el(),window=el();
  const selectors={"[data-fresh-chat-host]":panel,"[data-fresh-chat-resize]":handle,"[data-fresh-chat-open]":button,"[data-fresh-chat-backdrop]":backdrop,"[data-fresh-chat-close]":close,"[data-fresh-chat-container]":container};
  const document={querySelector:s=>selectors[s],addEventListener(){},body};
  panel.querySelector=s=>selectors[s];
  panel.getBoundingClientRect=()=>({width:parseInt(panel.styles["--ema-chat-width"])});
  let mounts=0,destroys=0;
  window.innerWidth=mobile?390:1440;window.matchMedia=()=>({matches:mobile});
  window.FreshChatConnector={mount(){mounts++;return {destroy(){destroys++;}};}};
  let stored=saved;
  vm.runInNewContext(code,{document,window,localStorage:{getItem:()=>stored,setItem:(k,v)=>stored=v}});
  return {panel,handle,button,window,width:()=>parseInt(panel.styles["--ema-chat-width"]),stored:()=>stored,mounts:()=>mounts,destroys:()=>destroys};
}
test("default, drag, persistence and reset without remounting",()=>{
  const f=fixture();assert.equal(f.width(),520);f.button.emit("click");
  f.handle.emit("pointerdown",{button:0,isPrimary:true,pointerId:1,clientX:920});
  f.handle.emit("pointermove",{pointerId:1,clientX:690});
  assert.equal(f.width(),750);assert.equal(f.stored(),null);
  f.handle.emit("pointerup",{pointerId:1});assert.equal(f.stored(),"750");
  assert.equal(f.mounts(),1);assert.equal(f.destroys(),0);
  assert.equal(fixture(f.stored()).width(),750);
  f.handle.emit("dblclick");assert.equal(f.width(),520);
});
test("clamping, cancellation, keyboard and window resize",()=>{
  const f=fixture("850");
  f.handle.emit("pointerdown",{button:0,isPrimary:true,pointerId:2,clientX:590});
  f.handle.emit("pointermove",{pointerId:2,clientX:2000});assert.equal(f.width(),360);
  f.handle.emit("pointercancel",{pointerId:2});assert.equal(f.width(),850);assert.equal(f.stored(),"850");
  f.handle.emit("keydown",{key:"End"});assert.equal(f.width(),1000);
  f.window.innerWidth=800;f.window.emit("resize");assert.equal(f.width(),720);
  f.window.innerWidth=1440;f.window.emit("resize");assert.equal(f.width(),1000);
  f.handle.emit("keydown",{key:"ArrowRight"});assert.equal(f.width(),980);
  f.handle.emit("keydown",{key:"Enter"});assert.equal(f.width(),520);
});
test("mobile does not resize or persist changes",()=>{
  const f=fixture("700",true);
  f.handle.emit("pointerdown",{button:0,isPrimary:true,pointerId:1,clientX:0});
  f.handle.emit("pointermove",{pointerId:1,clientX:-500});
  f.handle.emit("keydown",{key:"End"});f.handle.emit("dblclick");
  assert.equal(f.stored(),"700");assert.equal(f.panel.classList.contains("resizing"),false);
});
