#!/usr/bin/env python3
"""Запуск bot.py на GitHub Actions. Правила стратегии целиком в bot.py, здесь только
свечи (Bitget USDT-фьючерсы), доставка сообщений, сохранение state.json и цикл."""
import base64, bisect, calendar, re, gzip, json, os, subprocess, sys, threading, time, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import bot

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_PATH = os.path.join(HERE, "cache.json.gz")
API = "https://api.bitget.com/api/v2/mix/market/"
GRAN = {5: "5m", 15: "15m", 30: "30m", 60: "1H", 240: "4H"}
CACHE, FRESH = {}, {}
BUSY_HOURS = range(20, 24)                       # американская сессия: раз в час, остальное время раз в 2 часа
TZ = 7 * 3600                                    # время в сообщениях и границы периодов: UTC+7
_lock, _next = threading.Lock(), [0.0]


def api(path, **q):
    q["productType"] = "USDT-FUTURES"
    with _lock:                                  # не чаще ~14 запросов в секунду
        wait = _next[0] - time.time()
        _next[0] = max(_next[0], time.time()) + 0.07
    if wait > 0: time.sleep(wait)
    for k in range(4):                           # повтор при ошибке и лимите запросов
        r = bot.http(API + path + "?" + urllib.parse.urlencode(q))
        if r.get("code") == "00000": return r["data"]
        time.sleep(1 + k)
    raise RuntimeError(f"Bitget: {r.get('msg')}")


def candles(**q):
    """Свечи с повтором, если пришёл пустой ответ."""
    for k in range(3):
        data = api("candles", **q)
        if data: return data
        time.sleep(1 + k)
    raise RuntimeError("Bitget: пустой ответ")


def rows(data):
    return {int(x[0]): tuple(float(v) for v in x[1:5]) for x in data}


def update(sym, m, pages):
    """Та же глубина, что в bot.py (pages*1000 свечей); докачиваются только новые."""
    need, step = pages * 1000, m * 60000
    old = CACHE.get((sym, m))
    missing = (int(time.time() * 1000) - max(old)) // step + 3 if old else need
    if old and missing < 1000:
        bars = dict(old)
        bars.update(rows(candles(symbol=sym, granularity=GRAN[m], limit=max(missing, 5))))
    else:
        bars = rows(candles(symbol=sym, granularity=GRAN[m], limit=1000))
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
    with ThreadPoolExecutor(4) as ex: list(ex.map(one, keys))


def kline(sym, interval, pages=1):
    r = FRESH.get((sym, int(interval)))
    if r is None: r = update(sym, int(interval), pages)
    if isinstance(r, Exception): raise r
    return r


bot.kline = kline


def bitget_universe(cfg):
    """Как bot.fetch_universe, но по Bitget: isRwa отсекает акции, ETF, сырьё и индексы.
    launchTime у Bitget пустой, поэтому возраст листинга — по числу дневных свечей."""
    crypto = {x["symbol"] for x in api("contracts")
              if x.get("symbolStatus") == "normal" and x.get("isRwa") != "YES" and x["symbol"].endswith("USDT")}
    turnover = {x["symbol"]: float(x.get("usdtVolume") or 0) for x in api("tickers")}
    out = []
    for s in sorted(crypto, key=lambda s: -turnover.get(s, 0)):
        if s[:-4] in cfg["exclude"]: continue
        if len(api("candles", symbol=s, granularity="1D", limit=40)) <= bot.MIN_AGE // 86400: continue
        out.append(s[:-4])
        if len(out) == cfg["max_coins"]: break
    return out


bot.fetch_universe = bitget_universe


def btc_dir_1h():
    """Направление SuperTrend BTC на последней закрытой 1ч свече (в bot.py фильтр был по 4ч)."""
    bars = bot.kline("BTCUSDT", 60, 1)
    res = bot.st(bars)
    k = int(time.time() * 1000) // 3600000 * 3600000
    return res[bisect.bisect_left([x[0] for x in bars], k) - 1][0]


bot.btc_dir = btc_dir_1h
bot.BTC_TF = "1ч"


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
    print(datetime.now().strftime("%d.%m %H:%M"), redact(text))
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
LATE = 0.25             # «поздно», если цена уже прошла в плюс больше четверти расстояния до стопа


