#!/usr/bin/env python3
"""300 монет на Bitget USDT-фьючерсах: сначала все монеты Coinbase (по суточному объёму),
остаток добирается самыми торгуемыми на Bitget. Токены акций, металлов и т.п. исключены."""
import json, time, urllib.request
def get(u): return json.load(urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "supertrend-bot"}), timeout=30))
CB, BG = "https://api.exchange.coinbase.com/", "https://api.bitget.com/api/v2/mix/market/"
STABLE = {"USDT", "USDC", "DAI", "PYUSD", "EURC", "USDS", "USD1", "GUSD", "PAX", "TUSD"}
stats = get(CB + "products/stats")
vol = {}
for p in get(CB + "products"):
    if p["quote_currency"] != "USD" or p.get("status") != "online" or p["base_currency"] in STABLE: continue
    s = stats.get(p["id"], {}).get("stats_24hour") or {}
    vol[p["base_currency"]] = float(s.get("volume", 0)) * float(s.get("last", 0))
rwa = {x["symbol"] for x in get(BG + "contracts?productType=USDT-FUTURES")["data"] if x.get("isRwa") == "YES"}
turnover = {x["symbol"]: float(x.get("usdtVolume") or 0)
            for x in get(BG + "tickers?productType=USDT-FUTURES")["data"]
            if x["symbol"].endswith("USDT") and x["symbol"] not in rwa and x["symbol"][:-4] not in STABLE and x["symbol"].isascii()}
coins = []


def add(candidates):
    for c in candidates:
        if len(coins) == 300: return
        if c in coins or c + "USDT" not in turnover: continue
        n = len(get(BG + f"candles?symbol={c}USDT&productType=USDT-FUTURES&granularity=4H&limit=200")["data"])
        if n >= 162: coins.append(c)        # bot.py требует минимум 160 свечей 4ч
        time.sleep(0.07)


add(sorted(vol, key=vol.get, reverse=True))
from_coinbase = len(coins)
add([s[:-4] for s in sorted(turnover, key=turnover.get, reverse=True)])
print("С Coinbase:", from_coinbase, "Только Bitget:", coins[from_coinbase:])
s = json.load(open("settings.json"))
s["coins"] = coins
json.dump(s, open("settings.json", "w"), indent=1)
print("Монет:", len(coins))
