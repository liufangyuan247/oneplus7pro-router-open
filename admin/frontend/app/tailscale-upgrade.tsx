"use client";

import {useCallback, useEffect, useRef, useState} from "react";

type Policy = {enabled: boolean; hour: number};
type Task = {
  id?: string; phase: string; running: boolean; ok?: boolean; version?: string;
  fromVersion?: string; targetVersion?: string; message?: string; error?: string;
  downloadedBytes?: number; totalBytes?: number; hasBackup: boolean; backupVersion?: string;
  policy: Policy;
};
type Props = {service?: {currentVersion?: string; latestVersion?: string; upgradable?: boolean}; onUpdated: () => void; demo?: boolean; standalone?: boolean};
const endpoint = "/api/services/tailscale-upgrade";
const phases: Record<string,string> = {QUEUED:"排队",CHECKING:"检查版本",DOWNLOADING:"下载",PREFLIGHT:"校验程序",BACKING_UP:"备份",INSTALLING:"安装",RECONNECTING:"重新连接",VERIFYING:"验证连接与路由",SUCCEEDED:"已完成",UP_TO_DATE:"无需更新",ROLLED_BACK:"已回滚",RECOVERED:"已恢复，等待验证",FAILED:"未完成",DEFERRED:"已顺延",VALIDATED:"校验通过",IDLE:"就绪"};

// AbortSignal.timeout is unavailable on the router's older Android browsers.
async function request(url: string, init: RequestInit = {}) {
  const controller = new AbortController();
  const timer = setTimeout(()=>controller.abort(),15000);
  try {
    const response = await fetch(url,{...init,signal:controller.signal});
    return {response,data:await response.json()};
  } finally {clearTimeout(timer);}
}

export function TailscaleUpgrade({service,onUpdated,demo,standalone}: Props) {
  const [task,setTask] = useState<Task|null>(null);
  const [policy,setPolicy] = useState<Policy>({enabled:false,hour:4});
  const [error,setError] = useState("");
  const [busy,setBusy] = useState(false);
  const [saving,setSaving] = useState(false);
  const [reconnecting,setReconnecting] = useState(false);
  const dirty = useRef(false), mounted = useRef(true), lastFinished = useRef(""), active = useRef(false);
  const updated = useRef(onUpdated);
  useEffect(() => { updated.current = onUpdated; }, [onUpdated]);
  const reload = useCallback(async () => {
    if (demo) return;
    try {
      const {response,data} = await request(endpoint,{cache:"no-store"});
      if (!response.ok) throw Error(data.error || "无法查询升级任务");
      if (!mounted.current) return;
      setTask(data); setReconnecting(false);active.current=data.running;
      if (!dirty.current) setPolicy(data.policy);
      if (data.id && !data.running && data.id !== lastFinished.current) {
        lastFinished.current = data.id; updated.current();
      }
    } catch {
      if (!mounted.current) return;
      setReconnecting(true);
      active.current=true;
    }
  },[demo]);
  useEffect(() => {
    mounted.current=true;
    let stopped=false,timer:ReturnType<typeof setTimeout>;
    const poll=async()=>{await reload();if(!stopped)timer=setTimeout(poll,active.current?3000:30000);};
    void poll();
    return ()=>{mounted.current=false;stopped=true;clearTimeout(timer);};
  },[reload,task?.running]);

  const start = async (rollback=false) => {
    setError("");setBusy(true);active.current=true;
    setTask(old=>({...old,policy:old?.policy||policy,hasBackup:old?.hasBackup||false,running:true,phase:"QUEUED",message:"正在提交后台任务"}));
    try {
      const {response,data}=await request(rollback?"/api/services/rollback":"/api/services/upgrade",{
        method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({service:"tailscale"})});
      if(!response.ok||!data.ok)throw Error(data.error||"无法启动升级任务");
      if(mounted.current)setTask(data.task);
    } catch(err) {
      if(mounted.current) {
        if(err instanceof Error && !["AbortError","TypeError"].includes(err.name))setError(err.message);
        else setReconnecting(true);
      }
    } finally {
      if(mounted.current)setBusy(false);
      await reload();
    }
  };
  const save = async () => {
    setSaving(true);setError("");
    try {
      const {response,data}=await request(endpoint,{method:"PUT",headers:{"Content-Type":"application/json"},body:JSON.stringify(policy)});
      if(!response.ok)throw Error(data.error||"保存失败");
      dirty.current=false;setTask(data);setPolicy(data.policy);
    } catch(err) { setError(err instanceof Error?err.message:"保存失败"); }
    finally {setSaving(false);}
  };
  const running=busy||Boolean(task?.running);
  return <div className={`tailscale-upgrade${standalone?" panel standalone":""}`}>
    <div style={{display:"flex",gap:8,alignItems:"center",flexWrap:"wrap"}}>
      {service?.upgradable && <button type="button" disabled={demo||running} className="service-upgrade-btn" onClick={()=>void start()}>
        {running?"升级任务进行中":"一键升级至 "+service.latestVersion}
      </button>}
      {task?.hasBackup && <button type="button" disabled={demo||running} onClick={()=>{
        if(confirm(`恢复 Tailscale ${task.backupVersion} 及对应登录与路由状态？远程连接会短暂重连。`))void start(true);
      }}>回滚至 v{task.backupVersion}</button>}
      {service?.upgradable && <small>下载时保持在线，安装时远程连接会短暂重连。</small>}
    </div>
    {(task?.running||reconnecting) && <p role="status">
      {reconnecting?"连接暂时不可用，正在重新查询后台任务；升级不会随网页断开而停止。":`${phases[task?.phase||""]||task?.phase} · ${task?.message||""}`}
      {task?.phase==="DOWNLOADING"&&Boolean(task.downloadedBytes)&&<span> · {Math.round((task.downloadedBytes||0)/1024**2)} / {task.totalBytes?Math.round(task.totalBytes/1024**2):"—"} MiB</span>}
    </p>}
    {task && ["FAILED","ROLLED_BACK","RECOVERED","DEFERRED"].includes(task.phase) && <p role="status">{task.message}{task.error?`：${task.error}`:""}</p>}
    {error && <p role="alert" style={{color:"#b93838"}}>{error}</p>}
    <details style={{marginTop:10}}><summary>自动安装与维护记录</summary>
      <div style={{display:"flex",alignItems:"center",gap:10,flexWrap:"wrap",marginTop:12}}>
        <label><input type="checkbox" checked={policy.enabled} disabled={demo||saving} onChange={e=>{dirty.current=true;setPolicy({...policy,enabled:e.target.checked});}}/> 自动安装稳定版</label>
        <label>维护时刻（北京时间） <select value={policy.hour} disabled={demo||saving} onChange={e=>{dirty.current=true;setPolicy({...policy,hour:Number(e.target.value)});}}>
          {Array.from({length:24},(_,hour)=><option key={hour} value={hour}>{String(hour).padStart(2,"0")}:00–{String(hour).padStart(2,"0")}:59</option>)}
        </select></label>
        <button type="button" onClick={()=>void save()} disabled={demo||saving}>{saving?"保存中…":"保存设置"}</button>
      </div>
      <p>每小时检查；稳定版发布满 24 小时后才自动安装。有远程管理连接或传输时顺延，失败版本暂停自动重试。</p>
      {task?.id && <p>最近任务：{phases[task.phase]||task.phase}{task.targetVersion?` · v${task.targetVersion}`:""}{!task.running&&task.message?` · ${task.message}`:""}</p>}
    </details>
  </div>;
}