def report(cfg, pos, prices, now):
    """(заголовок, строки): куда по открытым сделкам ещё можно зайти и где поздно."""
    ready, late, paused = [], [], []
    for sym, p in pos.items():
        c = prices.get(sym + "USDT")
        if not c: continue
        d, side = p["dir"], "🔴 ШОРТ" if p["dir"] == -1 else "🟢 ЛОНГ"
        age = (now * 1000 - p["time"]) / 86400000
        move = (c / p["entry"] - 1) * 100 * d
        head = (f"{side} {sym}{' 🆕' if age < 1 else ''}: сейчас {bot.fp(c)} (бот вошёл {bot.fp(p['entry'])}, "
                f"{move:+.1f}%)")
        risk = (c - p["stop"]) * d
        if risk <= 0:
            late.append((move, f"{head} — уже у стопа, жду проверку")); continue
        line = f"{head}, стоп {bot.fp(p['stop'])} ({risk / c * 100:.1f}%), открыта {age:.1f} дн" + (f", тейк {bot.fp(p['tp'])}" if p.get("tp") else "")
        ok = (c - p["entry"]) * d <= LATE * abs(p["entry"] - p["stop"])
        if ok: line += f"; {bot.btc_advice(d)}"
        (late if not ok else paused if bot.short_blocked(cfg, d) else ready).append((move, line))
    lines = [f"\n✅ МОЖНО ЗАЙТИ ({len(ready)}):"] + [x for _, x in sorted(ready)]
    lines += [f"\n⛔ ПОЗДНО, движение ушло ({len(late)}):"] + [x for _, x in sorted(late)]
    if paused:
        lines += [f"\n⏸ ШОРТЫ НЕ БРАТЬ, {bot.btc24_txt()} ({len(paused)}):"] + [x for _, x in sorted(paused)]
    title = (f"📋 Отчёт {stamp(now)} (UTC+7). Открытых: {len(pos)} из лимита {cfg['max_open']}. "
             "🆕 = за последние сутки.")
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


def tickers():
    return {x["symbol"]: float(x["lastPr"]) for x in api("tickers") if x.get("lastPr")}


def open_summary(pos, prices):
    """Открытые позиции: тикер и % цены в сторону сделки (без плеча), от лучшей к худшей."""
    rows, none = [], []
    for sym, p in pos.items():
        c = prices.get(sym + "USDT")
        side = "шорт" if p["dir"] == -1 else "лонг"
        if c: rows.append(((c / p["entry"] - 1) * 100 * p["dir"], sym, side))
        else: none.append(f"▫️ {sym} {side}: нет цены")
    if not (rows or none): return []
    return ["", "Открытые позиции (% без плеча):"] + [
        f"{'🟢' if v >= 0 else '🔻'} {sym} {side} {v:+.1f}%" for v, sym, side in sorted(rows, reverse=True)] + none


def daily_report(cfg, state, now):
    day = time.strftime("%Y-%m-%d", time.gmtime(now + TZ))
    if state.get("report") == day or time.gmtime(now - 90 + TZ).tm_hour < REPORT_HOUR: return
    try:
        prices = tickers()
    except Exception as e:
        print("Отчёт: нет цен:", type(e).__name__); return
    FRESH.pop(("BTCUSDT", 5), None); FRESH.pop(("BTCUSDT", 60), None); bot.btc_ret24()     # свежие свечи, не с прошлой проверки
    for part in pack_report(*report(cfg, state["pos"], prices, now)): send(cfg, part)
    state["report"] = day; bot.save_state(state); sync()


def short_entry(cfg, sym, d, c, stop, out):
    """Одна строка на монету; расчёт позиции тот же, что в bot.msg_entry."""
    stop_pct = abs(c - stop) / c * 100
    tp = bot.take(cfg, c, stop)
    pos_usd = cfg["margin_usd"] * cfg["leverage"]
    return (f"{'🟢 ЛОНГ' if d == 1 else '🔴 ШОРТ'} {sym}: вход {bot.fp(c)}, стоп {bot.fp(stop)} "
            f"({stop_pct:.1f}%, ≈-{pos_usd * stop_pct / 100:.2f}$)"
            + (f", тейк {bot.fp(tp)} ({bot.take_pct(c, tp):.1f}%, ≈+{pos_usd * bot.take_pct(c, tp) / 100:.2f}$)" if tp else "")
            + (" ⚠️ стоп близко к ликвидации, пропусти" if bot.liq_warn(cfg, stop_pct) else "")
            + (f"; MA{cfg['ma_period']}: цена {'выше' if d == 1 else 'ниже'}, наклон {'вверх' if d == 1 else 'вниз'}"
               if cfg["ma_filter"] else "")
            + f"; {bot.btc_advice(d)}")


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
    """Номер часа, с которого начался текущий период: проверка идёт, когда он меняется."""
    h = int(t + TZ) // 3600
    return h if h % 24 in BUSY_HOURS else h - h % 2


