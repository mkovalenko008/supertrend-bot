#!/usr/bin/env python3
"""
Бот-уведомления: Мультитаймфрейм SuperTrend (основная стратегия).

Правила (те же, что в индикаторе и в бэктесте):
  ВХОД   : 5м, 15м, 30м и 1ч тренды в одну сторону + 4ч тренд туда же (ATR 150, множитель 12);
           цена не дальше 2% от 5-минутной линии и не дальше 20% от 1-часовой.
           BTC только советует (пометка в сообщении); жёсткий фильтр — btc_filter: true.
  СТОП   : за 15-минутной линией на момент входа (stop_tf; стоп-ордер на бирже, не двигается).
  ТЕЙК   : take_pct % движения цены от входа (6% = 30% маржи при x5); 0 — без тейка. Стоп не подтягивается.
  ВЫХОД  : по стопу или когда 1-часовой тренд разворачивается. Потом можно входить снова.
  ЛИМИТ  : не больше max_open открытых позиций; лишние сигналы только называются одной строкой.
  МОНЕТЫ : топ max_coins крипто-перпов USDT по обороту за 24ч, листинг старше 30 дней; список раз в сутки.
  СТАРТ  : при пустом state.json текущие сигналы запоминаются без сообщений.

Запуск:
  python3 bot.py          работает и присылает сигналы в Telegram
  python3 bot.py --dry    один проход: покажет состояние монет, ничего не отправляет
  python3 bot.py --test   отправит тестовое сообщение в Telegram
Нужен только Python 3.8+, сторонние библиотеки не требуются.
"""
import csv, json, os, sys, time, bisect, urllib.request, urllib.parse
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(HERE, "config.json")
STATE_PATH = os.path.join(HERE, "state.json")

DEFAULT = {
    "telegram_token": "",
    "telegram_chat_id": "",
    "margin_usd": 5,        # маржа на каждую сделку
    "leverage": 5,          # одно плечо на все сделки; позиция = margin_usd * leverage
    "btc_filter": False,
    "btc_short_block": True,   # не давать шорты, пока BTC за 24ч растёт
    "max_dist_5m_percent": 2.0,
    "max_dist_1h_percent": 20.0,
    "ma_filter": True,
    "ma_period": 125,
    "ma_slope_bars": 30,
    "stop_tf": 15,
    "take_rr": 0,
    "take_pct": 6,          # тейк: % движения цены от входа; 0 — выключен
    "max_open": 6,
    "tt_window_hours": 48,
    "tt_stale_days": 7,
    "max_coins": 150,
    "exclude": ("AVGO AMZN META PLTR TSM SQQQ TQQQ SNDK MO IREN AAOI LITE MP NET BE SPCX TSLA NBIS MSTR "
                "XAG XAUT PAXG SAMSUNG AMD NVDA GOOGL AAPL MSFT COIN").split(),
    "coins": ("ETH BTC SOL AAVE ADA DOGE EDEN ENA GRVT HYPE INIT LINK LTC MNT NEAR NOT O STRK SUI "
              "TRUMP WLD XRP ZEC").split(),
}
TF = ((5, 3), (15, 2), (30, 2), (60, 1), (240, 1))   # (минут, страниц по 1000 свечей)
NAMES = {5: "5м", 15: "15м", 30: "30м", 60: "1ч", 240: "4ч"}


