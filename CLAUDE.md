# 兩台機器共用這個 repo

深夜電影院（`forsmileangel/Midnight-Cinema`）和線上電影院（`forsmileangel/Online-Cinema`）在兩台電腦上都有人改。**GitHub 的 `main` 是唯一的正本**，兩台都以它為準。兩個 repo 一起照下面做，因為很多檔案是兩站共用的（`tools/check-shared.py`）。

## 每次動手前

1. 兩個 repo 都先拉最新版：`git pull --rebase origin main`（含 `--tags`）。
2. 拉完才開始改。不要在舊版本上動工。

## 每件事做完

1. 兩站跑 `scripts/test.ps1` 全部通過，用 `scripts/deploy.ps1` 部署成功。
2. **馬上推上 GitHub，不必再問使用者**（使用者 2026-11-27 同意，只限這兩個 repo）。改了版號就一起打標籤（`v<版號>`）。推完告訴使用者推了什麼。
3. 推之前再 `git fetch` 一次。如果對方剛推了新東西，先 `git rebase origin/main`，重跑測試再推。
4. 不要讓改好的東西留在本機過夜。

## 共用檔案

改了兩站共用的檔案（`tools/check-shared.py` 列的清單，含 `web/src`），要用 `python tools/check-shared.py --sync` 同步到另一站，兩個 repo 都 commit、都推。只推一邊會讓另一站落後。

## 不要做

- 不要 `git push --force`。
- rebase 遇到看不懂該怎麼合的衝突，停下來問使用者，不要猜。
- 不要刪除或改寫已經推上 GitHub 的 commit 與標籤。
