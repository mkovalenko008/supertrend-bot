#!/usr/bin/env python3
"""
Бот-уведомления: Мультитаймфрейм SuperTrend (основная стратегия).

Правила (те же, что в индикаторе и в бэктесте):
  ВХОД   : 5м, 15м, 30м и 1ч тренды в одну сторону + 4ч тренд туда же (ATR 150, множитель 12);
           цена не дальше 2% от 5-минутной линии и не дальше 20% от 1-часовой.
           Необязательно: фильтр BTC 4ч (btc_filter в config.json).
  СТОП   : за 30-минутной линией на момент входа (stop_tf; стоп-ордер на бирже, не двигается).
  ТЕЙК   : 1:2 от расстояния до стопа (take_rr; 0 — без тейка).
  ВЫХОД  : по стопу, тейку или когда 1-часовой тренд разворачивается. Потом можно входить снова.

Запуск:
  python3 bot.py          работает и присылает сигналы в Telegram
  python3 bot.py --dry    один проход: покажет состояние монет, ничего не отправляет
  python3 bot.py --test   отправит тестовое сообщение в Telegram
Нужен только Python 3.8+, сторонние библиотеки не требуются.
"""
import json, os, sys, time, bisect, urllib.request, urllib.parse
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(HERE, "config.json")
STATE_PATH = os.path.join(HERE, "state.json")

DEFAULT = {
    "telegram_token": "",
    "telegram_chat_id": "",
    "margin_usd": 5,        # маржа на каждую сделку
    "leverage": 5,          # одно плечо на все сделки; позиция = margin_usd * leverage
    "btc_filter": False,
    "max_dist_5m_percent": 2.0,
    "max_dist_1h_percent": 20.0,
    "ma_filter": True,
    "ma_period": 125,
    "ma_slope_bars": 30,
    "stop_tf": 30,
    "take_rr": 2,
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
        r = http("https://api.bybit.com/v5/market/kline?" + urllib.parse.urlencode(q))
        lst = r.get("result", {}).get("list", [])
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
    """Цена тейка: take_rr расстояний до стопа в сторону сделки; None, если тейк выключен."""
    return c + (c - stop) * cfg["take_rr"] if cfg["take_rr"] else None


def liq_warn(cfg, stop_pct):
    """Ликвидация ≈ в 100/плечо % от входа минус поддерживающая маржа (берём запас 3%)."""
    return "⚠️ Стоп близко к ликвидации — пропусти сделку\n" if stop_pct > 100 / cfg["leverage"] - 3 else ""


def msg_entry(cfg, sym, d, c, stop, out):
    stop_pct = abs(c - stop) / c * 100
    tp = take(cfg, c, stop)
    tp_txt = (f"Тейк: {fp(tp)}  (1:{cfg['take_rr']:g}, {stop_pct * cfg['take_rr']:.1f}%) — поставь тейк-ордер\n"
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
            + (f", по тейку ≈ +{pos_usd * stop_pct * cfg['take_rr'] / 100:.2f}$" if tp else "") + "\n"
            + liq_warn(cfg, stop_pct) +
            f"Тренд 5м/15м/30м/1ч/4ч: все {'вверх' if d == 1 else 'вниз'}\n"
            f"{ma_txt}"
            f"Если раньше стопа{' и тейка' if tp else ''} развернётся 1ч тренд — напишу закрывать.")


def cycle(cfg, state, send, dry=False):
    btc = None
    if cfg["btc_filter"]:
        try: btc = btc_dir()
        except Exception as e: print("BTC filter error:", e)
    fails = 0
    for sym in cfg["coins"]:
        s = sym + "USDT"
        try:
            r = tf_states(s)
        except Exception as e:
            print(datetime.now().strftime("%H:%M"), s, "ошибка:", e); fails += 1; time.sleep(0.5); continue
        if r is None:
            fails += 1; continue
        T, c, out, b5 = r
        t60, l60 = out[60]
        pos = state["pos"].get(sym)
        closes = [x[1][3] for x in b5]
        d, d5, d60 = signal(cfg, c, out, btc, closes)
        if dry:
            arrows = " ".join(("▲" if out[m][0] == 1 else "▼") for m, _ in TF)
            ma = ("ок" if ma_ok(cfg, closes, out[5][0]) else "боковик") if cfg["ma_filter"] else "выкл"
            print(f"{sym:6} {arrows}  MA {ma:7}  до 5м линии {d5 if d5 is not None else float('nan'):5.1f}%  "
                  f"до 1ч линии {d60 if d60 is not None else float('nan'):5.1f}%  "
                  f"{'СИГНАЛ ' + ('LONG' if d == 1 else 'SHORT') if d else '-'}")
            time.sleep(0.1); continue
        if pos:
            pd, tp = pos["dir"], pos.get("tp")      # у позиций, открытых до тейка, поля tp нет
            hit = None
            for ts, (o_, h_, l_, c_) in b5:
                if ts <= pos["time"]: continue
                # в одной свече и стоп, и тейк — считаем стопом
                if (pd == 1 and l_ <= pos["stop"]) or (pd == -1 and h_ >= pos["stop"]): hit = "stop"; break
                if tp and ((pd == 1 and h_ >= tp) or (pd == -1 and l_ <= tp)): hit = "tp"; break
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
        elif d:
            stop = out[cfg["stop_tf"]][1]; tp = take(cfg, c, stop)
            send(msg_entry(cfg, sym, d, c, stop, out))
            state["pos"][sym] = {"dir": d, "entry": c, "stop": stop, "time": T, "usd": cfg["margin_usd"] * cfg["leverage"]}
            if tp: state["pos"][sym]["tp"] = tp
            save_state(state)
        time.sleep(0.15)
    return fails


def main():
    args = sys.argv[1:]
    cfg = load_cfg()
    dry = "--dry" in args
    if dry:
        print(f"Проверка {len(cfg['coins'])} монет (Bybit), {datetime.now():%d.%m %H:%M}")
        print("порядок: 5м 15м 30м 1ч 4ч")
        cycle(cfg, {"pos": {}}, print, dry=True); return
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
    send(f"✅ Бот запущен. Слежу за {len(cfg['coins'])} монетами, маржа {cfg['margin_usd']:g}$ с плечом x{cfg['leverage']:g}, "
         f"фильтр BTC {'вкл' if cfg['btc_filter'] else 'выкл'}.")
    last = None; bad = 0; alerted = False
    while True:
        now = time.time(); bar = int(now) // 300
        if bar != last and (now % 300 >= 10 or last is None):
            last = bar
            fails = cycle(cfg, state, send)
            bad = bad + 1 if fails >= len(cfg["coins"]) // 2 else 0
            if bad >= 3 and not alerted:
                send("⚠️ Бот не может получить данные с Bybit уже 3 цикла подряд."); alerted = True
            if bad == 0: alerted = False
        time.sleep(5)


if __name__ == "__main__":
    main()