def load_cfg():
    cfg = dict(DEFAULT)
    if os.path.exists(CFG_PATH):
        cfg.update(json.load(open(CFG_PATH, encoding="utf-8")))
    else:
        json.dump(DEFAULT, open(CFG_PATH, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        print("Создал config.json — впиши туда telegram_token и запусти снова.")
    return cfg


def save_cfg(cfg):
    json.dump(cfg, open(CFG_PATH, "w", encoding="utf-8"), ensure_ascii=False, indent=2)


def load_state():
    if os.path.exists(STATE_PATH):
        return json.load(open(STATE_PATH, encoding="utf-8"))
    return {"pos": {}}


def save_state(state):
    tmp = STATE_PATH + ".tmp"
    json.dump(state, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_PATH)


def http(url, data=None, tries=4):
    last = None
    for k in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers={"User-Agent": "supertrend-bot"})
            return json.load(urllib.request.urlopen(req, timeout=20))
        except Exception as e:
            last = e
            time.sleep(1 + k)
    raise last


# ---------- SuperTrend (как в индикаторе: ATR по Уайлдеру, 150 / x12) ----------
def st(bars, L=150, M=12.0):
    atr = None; trs = []; res = []; upL = dnL = None; trend = 1; pc = None
    for i, (ts, (o, h, l, c)) in enumerate(bars):
        tr = h - l if pc is None else max(h - l, abs(h - pc), abs(l - pc)); trs.append(tr)
        if i < L - 1: atr = None
        elif i == L - 1: atr = sum(trs) / L
        else: atr = (atr * (L - 1) + tr) / L
        if atr is None:
            res.append((trend, None)); pc = c; continue
        up = c - M * atr; dn = c + M * atr
        up1 = upL if upL is not None else up; dn1 = dnL if dnL is not None else dn
        upL = max(up, up1) if pc is not None and pc > up1 else up
        dnL = min(dn, dn1) if pc is not None and pc < dn1 else dn
        if trend == -1 and c > dn1: trend = 1
        elif trend == 1 and c < up1: trend = -1
        res.append((trend, upL if trend == 1 else dnL)); pc = c
    return res


def kline(sym, interval, pages=1):
    out = {}; end = None
    for _ in range(pages):
        q = {"category": "linear", "symbol": sym, "interval": str(interval), "limit": 1000}
        if end: q["end"] = end
        for k in range(4):
            r = http("https://api.bybit.com/v5/market/kline?" + urllib.parse.urlencode(q))
            code, lst = r.get("retCode"), r.get("result", {}).get("list", [])
            if code == 10001 or (code == 0 and (lst or end)): break    # пустая следующая страница = конец истории
            time.sleep(1 + k)
        if code not in (0, 10001): raise RuntimeError(f"Bybit: {r.get('retMsg')}")   # на обрезанной истории не считаем
        if not lst: break
        for x in lst: out[int(x[0])] = tuple(float(v) for v in x[1:5])
        end = int(lst[-1][0]) - 1
        if len(lst) < 1000: break
    return sorted(out.items())


def tf_states(sym):
    """Состояние всех таймфреймов на последней закрытой 5м свече.
    Для каждого ТФ берётся последняя ЗАКРЫТАЯ свеча до текущей — ровно как в индикаторе и бэктесте."""
    now = int(time.time() * 1000)
    b5 = kline(sym, 5, 3)
    if not b5: return None
    if b5[-1][0] + 300000 > now: b5 = b5[:-1]
    T, (o, h, l, c) = b5[-1]
    out = {}
    for m, pages in TF:
        bars = b5 if m == 5 else kline(sym, m, pages)
        if len(bars) < 160: return None
        res = st(bars)
        ts = [x[0] for x in bars]
        k = T // (m * 60000) * (m * 60000)
        i = bisect.bisect_left(ts, k) - 1
        if i < 0 or res[i][1] is None: return None
        out[m] = res[i]
    return T, c, out, b5


def btc_dir():
    bars = kline("BTCUSDT", 240, 1)
    res = st(bars); ts = [x[0] for x in bars]
    k = int(time.time() * 1000) // (240 * 60000) * (240 * 60000)
    i = bisect.bisect_left(ts, k) - 1
    return res[i][0]


BTC24 = {"ret": None, "dir": None}   # BTC на последней проверке: изменение за 24ч и тренд
BTC_TF = "4ч"              # таймфрейм btc_dir(); cloud.py ставит 1ч
log = print                # cloud.py подменяет: лог там открытый


def btc_ret24():
    """close BTCUSDT на последней закрытой 5м свече / close 288 свечей назад - 1; None, если нет данных.
    Заодно запоминает тренд BTC для пометки в сообщениях."""
    try: BTC24["dir"] = btc_dir()
    except Exception as e: BTC24["dir"] = None; log(f"BTC тренд: нет данных ({type(e).__name__})")
    try:
        bars = kline("BTCUSDT", 5, 3)
        if bars[-1][0] + 300000 > int(time.time() * 1000): bars = bars[:-1]
        T, bar = bars[-1]
        BTC24["ret"] = bar[3] / dict(bars)[T - 288 * 300000][3] - 1
    except Exception as e:
        log(f"BTC 24ч: нет данных ({type(e).__name__})")
        BTC24["ret"] = None
    return BTC24["ret"]


def btc24_txt():
    r = BTC24["ret"]
    return "BTC 24ч: нет данных" if r is None else f"BTC 24ч: {r * 100:+.2f}%"


def btc_advice(d):
    """Совет по BTC для сделки в сторону d: сделку он не отменяет."""
    ret, trend = BTC24["ret"], BTC24["dir"]
    against = []
    if trend is not None and trend != d: against.append(f"{BTC_TF} тренд {'вверх' if trend == 1 else 'вниз'}")
    if ret is not None and ret * d < 0: against.append(f"за 24ч {ret * 100:+.2f}%")
    if against: return "⚠️ BTC против: " + ", ".join(against)
    if ret is None or trend is None: return "BTC: нет данных"
    return f"✅ BTC по пути: за 24ч {ret * 100:+.2f}%"


def short_blocked(cfg, d):
    return bool(cfg["btc_short_block"]) and d == -1 and (BTC24["ret"] or 0) > 0


def skip_line(sym):
    return f"пропуск: {sym} шорт, BTC за 24ч {BTC24['ret'] * 100:+.2f}%"


MIN_AGE = 30 * 86400      # листинг старше 30 дней


def fetch_universe(cfg):
    """Топ max_coins крипто-перпов Bybit по обороту за 24ч. symbolType отсекает акции, ETF, сырьё и валюты."""
    base = "https://api.bybit.com/v5/market/"
    items, cursor = [], ""
    while True:
        r = http(base + "instruments-info?category=linear&limit=1000&cursor=" + cursor)
        if r.get("retCode") != 0: raise RuntimeError(r.get("retMsg"))
        items += r["result"]["list"]; cursor = r["result"].get("nextPageCursor")
        if not cursor: break
    turnover = {x["symbol"]: float(x.get("turnover24h") or 0)
                for x in http(base + "tickers?category=linear")["result"]["list"]}
    ok = [x["symbol"] for x in items
          if x["quoteCoin"] == "USDT" and x["contractType"] == "LinearPerpetual" and x["status"] == "Trading"
          and x.get("symbolType", "") in ("", "innovation")
          and time.time() - int(x["launchTime"]) / 1000 > MIN_AGE
          and x["symbol"][:-4] not in cfg["exclude"]]
    ok.sort(key=lambda s: -turnover.get(s, 0))
    return [s[:-4] for s in ok[:cfg["max_coins"]]]


def refresh_coins(cfg, state, now=None, startup=False):
    """Кладёт список монет в cfg["coins"]: собирает заново при запуске и раз в сутки (UTC+7).
    Новые в списке монеты идут в state["quiet"]: их текущий сигнал только запоминается."""
    day = time.strftime("%Y-%m-%d", time.gmtime((now or time.time()) + 7 * 3600))
    old = state.get("universe")
    if old and old["day"] == day and not startup:
        cfg["coins"] = old["coins"]; return False
    try:
        coins = fetch_universe(cfg)
        if len(coins) < cfg["max_coins"] // 2: raise RuntimeError("список слишком короткий")
    except Exception as e:
        log(f"Список монет не обновлён: {type(e).__name__}")
        if old: cfg["coins"] = old["coins"]
        return False
    known = set(old["coins"]) if old and not startup else set()
    state["quiet"] = sorted((set(state.get("quiet", [])) | (set(coins) - known)) & set(coins))
    state["seen"] = {k: v for k, v in state.get("seen", {}).items() if k in coins}
    state["universe"] = {"day": day, "coins": coins}
    cfg["coins"] = coins
    return True


def ma_ok(cfg, closes, d):
    """Фильтр боковика: цена по нужную сторону SMA и SMA наклонена туда же.
    closes — закрытия закрытых 5м свечей; если их мало, сделку пропускаем."""
    n, k = cfg["ma_period"], cfg["ma_slope_bars"]
    if closes is None or len(closes) < n + k: return False
    now = sum(closes[-n:]) / n
    before = sum(closes[-n - k:-k]) / n
    return (closes[-1] - now) * d > 0 and (now - before) * d > 0


def signal(cfg, c, out, btc=None, closes=None):
    t = {m: s[0] for m, s in out.items()}; L = {m: s[1] for m, s in out.items()}
    d = t[5]
    if any(t[m] != d for m in (15, 30, 60, 240)): return 0, None, None
    d5 = abs(c - L[5]) / c * 100; d60 = abs(c - L[60]) / c * 100
    if d5 > cfg["max_dist_5m_percent"] or d60 > cfg["max_dist_1h_percent"]: return 0, d5, d60
    if (d == 1 and L[15] >= c) or (d == -1 and L[15] <= c): return 0, d5, d60
    if abs(c - L[15]) / c * 100 < 0.3: return 0, d5, d60
    if (c - L[cfg["stop_tf"]]) * d <= 0.003 * c: return 0, d5, d60     # линия стопа: нужная сторона, не ближе 0.3%
    if btc is not None and btc != d: return 0, d5, d60
    if cfg["ma_filter"] and not ma_ok(cfg, closes, d): return 0, d5, d60
    return d, d5, d60


def fp(x):
    return f"{x:.6g}" if x < 1 else f"{x:,.2f}"


# ---------- Telegram ----------
def tg_send(cfg, text):
    url = f"https://api.telegram.org/bot{cfg['telegram_token']}/sendMessage"
    data = urllib.parse.urlencode({"chat_id": cfg["telegram_chat_id"], "text": text}).encode()
    http(url, data)


def ensure_chat(cfg):
    if cfg["telegram_chat_id"]: return True
    r = http(f"https://api.telegram.org/bot{cfg['telegram_token']}/getUpdates")
    msgs = [u["message"] for u in r.get("result", []) if "message" in u]
    if not msgs:
        print("Напиши своему боту в Telegram любое сообщение (например /start) и запусти снова.")
        return False
    cfg["telegram_chat_id"] = str(msgs[-1]["chat"]["id"]); save_cfg(cfg)
    print("Нашёл чат:", cfg["telegram_chat_id"])
    return True


def take(cfg, c, stop):
    """Цена тейка: take_pct % от входа (или take_rr расстояний до стопа); None, если тейк выключен."""
    if cfg["take_pct"]: return c * (1 + (1 if c > stop else -1) * cfg["take_pct"] / 100)
    return c + (c - stop) * cfg["take_rr"] if cfg["take_rr"] else None


def take_pct(c, tp):
    return abs(tp - c) / c * 100


def liq_warn(cfg, stop_pct):
    """Ликвидация ≈ в 100/плечо % от входа минус поддерживающая маржа (берём запас 3%)."""
    return "⚠️ Стоп близко к ликвидации — пропусти сделку\n" if stop_pct > 100 / cfg["leverage"] - 3 else ""


def msg_entry(cfg, sym, d, c, stop, out):
    stop_pct = abs(c - stop) / c * 100
    tp = take(cfg, c, stop)
    tp_txt = (f"Тейк: {fp(tp)}  ({take_pct(c, tp):.1f}%) — поставь тейк-ордер\n"
              if tp else "")
    pos_usd = cfg["margin_usd"] * cfg["leverage"]
    side = "ЛОНГ" if d == 1 else "ШОРТ"
    ma_txt = (f"MA{cfg['ma_period']}: цена {'выше' if d == 1 else 'ниже'}, "
              f"наклон {'вверх' if d == 1 else 'вниз'}\n") if cfg["ma_filter"] else ""
    return (f"{'🟢' if d == 1 else '🔴'} {side} {sym}\n"
            f"Вход ~ {fp(c)} (закрытие 5м)\n"
            f"Стоп: {fp(stop)}  (за {NAMES[cfg['stop_tf']]} линией, {stop_pct:.1f}%) — поставь стоп-ордер\n"
            f"{tp_txt}"
            f"Позиция: {pos_usd:g}$ (маржа {cfg['margin_usd']:g}$, плечо x{cfg['leverage']:g}, изолированная)\n"
            f"По стопу ≈ -{pos_usd * stop_pct / 100:.2f}$"
            + (f", по тейку ≈ +{pos_usd * take_pct(c, tp) / 100:.2f}$" if tp else "") + "\n"
            + liq_warn(cfg, stop_pct) +
            f"Тренд 5м/15м/30м/1ч/4ч: все {'вверх' if d == 1 else 'вниз'}\n"
            f"{ma_txt}"
            f"{btc_advice(d)}\n"
            f"Если раньше стопа{' и тейка' if tp else ''} развернётся 1ч тренд — напишу закрывать.")


# ---------- Уровни TT CLUB (tt_levels.csv) с подтверждением стратегией ----------
TT_PATH = os.path.join(HERE, "tt_levels.csv")
_tt = {"mtime": None, "levels": []}


def tt_load():
    """Лимитки с reached=0. Файл перечитывается, только если изменился mtime."""
    try: mtime = os.path.getmtime(TT_PATH)
    except OSError: return []
    if mtime != _tt["mtime"]:
        levels = []
        with open(TT_PATH, encoding="utf-8-sig") as f:
            for row in csv.DictReader(line for line in f if not line.startswith("#")):
                try:
                    ticker = row["ticker"].strip().upper()
                    d = {"LONG": 1, "SHORT": -1}[row["direction"].strip().upper()]
                    for n in ("1", "2"):
                        price = (row.get("limit" + n) or "").strip()
                        if price and (row.get("reached" + n) or "").strip() != "1":
                            levels.append({"key": f"{ticker}|{'LONG' if d == 1 else 'SHORT'}|{float(price):g}",
                                           "ticker": ticker, "dir": d, "level": float(price)})
                except (KeyError, ValueError, AttributeError):
                    print("tt_levels.csv: пропущена строка с ошибкой")
        _tt.update(mtime=mtime, levels=levels)
    return _tt["levels"]


def tt_updated():
    return os.path.getmtime(TT_PATH)


def has_contract(sym):
    r = http("https://api.bybit.com/v5/market/instruments-info?category=linear&symbol=" + sym)
    if r.get("retCode") not in (0, 10001): raise RuntimeError(r.get("retMsg"))
    return any(x.get("status") == "Trading" for x in r.get("result", {}).get("list", []))


def tt_name(w):
    return f"{'LONG' if w['dir'] == 1 else 'SHORT'} {w['ticker']} {w['level']:g}"


def tt_step(cfg, state, send, now=None):
    """Касания лимиток, окна ожидания и входы по подтверждению. Вызывается на каждой 5м свече."""
    now = now or time.time()
    levels = tt_load()
    tt = state.setdefault("tt", {})
    done, win, checked = tt.setdefault("done", {}), tt.setdefault("win", {}), tt.setdefault("checked", {})
    absent = tt.setdefault("no_contract", [])
    changed = False
    if os.path.exists(TT_PATH) and now - tt_updated() > cfg["tt_stale_days"] * 86400:
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        if tt.get("stale") != day:
            send("уровни TT устарели"); tt["stale"] = day; changed = True
    fresh = [x for x in levels if x["key"] not in done]
    for x in fresh: checked.setdefault(x["key"], int(now * 1000))       # касания — только после первого чтения
    btc = None
    if cfg["btc_filter"] and (win or fresh):
        try: btc = btc_dir()
        except Exception as e: print("BTC filter error:", e)
    if win or fresh: btc_ret24()
    for ticker in sorted({x["ticker"] for x in fresh} | {w["ticker"] for w in win.values()}):
        sym = ticker + "USDT"
        if ticker in absent: continue
        try:
            if not tt.setdefault("contract", {}).get(ticker):
                if not has_contract(sym):
                    send(f"нет контракта: {ticker}"); absent.append(ticker); changed = True; continue
                tt["contract"][ticker] = True
            r = tf_states(sym)
        except Exception as e:
            print("TT: ошибка данных:", type(e).__name__); continue
        if r is None: continue
        T, c, out, b5 = r
        for x in fresh:
            if x["ticker"] != ticker or x["key"] in done: continue
            for ts, (o_, h_, l_, c_) in b5:
                if ts + 300000 <= checked[x["key"]]: continue           # свеча закрылась раньше прошлой проверки
                if (x["dir"] == 1 and l_ <= x["level"]) or (x["dir"] == -1 and h_ >= x["level"]):
                    touched = (ts + 300000) / 1000
                    w = dict(x, touched=touched, until=touched + cfg["tt_window_hours"] * 3600)
                    win[x["key"]] = w; done[x["key"]] = int(touched); changed = True
                    until = time.strftime("%d.%m %H:%M", time.gmtime(w["until"] + 7 * 3600))
                    send(f"TT: цена дошла до лимитки {tt_name(w)}. Жду подтверждения от стратегии до {until} (UTC+7)")
                    break
            checked[x["key"]] = T + 300000
        for key, w in list(win.items()):
            if w["ticker"] != ticker or key not in win: continue
            if now > w["until"]: continue
            d = signal(cfg, c, out, btc, [bar[1][3] for bar in b5])[0]
            if d != w["dir"] or ticker in state["pos"]: continue
            if short_blocked(cfg, d): log("TT " + skip_line(ticker)); continue     # окно остаётся открытым
            stop = out[cfg["stop_tf"]][1]
            if len(state["pos"]) >= cfg["max_open"]:
                send(f"лимит {cfg['max_open']} позиций достигнут, пропускаю: {ticker} (TT, уровень {w['level']:g})")
                state.setdefault("seen", {})[ticker] = {"dir": d, "entry": c, "stop": stop, "time": T}
            else:
                tp = take(cfg, c, stop)
                send(msg_entry(cfg, ticker, d, c, stop, out) + f"\nTT + стратегия: подтверждено, уровень {w['level']:g}")
                rec = {"dir": d, "entry": c, "stop": stop, "time": T, "usd": cfg["margin_usd"] * cfg["leverage"]}
                if tp: rec["tp"] = tp
                state["pos"][ticker] = rec
                state.get("seen", {}).pop(ticker, None)
            for k2 in [k for k, v in win.items() if v["ticker"] == ticker and v["dir"] == d]: del win[k2]
            changed = True
    for key, w in list(win.items()):
        if now > w["until"]:
            send(f"TT: {w['ticker']} {'LONG' if w['dir'] == 1 else 'SHORT'} {w['level']:g}: подтверждения не было")
            del win[key]; changed = True
    save_state(state)
    return changed


def tt_dry(cfg):
    levels = tt_load()
    print(f"\nУровни TT с reached=0: {len(levels)}" if os.path.exists(TT_PATH) else "\ntt_levels.csv не найден")
    cache = {}
    for x in levels:
        sym = x["ticker"] + "USDT"
        try:
            if x["ticker"] not in cache:
                cache[x["ticker"]] = tf_states(sym) if has_contract(sym) else "нет контракта"
            r = cache[x["ticker"]]
            if not isinstance(r, tuple): print(f"{tt_name(x):28} {r or 'мало данных'}"); continue
            T, c, out, b5 = r
            d = signal(cfg, c, out, btc_dir() if cfg["btc_filter"] else None, [bar[1][3] for bar in b5])[0]
            print(f"{tt_name(x):28} цена {fp(c)}, до уровня {(x['level'] / c - 1) * 100:+.1f}%, "
                  f"сигнал в эту сторону: {'да' if d == x['dir'] else 'нет'}")
        except Exception as e:
            print(f"{tt_name(x):28} ошибка: {e}")


def cycle(cfg, state, send, dry=False):
    btc = None
    if cfg["btc_filter"]:
        try: btc = btc_dir()
        except Exception as e: print("BTC filter error:", e)
    btc_ret24()
    if dry: print(btc24_txt())
    fails = 0
    seen = state.setdefault("seen", {})     # сигналы, учтённые без позиции (старт, лимит)
    first = not state.get("primed") and not state["pos"]
    new = []                                # новые входы — после всех выходов, чтобы слоты освободились
    quiet = set(state.get("quiet", []))     # монеты, чей текущий сигнал только запоминаем
    syms = cfg["coins"] + [x for x in state["pos"] if x not in cfg["coins"]]   # позиции вне списка тоже ведём

    def load(sym):
        try: return tf_states(sym + "USDT")
        except Exception: return None

    with ThreadPoolExecutor(4) as ex: data = dict(zip(syms, ex.map(load, syms)))
    count = {1: 0, -1: 0, "skip": 0}
    for sym in syms:
        r = data[sym]
        if r is None:      # не загрузилась — молча пропускаем на этот цикл
            fails += 1; continue
        T, c, out, b5 = r
        t60, l60 = out[60]
        pos = state["pos"].get(sym)
        closes = [x[1][3] for x in b5]
        d, d5, d60 = signal(cfg, c, out, btc, closes)
        if dry:
            if d:
                if short_blocked(cfg, d): count["skip"] += 1
                else: count[d] += 1
            arrows = " ".join(("▲" if out[m][0] == 1 else "▼") for m, _ in TF)
            ma = ("ок" if ma_ok(cfg, closes, out[5][0]) else "боковик") if cfg["ma_filter"] else "выкл"
            print(f"{sym:6} {arrows}  MA {ma:7}  до 5м линии {d5 if d5 is not None else float('nan'):5.1f}%  "
                  f"до 1ч линии {d60 if d60 is not None else float('nan'):5.1f}%  "
                  f"{'СИГНАЛ ' + ('LONG' if d == 1 else 'SHORT') if d else '-'}"
                  f"{' (пропуск: BTC за 24ч в плюсе)' if short_blocked(cfg, d) else ''}")
            continue
        silent = sym in quiet
        quiet.discard(sym)
        if pos:
            pd = pos["dir"]
            on = cfg["take_pct"] or cfg["take_rr"]
            tp = pos.get("tp") if on else None     # тейк выключен — не следим и не пишем
            hit = None
            for ts, (o_, h_, l_, c_) in b5:
                if ts <= pos["time"]: continue
                # в одной свече и стоп, и тейк — считаем стопом
                if (pd == 1 and l_ <= pos["stop"]) or (pd == -1 and h_ >= pos["stop"]): hit = "stop"; break
                if tp and ts >= pos.get("tp_since", 0) and ((pd == 1 and h_ >= tp) or (pd == -1 and l_ <= tp)): hit = "tp"; break
            usd = pos.get("usd")                    # у старых позиций размер другой, сумму не считаем
            def money(price):
                v = usd * (price / pos["entry"] - 1) * pd if usd else None
                return f", результат ≈ {v:+.2f}$" if usd else ""
            orders = "стоп- и тейк-ордера" if tp else "стоп-ордер"
            if hit == "stop":
                send(f"❌ СТОП {sym}: цена дошла до {fp(pos['stop'])}, это {(pos['stop'] / pos['entry'] - 1) * 100 * pd:+.1f}%{money(pos['stop'])}. "
                     f"Позиция закрыта{', убери тейк-ордер' if tp else ''}, жду новый сигнал.")
            elif hit == "tp":
                send(f"✅ ТЕЙК {sym}: цена дошла до {fp(tp)}, это {(tp / pos['entry'] - 1) * 100 * pd:+.1f}%{money(tp)}. "
                     "Позиция закрыта, убери стоп-ордер, жду новый сигнал.")
            elif t60 != pd:
                pl = (c / pos["entry"] - 1) * 100 * pd
                send(f"⚪ ВЫХОД {sym}: 1ч тренд развернулся — закрывай {'лонг' if pd == 1 else 'шорт'} "
                     f"и убери {orders}.\nВход был {fp(pos['entry'])}, сейчас {fp(c)} ({pl:+.1f}% без плеча{money(c)}).")
            if hit or t60 != pd:
                del state["pos"][sym]; save_state(state)
            elif on and "tp" not in pos:       # открыта до включения тейка: ставим и один раз сообщаем
                pos["tp"] = take(cfg, pos["entry"], pos["stop"]); pos["tp_since"] = int(time.time()) // 300 * 300000
                gain = (c / pos["entry"] - 1) * 100 * pd
                reached = gain >= take_pct(pos["entry"], pos["tp"])
                send(f"🎯 {'ЛОНГ' if pd == 1 else 'ШОРТ'} {sym}: " +
                     (f"уже {gain:+.1f}%, больше тейка — фиксируй по рынку" if reached
                      else f"поставь тейк {fp(pos['tp'])} (вход {fp(pos['entry'])}, сейчас {gain:+.1f}%)"))
                if reached: pos["tp"] = None      # тейк не ставим, дальше ведём по стопу и развороту 1ч
                save_state(state)
        else:
            old = seen.get(sym)
            if old:                          # учтённый сигнал «живёт», пока не стоп и не разворот 1ч
                od = old["dir"]
                stopped = any(ts > old["time"] and ((od == 1 and l_ <= old["stop"]) or (od == -1 and h_ >= old["stop"]))
                              for ts, (o_, h_, l_, c_) in b5)
                if stopped or t60 != od:
                    del seen[sym]; old = None; save_state(state)
            if d and not old and sym in cfg["coins"]:      # обычные входы только по своему списку
                if silent: seen[sym] = {"dir": d, "entry": c, "stop": out[cfg["stop_tf"]][1], "time": T}
                elif short_blocked(cfg, d): log(skip_line(sym))   # в seen не пишем: сможет войти позже
                else: new.append((sym, d, c, out, T))
    if not dry: state["quiet"] = sorted(quiet); save_state(state)
    else:
        print(f"\nМонет в списке: {len(cfg['coins'])}, без данных: {fails}. Сигналов сейчас: лонг {count[1]}, "
              f"шорт {count[-1]}; шортов отсечено по BTC: {count['skip']}")
    skipped = []
    for sym, d, c, out, T in new:
        stop = out[cfg["stop_tf"]][1]
        rec = {"dir": d, "entry": c, "stop": stop, "time": T}
        if first or len(state["pos"]) >= cfg["max_open"]:
            seen[sym] = rec
            if not first: skipped.append(sym)
        else:
            tp = take(cfg, c, stop)
            send(msg_entry(cfg, sym, d, c, stop, out))
            rec["usd"] = cfg["margin_usd"] * cfg["leverage"]
            if tp: rec["tp"] = tp
            state["pos"][sym] = rec
        save_state(state)
    if skipped:
        send(f"лимит {cfg['max_open']} позиций достигнут, пропускаю: {', '.join(skipped)}")
    if not dry and fails < len(cfg["coins"]) / 2:
        state["primed"] = True; save_state(state)
    return fails


def main():
    args = sys.argv[1:]
    cfg = load_cfg()
    dry = "--dry" in args
    if dry:
        refresh_coins(cfg, {})
        print(f"Проверка {len(cfg['coins'])} монет (Bybit), {datetime.now():%d.%m %H:%M}")
        print("порядок: 5м 15м 30м 1ч 4ч")
        cycle(cfg, {"pos": {}}, print, dry=True); tt_dry(cfg); return
    if not cfg["telegram_token"]:
        print("Впиши telegram_token в config.json (получить у @BotFather)."); return
    if not ensure_chat(cfg): return

    def send(text):
        print(datetime.now().strftime("%d.%m %H:%M"), text.replace("\n", " | "))
        try: tg_send(cfg, text)
        except Exception as e: print("Telegram ошибка:", e)

    if "--test" in args:
        send("✅ Тест: бот на связи."); return
    state = load_state()
    refresh_coins(cfg, state, startup=True); save_state(state)
    send(f"✅ Бот запущен. Слежу за {len(cfg['coins'])} монетами, маржа {cfg['margin_usd']:g}$ с плечом x{cfg['leverage']:g}, "
         f"фильтр BTC {'вкл' if cfg['btc_filter'] else 'выкл'}.")
    last = None; bad = 0; alerted = False
    while True:
        now = time.time(); bar = int(now) // 300
        if bar != last and (now % 300 >= 10 or last is None):
            last = bar
            if refresh_coins(cfg, state): save_state(state)
            tt_step(cfg, state, send)
            fails = cycle(cfg, state, send)
            bad = bad + 1 if fails >= len(cfg["coins"]) // 2 else 0
            if bad >= 3 and not alerted:
                send("⚠️ Бот не может получить данные с Bybit уже 3 цикла подряд."); alerted = True
            if bad == 0: alerted = False
        time.sleep(5)


if __name__ == "__main__":
    main()
