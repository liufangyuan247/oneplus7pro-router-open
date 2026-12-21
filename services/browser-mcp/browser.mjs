import {randomUUID} from 'node:crypto';
import {chromium} from 'playwright-core';
import Ajv from 'ajv';

const object = (properties, required = []) => ({type:'object', additionalProperties:false, properties, required});
const integer = (minimum, maximum) => ({type:'integer', minimum, maximum});
const selector = {type:'string', minLength:1, maxLength:180, pattern:'^(?!.*>>)[^\\x00-\\x1f]+$'};
const step = object({
  action:{enum:['click','hover','fill','scroll','wait','focus','press','select','check','uncheck']},
  selector, value:{type:'string',maxLength:4096}, y:integer(-5000,5000)
}, ['action']);


const session = {type:'string',pattern:'^[a-f0-9-]{36}$'};
const guard = condition => { if (!condition) throw Error('INVALID_ARGUMENTS'); };
const ajv = new Ajv({ownProperties:true});
const registry = new Map();

export function add({name,description,fields,openWorld,readOnly=true,prepare}) {
  guard(/^[a-zA-Z0-9_-]{1,64}$/.test(name) && !registry.has(name) && typeof prepare==='function');
  const tool={
    name, description,
    annotations:{readOnlyHint:readOnly, destructiveHint:!readOnly, openWorldHint:openWorld, idempotentHint:false},
    inputSchema:object({
      ...fields,
      frame:{...selector,description:'Optional CSS selector of an iframe for this call. Use the frames result to discover it.'},
      viewport:object({width:integer(320,2048),height:integer(320,1536)},['width','height']),
      session,
      keep:{type:'boolean',description:'Return a session ID for another observation within 60 seconds.'},
      steps:{type:'array',maxItems:8,items:step},
      inspect:selector,
      screenshot:{type:'boolean',description:'Defaults to true.'}
    })
  };
  registry.set(name,{tool,validate:ajv.compile(tool.inputSchema),prepare});
}

export const tools = ()=>Array.from(registry.values(),x=>x.tool);
export const hasTool = name=>registry.has(name);

let active;
let idle;
let busy = false;

export async function stop() {
  clearTimeout(idle);
  const current = active;
  active = undefined;
  if (current) await current.browser.close().catch(()=>{});
}


async function open(plan,key,viewport,signal) {
  const browser = await chromium.launch({
    executablePath:process.env.BROWSER_MCP_EXECUTABLE, chromiumSandbox:true, headless:true, timeout:10000,
    args:['--disable-gpu','--disable-background-networking','--disable-extensions',
          '--disable-sync','--disable-breakpad','--host-resolver-rules=MAP * ~NOTFOUND',
          '--force-webrtc-ip-handling-policy=disable_non_proxied_udp'],
    env:Object.fromEntries(['HOME','TMPDIR','PATH','LANG','PREFIX','XDG_RUNTIME_DIR','XDG_DATA_DIRS',
      'XDG_CACHE_HOME','XDG_CONFIG_HOME','LD_LIBRARY_PATH','FONTCONFIG_PATH'].filter(k=>process.env[k])
      .map(k=>[k,process.env[k]]))
  });

  const state = active = {browser,key,id:randomUUID(),errors:[],denied:0};
  signal.throwIfAborted();
  const context = state.context = await browser.newContext({viewport,acceptDownloads:false,serviceWorkers:'block',
    permissions:[],locale:plan.locale,offline:true,storageState:plan.storageState});
  context.setDefaultTimeout(3500);
  await context.routeWebSocket('**/*',ws=>ws.close());
  const page = state.page = await context.newPage();
  context.on('page',popup=>{if(popup!==page) void popup.close().catch(()=>{});});
  const report = s=>{if(state.errors.length<10)state.errors.push(s.slice(0,200));};
  page.on('pageerror',e=>report(e.message));
  page.on('console',e=>{if(e.type()==='error')report(e.text());});

  await plan.open(state, signal);
  state.details=plan.details;
}

