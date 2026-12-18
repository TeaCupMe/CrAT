# PostgreSQL и файловое хранилище

В C5 сервер получил [миграцию Alembic](../apps/server/src/crat_server/migrations/versions/0001_content.py) и внутренние интерфейсы для [публикаций](../apps/server/src/crat_server/content.py) и [файлов](../apps/server/src/crat_server/artifacts.py). Подключение к PostgreSQL открывается по запросу. Проверка доступности FastAPI не создаёт таблиц и не требует БД. Права на объекты и HTTP-маршруты для сотрудников относятся к следующим задачам.

## Проверка на временном PostgreSQL

После [установки зависимостей](development.md#чистая-установка) можно проверить хранилище без заранее созданной базы. Нужны утилиты PostgreSQL. На Windows с PostgreSQL 17 выполните из корня проекта в PowerShell.

```powershell
uv run --locked python tools/test_postgres.py --bin 'C:\Program Files\PostgreSQL\17\bin' --all
```

В Linux используйте обычную учётную запись, под которой разрешено запускать `initdb`.

```sh
uv run --locked python tools/test_postgres.py --bin "$(pg_config --bindir)" --all
```

[Скрипт](../tools/test_postgres.py) создаёт отдельный кластер в системном временном каталоге со случайным паролем и портом на 127.0.0.1. Он проверяет команды миграций и запускает pytest. В конце кластер останавливается и временный каталог удаляется. Без `--all` запускаются только [тесты PostgreSQL](../tests/integration/test_postgres.py). Если `initdb` и `pg_ctl` лежат рядом и доступны через PATH, `--bin` можно опустить.

Для уже подготовленной тестовой базы задайте `CRAT_TEST_DATABASE_URL` и выполните `uv run --locked python -m pytest tests/integration/test_postgres.py`. Каждая проверка создаёт изолированную схему со случайным именем и после теста удаляет именно её. Нужны права на создание схем. Без этой переменной обычный pytest пропускает тесты с PostgreSQL. В [CI](../.github/workflows/ci.yml) их запускает отдельное задание с PostgreSQL 17.

## Миграции приложения

Для постоянного окружения задайте `CRAT_DATABASE_URL` в окружении процесса. Формат адреса — `postgresql+psycopg://user:password@host:5432/crat`. Не сохраняйте реальные пароли в репозитории. База UTF-8 и учётная запись для миграций создаются при развёртывании. Перед обновлением проверьте адрес и [резервную копию](operations.md).

```sh
uv run --locked crat-db current
uv run --locked crat-db upgrade
uv run --locked crat-db current
```

После `0001_content` применяется [0002_rest](../apps/server/src/crat_server/migrations/versions/0002_rest.py). Она хранит [результаты команд сотрудников](rest.md) в `staff_command_results`. Откат этой миграции удаляет записи повторов. Повторный `upgrade` сохраняет данные. Скрипты поставляются внутри пакета `crat-server`. Откат первой миграции удаляет её таблицы, поэтому тест обратимости работает только в новой тестовой схеме. Файлы в БД не хранятся. Для восстановления нужны согласованные копии БД и каталога объектов.

После `0002_rest` применяется миграция [0003_jobs](../apps/server/src/crat_server/migrations/versions/0003_jobs.py). Она добавляет таблицу [фоновых задач K6](jobs.md) с уникальным ключом действия и индексами готовых и просроченных задач. При откате этой миграции удалятся отложенные действия и ключи повторов. Для проверки отката используется отдельная тестовая схема.

## Черновик и публикация

Карточка `content_items` задаёт UUID и тип. В `drafts` хранится текущий текст, в `published_versions` — история публикаций. Сценарий с ошибками можно сохранить и повторно открыть. Публикация запускает [проверку документа](../apps/server/src/crat_server/documents.py), для сценария используется [парсер C4](dsl.md#проверка-сценария).

```python
from pathlib import Path
from crat_server.content import Content
from crat_server.database import database

engine = database()
source = Path("examples/scenarios/gpio_baseline.yaml").read_bytes().decode("utf-8")
with engine.begin() as connection:
    content = Content(connection)
    draft = content.create("scenario", source)
    first = content.publish(draft.item_id, expected_revision=draft.revision, comment="Базовая проверка")
    print(first.reference())
```

- Первая ревизия черновика равна 1. `save(item_id, source, expected_revision=...)` проверяет и увеличивает ревизию одним запросом. При `RevisionConflict` клиент перечитывает черновик и предлагает автору сравнить тексты.
- `publish` блокирует строку черновика до конца транзакции и проверяет переданную ревизию. Повторная публикация той же текущей ревизии возвращает прежнюю версию с исходным комментарием. Нумерация версий отдельная для каждой карточки.
- Версия содержит исходный YAML, нормализованный JSONB, номер схемы, дату, комментарий и SHA-256 исходного текста в UTF-8. Комментарии YAML и окончания строк входят в хеш. PostgreSQL сверяет хеш при вставке и триггером запрещает UPDATE, DELETE и TRUNCATE версий.
- `history(item_id)` возвращает ссылки на версии. `version(version_id)` читает снимок. `restore(version_id, expected_revision=...)` копирует текст в новую ревизию текущего черновика. Для новой публикации нужен отдельный вызов `publish`.

Поддержаны типы `scenario`, `rubric`, `hardware_profile`, `hardware_requirements` и `check`. Конфигурация `check` с `schema_version: "1.0"` ссылается через `scenario_version_id`, `rubric_version_id`, `requirements_version_id` на UUID конкретных публикаций. Список `analysis` содержит пары `function` и `version`. Сервер проверяет типы ссылок, совпадение требований с выводом из сценария, ссылки рубрики на метрики и наличие одной версии каждой функции. Метод `check_version` возвращает [контракт C2](contracts.md). Проверка фактического наличия алгоритмов и полной совместимости размерностей зависит от будущей библиотеки анализа.

## Файлы

Передайте `LocalFiles` отдельный закрытый каталог вне корня веб-сервера. Для каждой записи укажите предел размера в байтах. Переданные ожидаемые размер и SHA-256 проверяются до публикации файла.

```python
from io import BytesIO
from pathlib import Path
from crat_server.artifacts import Artifacts, LocalFiles, artifact_transaction
from crat_server.database import database

engine = database()
files = LocalFiles(Path(".local/objects"))
with artifact_transaction(engine, files) as writer:
    saved = writer.put(BytesIO(b"example"), max_bytes=1024, expected_size=7)

with engine.begin() as connection:
    objects = Artifacts(connection, files)
    print(objects.find_by_sha256(saved.sha256))
    with objects.verified(saved.object_id, expected_sha256=saved.sha256) as verified:
        assert verified.read() == b"example"
```

Файл получает внутреннее имя по UUID. Одинаковые байты могут относиться к разным сдачам, поэтому поиск по хешу возвращает список метаданных. Сам хеш не даёт права на скачивание. При чтении проверяются размер и SHA-256 всего файла. Потребитель получает проверенную копию с позиции 0. Копии больше 1 МиБ временно размещаются на диске.

Запись идёт порциями во временный файл в том же каталоге. Готовый файл становится видимым атомарно без замены существующего объекта. В Linux требуется поддержка жёстких ссылок. Для связанных изменений используйте `Content(writer.db)` внутри `artifact_transaction`. Транзакцию завершает сам контекст. При исключении внутри блока новые файлы удаляются, изменения БД откатываются.

PostgreSQL и файловая система не имеют общей атомарной фиксации. Если процесс оборвётся или результат COMMIT останется неизвестным, на диске может остаться файл без строки БД. В этом случае он недоступен через репозиторий. Перед очисткой нужно остановить запись и сверить UUID с БД. Автоматическая очистка таких файлов в C5 не реализована.
