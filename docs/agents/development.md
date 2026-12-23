# Разработка и проверки

Действующие инструкции для кода, тестов и сборки.
Подробные команды — в [техническом README](../../scripts/README.md#окружение-и-проверки).
Live-песочница — в [отдельных инструкциях](sandbox.md).
Прежние ошибки проверок — в [истории находок](history.md#разработка-и-приёмка).

## Проверки и запуск

```bash
make setup VENV_PYTHON=python3.12
make check-runtime-lock
pytest test/test_autorepeater.py
pytest test/test_autorepeater.py -k имя_теста
make test
make coverage
make lint
make typecheck
git diff --check
python -m scripts.check_rebalance_policy --output /tmp/rebalance-policy-report.json
make claude-yandex-archive
make claude-yandex-archive USE_VENDORED_SDK=1
make claude-yandex-archive USE_VENDORED_SDK=1 OFFLINE_ARCHIVE=1
make claude-yandex-archive ARCHIVE_RELEASE=1 CLOUD_PACKAGE_SHA="$(git rev-parse HEAD)"
make check-cloud-archive CLOUD_PACKAGE_SHA="$(git rev-parse HEAD)"
```

Verified setup: CPython 3.12/Linux x86_64, glibc >=2.17; PyPI нужен для
установки и сборки offline payload. make setup устанавливает проверенные
runtime wheels через scripts.install_dependencies, затем dev tools под
runtime constraints. Проверки Make требуют актуальный schema2 receipt,
состав и хеши файлов; для внешнего PYTHON сначала запустить helper тем же
интерпретатором. Проверки не устанавливают пакеты автоматически.
CI: Python 3.12, pytest/pylint/flake8; общее и diff-покрытие >=90%.
Обязательный Offline checks до установки зависимостей проверяет выпуск через
scripts.release_version: __version__ совпадает с первым разделом CHANGELOG,
версия строго больше тегов и версии базы PR. На master допускается уже
созданный тег только для того же SHA. Release tag публикует аннотированный
тег после мержа; вручную теги новых выпусков не создавать.
Make использует .venv/bin/python, если он существует, иначе python3;
PYTHON переопределяет выбор для всех целей. make lint строгий: любое замечание
Pylint, Flake8 или Mypy завершает цель с ошибкой, --exit-zero не используется.
make typecheck запускает Mypy отдельно; явная область в pyproject.toml
включает Make/e2e/deploy helpers, установку и сборку зависимостей, runtime lock,
vendor/package smoke и API-wrapper, не всё приложение.
.coveragerc включает рабочие модули, main.py, handler.py, scripts; исключает
тесты, сборочные копии и окружения. PR diff сравнивается с SHA базы, push
master с предыдущим SHA; diff без исполняемых строк проходит без процента.
Пороги/область покрытия/workflows не менять ради процентов. Стремиться к
100% осмысленно, без pragma/exclusions. Проверять отслеживаемые и новые Python.
Для незакоммиченной работы diff-cover по git не включает untracked:
проверить их отдельно либо построить --diff-file без staging.
Для временных окружений выбирайте существующий интерпретатор через PYTHON;
архивные subprocess-тесты используют PATH того же окружения.
Запись об окружении конкретной сессии сохранена в [истории](history.md#разработка-и-приёмка).

```bash
# INVEST_TOKEN предоставляется через окружение для явного рабочего запуска
python main.py --algoritm INDEX -s IMOEX -d <dst> --debug
python main.py --algoritm ACCOUNT -s 2193248994 -d <dst> --debug
python main.py --algoritm COMPOSITE -s BALANCED -d <dst> --debug
```

Запуск CLI с конфигом требует обоих селекторов, `--algoritm` и `--src`.
Написание опции именно `algoritm`. У всех встроенных алгоритмов `--src` указывает
точное поле `name` в JSON. У ACCOUNT `source_account_id` берётся из конфига и
передаётся API без преобразований. Регистр и пробелы селекторов не нормализуются.
`-t` / `--threshold` и `-r` / `--reserve` отвергаются.
При непустом `--dst` торговый запуск пропускает общий обзор счетов.
Без `--dst` или с пустым `--dst` совместимый запуск сначала подготавливает конфиг,
затем выполняет обзор без заявок. Отдельный `--overview` выполняет тот же обзор
без селекторов, назначения и `--debug`. В торговом запуске `--debug` строит и
проверяет планы с чтением данных, без `submit_order`.

`LOG_LEVEL` задаёт уровень `tinkoffBot` независимо от dry-run. Допустимы INFO
по умолчанию и DEBUG без учёта регистра и внешних пробелов. Пустое или
недопустимое значение вызывает `ValueError` до изменения логгеров и создания
Client. CLI настраивает текстовый вывод. Облачная точка входа на каждом вызове
восстанавливает один JSON-обработчик stderr на корневом логгере с уровнем INFO.
Он принимает записи `tinkoffBot` и остальных логгеров, чей путь распространения
доходит до root. Повторная настройка переиспользует обработчик и форматтер.
`LOG_LEVEL=DEBUG` включает полные успешные SDK-ответы приложения.
При прямом вызове `Runner` вывод настраивает вызывающий код.

Облако по умолчанию COMPOSITE/BALANCED, run_sync без стрима и без debug.
Query algoritm/src при отсутствии ключа использует ALGORITM/SRC_ACCOUNT;
BALANCED default только для COMPOSITE. Пустой ключ не заменять окружением.
Token fallback INVEST_TOKEN/t_token сохраняется и для пустого token.
Dst при отсутствии query-ключа: DST_ACCOUNT/DEFAULT_DST_ACCOUNT.
Явный dst: непустая строка, не только пробелы; не преобразовывать ID.
Пустой/null/нестроковый dst отвергать до SDK-клиента, без fallback.
Event и queryStringParameters — JSON-объекты. event=None, отсутствие query
и query=None означают отсутствие параметров. Штатный вызов без query для
COMPOSITE/BALANCED на 2141399550 добавляет следом NEO/btcusdperpa на 2193248994.
Учитывается эффективный dst, в том числе из DST_ACCOUNT. Непустой query или
другая тройка селекторов и назначения выбирает один проход. Наличие
`TimerMessage` на выбор не влияет, `details.payload` не задаёт параметры.

Handler сначала пытается подготовить основной конфиг, затем разрешает dst
и при выборе штатной пары пытается подготовить NEO. В явном запросе сбой
основной подготовки имеет приоритет над ошибкой валидации dst. Обе попытки
подготовки пары предшествуют чтению общего токена, получению callback
остатка времени и созданию Runner. Если основной конфиг готов, handler
пишет его `Launch` до чтения токена. Если есть готовые проходы, handler
передаёт их Runner один и тот же доступный `get_remaining_time_in_millis`.
У каждого прохода свой SDK Client, таймаут функции общий. Готовые проходы
выполняются в порядке COMPOSITE → NEO даже после сбоя предыдущего прохода.
Ответ содержит исход основного прохода, если все выбранные проходы завершились
штатно. Фатальные исходы описаны в [контракте исполнения](contracts.md#исполнение-ошибки-и-события).

## Разработка и приёмка

Для нового алгоритма плоский модуль/тесты и одна регистрация
register_algorithm('NAME', AlgorithmDefinition(prepare_source, create)).
Реестр работает с фабриками. Новый алгоритм подключается своей регистрацией,
сохраняя CLI/Runner/движок.
Новый состав требует только JSON с уникальным name.
Архив автоматически включает плоские модули и нескрытые JSON дерева,
не внешние каталоги; проверять реальные конфиги/пять методов вне репозитория
с блокировкой сети. Диагностические scripts/тесты в архив не включаются.
Default-архив содержит requirements для установки в облаке. Vendored добавляет
локальный SDK; offline включает проверенный runtime payload без корневых
installer requirements, dev-only пакетов и копирования site-packages.
Оба резервных режима проверяют основной индекс; допустимая недоступность
выводится как WARNING, а разные SDK hashes требуют явного одобрения точной
пары в manifest. Политика источников, лицензий и команд — в
[техническом README](../../scripts/README.md#источники-и-резерв).
runtime-lock.json и runtime-file-lock.json обновляются явно с review;
обычные setup/build их не меняют. Required Offline checks после одного
coverage-прогона выполняет обязательный сетевой make check-cloud-package
с ARCHIVE_RELEASE=1 для точного SHA. Smoke не вызывает handler или RPC, не заменяет live E2E
и не подтверждает cold start в Yandex.

Local — умолчание; все три Make флага ARCHIVE_RELEASE/USE_VENDORED_SDK/
OFFLINE_ARCHIVE принимают только 0/1. CLI: --release, --expected-sha SHA,
--use-vendored-sdk, --offline-archive. Release/offline требует forced vendored SDK.
Release запрещает любые tracked-изменения index/worktree во всём репозитории
и дополнительные eligible untracked/ignored входы. Raw bytes проверяются без
filters/EOL/stat cache; index flags/sparse/submodules не подтверждают чистоту.
Local сохраняет выбранные bytes и отмечает этот же dirty predicate;
без Git facts пишет unknown (git_state=unavailable, head/dirty=null).
Ожидаемый SHA обязателен к совпадению и в local; неизвестные facts тогда — отказ.
Проверки повторяются перед публикацией, C34 atomic replace сохраняется.

Roots/ancestors, explicit-файлы и выбранные symlink-дети теперь отвергаются
до чтения/preparation, вместо пропуска; заменить их обычными файлами/каталогами
в приватном checkout. Архив имеет archive-manifest.json schema1 с точными
names/size/SHA-256/mode всех members, кроме самого manifest. Новые tests
пересчитывают inventory независимо и сохраняют реальные JSON/negative probes.
Фиксированные ZIP metadata и fingerprint точных CPython/zlib обеспечивают
равные bytes только при одинаковых inputs/source/toolchain. Старые ZIP без
manifest checker не сертифицирует. Read-only check-cloud-archive требует SHA
и те же reserve flags; проверяет готовый ZIP без pip/сети/выполнения приложения.
Точные команды, schema и безопасная диагностика — в
[инструкции сборки](../../scripts/README.md#сборка-облачного-архива).

Все деньги/количества Decimal, форматирование без экспоненты, целые с .0,
nano до 9 знаков. Reporting не импортирует SDK-адаптеры и не принимает клиента
или raw SDK-позиции; исключений для прежнего compatibility wrapper нет.
Чистый display получает PortfolioSnapshot, mapping InstrumentMatch и MoneyAmount | None;
SDK reads/conversion остаются в tinvest_account_overview, общий portfolio_entry/
instrument_matches используется и TInvestStrategyData. Отменённые legacy parity tests
не переносить: проверять bounded call_once, UID cache, полную загрузку до rendering,
продолжение отказов каждого счёта и независимость свежих trading reads до эффектов.
Total только из broker MoneyValue; тестировать отсутствие/повреждение/ноль,
валютные группы и incomplete subtotal, без суммы котировок и FX reads.
Проверять чистые formatter с заблокированными SDK/I/O и отсутствие импортов
адаптеров, включая локальные импорты внутри функций. GetInstrumentException
принадлежит display_data и используется lookup адаптера обзора.
Public tinvest_values.decimal_value сохраняет strategy/execution конверсию;
строгий MoneyAmount не заменять этим helper. Новые runtime-файлы включать в
--diff-file без staging при проверке незакоммиченного diff.
INFO причины/ограничения, WARNING неоднозначные UID; ERROR содержит полную
входящую ошибку SDK с cause/traceback/доступным tracking ID, DEBUG — полный
успешный response до конверсии и raw event/fallback text. При default INFO
не вычислять repr успешного ответа ради диагностического wrapper.
Клиента, kwargs, токены и исходящие metadata не читать/не выводить;
новых SDK-запросов ради логов не добавлять. В тестах входящий server marker
обязан сохраниться, отдельный credential marker в request/client — отсутствовать.
Machine evidence/его фильтры остаются отдельным компактным протоколом.
Новые зависимости согласовывать до добавления.
Ручные правки apply_patch; сохранять чужие dirty changes, без rollback.

Тесты pytest, TDD RED -> GREEN, чистые бизнес-проверки отдельно от SDK.
Порты autospec(spec_set=True), SDK-сервисы autospec(inspect.unwrap(Service),
instance=True,spec_set=True) с явными DTO; конструкторы/сеть не вызывать.
Проверять точное число/порядок/аргументы и отсутствие лишних вызовов.
Стримы конечные, заканчивать контролируемым TestException, рабочий стрим
не обязан завершаться. AST/import-тесты сохраняют границы SDK.

Глобальная immediate_settlement_timeout в test/conftest.py обнуляет только
ожидание нейтрального execution для обычных статичных снимков. Эти тесты
проверяют финансовые ограничения и остановку при неготовности, а не polling.
Сценарии ожидания явно восстанавливают конечное окно и подменяют monotonic/sleep
виртуальными часами. В test_fx_execution.py локальная settlement_clock обслуживает
и подтверждение FX-заявки в execution, и доступность денег в execution_market;
она не применяется к остальным FX-тестам. Глобальная фикстура не влияет на
торговые запуски или live E2E, расположенный вне дерева test/.


## Офлайн-модель

Офлайн-сценарии и seeds/hashes в test/data/rebalance_scenarios.json.
Исторические значения holdout и результаты калибровки сохранены в
[отчёте от 2026-10-06](../reports/2026-10-06-calibration.md).
Публичный snapshot 44 котировок не является реальным ACCOUNT; состава
такого счёта нет, на нём отличие не измерено. Не выдавать модель за real account.
Старый .004 допускается только компактным чистым oracle офлайн-утилиты
и историческими свидетельствами, не runtime helper.
Отчёт показывает turnover/order count/estimated commission/half-L1 error,
повторения, monthly2000, random prices/tail/off-grid/table boundaries,
резервные дефициты/вложенность/shared UID и оценочный риск владения.
Модельные FILL/комиссия/marks не гарантируют BESTPRICE/settlement/экономию.
RUB-модель поддерживает сигнатуры ExecutionData/OrderExecutor, включая
необязательный Valuation и чтение прежнего FILL по broker ID без новых эффектов.
Её денежные поля используют известную модельную отдельную комиссию; точная
модельная SELL-выручка не переносится в SDK-контракт с `Receipt.cash={}`.
Сравнение денежных границ модели с SDK и многовалютная регрессия настоящего
Runner проверяются отдельно на строгих SDK-моках, без внешних вызовов.
1000-сетка и крайние 0/null экстраполяции не гарантируют произвольные бюджеты.
