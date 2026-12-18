import {createHash} from 'node:crypto';
import {readFileSync,lstatSync} from 'node:fs';
import {isAbsolute} from 'node:path';
import {BlockList,isIP} from 'node:net';
import {lookup} from 'node:dns/promises';

function ranges(list) {
  const result=new BlockList();
  for(const range of list) {
    const [ip,bits]=range.split('/');
    result.addSubnet(ip,Number(bits));
  }
  return result;
}
const privateIPs=ranges(['10.0.0.0/8','100.64.0.0/10','127.0.0.0/8','172.16.0.0/12','192.168.0.0/16']);
const reserved=ranges(['0.0.0.0/8','169.254.0.0/16','192.0.0.0/24','192.0.2.0/24',
  '192.88.99.0/24','198.18.0.0/15','198.51.100.0/24','203.0.113.0/24','224.0.0.0/4','240.0.0.0/4']);
const check=value=>{if(!value)throw Error('Invalid browser profile');};
const record=value=>value && typeof value==='object' && !Array.isArray(value);
const keys=(value,allowed)=>check(record(value)&&Object.keys(value).every(k=>allowed.includes(k)));

function readJSON(path,limit) {
  const stat=lstatSync(path);
  check(isAbsolute(path)&&stat.isFile()&&!(stat.mode&0o077)&&stat.size<=limit);
  return JSON.parse(readFileSync(path,'utf8'));
}

function parse(value) {
  let url;
  try {url=new URL(value);} catch {throw Error('INVALID_URL');}
  if(!['http:','https:'].includes(url.protocol)||url.username||url.password||
     !(isIP(url.hostname)===4 || /^[a-z0-9.-]+$/i.test(url.hostname)))
    throw Error('ORIGIN_DENIED');
  return url;
}

