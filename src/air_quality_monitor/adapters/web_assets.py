"""HTTP assets and live-reload markup."""

import json
import os
import uuid
from pathlib import Path

HTML_PATH = Path(__file__).resolve().parents[1] / 'web' / 'index.html'


DEV_CHILD = os.environ.get('AIR_QUALITY_DEV_CHILD') == '1'


DEV_VERSION = uuid.uuid4().hex if DEV_CHILD else ''


HISTORY_CACHE_WORKER = r'''
// Exact Float64 concentrations; NaN means missing, never a quantized value.
self.onmessage=async({data:m})=>{
  const ctrl=new AbortController(),timeout=setTimeout(()=>ctrl.abort(),30000);
  try{
    const response=await fetch(m.url,{cache:'no-store',signal:ctrl.signal});
    const d=await response.json();if(!response.ok)throw Error(d.error||'HTTP '+response.status);
    const transfer=[];let bytes=0;
    const indexType=n=>n<=256?Uint8Array:n<=65536?Uint16Array:Uint32Array;
    const PI=indexType(d.points.length),FI=indexType(d.flags.length);
    const band=v=>!Number.isFinite(v)||v<0?7:v<12.5?0:v<30.5?1:v<50.5?2:v<125.5?3:v<225.5?4:v<325.5?5:6;
    for(const f of Object.values(d.frames)){
      const n=f.p.length/3,ix=new PI(n),pm=new Float64Array(n),flags=new FI(n),colors=new Uint8Array(n);
      for(let i=0;i<n;i++){ix[i]=f.p[i*3];pm[i]=f.p[i*3+1]===null?NaN:f.p[i*3+1];flags[i]=f.p[i*3+2];colors[i]=flags[i]?7:band(pm[i]);}
      delete f.p;Object.assign(f,{ix,pm,flags,colors});
      for(const a of [ix,pm,flags,colors]){bytes+=a.byteLength;transfer.push(a.buffer);}
    }
    d.bytes=bytes+2*JSON.stringify([d.points,d.flags]).length;
    self.postMessage({id:m.id,data:d},transfer);
  }catch(e){self.postMessage({id:m.id,error:String(e.message||e)});}
  finally{clearTimeout(timeout);}
};
'''


HTML = HTML_PATH.read_text(encoding="utf-8")


# Only present in development mode; each server process has a unique version.
DEV_SCRIPT = r"""<script>
(() => {
  const pageVersion = __DEV_VERSION__;
  const indicator = document.createElement('small');
  indicator.textContent = 'DEV · Live Reload 已啟用';
  indicator.style.display = 'block';
  document.querySelector('header').append(indicator);
  let paused=false,timer=null;
  async function checkVersion() {
    if(paused)return;
    try {
      const response = await fetch('/api/dev-version', {cache:'no-store', signal:AbortSignal.timeout(2500)});
      if (response.ok) {
        const data = await response.json();
        if (data.version && data.version !== pageVersion) {
          window.location.reload();
          return;
        }
        indicator.textContent = 'DEV · Live Reload 已啟用';
      }
    } catch (error) {
      indicator.textContent = 'DEV · 等待本機伺服器重新啟動…';
    }
    if(!paused)timer=setTimeout(checkVersion, 1000);
  }
  window.addEventListener('pagehide',()=>{paused=true;clearTimeout(timer)});
  window.addEventListener('pageshow',e=>{if(e.persisted){paused=false;clearTimeout(timer);checkVersion()}});
  checkVersion();
})();
</script>"""


def page_html():
    if not DEV_CHILD:
        return HTML
    script = DEV_SCRIPT.replace('__DEV_VERSION__', json.dumps(DEV_VERSION))
    return HTML.replace('</body>', script + '</body>', 1)
