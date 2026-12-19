# Службы, каталоги и административные команды

## Основные службы

| Служба | Назначение | Пользователь | Порт |
|---|---|---|---|
| `worksheet-worker.service` | Responses API для обычного текста режима `api` | `worksheet-worker` | 8443 |
| `worksheet-worker-sandbox-admin.service` | Codex CLI для режима `codex` и задач всех экземпляров | `worksheet-chat-admin` | 8445 |
| `worksheet-gateway-<имя>.service` | Приём и доставка одного чата | `worksheet-gateway` | — |

Worker слушают loopback. RPC использует HTTPS, отдельный доверенный
CA и транспортный токен каждого профиля.

Unit шлюза создаётся для каждой записи конфигурации. Например,
экземпляру `main` соответствует `worksheet-gateway-main.service`.
Его зависимости выбираются по режиму: `codex` использует общий Codex
worker, `api` — API-worker и общий Codex worker для задач.

`worksheet-worker-local-user.service` на порту 8444 — резервный профиль
Codex под оператором `w495`, с отдельными CA, ключом и токеном.
Для обычного экземпляра из [руководства установки](../how-to/install.md)
он не требуется.

`worksheet-gateway-bot.service` — экспериментальный Team Bot API.
`worksheet-gateway.service` — агрегированный шлюз, который установщик
отключает при настройке раздельных экземпляров. Один чат должен
обслуживаться одним polling writer.

## Конфигурации и состояние

| Путь | Содержимое |
|---|---|
| `/opt/messenger-worksheets/app` | Установленный код; владелец root |
| `/opt/messenger-worksheets/venv` | Python-зависимости |
| `/opt/messenger-worksheets/admin` | Python-скрипты административных проверок |
| `/etc/messenger-worksheets/worker.env` | Настройки API-worker |
| `/etc/messenger-worksheets/worker-sandbox-admin.env` | Настройки общего Codex worker |
| `/etc/messenger-worksheets/instances.json` | Реестр имён, режимов и chat ID без секретов |
| `/etc/messenger-worksheets/gateway-<имя>.env` | Настройки одного экземпляра |
| `/etc/messenger-worksheets/gateway.env` | Начальная конфигурация первого установщика |
| `/etc/messenger-worksheets/worker/` | TLS API-worker |
| `/etc/messenger-worksheets/sandbox-admin/` | TLS общего Codex worker |
| `/etc/messenger-worksheets/local-user/` | TLS резервного профиля |
| `/var/lib/messenger-worksheets-worker` | Состояние API-worker |
| `/var/lib/messenger-worksheets-chat-admin` | Codex-авторизация и задачи общего worker |
| `/var/lib/messenger-worksheets-gateway-<имя>` | SQLite и копии файлов одного экземпляра |
| `/var/lib/messenger-worksheets-skills` | Реестр пакетов, версий и подключений навыков шлюзов установки |

Файлы окружения имеют права `0600`. Приватные TLS-ключи принадлежат
root и группе соответствующего worker, имеют права `0640`. Каталоги
состояния служб создаются с правами `0700`.

Реестр навыков отделён от рабочих папок Codex. Worker получает копии
снимка в `input/skills/ИМЯ/` своего запроса и не пишет в реестр.
Области, версии и квоты описаны в [справочнике навыков](skills.md).

`StateDirectory` шлюза имеет имя `messenger-worksheets-gateway-<имя>`.
Его путь сохраняется при смене режима того же экземпляра.
Существующие имена `api` и `sandbox-admin` остаются прежними: обновление
не переносит их SQLite и каталоги состояния. Старый конфигурационный
ключ `local_user` без `mode` нормализуется в `sandbox-admin`.

Установщик записывает реестр и создаёт unit-файлы. Административный
менеджер работает только с именами из этого реестра. При применении
новой конфигурации он отключает удалённые экземпляры, сохраняя их
данные. Произвольные имена unit в аргументах helper не принимаются.

## Архив шлюза и рабочая папка треда

В состоянии каждого шлюза архив вложений находится в
`gateway/thread-context/archive/thread-<timestamp-корня>/`.
Журнал, метаданные и границы `/reset` хранятся в его SQLite.
Этот архив отделён от короткого кеша и очереди доставки файлов.

В `STATE_DIRECTORY` Codex worker создаётся структура:

```text
threads/<UUID-чата>/<время-корня>/
├── input/
│   ├── conversation.jsonl
│   ├── materials.json
│   └── history/
├── turns/
│   └── <UUID-запроса>/
│       ├── input/
│       └── out/
└── resets/
    └── <время-cutoff>/
        ├── input/
        └── turns/
```

`<время-корня>` имеет формат `YYYY-MM-DD_HH-MM-SS-nnnnnnnnn`
в часовом поясе `Europe/Moscow`. Это время корневого сообщения,
а не запуска worker. Messenger передаёт микросекунды, поэтому
последние три цифры дробной части всегда `000`. UUID берётся из
канонического ID чата `0/0/<UUID>`.