const custom=name=>typeof name==='string' && /^x-(?!forwarded|real-ip|http-|original-|rewrite-)[a-z0-9-]+$/.test(name);
function siteRule(input,digest,interactive) {
  const config=typeof input==='string'?{origin:input}:input;
  keys(config,['origin','address','caFile','pages','assets','forwardHeaders','readPost']);
  const {origin,address,caFile,pages,assets=[],forwardHeaders=[],readPost=[]}=config;
  const url=parse(origin);
  check(origin===url.origin);
  // Private addresses are permitted only as explicit, fixed endpoints.
  const fixed=address??(isIP(url.hostname)===4?url.hostname:null);
  if(fixed!==null)check(isIP(fixed)===4&&!reserved.check(fixed)&&(!isIP(url.hostname)||fixed===url.hostname));
  const validPath=p=>typeof p==='string'&&/^\/(?!\/)[^?#\\\s]*$/.test(p)&&new URL(p,url).pathname===p;
  if(pages!==undefined)check(Array.isArray(pages)&&pages.every(p=>typeof p==='string'&&
    p.startsWith('/')&&!p.startsWith('//')&&new URL(p,url).href===origin+p&&!p.includes('#')));
  check(Array.isArray(assets)&&assets.every(p=>validPath(p)&&p!=='/'));
  check(Array.isArray(forwardHeaders)&&forwardHeaders.every(custom));
  check(Array.isArray(readPost)&&(!interactive||!readPost.length));
  for(const rule of readPost) {
    keys(rule,['path','json','accept','headers']);
    check(validPath(rule.path));
    if(rule.headers!==undefined) {
      check(record(rule.headers)&&Object.keys(rule.headers).length&&rule.json===undefined&&
        Object.entries(rule.headers).every(([k,v])=>custom(k)&&typeof v==='string'&&v.length));
    } else check(record(rule.json)&&typeof rule.accept==='string'&&rule.accept.length<256);
  }
  let ca;
  if(caFile!==undefined) {
    check(url.protocol==='https:'&&isAbsolute(caFile));
    ca=readFileSync(caFile);
    digest.update(ca);
  }
  return {origin,fixed,ca,pages,assets,forwardHeaders,readPost};
}

function profile(name,input) {
  keys(input,['mode','sites','publicWeb','locale','storageState','methods']);
  const {mode='observe',sites=[],publicWeb=false,locale='zh-CN',storageState,methods=['GET','HEAD','POST','OPTIONS']}=input;
  const interactive=mode==='interact';
  check((interactive||mode==='observe')&&Array.isArray(sites)&&typeof publicWeb==='boolean');
  check(typeof locale==='string'&&/^[a-zA-Z0-9-]{2,40}$/.test(locale));
  check(Array.isArray(methods)&&methods.includes('GET')&&
    methods.every(m=>['GET','HEAD','POST','OPTIONS','PUT','PATCH','DELETE'].includes(m)));
  check(interactive||(!storageState&&input.methods===undefined));
  check(!publicWeb||(!interactive&&!storageState));
  const digest=createHash('sha256').update(JSON.stringify(input));
  const rules=new Map();
  for(const item of sites) {
    const rule=siteRule(item,digest,interactive);
    check(!rules.has(rule.origin));
    rules.set(rule.origin,rule);
  }
  // Public browsing and private sites must never share the same session.
  if(publicWeb)check(!rules.size);
  const state=storageState?readJSON(storageState,4*1024*1024):undefined;
  if(state)check(record(state)&&Array.isArray(state.cookies)&&Array.isArray(state.origins));
  const targets=publicWeb?['public HTTP(S)']:Array.from(rules.values(),r=>
    r.pages?r.pages.map(p=>r.origin+p).join(', ')||'(resources only)':r.origin);
  return {name,interactive,locale,methods,storageState:state,
    summary:(targets.join(', ')||'none configured')+'. Policy SHA-256: '+digest.digest('hex'),
    approve(value,document=true) {
      const url=parse(value);
      const rule=rules.get(url.origin)??(publicWeb?{assets:[],forwardHeaders:[],readPost:[]}:null);
      if(!rule || (document && rule.pages && !rule.pages.includes(url.pathname+url.search)))
        throw Error('ORIGIN_DENIED');
      return {url,rule};
    }
  };
}

export function profiles() {
  const {BROWSER_MCP_CONFIG:path,BROWSER_MCP_SITE:site,BROWSER_MCP_ORIGINS:origins}=process.env;
  if(path) {
    check(!site&&!origins);
    const config=readJSON(path,128*1024);
    keys(config,['profiles']);
    check(record(config.profiles)&&Object.keys(config.profiles).length>0);
    return Object.entries(config.profiles).map(([key,value])=>{
      check(/^[a-z][a-z0-9_]{0,49}$/.test(key));
      return profile('browser_'+key,value);
    });
  }
  const sites=(origins||'').split(',').map(s=>s.trim()).filter(Boolean).map(s=>{
    const url=parse(s);
    check(url.href===url.origin+'/'&&!isIP(url.hostname));
    return url.origin;
  });
  if(site) {
    const config=readJSON(site,32768);
    const url=parse(config.origin);
    check(url.protocol==='https:'&&url.hostname==='127.0.0.1'&&config.caFile&&config.pages?.length);
    if(sites.length)return [profile('browser_observe',{sites:[config]}),profile('browser_public',{sites})];
    sites.push(config);
  }
  return [profile('browser_observe',{sites})];
}

export async function connectionFor(url,rule) {
  const address=rule.fixed??(await lookup(url.hostname,{family:4})).address;
  if(isIP(address)!==4 || reserved.check(address) || (!rule.fixed&&privateIPs.check(address)))
    throw Error('ADDRESS_DENIED');
  const options={family:4,agent:false,lookup:(_host,_options,done)=>done(null,address,4)};
  if(url.protocol==='https:') {
    options.rejectUnauthorized=true;
    if(rule.ca)options.ca=rule.ca;
    if(!isIP(url.hostname))options.servername=url.hostname;
  }
  return options;
}
