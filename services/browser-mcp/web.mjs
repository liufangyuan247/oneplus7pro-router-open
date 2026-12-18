import {request as http} from 'node:http';
import {request as https} from 'node:https';
import {isDeepStrictEqual} from 'node:util';
import {profiles,connectionFor} from './policy.mjs';

async function permittedRequest(req,url,site,profile) {
  const headers={'accept-encoding':'identity','user-agent':'Browser-MCP/1.0'};
  const data=req.postDataBuffer();
  const source=await req.allHeaders();
  if(profile.interactive) {
    if(!profile.methods.includes(req.method()) || data?.length>2*1024*1024)
      throw Error('REQUEST_DENIED');
    for(const key of ['accept','accept-language','content-type','origin','referer','cookie',
        'authorization','access-control-request-headers','access-control-request-method',
        'sec-fetch-site','sec-fetch-mode','sec-fetch-dest',...site.forwardHeaders])
      if(source[key])headers[key]=source[key];
    return {method:req.method(),headers,body:data};
  }
  if(!req.isNavigationRequest() && site.forwardHeaders.length){
    if(source.origin && source.origin!==site.origin)throw Error('REQUEST_DENIED');
    for(const key of site.forwardHeaders)if(source[key])headers[key]=source[key];
  }
  if(req.method()==='GET' && !data) {
    if(site.pages && !site.pages.includes(url.pathname+url.search)) {
      const asset=site.assets.some(path=>path===url.pathname ||
        (path.endsWith('/') && url.pathname.startsWith(path) && /^[a-zA-Z0-9._/-]+$/.test(url.pathname)));
      if(req.isNavigationRequest()||!asset)throw Error('REQUEST_DENIED');
    }
    return {method:'GET',headers};
  }
  // Read-only queries must match a fixed JSON body or a bodyless header rule.
  if(site.readPost.length && req.method()==='POST' && !req.isNavigationRequest() && !url.search &&
      source.origin===site.origin) {
    if(!data) {
      const rule=site.readPost.find(r=>r.path===url.pathname && r.headers &&
        Object.entries(r.headers).every(([key,val])=>source[key]===val));
      if(!rule)throw Error('REQUEST_DENIED');
      return {method:'POST',headers:{...headers,...rule.headers,Origin:site.origin}};
    }
    if(data.length>16384||source['content-type']!=='application/json')throw Error('REQUEST_DENIED');
    const input=JSON.parse(data.toString('utf8'));
    const rule=site.readPost.find(r=>r.path===url.pathname && r.json &&
      r.accept===source.accept && isDeepStrictEqual(r.json,input));
    if(rule)return {method:'POST',body:JSON.stringify(rule.json),headers:{
      ...headers,Origin:site.origin,Accept:rule.accept,'Content-Type':'application/json'
    }};
  }
  throw Error('REQUEST_DENIED');
}

async function fetchPage(url,rule,state,signal,options) {
  if(++state.requests>100)throw Error('NETWORK_LIMIT');
  const connection=await connectionFor(url,rule);
  const request=url.protocol==='https:'?https:http;
  return new Promise((resolve,reject)=>{
    const req=request(url,{
      ...connection,
      signal:AbortSignal.any([signal,AbortSignal.timeout(9000)]),
      method:options.method,headers:options.headers
    },res=>{
      const chunks=[];
      let received=0;
      res.on('error',reject);
      res.on('data',chunk=>{
        received+=chunk.length;
        state.bytes+=chunk.length;
        if(received>5*1024*1024||state.bytes>24*1024*1024) {
          res.destroy(Error('NETWORK_LIMIT'));
          return;
        }
        chunks.push(chunk);
      });
      res.on('end',()=>{
        const headers={};
        for (const key of ['content-type','content-encoding','content-security-policy',
          'x-content-type-options','x-frame-options','access-control-allow-origin','cross-origin-resource-policy'])
          if(res.headers[key])headers[key]=res.headers[key];
        if(state.profile.interactive) {
          for(const key of ['access-control-allow-credentials','access-control-allow-headers',
            'access-control-allow-methods','access-control-expose-headers','cache-control','vary'])
            if(res.headers[key])headers[key]=res.headers[key];
          if(res.headers['set-cookie'])headers['set-cookie']=res.headers['set-cookie'].join('\n');
        }
        try {
          if(res.statusCode>=300 && res.statusCode<400 && res.headers.location) {
            const next=state.profile.approve(new URL(res.headers.location,url).href).url;
            if(url.protocol==='https:'&&next.protocol!=='https:')throw Error('ORIGIN_DENIED');
            headers.location=next.href;
          }
          resolve({status:res.statusCode,headers,body:Buffer.concat(chunks)});
        } catch(e) {reject(e);}
      });
    });
    req.on('error',reject);
    req.end(options.body);
  });
}