| Относительный путь | Содержимое |
|---|---|
| `input/conversation.jsonl` | Полный очищенный журнал сообщений текущего поколения |
| `input/materials.json` | Опись исходных имён, безопасных имён файлов, размеров и SHA-256 |
| `input/history/` | Синхронизированные исходники и материалы прошлых ответов |
| `turns/<UUID>/input/` | Входные файлы конкретного запроса |
| `turns/<UUID>/out/` | Только результаты, предназначенные для отправки этим запросом |
| `resets/<время-cutoff>/` | Поколение контекста после `/reset` со своими `input/` и `turns/` |

Рабочий каталог Codex — корень текущего поколения. Там могут
сохраняться дополнительные промежуточные файлы. Успех, ошибка и отмена
не удаляют папку; очистка кеша RPC также не удаляет её содержимое.
Один тред блокируется на время синхронизации или выполнения хода.
Другие треды используют отдельные папки и блокировки.

В основном развёртывании `STATE_DIRECTORY` общего worker —
`/var/lib/messenger-worksheets-chat-admin`. Пределы архива и передачи
описаны в [справочнике конфигурации](configuration.md#история-и-файлы).

## Административный helper

Вызов: `sudo -n /usr/local/sbin/worksheet-admin операция`.
Helper принимает ровно одну операцию из фиксированного набора.
Произвольные команды, пути и дополнительные аргументы не принимаются.

Управление экземплярами использует реестр. Helper также предоставляет
операции авторизации, диагностики и проверок worker:

| Операция | Действие |
|---|---|
| `status` | Состояние экземпляров и worker, выбранных по реестру |
| `check-instances` | Проверка аккаунта и всех настроенных чатов чтением |
| `start-instances` | Запуск настроенных экземпляров и нужных им worker |
| `stop-instances` | Остановка настроенных экземпляров |
| `restart-instances` | Остановка polling, перезапуск нужных worker и запуск шлюзов |
| `enable-instances` | Автозапуск настроенных экземпляров |
| `login-sandbox-admin` | Device authorization Codex под `worksheet-chat-admin` |
| `diagnose-openai` | Диагностика API и Codex с очищенным выводом |
| `diagnose-sandbox` | Сравнение запуска инструментов во временных unit |
| `check-tls-isolation` | Проверка трёх TLS-профилей и отсутствия общего доверия |
| `smoke-api` | Текстовый запрос к первому экземпляру режима `api` |
| `smoke-sandbox-task` | Создание тестового файла через первый маршрут задач |
| `smoke-sandbox-link` | Скачивание example.com через маршрут задач и сравнение результата |
| `smoke-models` | Чтение каталогов моделей настроенных маршрутов |
| `smoke-controls` | Проверка plan/review и отмены тестовой задачи через RPC |
| `smoke-thread-workspace` | Два запроса модели: сохранение исходника и промежуточного файла между ходами, раздельные результаты |
| `revoke` | Удаление helper и его sudoers-правила |

Операции не принимают имя экземпляра или unit дополнительным аргументом.
Добавление, удаление и режим экземпляра задаются в
`deployment/instances.local.json` и применяются установщиком.

Проверки задач выбирают первый подходящий маршрут по реестру.
Для режима `api` это отдельный маршрут Codex, для `codex` — основной.
Произвольное имя экземпляра не требует отдельной smoke-команды.

`smoke-thread-workspace` вызывает модель в синтетическом отдельном треде
и расходует её квоту. Он не отправляет сообщения в Мессенджер и не
подтверждает доставку пользователю. Операция helper не принимает
дополнительных аргументов. Её реализует
`deployment/smoke_test_worker.py --thread-workspace`.

### Фиксированные профили и совместимость

Worker имеют фиксированные профили `api` и `sandbox`. Прежние операции
шлюзов соответствуют именам экземпляров `api` и `sandbox-admin`.
Специальные операции сохраняют совместимость с существующими установками
и работают с прежними конфигурациями при отсутствии реестра.
При наличии реестра старые команды переключения шлюзов разрешены только
для пары `api/api` и `sandbox-admin/codex`. Для других имён и режимов
используйте `start-instances`, `stop-instances` и `restart-instances`:
это не позволит случайно вернуть выведенный из работы обработчик чата.
`{api,sandbox}` ниже обозначает два полных имени операции, а не аргумент.

| Операция | Действие |
|---|---|
| `start-worker-{api,sandbox}` | Запуск worker |
| `restart-worker-{api,sandbox}` | Перезапуск worker |
| `stop-worker-{api,sandbox}` | Остановка worker |
| `start-gateway-{api,sandbox}` | Запуск шлюза |
| `stop-gateway-{api,sandbox}` | Остановка шлюза |
| `logs-worker-{api,sandbox}` | Журнал worker |
| `logs-gateway-{api,sandbox}` | Журнал шлюза |
| `check-messenger-api-cleanroom` | Проверка экземпляра с именем `api` чтением |
| `check-messenger-local-cleanroom` | Проверка экземпляра с именем `sandbox-admin` чтением |

Например, `start-worker-sandbox` — полное имя операции; фигурные
скобки из таблицы в команду не вводятся. Все операции определены в
[deployment/worksheet-admin](../../deployment/worksheet-admin).

Порядок запуска и проверки — в
[установке](../how-to/install.md), обновление и остановка — в
[эксплуатации](../how-to/operate.md).