def stamp(t):
    return time.strftime("%d.%m.%Y %H:%M", time.gmtime(t + TZ))


def watch_list(coins, state):
    """Монеты из списка плюс все с открытой позицией, даже если они из списка выпали."""
    return coins + [c for c in state["pos"] if c not in coins]


ENC_PATH = os.path.join(HERE, "tt_levels.enc")
_sealed = {}


def crypt(data, decrypt=False):
    """AES-256 через openssl, ключ из секрета TT_KEY. Тем же способом шифрует скрипт на Mac."""
    cmd = ["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "100000", "-md", "sha256", "-salt", "-pass", "env:TT_KEY"]
    return subprocess.run(cmd + (["-d"] if decrypt else []), input=data, capture_output=True, check=True).stdout


def tt_fetch():
    """Свежий tt_levels.enc из репозитория -> tt_levels.csv (он в .gitignore)."""
    if not os.environ.get("TT_KEY"): return
    try:
        if os.environ.get("GIT_SYNC") == "1":
            subprocess.run(["git", "-C", HERE, "fetch", "-q", "origin", "main"], check=True, capture_output=True, timeout=60)
            data = subprocess.run(["git", "-C", HERE, "show", "origin/main:tt_levels.enc"],
                                  check=True, capture_output=True).stdout
        else:
            data = open(ENC_PATH, "rb").read()
        text = crypt(data, decrypt=True)
        if not os.path.exists(bot.TT_PATH) or open(bot.TT_PATH, "rb").read() != text:
            with open(bot.TT_PATH, "wb") as f: f.write(text)
    except Exception as e:
        print("TT: файл уровней не получен:", type(e).__name__)


def save_state_sealed(state):
    """state.json лежит в открытом репозитории, поэтому раздел tt пишется зашифрованным."""
    out = {k: v for k, v in state.items() if k != "tt"}
    if state.get("tt") and os.environ.get("TT_KEY"):
        raw = json.dumps(state["tt"], sort_keys=True).encode()
        if _sealed.get("raw") != raw:
            _sealed.update(raw=raw, enc=base64.b64encode(crypt(raw)).decode())
        out["tt_enc"] = _sealed["enc"]
    _save_state(out)


def load_state_sealed():
    state = _load_state()
    enc = state.pop("tt_enc", None)
    if enc and os.environ.get("TT_KEY"):
        try: state["tt"] = json.loads(crypt(base64.b64decode(enc), decrypt=True))
        except Exception as e: print("TT: состояние не расшифровано:", type(e).__name__)
    return state


_load_state = bot.load_state
bot.load_state, bot.save_state = load_state_sealed, save_state_sealed


def redact(text):
    """Что печатать в открытый лог: без строк про уровни TT."""
    return " | ".join("[TT]" if "TT" in x or "нет контракта" in x else x for x in text.split("\n"))


def bitget_has_contract(sym):
    return any(x["symbol"] == sym and x.get("symbolStatus") == "normal" for x in api("contracts"))


def bitget_tt_updated():
    """В репозитории mtime = время скачивания, поэтому берём дату из первой строки файла."""
    with open(bot.TT_PATH, encoding="utf-8-sig") as f:
        m = re.search(r"\d{4}-\d{2}-\d{2}", f.readline())
    return calendar.timegm(time.strptime(m.group(), "%Y-%m-%d")) if m else os.path.getmtime(bot.TT_PATH)


bot.has_contract = bitget_has_contract
bot.log = lambda text: print(redact(text))
bot.tt_updated = bitget_tt_updated


def tt_pass(cfg, state):
    """Уровни TT проверяются каждые 5 минут, между большими проверками."""
    tt_fetch()
    if not (bot.tt_load() or state.get("tt", {}).get("win")): return
    FRESH.clear()
    found = []
    changed = bot.tt_step(cfg, state, found.append)
    if found:
        for part in pack(found[0].replace("\n", " "), found[1:]): send(cfg, part)
    if changed: sync()


def config():
    cfg = dict(bot.DEFAULT)
    cfg.update(json.load(open(os.path.join(HERE, "settings.json"), encoding="utf-8")))
    cfg["telegram_token"] = os.environ.get("TELEGRAM_TOKEN", "").strip()
    cfg["telegram_chat_id"] = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    return cfg


def main():
    mode = os.environ.get("MODE") or (sys.argv[1] if len(sys.argv) > 1 else "run")
    cfg = config()
    if mode == "dry":
        load_cache(); bot.refresh_coins(cfg, {}); coins = cfg["coins"]; prefetch(coins)
        print(f"Проверка {len(coins)} монет (Bitget), {datetime.now():%d.%m %H:%M} UTC")
        print("порядок: 5м 15м 30м 1ч 4ч")
        fails = bot.cycle(cfg, {"pos": {}}, print, dry=True)
        tt_fetch(); FRESH.clear()
        if not os.environ.get("GITHUB_ACTIONS"): bot.tt_dry(cfg)     # в открытый лог уровни не печатаем
        print("Монет без данных:", fails)
        sys.exit(1 if fails > len(coins) // 10 else 0)
    if not (cfg["telegram_token"] and cfg["telegram_chat_id"]):
        print("Секреты TELEGRAM_TOKEN и TELEGRAM_CHAT_ID не заданы."); sys.exit(1)
    if mode == "test":
        tt_fetch()
        print("Уровней TT получено:", len(bot.tt_load()))
        sys.exit(0 if send(cfg, f"✅ Тест: бот на связи (GitHub). Уровней от клуба получено: {len(bot.tt_load())}.") else 1)
    state = bot.load_state()
    hello = not state.get("started") or not state.get("universe")     # самозапуски раз в ~5 часов не в счёт
    bot.refresh_coins(cfg, state)
    coins = cfg["coins"]
    if hello:
        send(cfg, f"✅ Бот запущен на GitHub. Слежу за {len(coins)} монетами, маржа {cfg['margin_usd']:g}$, плечо x{cfg['leverage']:g}.")
        state["started"] = True
    bot.save_state(state); sync()
    load_cache()
    end = time.time() + float(os.environ.get("RUN_SECONDS", 19500))
    bar = None
    while time.time() < end:
        now = time.time()
        # +60 с: 5-минутная свеча на границе периода уже закрыта
        if slot(now - 60) != state.get("slot"):
            bot.refresh_coins(cfg, state); coins = cfg["coins"]
            watch = watch_list(coins, state)
            send(cfg, f"🔄 Проверка {stamp(now)} (UTC+7). Монет: {len(watch)}, "
                      f"открытых позиций: {len(state['pos'])}.")
            state["slot"] = slot(now - 60); bot.save_state(state); sync()
            tt_pass(cfg, state)
            prefetch(watch)
            found = []
            fails = bot.cycle(cfg, state, found.append)
            title = (f"Итог проверки {stamp(now)}: сообщений {len(found)}, на каждую маржа {cfg['margin_usd']:g}$, плечо x{cfg['leverage']:g}, позиция {cfg['margin_usd'] * cfg['leverage']:g}$. "
                     "Стоп ставь ордером на бирже; выход по развороту 1ч я напишу."
                     if found else f"Итог проверки {stamp(now)}: новых сигналов нет.")
            try: summary = open_summary(state["pos"], tickers())
            except Exception as e:
                print("Позиции: нет цен:", type(e).__name__); summary = []
            for part in pack(title, found + summary): send(cfg, part)
            sync()
            print(f"{stamp(time.time())} цикл: {time.time() - now:.0f} с, без данных {fails}, "
                  f"позиций {len(state['pos'])}", flush=True)
            if fails >= len(watch) // 2:
                send(cfg, "⚠️ Бот не смог получить данные с Bitget по большинству монет.")
        if int(time.time()) // 300 != bar and time.time() % 300 >= 10:
            bar = int(time.time()) // 300
            try: tt_pass(cfg, state)
            except Exception as e: print("TT ошибка:", type(e).__name__)
        daily_report(cfg, state, time.time())
        time.sleep(20)
    save_cache()


if __name__ == "__main__":
    main()
