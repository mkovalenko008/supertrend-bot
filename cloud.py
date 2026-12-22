#!/usr/bin/env python3
"""Запуск bot.py на GitHub Actions. Правила стратегии целиком в bot.py, здесь только
свечи (Bitget USDT-фьючерсы), доставка сообщений, сохранение state.json и цикл."""
import bisect, gzip, json, os, subprocess, sys, threading, time, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import bot

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_PATH = os.path.join(HERE, "cache.json.gz")
API = "https://api.bitget.com/api/v2/mix/market/"
GRAN = {5: "5m", 15: "15m", 30: "30m", 60: "1H", 240: "4H"}
CACHE, FRESH = {}, {}
PERIOD = 7200                                    # проверка раз в 2 часа
TZ = 7 * 3600                                    # время в сообщениях и границы периодов: UTC+7
_lock, _next = threading.Lock(), [0.0]


def api(path, **q):
    q["productType"] = "USDT-FUTURES"
    with _lock:                                  # не чаще ~14 запросов в секунду
        wait = _next[0] - time.time()
        _next[0] = max(_next[0], time.time()) + 0.07
    if wait > 0: time.sleep(wait)
    r = bot.http(API + path + "?" + urllib.parse.urlencode(q))
    if r.get("code") != "00000": raise RuntimeError(f"Bitget: {r.get('msg')}")
    return r["data"]


def rows(data):
    return {int(x[0]): tuple(float(v) for v in x[1:5]) for x in data}


def update(sym, m, pages):
    """Та же глубина, что в bot.py (pages*1000 свечей); докачиваются только новые."""
    need, step = pages * 1000, m * 60000
    old = CACHE.get((sym, m))
    missing = (int(time.time() * 1000) - max(old)) // step + 3 if old else need
    if old and missing < 1000:
        bars = dict(old)
        bars.update(rows(api("candles", symbol=sym, granularity=GRAN[m], limit=max(missing, 5))))
    else:
        bars = rows(api("candles", symbol=sym, granularity=GRAN[m], limit=1000))
        while bars and len(bars) < need:
            more = rows(api("history-candles", symbol=sym, granularity=GRAN[m], limit=200, endTime=min(bars)))
            more = {t: v for t, v in more.items() if t not in bars}
            if not more: break
            bars.update(more)
    bars = {t: bars[t] for t in sorted(bars)[-need:]}
    CACHE[(sym, m)] = bars
    return list(bars.items())


def prefetch(coins):
    FRESH.clear()
    def one(key):
        try: FRESH[key[:2]] = update(*key)
        except Exception as e: FRESH[key[:2]] = e
    keys = [(c + "USDT", m, p) for c in coins for m, p in bot.TF]
    with ThreadPoolExecutor(8) as ex: list(ex.map(one, keys))


def kline(sym, interval, pages=1):
    r = FRESH.get((sym, int(interval)))
    if r is None: r = update(sym, int(interval), pages)
    if isinstance(r, Exception): raise r
    return r


bot.kline = kline


def btc_dir_1h():
    """Направление SuperTrend BTC на последней закрытой 1ч свече (в bot.py фильтр был по 4ч)."""
    bars = bot.kline("BTCUSDT", 60, 1)
    res = bot.st(bars)
    k = int(time.time() * 1000) // 3600000 * 3600000
    return res[bisect.bisect_left([x[0] for x in bars], k) - 1][0]


bot.btc_dir = btc_dir_1h


def load_cache():
    try:
        for s, m, b in json.load(gzip.open(CACHE_PATH, "rt")):
            CACHE[(s, m)] = {t: tuple(v) for t, *v in b}
    except Exception as e:
        print("Кэш свечей не загружен:", type(e).__name__)


def save_cache():
    with gzip.open(CACHE_PATH, "wt", compresslevel=3) as f:
        json.dump([[s, m, [[t, *v] for t, v in b.items()]] for (s, m), b in CACHE.items()], f)


_save_state = bot.save_state


bot.save_state = _save_state      # во время проверки только файл, в репозиторий после отправки


def sync():
    if os.environ.get("GIT_SYNC") != "1": return
    git = lambda *a: subprocess.run(["git", "-C", HERE, *a]).returncode
    git("add", "state.json")
    if git("diff", "--cached", "--quiet") != 0: git("commit", "-qm", "state [skip ci]")
    for k in range(5):
        if git("push", "-q") == 0: return
        git("pull", "-q", "--rebase"); time.sleep(2 + k)
    print("ВНИМАНИЕ: state.json не отправлен в репозиторий")




