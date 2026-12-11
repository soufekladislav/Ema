/* EMA host form adapter; no storage or secret transmission outside normal form POST. */
(()=>{
"use strict";
for(const form of document.querySelectorAll("form[data-form-edit]")){
 const cancel=form.querySelector("[data-form-cancel]"), status=form.querySelector("[data-form-status]");
 let pending=false;
 function message(value){if(status){status.textContent=value;status.hidden=!value;}}
 function clearError(){for(const field of form.querySelectorAll("[data-form-invalid]")){field.removeAttribute("aria-invalid");field.removeAttribute("data-form-invalid");}}
 message("");
 cancel?.addEventListener("click",()=>{
   if(pending)return;
   form.reset();clearError();message("");
   // Hide any currently revealed password before closing the editor.
   form.querySelectorAll('.fresh-secret-toggle[aria-pressed="true"]').forEach(button=>button.click());
   const details=form.closest("details");
   if(details){details.open=false;details.querySelector(":scope > summary")?.focus();}
 });
 form.addEventListener("input",e=>{if(e.target.hasAttribute("data-form-invalid")){e.target.removeAttribute("aria-invalid");e.target.removeAttribute("data-form-invalid");message("");}});
 if(!form.hasAttribute("data-form-crm"))continue;
 form.addEventListener("submit",async e=>{
   e.preventDefault();if(pending)return;
   if(!form.reportValidity())return;
   clearError();message("Ukládám…");pending=true;
   const buttons=[...form.querySelectorAll('button[type="submit"],[data-form-cancel]')];
   const data=new FormData(form);
   const fields=[...form.querySelectorAll("input:not([type=hidden]),textarea,select")];
   const enabled=[...buttons,...fields].filter(node=>!node.disabled);
   enabled.forEach(node=>node.disabled=true);
   try{
     const response=await fetch(form.action,{method:"POST",body:data,credentials:"same-origin",redirect:"error",cache:"no-store",headers:{"X-Fresh-Form":"1","Accept":"application/json"}});
     if(!response.headers.get("content-type")?.includes("application/json"))throw Error("unconfirmed");
     const body=await response.json();
     if(response.ok&&body.ok===true){message(body.message||"Uloženo.");location.reload();return;}
     message(typeof body.message==="string"?body.message:"Uložení se nepodařilo. Změny zůstávají ve formuláři.");
     const target=typeof body.field==="string"?form.elements.namedItem(body.field):null;
     if(target instanceof HTMLElement){target.setAttribute("aria-invalid","true");target.setAttribute("data-form-invalid","");enabled.forEach(node=>node.disabled=false);target.focus();}
   }catch{message("Uložení nebylo potvrzeno. Změny zůstávají ve formuláři. Ověř stav před opakováním.");}
   finally{enabled.forEach(node=>node.disabled=false);pending=false;}
 });
}
})();
