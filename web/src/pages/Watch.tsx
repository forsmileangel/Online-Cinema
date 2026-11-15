import { useCallback, useEffect, useRef, useState } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { MissingEpisodes } from "../components/MissingEpisodes";
import { OfflinePanel, notifyOfflinePlayback } from "../components/Offline";
import { NextEpisodeBuffer } from "../components/NextEpisodeBuffer";
import { CastBar } from "../components/CastBar";
import { Player } from "../components/Player";
import { PosterRow } from "../components/PosterRow";
import { api } from "../api";
import { useCasting } from "../hooks/useCasting";
import { usePlaybackRecovery } from "../hooks/usePlaybackRecovery";
import { APP, storageKey } from "../appConfig";
import { useSource, useZh, withSrc } from "../source";
import type { Episode, VideoDetail } from "../types";

function looksJp(s: string) {
  return /[\u3040-\u30ff]/.test(s);
}

function mergeEpisodes(prev: VideoDetail, next: VideoDetail): VideoDetail {
  const incoming = new Map((next.episodes || []).filter((e) => e.playlist).map((e) => [e.id, e.playlist]));
  const episodes = (prev.episodes || []).map((e) =>
    incoming.has(e.id) ? { ...e, playlist: incoming.get(e.id) || e.playlist } : e,
  );
  const extras = (next.episodes || []).filter((e) => !episodes.some((x) => x.id === e.id));
  return {
    ...prev,
    episodes: [...episodes, ...extras],
    playlist: next.playlist || prev.playlist,
  };
}

// Standard "第N集" titles show only N so several episodes fit on each rail row;
// any other title (lines, named episodes) keeps its full text on a row of its own.
function epLabel(title: string) {
  return /^第\s*(\d{1,4})\s*集$/.exec(title.trim())?.[1] ?? title;
}

function epKey(source: string, id: string) {
  return storageKey(`ep.${source}.${id}`);
}

const AUTO_KEY = storageKey("autoplay.next");

function loadAutoplay() {
  try {
    const v = localStorage.getItem(AUTO_KEY);
    if (v === "0") return false;
    if (v === "1") return true;
  } catch {
    /* ignore */
  }
  return true;
}

function saveAutoplay(on: boolean) {
  try {
    localStorage.setItem(AUTO_KEY, on ? "1" : "0");
  } catch {
    /* ignore */
  }
}

function FavUnderFs({ on, onClick }: { on: boolean; onClick: () => void }) {
  return (
    <div className="fs-col fav-idle">
      <button type="button" disabled>
        全螢幕
      </button>
      <button
        type="button"
        className={on ? "on" : ""}
        data-tv="1"
        aria-pressed={on}
        aria-label={on ? "取消收藏" : "收藏"}
        onClick={onClick}
      >
        {on ? "已收藏" : "收藏"}
      </button>
    </div>
  );
}

