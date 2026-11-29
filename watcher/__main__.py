import argparse
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from itertools import zip_longest
import logging
import os
from pathlib import Path
from time import monotonic

from .crawl import Crawl, scan
from .discord import Discord, notification
from .history import GitHubHistory, LocalHistory
from .http import HTTP, RequestFailed
from .rules import load_config
from .yahoo import Yahoo, confirmed_shipping, matches_detail, prices


log = logging.getLogger("watcher")


def run(config, yahoo, history_store, send=None, *, now=None, crawl_store=None):
    now = now or datetime.now(timezone.utc)
    crawl = crawl_store.load() if crawl_store is not None else Crawl()
    original = crawl.encode()
    deadline = monotonic() + 215
    try:
        return monitor(config, yahoo, history_store, send, now, crawl, crawl_store is not None,
                       lambda: monotonic() >= deadline)
    finally:
        if send is not None and crawl_store is not None and original != crawl.encode():
            crawl_store.save(crawl)


def monitor(config, yahoo, history_store, send, now, crawl, persistent, expired):
    history = history_store.load()
    cutoff = history.skip_before
    if cutoff is None and send is not None and not history.initialized and config.first_run == "skip":
        cutoff = now

    def eligible(listing):
        return (listing.end > now and listing.id not in history.sent
                and (config.include_older or cutoff is None or listing.start > cutoff)
                and any(watch.matches_title(listing.title) for watch in config.watches))

    for id_, entry in list(crawl.pending.items()):
        if not eligible(entry.listing):
            del crawl.pending[id_]

    queries = list(dict.fromkeys(watch.query for watch in config.watches))
    listings = {}
    dropped = 0
    results = (scan(config, yahoo, crawl, queries, now, expired) if persistent else
               (listing for query in queries for listing in yahoo.search(query, config.search_pages)))
    for listing in results:
        listings[listing.id] = listing
        if eligible(listing):
            dropped += not crawl.remember(listing, now)
    if dropped:
        log.warning("候補の保存上限に達しました（保存できなかった検出: %s 件）", dropped)
    if expired():
        log.warning("時間予算に達したため、残りを次回に回します")
        return 0

    if send is not None and not history.initialized and config.first_run == "skip":
        next_history = replace(history, initialized=True, skip_before=now)
        history_store.save(next_history)
        history = next_history
        log.info("初回の既存出品を除外します（出品時刻の基準 %s）", now.isoformat())
        # Listings started during the scan are still eligible below.

    recent_boundary = now - timedelta(days=1)
    old_before = max(cutoff, recent_boundary) if cutoff else recent_boundary
    ready = [entry for entry in crawl.pending.values() if entry.due <= now]
    recent = sorted((entry for entry in ready if entry.listing.start > old_before),
                    key=lambda entry: (entry.discovered, entry.listing.end))
    older = sorted((entry for entry in ready if entry.listing.start <= old_before),
                   key=lambda entry: (entry.discovered, entry.listing.end))
    candidates = [entry for pair in zip_longest(recent, older) for entry in pair if entry is not None]
    failures = 0
    checked = older_sent = 0
    matches = []
    unknown_shipping = set()
    for entry in candidates:
        if expired() or checked >= config.max_details:
            break
        listing = entry.listing
        past = listing.start <= old_before
        if config.include_older and past and older_sent >= config.older_notification_limit:
            continue
        checked += 1
        watches = list(dict.fromkeys(watch for watch in config.watches if watch.matches_title(listing.title)))
        try:
            item = yahoo.detail(listing)
        except RequestFailed as error:
            if error.status in (403, 429):
                raise
            if error.status == 404:
                log.info("%s: 商品ページなし", listing.id)
                del crawl.pending[listing.id]
                continue
            log.warning("%s: %s", listing.id, error)
            failures += 1
            entry.defer(now, True)
            continue
        except ValueError as error:
            log.warning("%s: %s", listing.id, error)
            failures += 1
            entry.defer(now, True)
            continue
        if item.get("status") != "open":
            del crawl.pending[listing.id]
            continue
        entry.defer(now, False)
        for watch in watches:
            if not matches_detail(item, watch):
                continue
            quote = confirmed_shipping(item, listing, watch.prefecture)
            shipping = quote.total(watch.prefecture, watch.count) if quote else None
            if shipping is None:
                unknown_shipping.add(listing.id)
                log.info("%s: %s向け送料は不明", listing.id, watch.prefecture)
                continue
            current, buy_now = prices(item, listing.fixed_price)
            if not any(value is not None and value + shipping <= watch.max_total_yen
                       for value in (current, buy_now)):
                continue
            if send is not None:
                try:
                    send(notification(listing, watch, shipping, current, buy_now))
                except RequestFailed:
                    entry.due = now
                    log.error("%s: Discord の配信を確認できません。履歴に記録しません", listing.id)
                    raise
                next_history = replace(history.record(listing.id), initialized=True)
                history_store.save(next_history)
                history = next_history
            del crawl.pending[listing.id]
            older_sent += past
            matches.append(listing)
            log.info("%s: %s", listing.id, "通知済み" if send is not None else "条件に一致（試行）")
            break
    if send is not None and not history.initialized and not failures:
        history_store.save(replace(history, initialized=True))
    log.info("集計 検索ID=%s 詳細候補=%s 詳細対象=%s 一致=%s 詳細エラー=%s",
             len(listings), len(candidates), checked, len(matches), failures)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        result_name = "通知済み" if send is not None else "条件に一致"
        lines = [
            f"## タイヤ監視の結果（{'本番' if send is not None else '試行'}）",
            "",
            f"- 検索で取得した出品: {len(listings)} 件",
            f"- 詳細を確認: {checked} / {len(candidates)} 件",
            f"- 次回以降の確認候補: {len(crawl.pending)} 件",
            f"- 送料不明の判定があった出品: {len(unknown_shipping)} 件",
            f"- {result_name}: {len(matches)} 件",
            f"- 詳細取得エラー: {failures} 件",
        ]
        if send is None:
            lines.extend(["", "試行では Discord 送信や履歴の書き込みは行いません。"])
        if matches:
            lines.extend(["", "### 該当した出品",
                          *(f"- [商品 {item.id}]({item.url})" for item in matches)])
        with Path(summary).open("a", encoding="utf-8") as file:
            file.write("\n".join(lines) + "\n")
    return 1 if failures else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Yahoo!オークション中古タイヤ監視")
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument("--dry-run", action="store_true", help="Discordへの送信と履歴の書き込みを省略")
    parser.add_argument("--github-state", action="store_true", help="GitHubの既定ブランチの履歴を使う")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        config = load_config(args.config)
        http = HTTP()
        if args.github_state:
            connection = (http, os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_REF_NAME"],
                          os.environ["GITHUB_TOKEN"])
            history = GitHubHistory(*connection)
            crawl = GitHubHistory(*connection, record_type=Crawl, filename="crawl.json")
        else:
            history = LocalHistory(Path("state.local.json"))
            crawl = LocalHistory(Path("crawl.local.json"), Crawl)
        discord = None if args.dry_run else Discord(http, os.environ.get("DISCORD_WEBHOOK_URL", ""))
        return run(config, Yahoo(http), history, discord.send if discord else None, crawl_store=crawl)
    except (RuntimeError, ValueError, KeyError, OSError, TypeError) as error:
        log.error("%s", error)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
