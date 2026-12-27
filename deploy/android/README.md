# Samsung Galaxy S21 (SM-G991B) с Alpine 3.23

`llmchat` и `ai-web` имеют отдельные супервизоры runit, конфигурации и ссылки на выпуски. Swift читает Telegram через long polling, а DeepSeek Web использует Firefox и отдельный профиль. Swift, HTTP worker и временный VNC используют локальные порты `18080`, `8766` и `15944` соответственно. Профиль хранится в `/opt/llmchat/data/firefox-profile`.

По умолчанию служба открывает DeepSeek в Firefox при запуске и держит окно открытым между запросами. При переходе с локального API задайте `DEEPSEEK_WEB_BACKEND=browser` и `DEEPSEEK_WEB_IDLE_SECONDS=never` в `/opt/ai-web/.env`. Служба использует существующий профиль Firefox. Чтобы ограничить время простоя, задайте `DEEPSEEK_WEB_IDLE_SECONDS` в секундах.

До установки сверить статусы всех работающих ботов, свободные порты, память и место на диске. Из прежнего `.env` нужны `TG_BOT_TOKEN` и `DATABASE_URL` с сессионным подключением к PostgreSQL, а также `STATE_ENCRYPTION_KEY`, если он использовался раньше. Перенести `ROUTER_API_KEY` для OpenRouter и Yandex и `DEEPSEEK_API_KEY` для DeepSeek API, чтобы сохранить доступ к этим сервисам. Добавить новый `DEEPSEEK_WEB_WORKER_TOKEN` со значением из `openssl rand -hex 32`. Скопировать файл по SSH с правами `0600`. Если предыдущий экземпляр этого же Telegram-бота активен, остановить его перед включением polling на телефоне.

