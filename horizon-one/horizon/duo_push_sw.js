self.addEventListener('push',event=>{
  let msg={title:'HORIZON DUO',body:'Opening model notification',tag:'duo-alert'};
  try{msg={...msg,...event.data.json()}}catch(e){}
  event.waitUntil(self.registration.showNotification(msg.title,{body:msg.body,tag:msg.tag,renotify:true,data:{url:'/'}}));
});
self.addEventListener('notificationclick',event=>{
  event.notification.close();
  event.waitUntil((async()=>{const windows=await clients.matchAll({type:'window',includeUncontrolled:true});for(const w of windows){if(new URL(w.url).origin===self.location.origin){await w.focus();return;}}await clients.openWindow('/');})());
});