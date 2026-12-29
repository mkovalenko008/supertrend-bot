# SuperTrend-бот: сигналы в Telegram, работает на GitHub Actions

Правила в `bot.py`: стоп за 15м линией (`stop_tf`), без тейка (`take_rr: 0`), выход по развороту 1ч, лимит позиций фактически снят (`max_open`: 150 = все монеты списка). `cloud.py` берёт свечи с Bitget USDT-фьючерсов и проверяет монеты раз в 2 часа (по чётным часам UTC+7), а с 20:00 до 00:00 раз в час.

Монеты: топ-150 крипто-перпов USDT по обороту за 24ч, листинг старше 30 дней; список обновляется раз в сутки (`max_coins`, `exclude`). BTC только советует: в сообщении пометка «по пути» или «против» (жёсткие фильтры `btc_filter`, `btc_short_block` выключены). На GitHub список строится по Bitget.
Перед каждой проверкой присылает сообщение с датой и временем,
после неё один общий список сигналов.
Уровни TT CLUB (`tt_levels.csv`): файл приходит зашифрованным (`tt_levels.enc`, секрет `TT_KEY`); касание лимитки открывает окно 48 ч, вход только после подтверждения `signal()`; проверка каждые 5 минут.
Каждое утро после 10:00 (UTC+7) — отчёт: куда ещё можно зайти, где поздно, старые сделки без тейка.
Новые входы только по направлению 1-часового тренда BTC (`btc_filter`).
Фильтр боковика: цена по нужную сторону SMA125 на 5м и SMA наклонена туда же (`ma_filter`).
Один запуск работает около 5,5 часов и сам запускает следующий.

| Что | Где / команда |
|---|---|
| Логи | вкладка Actions → bot |
| Открытые позиции | `state.json` |
| Маржа, плечо, число монет, исключения | `settings.json` |
| Токен и ID чата | GitHub Secrets (`python3 setup_secrets.py`) |

Остановить:

    gh workflow disable bot.yml -R mkovalenko008/supertrend-bot
    gh run list -R mkovalenko008/supertrend-bot -s in_progress
    gh run cancel НОМЕР -R mkovalenko008/supertrend-bot

Запустить снова (после остановки):

    gh workflow enable bot.yml -R mkovalenko008/supertrend-bot
    gh workflow run bot.yml -R mkovalenko008/supertrend-bot

Перезапустить: отменить текущий запуск (`gh run cancel`) и выполнить `gh workflow run`.