export function Watch() {
  const { prefix, showOriginal, tv } = useSource();
  const { zhMap, queueZh } = useZh();
  const { id = "", source: sourceParam } = useParams();
  const [searchParams] = useSearchParams();
  const requestedEpisode = searchParams.get("ep") || undefined;
  const source = sourceParam && sourceParam !== "watch" ? sourceParam : APP.defaultSource;
  // A source whose listings are English: titles come from the batch translation, with a toggle.
  const translated = !!APP.translateSource && source === APP.translateSource;
  const [data, setData] = useState<VideoDetail | null>(null);
  const [err, setErr] = useState("");
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [zhTitle, setZhTitle] = useState("");
  const [zhDesc, setZhDesc] = useState("");
  const [zhNames, setZhNames] = useState<string[]>([]);
  const [showOrig, setShowOrig] = useState(false);
  const [translating, setTranslating] = useState(false);
  const [returnPosition, setReturnPosition] = useState<number>();
  const [epId, setEpId] = useState("");
  const [epTouched, setEpTouched] = useState(false);
  const [resumeEp, setResumeEp] = useState("");
  const [episodeError, setEpisodeError] = useState("");
  const [resolveAttempt, setResolveAttempt] = useState(0);
  const [retryResume, setRetryResume] = useState<{ episode: string; position: number; paused: boolean } | null>(null);
  const recoveryProgress = useRef<(position: number) => void>(() => {});
  const [autoplay, setAutoplay] = useState(loadAutoplay);
  const posRef = useRef(0);
  const lastSent = useRef(0);
  // The latest point the player reported, and what was last written, so pause/leave can save at once.
  const progress = useRef({ pos: 0, dur: 0 });
  const lastSaved = useRef(-1);
  const [notice, setNotice] = useState("");
  const epRailRef = useRef<HTMLDivElement>(null);
  const endLock = useRef("");
  const autoplayRef = useRef(autoplay);
  autoplayRef.current = autoplay;

  useEffect(() => {
    setData(null);
    setErr("");
    setEpisodeError("");
    setRetryResume(null);
    setZhTitle("");
    setZhDesc("");
    setZhNames([]);
    setShowOrig(false);
    setReturnPosition(undefined);
    setEpId("");
    setEpTouched(false);
    setResumeEp("");
    setNotice("");
    posRef.current = 0;
    lastSent.current = 0;
    progress.current = { pos: 0, dur: 0 };
    lastSaved.current = -1;
    endLock.current = "";
    const controller = new AbortController();
    api
      .video(id, source, controller.signal, requestedEpisode)
      .then((next) => { if (!controller.signal.aborted) { posRef.current = next.position_sec || 0; setData(next); } })
      .catch((e: Error) => { if (!controller.signal.aborted) setErr(e.message); });
    return () => controller.abort();
  }, [id, source, requestedEpisode, loadAttempt]);

  useEffect(() => {
    if (!data) return;
    const blob = `${data.title} ${data.original_title || ""} ${data.description || ""}`;
    const auto = translated || data.needs_translate || looksJp(blob);
    if (!auto) return;
    const names = [
      ...data.actresses.map((t) => t.name),
      ...data.genres.map((t) => t.name),
      ...(data.maker ? [data.maker.name] : []),
    ];
    setTranslating(true);
    const origTitle = data.original_title || data.title;
    if (translated) queueZh(origTitle);
    api
      .translate({
        title: origTitle,
        description: data.description || "",
        names,
      })
      .then((t) => {
        setZhTitle(t.title && t.title !== origTitle ? t.title : "");
        setZhDesc(t.description && t.description !== data.description ? t.description : "");
        setZhNames(t.names || []);
      })
      .catch(() => {})
      .finally(() => setTranslating(false));
  }, [data?.id, source]);

  useEffect(() => {
    if (!data) return;
    const ids = (data.episodes || []).map((e) => e.id);
    if (!ids.length) {
      setEpId("");
      return;
    }
    let saved = "";
    try {
      saved = localStorage.getItem(epKey(source, data.id)) || "";
    } catch {
      /* ignore */
    }
    const pick = data.resolved_episode_id && ids.includes(data.resolved_episode_id) ? data.resolved_episode_id : data.episode_id && ids.includes(data.episode_id) ? data.episode_id : ids.includes(saved) ? saved : ids[0];
    setResumeEp((cur) => cur || pick);
    setEpId((cur) => (ids.includes(cur) ? cur : pick));
  }, [data, source]);

  useEffect(() => {
    if (!data || !epId) return;
    const ids = (data.episodes || []).map((e) => e.id);
    const want = [epId];
    if (autoplay) {
      const i = ids.indexOf(epId);
      if (i >= 0 && i + 1 < ids.length) want.push(ids[i + 1]);
    }
    const missing = want.filter((eid) => {
      const ep = (data.episodes || []).find((e) => e.id === eid);
      return ep && !ep.playlist;
    });
    if (!missing.length) return;
    const controller = new AbortController();
    for (const eid of missing) {
      void api.video(id, source, controller.signal, eid).then((next) => {
        if (controller.signal.aborted) return;
        if (!(next.episodes || []).some((e) => e.id === eid && e.playlist)) throw new Error("這一集尚無可播放的來源");
        setData((prev) => prev ? mergeEpisodes(prev, next) : prev);
        if (eid === epId) setEpisodeError("");
      }).catch((e) => {
        if (!controller.signal.aborted && eid === epId) setEpisodeError(e instanceof Error ? e.message : "解析失敗，請重試");
      });
    }
    return () => controller.abort();
  }, [epId, id, source, autoplay, resolveAttempt]);

  const save = useCallback(
    (pos: number, dur: number, keepalive = false) => {
      if (!data || dur < 1) return;
      lastSent.current = Date.now();
      lastSaved.current = pos;
      void api.saveHistory({
        id: data.id,
        title: data.title,
        cover: data.cover,
        position_sec: pos,
        duration_sec: dur,
        source: data.source || source,
        episode_id: epId || undefined,
      }, keepalive).catch(() => {});
    },
    [data, source, epId],
  );

  const onProgress = useCallback(
    (pos: number, dur: number) => {
      posRef.current = pos;
      recoveryProgress.current(pos);
      if (dur > 1 && pos < dur - 1) endLock.current = "";
      if (dur >= 1) progress.current = { pos, dur };
      if (Date.now() - lastSent.current < 5000) return;
      save(pos, dur);
    },
    [save],
  );

  // Pausing, finishing, leaving the page or closing the tab writes the position at once instead of
  // up to five seconds later. keepalive lets the request finish after the page is gone.
  const flush = useCallback((keepalive = false) => {
    const { pos, dur } = progress.current;
    if (dur < 1 || pos === lastSaved.current) return;
    save(pos, dur, keepalive);
  }, [save]);
  const flushRef = useRef(flush);
  flushRef.current = flush;
  useEffect(() => {
    const now = () => flushRef.current(false);
    const gone = () => flushRef.current(true);
    const hidden = () => { if (document.visibilityState === "hidden") flushRef.current(true); };
    // Media events do not bubble; capturing at the document still sees the video's.
    document.addEventListener("pause", now, true);
    document.addEventListener("ended", now, true);
    window.addEventListener("pagehide", gone);
    document.addEventListener("visibilitychange", hidden);
    return () => {
      document.removeEventListener("pause", now, true);
      document.removeEventListener("ended", now, true);
      window.removeEventListener("pagehide", gone);
      document.removeEventListener("visibilitychange", hidden);
      flushRef.current(true);
    };
  }, [id, source]);

  const origMode = translated ? showOriginal : showOrig;
  const origTitle = data?.original_title || data?.title || "";
  const hasZh = Boolean(zhTitle || zhDesc || zhNames.some((n) => n) || zhMap[origTitle]);
  const title = origMode ? origTitle : zhTitle || zhMap[origTitle] || origTitle;
  const desc = origMode ? data?.description : zhDesc || data?.description;
  function zhName(i: number, orig: string) {
    const n = zhNames[i];
    return !origMode && n && n !== orig ? n : orig;
  }
  const episodes: Episode[] = data?.episodes || [];
  let savedEp = "";
  try {
    savedEp = data ? localStorage.getItem(epKey(source, data.id)) || "" : "";
  } catch {
    /* ignore */
  }
  const epIds = episodes.map((e) => e.id);
  const activeEp = epIds.includes(epId) ? epId : data?.resolved_episode_id && epIds.includes(data.resolved_episode_id) ? data.resolved_episode_id : data?.episode_id && epIds.includes(data.episode_id) ? data.episode_id : epIds.includes(savedEp) ? savedEp : epIds[0] || "";
  const currentEp = episodes.find((e) => e.id === activeEp);
  const playlist = currentEp?.playlist || (!episodes.length ? data?.playlist || "" : "");
  const resume = data?.episode_id || resumeEp;
  const startAt = retryResume?.episode === activeEp ? retryResume.position : episodes.length
    ? (!epTouched && data?.episode_id && activeEp === resume ? data?.position_sec || 0 : 0)
    : data?.position_sec || 0;
  const castTitle = activeEp && episodes.length > 1 ? `${title} ${currentEp?.title || activeEp}` : title;
  const cast = useCasting({
    identity: `${source}:${id}`,
    context: { cover: data?.cover || "", source, video_id: id, episode_id: activeEp, autoplay_next: autoplay },
    playlist: data?.id === id && data.source === source ? playlist : "",
    title: castTitle,
    getPosition: () => posRef.current,
    onEpisode: (episode, remotePlaylist, nextAutoplay) => {
      if (episode) setEpId(episode);
      setAutoplay(nextAutoplay);
      setData((prev) => {
        if (!prev || !episode || !remotePlaylist || prev.episodes?.find((e) => e.id === episode)?.playlist === remotePlaylist) return prev;
        return { ...prev, episodes: prev.episodes?.map((e) => e.id === episode ? { ...e, playlist: remotePlaylist } : e) };
      });
    },
    onReturn: setReturnPosition,
  });

  const recovery = usePlaybackRecovery(`${source}:${id}:${activeEp}`, !cast.active && !cast.restoring,
    async ({ position, paused }, signal) => {
      const next = await api.video(id, source, signal, activeEp || undefined);
      if (signal.aborted) return;
      if (episodes.length && !(next.episodes || []).some(e => e.id === activeEp && e.playlist)) {
        throw Object.assign(new Error("這一集尚無可播放的來源"), { status: 404 });
      }
      if (!episodes.length && !next.playlist) throw Object.assign(new Error("目前沒有可播放的來源"), { status: 404 });
      setRetryResume({ episode: activeEp, position, paused });
      setData(prev => prev ? mergeEpisodes(prev, next) : next);
      setEpisodeError("");
      setResolveAttempt(n => n + 1);
    });
  recoveryProgress.current = recovery.progress;

  useEffect(() => {
    const root = epRailRef.current;
    const on = root?.querySelector<HTMLElement>(".chip.on");
    if (!root || !on) return;
    const reveal = () => {
      const r = on.getBoundingClientRect();
      const b = root.getBoundingClientRect();
      root.scrollTop += r.top + r.height / 2 - b.top - b.height / 2;
    };
    reveal();
    const observer = new ResizeObserver(reveal);
    observer.observe(root);
    return () => observer.disconnect();
  }, [activeEp, episodes.length]);

  const downloaded = useCallback((items: { episode: string; url: string }[]) => {
    setData(prev => {
      if (!prev) return prev;
      const updates = items.filter(item => item.episode !== activeEp && prev.episodes?.some(ep => ep.id === item.episode && ep.playlist !== item.url));
      if (!updates.length) return prev;
      return { ...prev, episodes: prev.episodes?.map(ep => ({ ...ep, playlist: updates.find(item => item.episode === ep.id)?.url || ep.playlist })) };
    });
  }, [activeEp]);

  function pickEpisode(nextId: string) {
    if (nextId === epId) return;
    if (cast.active) { void cast.episode(nextId); return; }
    flush(); // The episode being left keeps its position.
    recovery.stop();
    setRetryResume(null);
    setEpisodeError("");
    endLock.current = "";
    setEpId(nextId);
    setEpTouched(true);
    setReturnPosition(0);
    posRef.current = 0;
    lastSent.current = 0;
    progress.current = { pos: 0, dur: 0 };
    lastSaved.current = -1;
    try {
      localStorage.setItem(epKey(source, id), nextId);
    } catch {
      /* ignore */
    }
  }

  const onEnded = useCallback(() => {
    if (!autoplayRef.current || cast.active) return;
    const ids = (data?.episodes || []).map((e) => e.id);
    const current = ids.includes(epId) ? epId : ids[0] || "";
    const i = ids.indexOf(current);
    if (i < 0 || i >= ids.length - 1) return;
    const token = `${id}:${current}`;
    if (endLock.current === token) return;
    endLock.current = token;
    pickEpisode(ids[i + 1]);
  }, [cast.active, data, epId, id]);

  function retryEpisode(position = posRef.current, paused = false) {
    setEpisodeError("正在重新連接這一集…");
    recovery.retryNow(position, paused);
  }

  function playbackError(position: number, paused: boolean) {
    posRef.current = position;
    setEpisodeError("播放來源暫時中斷，已保留播放進度。");
    recovery.start(position, paused);
  }

  async function toggleFav() {
    if (!data) return;
    const src = data.source || source;
    try {
      if (data.favorited) await api.removeFavorite(data.id, src);
      else await api.addFavorite({ id: data.id, title: data.title, cover: data.cover, source: src });
      setData({ ...data, favorited: !data.favorited });
      setNotice("");
    } catch (e) {
      setNotice(`${data.favorited ? "取消收藏" : "收藏"}失敗：${e instanceof Error ? e.message : "請重試"}`);
    }
  }

  if (err) return (
    <div className="err" role="alert">
      <p>無法載入影片：{err}</p>
      <div className="actions">
        <button className="btn" type="button" data-tv="1" onClick={() => setLoadAttempt(n => n + 1)}>重新載入</button>
        {/* Members-only videos: the account is managed on this computer's settings page. */}
        {((APP.features.ininav && source === "ininav") || (APP.features.huangguoAccount && source === "huangguo"))
          && !prefix && err.includes("「設定」") && (
          <Link className="btn alt" data-tv="1" to="/settings">前往設定登入</Link>
        )}
        <button className="btn alt" type="button" data-tv="1" onClick={() => window.history.back()}>返回上一頁</button>
        <Link className="btn alt" data-tv="1" to={prefix || "/"}>返回首頁</Link>
      </div>
    </div>
  );
  if (!data) return <div className="empty">{source === "anigamer" ? "動畫瘋準備中，首次約需 35 秒；開啟自動下一集可提前準備…" : "解析片源中…"}</div>;

  const manyEps = episodes.length > 1;
  const episodeIndex = episodes.findIndex((e) => e.id === activeEp);
  const previousEpisode = episodes[episodeIndex - 1];
  const nextEpisode = episodeIndex >= 0 ? episodes[episodeIndex + 1] : undefined;
  // Off a TV the switcher sits in the player's button row, so its buttons shrink to arrows.
  const episodeControls = manyEps ? (
    <div className="episode-controls" role="group" aria-label="切換集數" onClick={(e) => e.stopPropagation()}>
      <button type="button" aria-label="上一集" disabled={!previousEpisode || cast.busy || cast.restoring}
        title={previousEpisode ? `上一集：${previousEpisode.title}` : "已是第一集"}
        onClick={() => { if (previousEpisode) pickEpisode(previousEpisode.id); }}>{tv ? "◀ 上一集" : "◀"}</button>
      <span>{currentEp?.title}</span>
      <button type="button" aria-label="下一集" disabled={!nextEpisode || cast.busy || cast.restoring}
        title={nextEpisode ? `下一集：${nextEpisode.title}` : "已是最後一集"}
        onClick={() => { if (nextEpisode) pickEpisode(nextEpisode.id); }}>{tv ? "下一集 ▶" : "▶"}</button>
    </div>
  ) : null;
  const epPicker = manyEps ? (
    <>
      <div className="ep-label">選集</div>
      <button
        type="button"
        className={`ep-auto${autoplay ? " on" : ""}`}
        data-tv="1"
        aria-pressed={autoplay}
        disabled={cast.busy}
        onClick={() => {
          const next = !autoplay;
          if (cast.active) void cast.autoplay(next);
          else setAutoplay(next);
          saveAutoplay(next);
        }}
      >
        {autoplay ? "自動下一集：開" : "自動下一集：關"}
      </button>
      <div className="ep-rail-list" ref={epRailRef}>
        {episodes.map((e) => {
          const label = epLabel(e.title);
          const local = e.playlist?.startsWith("/api/offline/media/");
          return (
            <button
              key={e.id}
              type="button"
              className={`chip${/^\d{1,4}$/.test(label) ? "" : " wide"}${e.id === activeEp ? " on" : ""}${local ? " is-local" : ""}`}
              aria-current={e.id === activeEp ? "step" : undefined}
              aria-label={local ? `${e.title}（已下載）` : e.title}
              title={local ? `${e.title}（已下載）` : e.title}
              data-tv="1"
              disabled={cast.busy}
              onClick={() => pickEpisode(e.id)}
            >
              {label}
            </button>
          );
        })}
      </div>
    </>
  ) : null;
  const offlinePanel = (
    <OfflinePanel key={`${source}:${id}`} source={source} id={id} title={data.title} episodes={episodes} current={activeEp}
      local={playlist.startsWith("/api/offline/media/")} onReady={downloaded} />
  );
  const nextBuffer = (
    <NextEpisodeBuffer key={`${source}:${id}:${activeEp}`} enabled={autoplay}
      url={episodes[epIds.indexOf(activeEp) + 1]?.playlist || ""}
      title={episodes[epIds.indexOf(activeEp) + 1]?.title || ""}
      castSession={cast.active?.session_id} qualityKey={storageKey("quality")} />
  );

  return (
    <div className="watch">
      {/* Above the player: below it, the hint sat under the fold on a normal screen. */}
      <MissingEpisodes source={source} id={id} title={data.title} episodes={episodes} />
      <div className={`watch-stage${manyEps ? " has-eps" : ""}${tv ? "" : " side-layout"}`}>
        <div className="player-wrap">
          <div className="player-screen">
            {!cast.restoring && playlist && !episodeError ? (
              <Player key={`${activeEp}:${resolveAttempt}`} onPlaybackStarted={() => {
                // Lets the player reuse downloaded segments; nothing to show if it fails.
                void notifyOfflinePlayback(source, id, activeEp).catch(() => undefined);
              }} onError={playbackError} src={playlist} startAt={startAt} startPaused={retryResume?.episode === activeEp && retryResume.paused} onProgress={onProgress} onEnded={onEnded} remote={cast} returnPosition={returnPosition} favorited={!!data.favorited} onToggleFav={() => void toggleFav()} episodeControls={episodeControls} nextEpisode={nextEpisode && !cast.active && !cast.busy ? { title: nextEpisode.title, onPlay: () => pickEpisode(nextEpisode.id) } : undefined}
                onPreviousEpisode={previousEpisode && !cast.active && !cast.busy ? () => pickEpisode(previousEpisode.id) : undefined}
                media={APP.privateMediaSession ? { title: APP.name, episode: currentEp?.title } : { title, episode: currentEp?.title, cover: data.cover }} />
            ) : (
              <div className="player">
                <div className="empty">{episodeError ? (recovery.pending ? "正在重新連線，稍後從原進度繼續…" : "這一集無法播放") : source === "anigamer" ? `正在準備${currentEp?.title || "這一集"}…` : `載入第${activeEp || ""}集…`}</div>
                <FavUnderFs on={!!data.favorited} onClick={() => void toggleFav()} />
              </div>
            )}
            {episodeError ? <p className="banner err" role="alert">{recovery.message || episodeError} {recovery.pending
              ? <button className="btn" onClick={() => recovery.stop()}>停止自動重試</button>
              : <button className="btn" onClick={() => retryEpisode()}>重試這一集</button>}</p> : null}
          </div>
          {tv ? <>
            <CastBar controller={cast} currentEpisode={currentEp?.title} currentTitle={title} />
            {offlinePanel}
            {nextBuffer}
          </> : null}
        </div>
        {tv ? (manyEps ? <aside className="ep-rail" aria-label="選集">{epPicker}</aside> : null) : (
          // Everything that sat under the picture moves here: beside it on a wide window, below it on a narrow one.
          <aside className="ep-rail side-rail" aria-label={manyEps ? "選集與投放" : "投放與離線下載"}>
            <div className="side-title">
              <div className="side-title-text" title={title}>{title}</div>
              {manyEps && currentEp?.title ? <div className="side-title-ep" aria-live="polite">目前播放：{currentEp.title}</div> : null}
            </div>
            <CastBar compact controller={cast} />
            {manyEps ? <div className="side-eps">{epPicker}</div> : null}
            <div className="side-extra">
              {offlinePanel}
              {nextBuffer}
            </div>
          </aside>
        )}
      </div>
      <div className="meta">
        <h1>{title}</h1>
        {!hasZh && data.original_title && data.original_title !== title ? (
          <p className="orig-title">{data.original_title}</p>
        ) : null}
        <p className="muted">
          {APP.lowercaseIds === null || APP.lowercaseIds.includes(source) ? data.id : data.id.toUpperCase()}
          {activeEp && manyEps ? ` · ${currentEp?.title || activeEp}` : ""}
          {data.duration_label ? ` · ${data.duration_label}` : ""}
          {data.release_date ? ` · ${data.release_date}` : ""}
          {translating ? " · 翻譯中…" : ""}
        </p>
        <div className="actions">
          {translated ? null : hasZh ? (
            <button className="btn alt" type="button" onClick={() => setShowOrig(!showOrig)}>
              {showOrig ? "顯示譯文" : "顯示原文"}
            </button>
          ) : looksJp(`${data.title} ${data.description || ""}`) ? (
            <button
              className="btn alt"
              type="button"
              disabled={translating}
              onClick={() => {
                setTranslating(true);
                api
                  .translate({ title: data.title, description: data.description || "" })
                  .then((t) => {
                    setZhTitle(t.title);
                    setZhDesc(t.description);
                    setShowOrig(false);
                    setNotice("");
                  })
                  .catch((e: Error) => setNotice(`翻譯失敗：${e.message}`))
                  .finally(() => setTranslating(false));
              }}
            >
              翻譯成繁中
            </button>
          ) : null}
        </div>
        {notice ? <p className="status" role="alert">{notice}</p> : null}
        {data.actresses.length ? (
          <div className="cast-block">
            <div className="cast-label">{APP.peopleLabel}</div>
            <div className="chips">
              {data.actresses.map((t, i) => (
                <Link
                  key={t.slug}
                  className="chip actor"
                  to={withSrc(`${prefix}/c/${t.kind || "actresses"}/${encodeURIComponent(t.slug)}`, source)}
                >
                  {zhName(i, t.name)}
                </Link>
              ))}
            </div>
          </div>
        ) : null}
        {desc ? <p className="synopsis">{desc}</p> : null}
        <div className="chips">
          {data.genres.map((t, i) => t.browsable === false ? (
            <span key={t.slug} className="chip">{zhName(data.actresses.length + i, t.name)}</span>
          ) : (
            <Link key={t.slug} className="chip" to={withSrc(`${prefix}/c/${t.kind || "genres"}/${encodeURIComponent(t.slug)}`, source)}>
              {zhName(data.actresses.length + i, t.name)}
            </Link>
          ))}
          {data.maker ? (
            <Link className="chip" to={withSrc(`${prefix}/c/makers/${encodeURIComponent(data.maker.slug)}`, source)}>
              {zhName(data.actresses.length + data.genres.length, data.maker.name)}
            </Link>
          ) : null}
        </div>
      </div>
      <PosterRow title="相關作品" items={data.related.filter((x) => x.id !== data.id)} />
    </div>
  );
}
