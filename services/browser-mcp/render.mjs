// Replay an immutable HTTP snapshot supplied by a trusted local MCP client.
// Nothing in the resource table is ever forwarded to a network or file loader.
import {createHash} from 'node:crypto';

const origin='https://render.invalid';
const check=ok=>{if(!ok)throw Error('INVALID_ARGUMENTS');};
const css={type:'string',minLength:1,maxLength:180,pattern:'^(?!.*>>)[^\\x00-\\x1f]+$'};

function local(path) {
  check(typeof path==='string' && /^\/(?!\/)/.test(path) && !/[\\\x00-\x1f]/.test(path));
  const url=new URL(path,origin);
  check(url.origin===origin);
  return url;
}

function prepare(args,meta) {
  const scope=meta?.['client/session-scope'];
  const resources=meta?.['client/resources'];
  check(/^[a-f0-9]{64}$/.test(scope) && Array.isArray(resources) && resources.length>0 && resources.length<=256);
  const target=local(args.path);
  const routes=resources.map(({method='GET',path,headers={},mime,data},index)=>{
    const url=local(path);
    check(['GET','POST'].includes(method) && typeof mime==='string' && /^[\w.+-]+\/[\w.+-]+$/.test(mime));
    check(typeof data==='string' && /^[A-Za-z0-9+/]*={0,2}$/.test(data));
    check(headers && typeof headers==='object' && Object.keys(headers).length<=8);
    const match=Object.entries(headers);
    check(match.every(([k,v])=>/^[-a-z0-9]+$/.test(k) && typeof v==='string'));
    return {index,method,url:url.pathname+url.search,match,mime,body:Buffer.from(data,'base64')};
  });
  const key=createHash('sha256').update(JSON.stringify([target.href,resources])).digest('hex');
  const loaded=new Set();
  return {
    key,scope,locale:'zh-CN',
    async open(state) {
      let requests=0,bytes=0;
      state.missingResources=[];
      await state.context.route('**/*',async route=>{
        const req=route.request(),url=new URL(req.url()),headers=req.headers();
        const item=url.origin===origin && routes.find(r=>r.method===req.method() &&
          r.url===url.pathname+url.search && r.match.every(([k,v])=>headers[k]===v));
        if(++requests>512 || !item || (bytes+=item.body.length)>32*1024*1024) {
          state.denied++;
          // Keep only the resource path. Never echo query strings or headers.
          if(!item && url.origin===origin && state.missingResources.length<10) {
            const path=url.pathname.slice(0,160);
            if(!state.missingResources.includes(path))state.missingResources.push(path);
          }
          return route.abort('blockedbyclient');
        }
        loaded.add(item.index);
        return route.fulfill({contentType:item.mime,body:item.body,headers:{'cache-control':'no-store'}});
      });
      await state.page.goto(target.href,{waitUntil:'domcontentloaded',timeout:10000});
    },
    async details(state) {return {loadedResources:[...loaded],missingResources:state.missingResources};}
  };
}

export function registerRender(add) {
  add({name:'browser_render',openWorld:false,
    description:'Render an offline HTTP snapshot supplied by the local client. No network or disk access.',
    fields:{path:{type:'string',maxLength:2048},ready:css,hide:css,full_page:{type:'boolean'}},prepare});
}