def send(cfg, text):
    print(datetime.now().strftime("%d.%m %H:%M"), text.replace("\n", " | "))
    url = f"https://api.telegram.org/bot{cfg['telegram_token']}/sendMessage"
    data = urllib.parse.urlencode({"chat_id": cfg["telegram_chat_id"], "text": text}).encode()
    for k in range(6):
        try:
            urllib.request.urlopen(url, data=data, timeout=20).read()
            time.sleep(1.1)                      # лимит Telegram: около 1 сообщения в секунду
            return True
        except urllib.error.HTTPError as e:
            wait = 3 + k
            if e.code == 429:
                try: wait = json.load(e)["parameters"]["retry_after"] + 1
                except Exception: pass
            print("Telegram ошибка: HTTP", e.code); time.sleep(wait)
        except Exception as e:
            print("Telegram ошибка:", type(e).__name__); time.sleep(3 + k)
    return False


REPORT_HOUR = 10        # ежедневный отчёт по открытым сделкам (время Бангкока, UTC+7)
MIN_RR = 1.5            # «ещё можно зайти», пока до тейка хотя бы в 1.5 раза дальше, чем до стопа


def eta(stop_pct):
    """Сколько обычно шло до тейка (средняя половина случаев): бэктест 90 дней, стоп 30м, тейк 1:2."""
    return "3–10 дн" if stop_pct < 6 else "6–13 дн" if stop_pct < 9 else "6–14 дн"


def report(cfg, pos, prices, now):
    """(заголовок, строки): куда ещё можно зайти, где поздно и старые сделки без тейка."""
    ready, late, old = [], [], []
    for sym, p in pos.items():
        c = prices.get(sym + "USDT")
        if not c: continue
        d, side = p["dir"], "🔴 ШОРТ" if p["dir"] == -1 else "🟢 ЛОНГ"
        age = (now * 1000 - p["time"]) / 86400000
        new = " 🆕" if age < 1 else ""
        move = (c / p["entry"] - 1) * 100 * d
        tp = p.get("tp")
        if not tp:
            old.append((move, f"{sym} {move:+.1f}%")); continue
        risk, reward = (c - p["stop"]) * d, (tp - c) * d
        head = f"{side} {sym}{new}: сейчас {bot.fp(c)} (бот вошёл {bot.fp(p['entry'])}, {move:+.1f}%)"
        if risk <= 0 or reward <= 0:
            late.append((0, f"{head} — уже у {'стопа' if risk <= 0 else 'тейка'}, жду проверку")); continue
        rr = reward / risk
        line = (f"{head}, стоп {bot.fp(p['stop'])} ({risk / c * 100:.1f}%), тейк {bot.fp(tp)} "
                f"({reward / c * 100:.1f}%), 1:{rr:.1f}, открыта {age:.1f} дн")
        if rr >= MIN_RR:
            ready.append((rr, line + f", до тейка обычно {eta(abs(p['stop'] / p['entry'] - 1) * 100)}"))
        else:
            late.append((rr, line))
    lines = [f"\n✅ МОЖНО ЗАЙТИ ({len(ready)}):"] + [x for _, x in sorted(ready, reverse=True)]
    lines += [f"\n⛔ ПОЗДНО, движение ушло ({len(late)}):"] + [x for _, x in sorted(late)]
    if old:
        lines += [f"\nСтарые сделки без тейка ({len(old)}), по новым правилам не вход; от входа бота:",
                  *(", ".join(x for _, x in sorted(old, reverse=True)[i:i + 8]) for i in range(0, len(old), 8))]
    title = (f"📋 Отчёт {stamp(now)} (UTC+7). Открытых: {len(pos)}. 🆕 = за последние сутки.\n"
             "Время до тейка — по истории; до тейка доходит около половины сделок.")
    return title, lines


def pack_report(title, lines, limit=3900):
    """Как pack, но сохраняет пустые строки между разделами."""
    parts, cur = [], title
    for line in lines:
        if len(cur) + len(line) + 1 > limit:
            parts.append(cur); cur = line.lstrip("\n")
        else:
            cur += "\n" + line
    return parts + [cur]


def daily_report(cfg, state, now):
    day = time.strftime("%Y-%m-%d", time.gmtime(now + TZ))
    if state.get("report") == day or time.gmtime(now - 90 + TZ).tm_hour < REPORT_HOUR: return
    try:
        prices = {x["symbol"]: float(x["lastPr"]) for x in api("tickers") if x.get("lastPr")}
    except Exception as e:
        print("Отчёт: нет цен:", type(e).__name__); return
    for part in pack_report(*report(cfg, state["pos"], prices, now)): send(cfg, part)
    state["report"] = day; bot.save_state(state); sync()


