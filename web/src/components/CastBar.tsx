import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import type { CastSession } from "../api";
import { APP } from "../appConfig";
import type { CastingController } from "../hooks/useCasting";

/** "電腦已預先緩衝 2 分 40 秒 · 1080p" */
function castDetail(status: CastSession | null) {
  if (!status) return "";
  const parts: string[] = [];
  const ahead = Math.round(status.buffer_ahead || 0);
  if (ahead >= 5) parts.push(`電腦已預先緩衝 ${ahead >= 60 ? `${Math.floor(ahead / 60)} 分 ${ahead % 60} 秒` : `${ahead} 秒`}`);
  if (status.quality_label) parts.push(status.quality_label);
  return parts.join(" · ");
}

export function CastBar({ controller, currentEpisode, currentTitle, compact }: { controller: CastingController; currentEpisode?: string; currentTitle?: string; compact?: boolean }) {
  const { devices, selected, setSelected, busy, active, status, msg, uncertain, canControl,
    scan, play, control, returnToLocal } = controller;
  const device = devices.find((d) => d.uuid === selected);
  const nestHub = /nest hub|google home hub/i.test(device?.model || "");
  const [mac, setMac] = useState("");
  useEffect(() => setMac(device?.mac || ""), [device?.uuid, device?.mac]);
  const kaohsiung = APP.features.kaohsiung ? <p><label><input type="checkbox" checked={controller.inKaohsiung} disabled={busy || !!active}
    onChange={(e) => void controller.setInKaohsiung(e.target.checked)} /> 我在高雄</label>
    <span className="muted"> · 勾選後顯示高雄 Philips 電視</span></p> : null;
  const playButton = <button className="btn" type="button" disabled={busy || !controller.canPlay || !device || (device.online === false && device.kind !== "chromecast")} onClick={() => void play()}>
    {busy ? "處理中…" : active ? "重新投放" : "投放到電視"}
  </button>;
  const wakeButton = device?.online === false && device.kind === "dlna" && !device.manual_power_on ? <button className="btn" disabled={busy || !controller.canPlay || !device.can_wake} onClick={() => void play(true)}>嘗試喚醒並投放</button> : null;
  const targetSelect = <select className="field cast-target" aria-label="投放電視" value={selected} disabled={busy || !!active} onChange={(e) => setSelected(e.target.value)}>
    {!devices.some((d) => d.uuid === selected) ? <option value={selected}>{selected ? "已選電視離線" : APP.cast.pick}</option> : null}
    {devices.map((d) => <option key={d.uuid} value={d.uuid}>{d.location === "kaohsiung" ? "高雄 · " : ""}{d.name}{d.online === false ? "（離線）" : ""} · {d.kind === "dlna" ? APP.cast.dlna : "Chromecast"}</option>)}
  </select>;
  const sessionButtons = active ? <>
    <button className="btn alt" type="button" disabled={!canControl} onClick={() => void control(status?.paused ? "resume" : "pause")}>
      {status?.paused ? "電視續播" : "電視暫停"}
    </button>
    <button className="btn alt" type="button" disabled={!active.session_id || status?.pending_action === "stop"} onClick={() => void control("stop")}>停止投放</button>
    {status?.phase === "error" ? <button className="btn alt" disabled={busy} onClick={() => void controller.retry()}>重試這一集</button> : null}
    {/* The same as stopping and casting again: the TV starts afresh from where it is. */}
    {status?.phase !== "error" && (status?.playing || status?.paused) ? <button className="btn alt" type="button" disabled={!canControl} title="聲音和畫面對不上時，讓電視從目前進度重新載入" onClick={() => void controller.retry()}>重新同步聲音</button> : null}
    {status?.quality === "720p" ? <button className="btn alt" type="button" disabled={busy} onClick={() => void controller.restoreQuality()}>恢復原畫質</button> : null}
    {uncertain || status?.idle || status?.phase === "stopped" || status?.phase === "ended" ? <button className="btn alt" type="button" disabled={busy} onClick={() => void returnToLocal()}>我已用遙控器停止，回本機</button> : null}
  </> : null;
  const manualNote = device?.manual_power_on ? <p className="muted">這台電視需手動開機。請先用遙控器開機，再按「掃描電視」後投放。</p> : null;
  const chromecastHelp = <p className="muted">投放時會自動確認連線並啟動 Chromecast／Nest Hub；裝置需接通電源並連上同一個 Wi-Fi。電視自動開機需啟用 HDMI-CEC。</p>;
  const nestHubNote = nestHub ? <p className="muted">Nest Hub 使用 720p 串流（高畫質自動轉檔）。</p> : null;
  const wakeHelp = <>
    <p>已記住 MAC 不代表電視支援待機喚醒。若嘗試後未回應，請先用遙控器開機，再按「掃描電視」。電視需支援並開啟網路待機；LG 需開啟「行動裝置開啟電視／透過 Wi-Fi 開啟電視」。首次請開機掃描；若無法自動記錄，填入電視目前使用的網路 MAC 位址。</p>
    <input className="field" aria-label="電視 MAC 位址" value={mac} maxLength={17} placeholder="10:20:30:40:50:60" onChange={(e) => setMac(e.target.value)} />
    <button className="btn alt" disabled={busy} onClick={() => void controller.saveMac(mac)}>儲存 MAC</button>
  </>;
  const statusLine = <p className="cast-status" role="status">{msg || "選擇電視後即可投放"}{active && status && !busy ? ` · ${status.buffering ? "緩衝中" : status.paused ? "已暫停" : status.playing ? "播放中" : "已停止"}${castDetail(status) ? ` · ${castDetail(status)}` : ""}` : ""}{!devices.length && !busy ? <> · <Link to="/settings">投放設定</Link></> : null}</p>;

  if (compact) {
    // Beside or under the picture: the title lives in the side column, and the two help texts share one disclosure.
    const wakeable = device?.kind === "dlna" && !device.manual_power_on;
    return (
      <div className="cast-bar compact" aria-label="電視投放控制">
        {kaohsiung}
        <div className="cast-actions">
          {playButton}
          {wakeButton}
          {targetSelect}
          <button className="btn alt" type="button" aria-label="掃描電視" title="掃描電視" disabled={busy} onClick={() => void scan()}>掃描</button>
        </div>
        {active ? <div className="cast-actions cast-session">{sessionButtons}</div> : null}
        {manualNote}
        {nestHubNote}
        {device?.kind === "chromecast" || wakeable ? <details className="cast-help"><summary>{wakeable ? "電視喚醒設定" : "投放說明"}</summary>
          {wakeable ? wakeHelp : chromecastHelp}</details> : null}
        {statusLine}
      </div>
    );
  }

  return (
    <div className="cast-bar" aria-label="電視投放控制">
      {kaohsiung}
      <div className="cast-actions">
        {playButton}
        {wakeButton}
        {targetSelect}
        <button className="btn alt" type="button" disabled={busy} onClick={() => void scan()}>掃描電視</button>
        {sessionButtons}
        {currentTitle ? <span className="cast-current-title" title={currentTitle} aria-live="polite" style={{ flex: "1 1 180px", minWidth: 0, overflowWrap: "anywhere", fontWeight: 600, lineHeight: 1.4 }}>{currentTitle}</span> : null}
        {currentEpisode ? <span className="cast-current-episode" aria-live="polite">目前播放：{currentEpisode}</span> : null}
      </div>
      {manualNote}
      {device?.kind === "chromecast" ? <details><summary>投放說明</summary>{chromecastHelp}</details> : null}
      {nestHubNote}
      {device?.kind === "dlna" && !device.manual_power_on ? <details><summary>電視喚醒設定</summary>{wakeHelp}</details> : null}
      {statusLine}
    </div>
  );
}
