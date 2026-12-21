import {createServer} from 'node:http';
import {chmodSync,existsSync,lstatSync,unlinkSync} from 'node:fs';
import {dirname,isAbsolute} from 'node:path';
import {add,call,hasTool,stop,tools} from './browser.mjs';
import {register} from './web.mjs';
import {registerRender} from './render.mjs';

process.umask(0o077);
register(add);
if(process.argv[2]==='--socket')registerRender(add);

const versions=['2025-11-25','2025-06-18','2025-03-26','2024-11-05'];
const maxSize=128*1024;
const pending=new Map();
const error=(id,code,message)=>({jsonrpc:'2.0',id,error:{code,message}});

async function dispatch(raw,controller,stdio=false) {
  let body;
  try {body=JSON.parse(raw);} catch {return error(null,-32700,'Parse error');}
  if(body?.jsonrpc!=='2.0'||typeof body.method!=='string')return error(null,-32600,'Invalid request');
  if(Buffer.byteLength(raw)>maxSize && !(!stdio && body.method==='tools/call' && body.params?.name==='browser_render'))
    return error(null,-32600,'Request too large');
  const {id,method,params={}}=body;
  if(id===undefined) {
    if(stdio && method==='notifications/cancelled')pending.get(params?.requestId)?.abort();
    return;
  }
  if(typeof id!=='string' && !Number.isSafeInteger(id))return error(null,-32600,'Invalid ID');
  const rpc=result=>({jsonrpc:'2.0',id,result});
  if(method==='initialize')return rpc({
    protocolVersion:versions.includes(params?.protocolVersion)?params.protocolVersion:versions[0],
    capabilities:{tools:{}},serverInfo:{name:'browser-mcp',version:'1.1.1'}
  });
  if(method==='ping')return rpc({});
  if(method==='tools/list')return rpc({tools:tools()});
  if(method!=='tools/call')return error(id,-32601,'Method not found');
  if(!hasTool(params?.name))return error(id,-32602,'Unknown tool');
  if(stdio && pending.has(id))return error(id,-32600,'Duplicate ID');
  if(stdio)pending.set(id,controller);
  const timer=setTimeout(()=>controller.abort(),35000);
  try {
    return rpc(await call(params.name,params.arguments??{},params._meta,controller.signal));
  } catch(e) {
    if(e.diagnostic && !controller.signal.aborted)
      return rpc({isError:true,content:[{type:'text',text:e.diagnostic.code}],structuredContent:e.diagnostic});
    const known=['INVALID_ARGUMENTS','BROWSER_BUSY','SESSION_UNAVAILABLE','INVALID_URL',
      'ORIGIN_DENIED','ADDRESS_DENIED','REQUEST_DENIED','NETWORK_LIMIT','FETCH_FAILED',
      'TLS_CERTIFICATE_ERROR','RESULT_LIMIT'];
    const message=known.includes(e.message)?e.message:
      (e.name==='TimeoutError'||controller.signal.aborted?'BROWSER_TIMEOUT':'BROWSER_REJECTED');
    return rpc({isError:true,content:[{type:'text',text:message}]});
  } finally {
    clearTimeout(timer);
    if(stdio)pending.delete(id);
  }
}

function listen(socket) {
  const dir=lstatSync(dirname(socket));
  if(!isAbsolute(socket)||Buffer.byteLength(socket)>106||!dir.isDirectory()||(dir.mode&0o077))
    throw Error('Use a private socket directory');
  if(existsSync(socket)){
    if(!lstatSync(socket).isSocket())throw Error('Not a socket');
    // The launcher holds the exclusive service lock.
    unlinkSync(socket);
  }
  const server=createServer(async(req,res)=>{
    function send(status,obj) {
      res.writeHead(status,{'content-type':'application/json','cache-control':'no-store'});
      res.end(obj?JSON.stringify(obj):undefined);
    }
    if(req.headers.origin || req.headers.host!=='localhost' || req.url!=='/mcp')return send(403);
    if(req.method!=='POST')return send(405);
    if(req.headers['content-type']?.split(';')[0]!=='application/json')return send(415);
    const version=req.headers['mcp-protocol-version'];
    if(version && !versions.includes(version))return send(400);
    const controller=new AbortController();
    res.once('close',()=>controller.abort());
    try {
      const chunks=[];
      let size=0;
      for await(const chunk of req) {
        size+=chunk.length;
        if(size>12*1024*1024)return send(413);
        chunks.push(chunk);
      }
      const response=await dispatch(Buffer.concat(chunks),controller);
      if(!res.destroyed)send(response?200:202,response);
    } catch {
      if(!res.headersSent)send(400);
    }
  });
  server.maxConnections=4;
  server.requestTimeout=15000;
  server.listen(socket,()=>{chmodSync(socket,0o600); console.error('browser-mcp ready');});
  return server;
}

async function stdio() {
  const output = response=>{if(response)process.stdout.write(JSON.stringify(response)+'\n');};
  let buffer='';
  const work=new Set();
  process.stdin.setEncoding('utf8');
  for await(const chunk of process.stdin) {
    buffer+=chunk;
    let end;
    while((end=buffer.indexOf('\n'))>=0) {
      const line=buffer.slice(0,end).trim();
      buffer=buffer.slice(end+1);
      if(!line)continue;
      if(Buffer.byteLength(line)>maxSize)throw Error('Request too large');
      const task=dispatch(line,new AbortController(),true).then(output);
      work.add(task);
      task.finally(()=>work.delete(task));
    }
    if(Buffer.byteLength(buffer)>maxSize)throw Error('Request too large');
  }
  await Promise.all(work);
  await stop();
}

let server;
async function shutdown() {
  server?.close();
  for(const controller of pending.values())controller.abort();
  await stop();
  process.exit(0);
}
process.on('SIGTERM',shutdown);
process.on('SIGINT',shutdown);
if(process.argv[2]==='--socket')server=listen(process.env.BROWSER_MCP_SOCKET);
else if(!process.argv[2]||process.argv[2]==='--stdio')await stdio();
else throw Error('Expected --stdio or --socket');
