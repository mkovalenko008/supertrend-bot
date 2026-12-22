#!/usr/bin/env python3
"""Топ-200 монет Coinbase по суточному объёму из тех, что есть на Bitget USDT-фьючерсах."""
import json, urllib.request
def get(u): return json.load(urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "supertrend-bot"}), timeout=30))
CB, BG = "https://api.exchange.coinbase.com/", "https://api.bitget.com/api/v2/mix/market/"
STABLE = {"USDT", "USDC", "DAI", "PYUSD", "EURC", "USDS", "USD1", "GUSD", "PAX", "TUSD"}
stats = get(CB + "products/stats")
vol = {}
for p in get(CB + "products"):
    if p["quote_currency"] != "USD" or p.get("status") != "online" or p["base_currency"] in STABLE: continue
    s = stats.get(p["id"], {}).get("stats_24hour") or {}
    vol[p["base_currency"]] = float(s.get("volume", 0)) * float(s.get("last", 0))
have = {x["symbol"] for x in get(BG + "tickers?productType=USDT-FUTURES")["data"]}
coins = []
for c in sorted(vol, key=vol.get, reverse=True):
    if c + "USDT" not in have: continue
    n = len(get(BG + f"candles?symbol={c}USDT&productType=USDT-FUTURES&granularity=4H&limit=200")["data"])
    if n >= 162: coins.append(c)        # bot.py требует минимум 160 свечей 4ч
    if len(coins) == 200: break
s = json.load(open("settings.json"))
s["coins"] = coins
json.dump(s, open("settings.json", "w"), indent=1)
print("Монет:", len(coins))