def short_entry(cfg, sym, d, c, stop, out):
    """Одна строка на монету; расчёт позиции тот же, что в bot.msg_entry."""
    stop_pct = abs(c - stop) / c * 100
    tp = bot.take(cfg, c, stop)
    pos_usd = cfg["margin_usd"] * cfg["leverage"]
    return (f"{'🟢 ЛОНГ' if d == 1 else '🔴 ШОРТ'} {sym}: вход {bot.fp(c)}, стоп {bot.fp(stop)} "
            f"({stop_pct:.1f}%, ≈-{pos_usd * stop_pct / 100:.2f}$)"
            + (f", тейк {bot.fp(tp)} ({stop_pct * cfg['take_rr']:.1f}%, ≈+{pos_usd * stop_pct * cfg['take_rr'] / 100:.2f}$)" if tp else "")
            + (f", до тейка обычно {eta(stop_pct)}" if tp else "")
            + (" ⚠️ стоп близко к ликвидации, пропусти" if bot.liq_warn(cfg, stop_pct) else "")
            + (f"; MA{cfg['ma_period']}: цена {'выше' if d == 1 else 'ниже'}, наклон {'вверх' if d == 1 else 'вниз'}"
               if cfg["ma_filter"] else ""))


bot.msg_entry = short_entry


def pack(title, lines, limit=3900):
    """Одно сообщение; на части делится только если не влезает в лимит Telegram."""
    parts, cur = [], title
    for line in lines:
        line = line.replace("\n", " ")
        if len(cur) + len(line) + 1 > limit:
            parts.append(cur); cur = line
        else:
            cur += "\n" + line
    return parts + [cur]


def slot(t):
    return int(t + TZ) // PERIOD


def stamp(t):
    return time.strftime("%d.%m.%Y %H:%M", time.gmtime(t + TZ))


def watch_list(coins, state):
    """Монеты из списка плюс все с открытой позицией, даже если они из списка выпали."""
    return coins + [c for c in state["pos"] if c not in coins]


def config():
    cfg = dict(bot.DEFAULT)
    cfg.update(json.load(open(os.path.join(HERE, "settings.json"), encoding="utf-8")))
    cfg["telegram_token"] = os.environ.get("TELEGRAM_TOKEN", "").strip()
    cfg["telegram_chat_id"] = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    return cfg


def main():
    mode = os.environ.get("MODE") or (sys.argv[1] if len(sys.argv) > 1 else "run")
    cfg = config(); coins = cfg["coins"]
    if mode == "dry":
        load_cache(); prefetch(coins)
        print(f"Проверка {len(coins)} монет (Bitget), {datetime.now():%d.%m %H:%M} UTC")
        print("порядок: 5м 15м 30м 1ч 4ч")
        fails = bot.cycle(cfg, {"pos": {}}, print, dry=True)
        print("Монет без данных:", fails)
        sys.exit(1 if fails > len(coins) // 10 else 0)
    if not (cfg["telegram_token"] and cfg["telegram_chat_id"]):
        print("Секреты TELEGRAM_TOKEN и TELEGRAM_CHAT_ID не заданы."); sys.exit(1)
    if mode == "test":
        sys.exit(0 if send(cfg, "✅ Тест: бот на связи (GitHub).") else 1)
    state = bot.load_state()
    if not state.get("started"):
        send(cfg, f"✅ Бот запущен на GitHub. Слежу за {len(coins)} монетами, маржа {cfg['margin_usd']:g}$, плечо x{cfg['leverage']:g}.")
        state["started"] = True; bot.save_state(state); sync()
    load_cache()
    end = time.time() + float(os.environ.get("RUN_SECONDS", 19500))
    while time.time() < end:
        now = time.time()
        # +60 с: 5-минутная свеча на границе периода уже закрыта
        if slot(now - 60) != state.get("slot"):
            watch = watch_list(coins, state)
            send(cfg, f"🔄 Проверка {stamp(now)} (UTC+7). Монет: {len(watch)}, "
                      f"открытых позиций: {len(state['pos'])}.")
            state["slot"] = slot(now - 60); bot.save_state(state); sync()
            prefetch(watch)
            found = []
            fails = bot.cycle({**cfg, "coins": watch}, state, found.append)
            title = (f"Итог проверки {stamp(now)}: сигналов {len(found)}, на каждую маржа {cfg['margin_usd']:g}$, плечо x{cfg['leverage']:g}, позиция {cfg['margin_usd'] * cfg['leverage']:g}$. "
                     "Стоп и тейк ставь ордерами на бирже; выход по развороту 1ч я напишу."
                     if found else f"Итог проверки {stamp(now)}: новых сигналов нет.")
            for part in pack(title, found): send(cfg, part)
            sync()
            print(f"{stamp(time.time())} цикл: {time.time() - now:.0f} с, без данных {fails}, "
                  f"позиций {len(state['pos'])}", flush=True)
            if fails >= len(watch) // 2:
                send(cfg, "⚠️ Бот не смог получить данные с Bitget по большинству монет.")
        daily_report(cfg, state, time.time())
        time.sleep(20)
    save_cache()


if __name__ == "__main__":
    main()
