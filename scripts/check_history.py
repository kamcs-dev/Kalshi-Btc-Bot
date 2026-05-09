"""Pull settled hourly KXBTC contracts from the last N hours and report widths per hour."""
import asyncio
import aiohttp
from collections import defaultdict
from datetime import datetime, timezone, timedelta


async def go(hours_back: int = 48):
    async with aiohttp.ClientSession() as s:
        all_markets = []
        cursor = ""
        for _ in range(40):  # walk many pages to get history
            params = {"series_ticker": "KXBTC", "status": "settled", "limit": 200}
            if cursor:
                params["cursor"] = cursor
            async with s.get(
                "https://api.elections.kalshi.com/trade-api/v2/markets",
                params=params,
            ) as r:
                d = await r.json()
                page = d.get("markets", [])
                all_markets.extend(page)
                cursor = d.get("cursor") or ""
                if not cursor or not page:
                    break

        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours_back)
        print(f"Pulled {len(all_markets)} settled markets total")

        # Group by close hour, only keep 1h-duration brackets
        by_hour = defaultdict(lambda: defaultdict(int))  # close_hour -> {width -> count}
        for m in all_markets:
            ticker = m.get("ticker", "")
            if "-B" not in ticker:
                continue
            cap = m.get("cap_strike")
            floor = m.get("floor_strike")
            if cap is None or floor is None:
                continue
            try:
                o = datetime.fromisoformat(m["open_time"].replace("Z", "+00:00"))
                c = datetime.fromisoformat(m["close_time"].replace("Z", "+00:00"))
                duration_h = (c - o).total_seconds() / 3600.0
            except Exception:
                continue
            if abs(duration_h - 1.0) > 0.1:  # not an hourly contract
                continue
            if c < cutoff:
                continue
            width = round(float(cap) + 0.01 - float(floor), 0)
            by_hour[c][int(width)] += 1

        if not by_hour:
            print(f"No hourly settled contracts found in last {hours_back}h")
            return

        print(f"\nHourly width per close time (last {hours_back}h, UTC):\n")
        print(f"  {'Close (UTC)':<22}  {'Width':<8}  Brackets")
        print("  " + "-" * 50)
        for close_t in sorted(by_hour.keys()):
            widths = by_hour[close_t]
            for width, count in sorted(widths.items()):
                print(f"  {close_t.strftime('%Y-%m-%d %H:%M'):<22}  ${width:<7}  {count}")


asyncio.run(go(hours_back=72))