async function operate(state,args) {
  const {page}=state;
  const app=args.frame?page.frameLocator('css='+args.frame).first():page;
  const css = s=>app.locator('css='+s).first();
  state.phase='viewport';
  if (args.viewport) await page.setViewportSize(args.viewport);
  state.phase='ready';
  if(args.ready) await css(args.ready).waitFor({state:'attached',timeout:12000});
  state.phase='hide';
  if(args.hide) await css(args.hide).waitFor({state:'hidden',timeout:12000});
  for (const [index, step] of (args.steps||[]).entries()) {
    state.phase='step';
    state.step=index;
    if (step.action==='scroll') {
      guard(Number.isInteger(step.y));
      if(step.selector) await css(step.selector).hover();
      await page.mouse.wheel(0, step.y);
      continue;
    }
    guard(step.selector);
    const element=css(step.selector);
    if(step.action==='wait') await element.waitFor({state:'visible',timeout:12000});
    if(step.action==='click') await element.click();
    if(step.action==='hover') await element.hover();
    if(step.action==='focus') await element.focus();
    if(step.action==='press') {
      guard(typeof step.value==='string' && step.value.length<=64);
      await element.press(step.value);
    }
    if(step.action==='select') {
      guard(typeof step.value==='string');
      await element.selectOption({value:step.value});
    }
    if(step.action==='check'||step.action==='uncheck')await element.setChecked(step.action==='check');
    if(step.action==='fill') {
      guard(typeof step.value==='string' && await element.evaluate(e=>!['password','file'].includes(e.type)));
      await element.fill(step.value);
    }
  }
  await page.waitForTimeout(650);
  state.phase='inspect';
  const info=await css(args.inspect||'body').evaluate(async element=>{
    await document.fonts.ready;
    const style = getComputedStyle(element);
    const box = e=>{
      const {x,y,width,height}=e.getBoundingClientRect();
      return {x,y,width,height};
    };
    const visible = e=>e.getClientRects().length && getComputedStyle(e).visibility!=='hidden';
    const label = e=>({tag:e.localName,role:e.getAttribute('role'),
      label:(e.getAttribute('aria-label')||e.placeholder||e.innerText||'').trim().slice(0,70),box:box(e)});
    const controls=Array.from(document.querySelectorAll('a,button,input,select,textarea,[role],h1,h2,h3'))
      .filter(visible).slice(0,60).map(label);
    const overflow=Array.from(element.querySelectorAll('*')).slice(0,2000)
      .filter(e=>e.clientWidth>0&&e.scrollWidth>e.clientWidth+2&&visible(e)).slice(0,15).map(label);
    return {clientWidth:document.documentElement.clientWidth,scrollWidth:document.documentElement.scrollWidth,
      frames:Array.from(document.querySelectorAll('iframe')).slice(0,10).map(e=>({
        title:e.title.slice(0,80),id:e.id.slice(0,80),className:e.className.slice(0,80),box:box(e)})),
      selected:label(element),style:Object.fromEntries(['display','color','backgroundColor','fontFamily',
        'fontSize','lineHeight','padding','margin','gap','overflow','gridTemplateColumns','position']
        .map(name=>[name,style[name]])),controls,overflow};
  });
  const details = {...await state.details(state,app),
    path:new URL(page.url()).pathname, viewport:page.viewportSize(),...info,
    blockedRequests:state.denied,errors:state.errors,
    ...(args.keep?{session:state.id}:{})};
  const text=JSON.stringify(details);
  if (Buffer.byteLength(text)>80000) throw Error('RESULT_LIMIT');
  const content=[{type:'text',text}];
  if(args.screenshot!==false) {
    state.phase='capture';
    const image = await capture(page,app,args);
    if (image.length>2600000) throw Error('RESULT_LIMIT');
    content.push({type:'image',mimeType:'image/png',data:image.toString('base64')});
  }
  return {content};
}

