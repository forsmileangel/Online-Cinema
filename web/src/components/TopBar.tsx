import { useEffect, useState, type FormEvent } from "react";
import { NavLink, useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { loadRecent, loadScope, parseScope, rememberSearch, searchPath } from "../searchPrefs";
import { APP } from "../appConfig";
import { searchHint, sourceGroup, usePageSource, useSource } from "../source";
import type { SourceInfo } from "../types";
import { lastWatch } from "../lastWatch";

export function TopBar() {
  const loc = useLocation();
  const [params] = useSearchParams();
  const onSearchPage = loc.pathname.endsWith("/search");
  const urlQ = onSearchPage ? params.get("q") || "" : "";
  const [q, setQ] = useState(urlQ);
  const [recent, setRecent] = useState(loadRecent);
  const nav = useNavigate();
  const { source, setSource, sources, prefix, tv, showOriginal, setShowOriginal } = useSource();
  const pageSource = usePageSource();

  const atHome = /^\/(tv\/?)?$/.test(loc.pathname);

  // The video this tab was last on, offered from every other page (not in TV mode: the remote goes back).
  const resume = tv || loc.pathname.includes("/watch/") ? "" : lastWatch();

  /** The page before this one; the home page when this is the first page opened (a bookmark, a shared link). */
  function goBack() {
    const opened = (window.history.state as { idx?: number } | null)?.idx ?? 0;
    if (opened > 0) nav(-1);
    else nav(prefix || "/");
  }

  // The box shows what the current results are for, also after Back/Forward.
  useEffect(() => {
    if (onSearchPage) setQ(urlQ);
  }, [onSearchPage, urlQ]);

  function onSearch(e: FormEvent) {
    e.preventDefault();
    const query = q.trim();
    if (!query) return;
    setRecent(rememberSearch(query));
    nav(searchPath(prefix, query, pageSource, onSearchPage ? parseScope(params.get("scope")) : loadScope()));
  }

  function pickSource(next: string) {
    setSource(next);
    // On a results page, run the same search on the new source instead of starting over.
    if (onSearchPage && urlQ) nav(searchPath(prefix, urlQ, next, parseScope(params.get("scope"))));
    else nav(prefix || "/");
  }

  const groups: [string, SourceInfo[]][] = [];
  for (const s of sources) {
    const last = groups[groups.length - 1];
    if (last && last[0] === (s.group || "")) last[1].push(s);
    else groups.push([s.group || "", [s]]);
  }
  const option = (s: SourceInfo) => (
    <option key={s.id} value={s.id}>
      {s.label}
    </option>
  );

  return (
    <header className="topbar">
      <div className="brand-wrap">
        {/* An installed app window has no Back button of its own; a TV has the remote's. */}
        {atHome || tv ? null : (
          <button type="button" className="back" onClick={goBack} aria-label="返回上一頁" title="返回上一頁">
            <span aria-hidden>←</span><span className="hide-sm"> 返回</span>
          </button>
        )}
        <NavLink to={prefix || "/"} className="brand">
          <span className="brand-mark" />
          <span className="brand-name">{APP.name}</span>
          <span className="brand-version" title="目前執行的版本">V{__APP_VERSION__}</span>
        </NavLink>
      </div>
      <form className="search" role="search" onSubmit={onSearch}>
        <input
          value={q}
          onChange={(e) => setQ(e.target.value.slice(0, 50))}
          onFocus={() => setRecent(loadRecent())}
          placeholder={searchHint(sourceGroup(sources, pageSource))}
          aria-label="搜尋"
          maxLength={50}
          enterKeyHint="search"
          list="recent-searches"
        />
        {q ? (
          <button type="button" className="search-clear" aria-label="清除搜尋文字" onClick={() => setQ("")}>
            ✕
          </button>
        ) : null}
        <datalist id="recent-searches">
          {recent.map((r) => (
            <option key={r} value={r} />
          ))}
        </datalist>
      </form>
      <label className="src-select">
        <span className="hide-sm" aria-hidden>來源</span>
        <select className="field" aria-label="來源" value={pageSource} onChange={(e) => pickSource(e.target.value)}>
          {groups.map(([group, list]) =>
            group ? (
              <optgroup key={group} label={group}>
                {list.map(option)}
              </optgroup>
            ) : (
              list.map(option)
            ),
          )}
        </select>
      </label>
      <nav className="nav">
        {APP.translateSource && pageSource === APP.translateSource ? (
          <button
            type="button"
            className="ghost"
            data-tv="1"
            onClick={() => setShowOriginal(!showOriginal)}
          >
            {showOriginal ? "顯示譯文" : "顯示原文"}
          </button>
        ) : null}
        {resume ? (
          <NavLink to={resume} className="resume" title="回到剛才在看的影片" aria-label="回到剛才在看的影片">
            ▶<span className="hide-sm"> 回到影片</span>
          </NavLink>
        ) : null}
        <NavLink to={`${prefix}/`} end>
          首頁
        </NavLink>
        {!APP.noPicks.includes(source) ? (
          <NavLink to={`${prefix}/#picks`} className="hide-sm">
            選片
          </NavLink>
        ) : null}
        <NavLink to={`${prefix}/offline`}>離線影片</NavLink>
        <NavLink to={`${prefix}/favorites`} className={() => (/\/(favorites|history)$/.test(loc.pathname) ? "active" : "")}>
          收藏
        </NavLink>
        {tv ? null : (
          <NavLink to="/settings">
            設定
          </NavLink>
        )}
      </nav>
    </header>
  );
}