async function start(state,profile,target) {
  const {page,context}=state;
  state.profile=profile;
  state.requests=state.bytes=0;
  state.failures=[];
  const lifetime=new AbortController();
  context.once('close',()=>lifetime.abort());

  page.on('response',response=>{
    if(response.request().isNavigationRequest() && response.frame()===page.mainFrame())
      state.status=response.status();
  });
  await context.route('**/*',async route=>{
    const req=route.request();
    try {
      if(req.url().length>4096)
        throw Error('REQUEST_DENIED');
      const {url,rule}=profile.approve(req.url(),req.isNavigationRequest());
      const options=await permittedRequest(req,url,rule,profile);
      const reply=await fetchPage(url,rule,state,lifetime.signal,options);
      if(reply.status>=400 && state.failures.length<20)
        state.failures.push({path:url.pathname.slice(0,160),status:reply.status});
      await route.fulfill(reply);
    } catch(e) {
      state.denied++;
      const code=['ORIGIN_DENIED','ADDRESS_DENIED','REQUEST_DENIED','NETWORK_LIMIT'].includes(e.message)
        ?e.message:(/CERT|UNABLE_TO_VERIFY|SELF_SIGNED/.test(e.code||'')?'TLS_CERTIFICATE_ERROR':'FETCH_FAILED');
      if(req.isNavigationRequest())state.navigationFailure=code;
      if(state.failures.length<20)state.failures.push({type:req.resourceType(),code});
      await route.abort().catch(()=>{});
    }
  });
  await navigate(state,target);
}

async function navigate(state,target) {
  state.navigationFailure=null;
  try {
    const response=await state.page.goto(target.href,{waitUntil:'domcontentloaded',timeout:15000});
    if(!response)throw Error('FETCH_FAILED');
  } catch(e) {throw state.navigationFailure?Error(state.navigationFailure):e;}
}

export function register(add) {
  for(const profile of profiles())add({
    name:profile.name,openWorld:true,readOnly:!profile.interactive,
    description:(profile.interactive?'Interactive browser. Actions can change remote data. Methods: '
        +profile.methods.join(', ')+'. ':'Read-only browser. ')
      +'Open a URL or resume a session. Returns visible text, links, layout, errors and optional PNG. '
      +'Use CSS selectors. Allowed targets: '+profile.summary,
    fields:{url:{type:'string',minLength:1,maxLength:4096}},
    prepare(args,meta){
      if(!args.session&&!args.url)throw Error('INVALID_ARGUMENTS');
      const target=args.url?profile.approve(args.url).url:null;
      const scope=meta?.['client/session-scope']??'';
      if(typeof scope!=='string'||scope.length>128)throw Error('INVALID_ARGUMENTS');
      return {
        scope,key:profile.name,target,locale:profile.locale,storageState:profile.storageState,
        open:state=>start(state,profile,target),
        goto:state=>navigate(state,target),
        async details(state,app) {
          const {url}=profile.approve(state.page.url());
          const content=await app.locator('body').evaluate(()=>({
            title:document.title.slice(0,200),
            text:document.body.innerText.trim().slice(0,6000),
            links:[...document.links].filter(e=>['http:','https:'].includes(e.protocol) && e.getClientRects().length)
              .slice(0,25).map(e=>({label:e.innerText.trim().slice(0,90),url:(e.origin+e.pathname).slice(0,300)}))
          }));
          return {mode:'web',origin:url.origin,status:state.status,...content,
            title:content.title||(await state.page.title()).slice(0,200),failures:state.failures};
        }
      };
    }
  });
}