async function capture(page,app,args) {
  const viewport=page.viewportSize();
  let resized=false;
  try {
    if(args.full_page) {
      // A viewport-sized iframe hides its document overflow from fullPage.
      if(args.frame) {
        const extra=await app.locator('body').evaluate(body=>{
          let overflow=Math.max(0,document.documentElement.scrollHeight-innerHeight);
          for(const el of Array.from(body.querySelectorAll('*')).slice(0,2500)) {
            if(el.clientWidth<innerWidth/2 || el.clientHeight<innerHeight/3)continue;
            if(/^(auto|scroll)$/.test(getComputedStyle(el).overflowY))
              overflow=Math.max(overflow,el.scrollHeight-el.clientHeight);
          }
          return overflow;
        });
        if(extra>0) {
          const height=viewport.height+extra;
          if(height*viewport.width>8000000)throw Error('RESULT_LIMIT');
          await page.setViewportSize({width:viewport.width,height});
          resized=true;
        }
      }
      const size=await page.evaluate(()=>[document.documentElement.scrollWidth,document.documentElement.scrollHeight]);
      if(size[0]*size[1]>8000000)throw Error('RESULT_LIMIT');
    }
    return await page.screenshot({type:'png',animations:'disabled',timeout:6000,fullPage:!!args.full_page,
      mask:page.frames().map(frame=>frame.locator('input[type=password],input[autocomplete*=password],[data-sensitive]'))});
  } finally {
    if(resized)await page.setViewportSize(viewport);
  }
}


export async function call(name,args,meta,signal) {
  const provider=registry.get(name);
  if (!provider || !provider.validate(args)) throw Error('INVALID_ARGUMENTS');
  if (busy) throw Error('BROWSER_BUSY');
  const plan=provider.prepare(args,meta);
  const key=JSON.stringify([name,plan.scope,plan.key]);
  if (args.session && !(active?.id===args.session && active.key===key))
    throw Error('SESSION_UNAVAILABLE');
  if (!args.session && active) throw Error('BROWSER_BUSY');
  busy=true;
  clearTimeout(idle);
  const abort=()=>{void stop();};
  signal.addEventListener('abort',abort,{once:true});
  try {
    signal.throwIfAborted();
    if(!args.session) await open(plan,key,args.viewport||{width:1440,height:900},signal);
    else if(plan.target) await plan.goto(active);
    signal.throwIfAborted();
    const result=await operate(active,args);
    signal.throwIfAborted();
    if(args.keep && active) idle=setTimeout(()=>void stop(),60000);
    else await stop();
    return result;
  } catch(error) {
    if (error.name==='TimeoutError' && active && !signal.aborted) {
      const phase=active.phase || 'open';
      let code={ready:'PAGE_NOT_READY',hide:'PAGE_NOT_READY',step:'ACTION_TIMEOUT',
        inspect:'INSPECTION_TIMEOUT',capture:'CAPTURE_TIMEOUT'}[phase] || 'BROWSER_TIMEOUT';
      try {
        const frame=args.frame && active.page.locator('css='+args.frame).first();
        if(frame && !await frame.count()) code='FRAME_NOT_FOUND';
        else if(['inspect','step'].includes(phase)) {
          const target=phase==='inspect' ? args.inspect||'body' : args.steps[active.step].selector;
          const context=frame ? frame.contentFrame() : active.page;
          if(target && !await context.locator('css='+target).count()) code='ELEMENT_NOT_FOUND';
        }
      } catch { /* The context may already have closed. */ }
      error.diagnostic={code,phase,blockedRequests:active.denied,
        ...(phase==='step'?{step:active.step}:{}),missingResources:active.missingResources||[]};
    }
    await stop();
    throw error;
  } finally {
    signal.removeEventListener('abort',abort);
    busy=false;
  }
}
