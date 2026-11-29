from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
import json

from .yahoo import AUCTION_ID, Listing, timestamp


@dataclass
class Pending:
    listing: Listing
    discovered: datetime
    due: datetime
    attempts: int = 0

    def defer(self, now: datetime, failure: bool):
        self.attempts = min(self.attempts + 1, 5) if failure else 0
        minutes = 15 * 2 ** self.attempts if failure else 180
        self.due = now + timedelta(minutes=minutes)


@dataclass
class Crawl:
    cursors: dict[str, tuple[int, datetime | None]] = field(default_factory=dict)
    pending: dict[str, Pending] = field(default_factory=dict)

    def encode(self) -> bytes:
        return json.dumps({"version": 1, **asdict(self)}, default=datetime.isoformat,
                          ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()

    @classmethod
    def read(cls, data: bytes):
        try:
            raw = json.loads(data)
            if raw["version"] != 1:
                raise ValueError
            cursors = {}
            for key, (offset, visited) in raw["cursors"].items():
                if type(offset) is not int or offset < 1:
                    raise ValueError
                cursors[key] = (offset, timestamp(visited) if visited else None)
            pending = {}
            for id_, row in raw["pending"].items():
                listing = row["listing"]
                if not AUCTION_ID.fullmatch(id_) or listing["id"] != id_:
                    raise ValueError
                for key in ("start", "end"):
                    listing[key] = timestamp(listing[key])
                listing["listed_fees"] = tuple(listing["listed_fees"])
                pending[id_] = Pending(Listing(**listing), timestamp(row["discovered"]),
                                       timestamp(row["due"]), row["attempts"])
            return cls(cursors, pending)
        except (ValueError, TypeError, KeyError, AttributeError):
            raise ValueError("巡回・候補ファイルの形式が不正です") from None

    def remember(self, listing: Listing, now: datetime) -> bool:
        previous = self.pending.get(listing.id)
        if previous is not None:
            if previous.listing != listing:
                previous.listing = listing
                previous.due = now
                previous.attempts = 0
            return True
        if len(self.pending) >= 800:
            return False
        self.pending[listing.id] = Pending(listing, now, now)
        return True


def scan(config, yahoo, crawl, queries, now, expired):
    crawl.cursors = {query: value for query, value in crawl.cursors.items() if query in queries}
    head = {}
    for query in queries:
        offset = 1
        for _ in range(config.search_pages):
            if expired():
                return
            rows, total, size = yahoo.page(query, offset)
            yield from rows
            offset += size
            if offset > total:
                break
        head[query] = (offset, total, size)

    # Pick the least recently visited query and advance its deeper page range.
    deep = [query for query in queries if head[query][0] <= head[query][1]]
    if not deep or not config.deep_pages:
        return
    query = min(deep, key=lambda key: crawl.cursors.get(key, (1, None))[1] or
                datetime.min.replace(tzinfo=now.tzinfo))
    first, total, size = head[query]
    saved, _ = crawl.cursors.get(query, (first, None))
    offset = saved if first <= saved <= total and (saved - 1) % size == 0 else first
    visited = 0
    for _ in range(config.deep_pages):
        if expired():
            break
        rows, total, size = yahoo.page(query, offset)
        yield from rows
        visited += 1
        offset += size
        crawl.cursors[query] = (first if offset > total else offset, now)
        if offset > total:
            return
    if visited > 1:
        crawl.cursors[query] = (offset - size, now)
