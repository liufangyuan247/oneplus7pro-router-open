"use client";

import { useEffect, useState } from "react";

type Relay = { enabled: boolean; path: string; url?: string; name: string; cached: boolean };

async function copyText(text: string) {
  if (window.isSecureContext && navigator.clipboard?.writeText) {
    try { await navigator.clipboard.writeText(text); return; } catch { /* LAN fallback */ }
  }
  const input = document.createElement("textarea");
  input.value = text;
  input.style.position = "fixed";
  input.style.opacity = "0";
  document.body.appendChild(input);
  input.select();
  const copied = document.execCommand("copy");
  input.remove();
  if (!copied) throw new Error("请选中下方地址手动复制");
}

export function SubscriptionRelay({ id, name, onClose, onChanged }: {
  id: string; name: string; onClose: () => void; onChanged: () => void;
}) {
  const pool = id === "pool";
  const [relay, setRelay] = useState<Relay | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [origin, setOrigin] = useState("");
  const [qrVersion, setQRVersion] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    fetch(`/api/mihomo/subscriptions/relay?id=${encodeURIComponent(id)}`, { cache: "no-store", signal: controller.signal })
      .then(async (response) => {
        const body = await response.json();
        if (!response.ok) throw new Error(body.error || "无法读取中转设置");
        setOrigin(window.location.origin);
        setRelay(body);
      }).catch((cause) => { if (!controller.signal.aborted) setError(cause instanceof Error ? cause.message : "无法读取中转设置"); });
    return () => controller.abort();
  }, [id]);
  useEffect(() => {
    const escape = (event: KeyboardEvent) => { if (event.key === "Escape" && !busy) onClose(); };
    document.addEventListener("keydown", escape);
    return () => document.removeEventListener("keydown", escape);
  }, [busy, onClose]);

  const action = async (value: "enable" | "disable" | "rotate") => {
    if (value === "rotate" && !window.confirm("重新生成后，旧地址和二维码立即失效，已导入的设备需要重新添加。继续吗？")) return;
    setBusy(true); setError(""); setMessage("");
    try {
      const response = await fetch("/api/mihomo/subscriptions/relay", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ id, action: value }),
      });
      const body = await response.json();
      if (!response.ok) throw new Error(body.error || "保存中转设置失败");
      setRelay(body); setQRVersion((previous) => previous + 1); onChanged();
      setMessage(value === "disable" ? "中转已关闭，旧地址已失效" : value === "rotate" ? "已生成新地址，请重新添加到其他设备" : pool ? "统一中转已开启，原分源中转地址已替换" : "已开启中转，没有请求原始订阅链接");
    } catch (cause) { setError(cause instanceof Error ? cause.message : "保存中转设置失败"); }
    finally { setBusy(false); }
  };
  const url = relay?.path ? relay.url || origin + relay.path : "";
  const qr = `/api/mihomo/subscriptions/relay?id=${encodeURIComponent(id)}&qr=1&scheme=${origin.startsWith("https:") ? "https" : "http"}&v=${qrVersion}`;

  return (
    <div className="modal-backdrop" onClick={() => { if (!busy) onClose(); }}>
      <section className="log-modal subscription-relay-modal" role="dialog" aria-modal="true" aria-labelledby="subscription-relay-title" onClick={(event) => event.stopPropagation()}>
        <header>
          <div><strong id="subscription-relay-title">{pool ? "统一订阅中转" : `${name} · 订阅中转`}</strong><p className="modal-header-desc">给 FlClash / Mihomo / Clash Verge 设备使用</p></div>
          <button type="button" disabled={busy} onClick={onClose}>关闭</button>
        </header>
        <div className="subscription-relay-content">
          <p className="subscription-relay-note">{pool
            ? "一个地址包含已加入总池的全部节点、家庭 / ChatGPT / Antigravity 分组，以及你自己的分流规则和 DNS。Gemini 与 Google AI 使用 Antigravity 分组。新设备初始选择跟随路由器，导入后可独立切换节点；订阅名称为「统一节点池（中转）」。"
            : `直接返回路由器保存的原始订阅文件，完整保留节点、分组、规则和 DNS；订阅名称为「${name}（中转）」。`}
            中转读取本地缓存，不访问原始订阅链接，也不占用机场链接的拉取次数。</p>
          {error && <p className="subscription-node-error" role="alert">{error}</p>}
          {message && <p className="subscription-relay-message" role="status">{message}</p>}
          {!relay && !error && <p>正在读取中转设置…</p>}
          {relay?.enabled ? <>
            {!relay.cached && <p className="subscription-node-error">当前{pool ? "总池或本地分流配置" : "节点缓存"}不可用，其他设备暂时无法拉取；中转不会自动请求原始订阅。</p>}
            <div className="subscription-relay-share">
              {/* QR is generated on this router; no subscription URL goes to a third party. */}
              {/* eslint-disable-next-line @next/next/no-img-element */}
              <img className="subscription-relay-qr" src={qr} alt={`${name}的订阅地址二维码`} width={256} height={256} onError={() => setError("二维码加载失败，可复制下方地址添加")} />
              <div className="subscription-relay-instructions">
                <h3>扫码或复制地址添加</h3>
                <p>在客户端的「订阅 / 配置」中新增远程订阅，粘贴下方 URL；支持扫码导入的客户端可直接扫描二维码。</p>
                {pool && <p>使用「规则」模式，并保留订阅自带的分组和规则。FlClash 若启用了覆写，请检查规则是否被替换；使用内置 Tailscale 时，将你自己的内网规则放在订阅规则之前。</p>}
                <p>设备需能访问当前路由器地址。外出使用时，请先通过 Tailscale 连接路由器，再用 Tailscale 地址打开此页面复制订阅。</p>
              </div>
            </div>
            <label className="subscription-field"><span className="subscription-field-label">订阅地址</span><input className="subscription-relay-url" value={url} readOnly onFocus={(event) => event.target.select()} aria-label="中转订阅地址" /></label>
            <div className="subscription-relay-actions">
              <button type="button" className="btn-primary" onClick={async () => { try { await copyText(url); setMessage("订阅地址已复制"); } catch (cause) { setError(cause instanceof Error ? cause.message : "复制失败"); } }}>复制订阅 URL</button>
              <button type="button" disabled={busy} onClick={() => action("rotate")}>重新生成地址</button>
              <button type="button" className="danger-quiet" disabled={busy} onClick={() => action("disable")}>关闭中转</button>
            </div>
            <p className="safe-note">持有此地址即可读取节点，请只给自己的设备使用。{pool
              ? "加入或移出总池、更新节点及修改分流策略后，其他设备刷新此订阅即可获取新内容，地址保持不变。各来源仍独立管理更新周期；未加入总池的来源不会导出。"
              : "修改原始地址或更新失败时，中转继续提供最后一次保存的完整订阅；成功更新后自动提供新内容，地址保持不变。中转本身不会更新机场订阅。"}</p>
          </> : relay && <>
            <p>{relay.cached ? pool ? "当前总池及分流配置已就绪，开启后统一替换原来的分源中转地址。" : "当前已有节点缓存，开启后即可供其他设备订阅。" : "当前没有可用的本地配置，请先更新已加入总池的订阅。"}</p>
            <button type="button" className="btn-primary" disabled={busy || !relay.cached} onClick={() => action("enable")}>{busy ? "正在开启…" : "开启订阅中转"}</button>
          </>}
        </div>
      </section>
    </div>
  );
}