Для Supabase взять корневой сертификат в настройках базы. После установки пользователя разместить его в `/opt/llmchat/certs/supabase-ca.crt` с владельцем `root:llmchat` и правами `0640`, каталог создать с тем же владельцем и правами `0750`. В URL подключения указать `sslmode=verify-full&sslrootcert=/opt/llmchat/certs/supabase-ca.crt`. Использовать хост и порт Session pooler из настроек своего проекта. [Подключение и проверка сертификата Supabase](https://supabase.com/docs/guides/database/connecting-to-postgres#connecting-with-ssl)

## PostgreSQL на телефоне

На телефоне сервер PostgreSQL запускается из Termux, где пакеты поддерживают Android без System V IPC. Установите `postgresql` в Termux. В Alpine установите `deploy/android/llmchat-postgres.init` как `/etc/init.d/llmchat-postgres` с правами `0755`. Выполните `/etc/init.d/llmchat-postgres setup` один раз, затем `/etc/init.d/llmchat-postgres start`. Для автозапуска используйте ссылку `/etc/bots.d/35-llmchat-postgres` перед `40-llmchat`. Сервер слушает только `127.0.0.1:5432`. Администрирование через `/etc/init.d/llmchat-postgres psql` использует закрытый Unix-сокет.

Создайте отдельную БД `llmchat` и роль-владельца `llmchat_bot` с паролем SCRAM. Укажите в `/opt/llmchat/.env` значение `DATABASE_URL=postgres://llmchat_bot:PASSWORD@127.0.0.1:5432/llmchat?sslmode=disable`. Оригинальный URL Supabase сохраните отдельно под root с правами `0600`. Сохраните `STATE_ENCRYPTION_KEY`, если он настроен.

При переносе остановите Swift-службу и дождитесь завершения записи состояния. С учётными данными источника в конфигурации libpq сделайте архив командой `pg_dump --format=custom --table='public.bot_*' --file=llmchat.dump`. Восстановите его в пустую целевую БД от имени её владельца командой `pg_restore --dbname=llmchat --no-owner --no-privileges --single-transaction llmchat.dump`. Размещайте архив в закрытом каталоге. Сравните таблицы и количество строк, переключите `DATABASE_URL`, запустите Swift и проверьте `/ready` и восстановление состояния в журнале. Firefox может оставаться запущенным.

Выбор БД выполняется через `DATABASE_URL` при старте. Supabase хранит копию на момент переноса. Для возврата с актуальными данными выполните такой же перенос с телефона в пустую удалённую БД и укажите её URL с проверкой TLS. При переключении оставляйте один активный экземпляр бота, поскольку блокировка записи действует внутри каждой БД.

## Установка

На Mac запустить `sh deploy/android/build.sh /tmp/llmchat-stage`. Сборка подготовит Linux aarch64 бинарник `bin/LLM_chat_bot`, его приватный glibc-рантайм в `lib/` и каталог `deepseek-web/`. Версия статического SDK использует инструкцию ARMv8.1, которой нет у процессора этого телефона. Приватный загрузчик работает из каталога релиза вместе с его библиотеками. В staging-каталог скопировать скрипты `deploy/android/{install.sh,llmchat.init,ai-web.init,split-web.sh,runtime.py,signal-group.sh}`, сохранив путь `deploy/android/`. При наличии подготовленных wheels положить их в `wheels/`.

На телефоне нужны `python3.12`, runit, `runuser`, `start-stop-daemon`, Bash и пакеты `firefox-esr geckodriver xvfb x11vnc xauth xdpyinfo font-liberation`. Перед установкой недостающих пакетов посмотреть план `apk add --simulate`. Для первой установки выполнить в Alpine от root:

```sh
sh /tmp/STAGE/deploy/android/install.sh /tmp/STAGE RELEASE_ID /tmp/phone.env
/etc/init.d/ai-web start
/etc/init.d/llmchat start
cd /opt/llmchat
runuser -u llmchat -- sv status /opt/llmchat/service/bot /opt/ai-web/service/web
rm /opt/ai-web/service/web/down
runuser -u llmchat -- sv -w 45 up /opt/ai-web/service/web
```

`RELEASE_ID` принимает полный Git SHA или `local-<short-sha>-<UTC timestamp>` для локального рабочего дерева. Пока компилируется Swift, установщик с `--browser-only` позволяет запустить один Web worker. Перед включением Swift перенести `bin/LLM_chat_bot` и `lib/` в `/opt/llmchat/current/`. Владелец файлов `root:llmchat`, права каталогов, бинарника и `lib/ld-linux-aarch64.so.1` — `0750`, остальных библиотек — `0640`.

## Вход с Mac

Для SSH с Mac доступны локальный адрес `192.168.100.5:2222` и адрес ZeroTier `172.22.146.24:2222`. Если ключ SSH защищён паролем, загрузите его в SSH-агент командой `ssh-add ~/.ssh/milby_phone` перед запуском с `BatchMode=yes`. [Команды SSH и настройки ключа хоста](../../docs/deepseek-api-phone.md#4-ssh-доступ-к-телефону-с-mac)

Владелец Finbot может открыть это окно без SSH: в меню «Настройки» нажать «🔐 Авторизация DeepSeek». Finbot по протоколу finbridge/1 запрашивает временное окно, показывает адрес телефона в ZeroTier и одноразовый пароль VNC, а после входа в браузере проверяет сеанс кнопкой «✅ Вошёл». VNC слушает адрес интерфейса `tun*`/`zt*` (ZeroTier), а при необходимости задаётся явно переменной `DEEPSEEK_WEB_VNC_BIND`. Одноразовый пароль действует до закрытия окна и не записывается в журналы.

Для ручного запуска из SSH использовать временное окно:

```sh
cd /opt/llmchat
runuser -u llmchat -- python3.12 -B /opt/ai-web/runtime.py maintenance start
```

С Mac открыть SSH-туннель на тот же телефон. К своей рабочей SSH-команде добавить `-N -T -o ExitOnForwardFailure=yes -L 127.0.0.1:15944:127.0.0.1:15944`. Подключиться командой `open vnc://127.0.0.1:15944`, ввести временный пароль из первого терминала и войти в DeepSeek в открытом Firefox.

Завершить окно из другого SSH-сеанса. При первом входе или смене аккаунта использовать `--account-changed`. После подтверждения `ready` включить Swift:

```sh
cd /opt/llmchat
runuser -u llmchat -- python3.12 -B /opt/ai-web/runtime.py maintenance finish --account-changed
test -x /opt/llmchat/current/bin/LLM_chat_bot
rm /opt/llmchat/service/bot/down
runuser -u llmchat -- sv -w 45 up /opt/llmchat/service/bot
wget -qO- http://127.0.0.1:18080/ready
```

Проверить запуск polling и восстановление PostgreSQL по `/opt/llmchat/log/bot/current`. DeepSeek Web выбран в новых чатах и автоматически применяется к ранее сохранённым чатам при первом запуске этой версии. Выбор другого сервиса через /menu → «Сервис ИИ» сохраняется после перезапуска.

В DeepSeek Web любой участник может настроить DeepThink в меню или командами `/reasoning on` и `/reasoning off`, а роль можно изменить через меню или `/setrole`. Кнопка «🌐 Поиск» рядом с DeepThink включает и выключает поиск в интернете. По умолчанию поиск включён. В группе настройки действуют на текущий топик. В меню «Своя роль» отправьте текст ответом на подсказку бота.

Браузерный DeepSeek Web принимает фотографии и документы из Telegram. Отправьте до 10 файлов одним альбомом и добавьте вопрос в подписи. Чтобы отправить изображения вместе с документами, выберите изображения как файлы. Без подписи бот попросит DeepSeek описать содержимое вложений. Поддерживаемые форматы определяет веб-форма DeepSeek. Среди них изображения, PDF, Office, электронные книги, текст и исходный код. Telegram Bot API позволяет скачать до 20 МБ на файл.

## Управление

Из `/opt/llmchat` выполнять `runuser -u llmchat -- sv status /opt/llmchat/service/bot /opt/ai-web/service/web`. Логи находятся в `/opt/llmchat/log/{bot,web}/current`. Чтобы выключить службу до явного включения, создать её файл `down` от root, затем вызвать `sv -w 45 down` с полным путём службы.

Профиль Linux Deploy на этом телефоне уже использует `/etc/bots.d`. Для автозапуска проверить, что имя свободно, и добавить ссылку `/etc/bots.d/40-llmchat` на `/etc/init.d/llmchat`. Запуск нового init-скрипта можно проверить без перезапуска телефона.

## Соседство с finbot и ainews

Первый выпуск проверьте с финансовым мостом в режиме `FINBRIDGE_ENABLED=false`. Для встроенного веб-режима сохраните `DEEPSEEK_WEB_BACKEND=browser` и `DEEPSEEK_WEB_IDLE_SECONDS=never`. Закрытый Unix-сокет обслуживает тот же Worker, который принимает запросы Swift. Финансовый запрос начинает пустой диалог и освобождает общее место после проверки страницы. Deep Think включён по умолчанию. Запрос `vision` может передать логическое поле `deepThink`. Совместимый мост объявляет `visionDeepThink: true` в ответе health. Фото финансового моста временно находятся в закрытом каталоге `/dev/shm/llmchat-finbridge-UID` и удаляются после обработки; при старте очищаются остатки прерванных заданий. Дисковый кеш и декодирование аудио Firefox отключены при включённом финансовом мосте. После аварийного завершения сервер восстанавливает только неактивный Unix-сокет с ожидаемыми владельцем, группой и режимом. `/dev/shm` должен быть смонтирован как tmpfs. При ошибке конфигурации сокета прежний интерфейс Swift сохраняется.

Перед включением моста оператор готовит `/run/bot-resources/heavy.lock` общей группы `botheavy` и закрытый каталог `/run/llmchat-fin` группы `finbridge` по инструкции finbot. После назначения групп перезапустите только нужных supervisors, чтобы фактические группы процессов обновились. Убедитесь, что все участники видят один и тот же inode файла блокировки. Веб-служба удерживает этот файл только во время прогрева, подготовки и генерации. Постоянная блокировка каталога профиля продолжает действовать независимо.

Добавьте в `/opt/ai-web/.env` согласованные значения. Пороги MEM_* сначала измерьте на телефоне. Без этих значений фазы с включённым общим допуском откладываются.

```dotenv
DEEPSEEK_WEB_BACKEND=browser
DEEPSEEK_WEB_IDLE_SECONDS=never
HEAVY_LOCK=/run/bot-resources/heavy.lock
MEM_BROWSER_START_MIB=
MEM_WARM_TEXT_MIB=
MEM_WARM_VISION_MIB=
FINBRIDGE_TURNS=true
FINBRIDGE_NEWS_ENABLED=false
FINBRIDGE_ENABLED=false
FINBRIDGE_SOCKET=/run/llmchat-fin/bridge.sock
FINBRIDGE_UID=
FINBRIDGE_GID=
FINBRIDGE_AINEWS_UID=
FINBRIDGE_PRIVATE_MOUNT=
FINBRIDGE_PERMIT_FILE=
```

`FINBRIDGE_UID` и `FINBRIDGE_AINEWS_UID` — числовые UID разных служб, `FINBRIDGE_GID` — GID finbridge. Защищённая точка монтирования `FINBRIDGE_PRIVATE_MOUNT` должна содержать `/opt/llmchat/run/tmp`, принадлежащий llmchat с правами 0700. `FINBRIDGE_PERMIT_FILE` — закрытый файл этого пользователя с маркером письменно разрешённого профиля. При смене аккаунта переутвердите привязку. Токен внутреннего HTTP Swift и профиль Firefox остаются у llmchat.

Установщик предназначен для первой установки. Для существующей установки `split-web.sh` переносит веб-обработчик в `/opt/ai-web`, сохраняя физическое расположение профиля, защищённого временного каталога и UID llmchat для совместимости клиентов. Профиль не копируется. Скрипт выполняется в согласованное окно обслуживания; существующая веб-служба перед переносом останавливается. `/etc/bots.d/38-ai-web` запускает отдельный супервизор, `/etc/bots.d/40-llmchat` управляет только Swift. Веб-служба использует `/opt/ai-web/current`, собственный Python runtime и `.env` с параметрами worker; Telegram и PostgreSQL остаются в конфигурации Swift. Совместимые HTTP и Unix-сокеты сохраняются.

Выпуски обновляются независимо. Для Swift подготовьте бинарник, переключите `/opt/llmchat/current` и перезапустите только `/etc/init.d/llmchat`. Для веб-службы подготовьте Python-зависимости в новом выпуске `/opt/ai-web/releases`, переключите `/opt/ai-web/current` в согласованное окно и перезапустите `/etc/init.d/ai-web`. Для отката восстановите предыдущую ссылку соответствующей службы. Проверяйте `/ready` Swift и health веб-службы; авторизация браузера сохраняется в прежнем профиле.

Перед включением FINBRIDGE_ENABLED сверяйте совместимую версию Swift, режим и готовность браузера. При отключённых новостях задайте `FINBRIDGE_NEWS_ENABLED=false` и `FINBRIDGE_TURNS=true`: Swift и Finbot используют общую очередь, сокет новостей и проверка heartbeat отключены. При включённых новостях требуется свежая отметка участия ainews. Подтвердите допустимость автоматизированного режима DeepSeek для аккаунта. Пройдите испытание с искусственным чеком и пробным копированием. Для возврата к автономному llmchat отключите мост и очередь совместного допуска. Сохраните два параметра постоянного сеанса.

При совместной работе с новостями задайте `FINBRIDGE_NEWS_ENABLED=true`, FINBRIDGE_NEWS_SOCKET и FINBRIDGE_NEWS_GID. Второй сокет принимает только текст от UID ainews. У него отдельные задания, результаты и поколение. Swift в этом режиме обязательно получает очередь через turnVersion 1. Пользуйтесь совместимым бинарником e029760 или новее. Служба новостей запрашивает health каждые две секунды. На Android с hidepid=2 PID берётся через SO_PEERCRED и сверяется со свежей отметкой того же UID и inode блокировки. Группа aid_readproc не нужна. Задания новостей включают DeepThink без поиска и начинают новый диалог. Для возврата отключите оба сокета и верните прежний режим ainews.
