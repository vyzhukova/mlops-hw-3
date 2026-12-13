# ДЗ 3. Агент поддержки NimbusDesk

Агент отвечает по документации, проверяет тариф и статус сервиса через отдельное API, запоминает предпочтения и готовит обращения. Чтобы создать обращение, пользователь должен отдельно подтвердить предложение. Вся работа с моделью идёт через Ollama.

## Как запустить

Из папки проекта в PowerShell:

```powershell
python -m pip install -r requirements.txt
make up
make health
```

При первом запуске Ollama скачивает `qwen3.5:4b` и `nomic-embed-text`. Затем приложение строит индекс Qdrant. Дождись сообщения `NimbusDesk is ready`. API будет доступно на [порту 8000](http://localhost:8000/health), просмотрщик трасс — на [порту 8090](http://localhost:8090).

Основные данные лежат в PostgreSQL, векторы документов и памяти — в Qdrant. При старте приложение пересобирает индексы. `make seed` повторно загружает документы и пересобирает индексы, сохраняя обращения и пользовательские записи. Скрипт запуска также переносит данные старой локальной версии, если находит файлы SQLite или JSON.

## Один запрос для проверки

В Git Bash:

```bash
curl -NsS --max-time 180 http://127.0.0.1:8000/chat \
  -H 'Authorization: Bearer token-alice' \
  -H 'Content-Type: application/json' \
  -H 'Accept: text/event-stream' \
  --data-binary '{"message":"What is the maximum file size on the Team plan?"}'
```

В ответ придут `meta` с ID запроса, несколько `delta` с текстом и `done` с источниками и метриками. В случае ошибки поток завершится событием `error`. Остальные ручки описаны в [API.md](docs/API.md). Запросы для демонстрации собраны в [DEMO.md](docs/DEMO.md).

## Как повторить проверки

| Команда | Что проверяет |
|---|---|
| `make unit` | Тесты без Docker и модели |
| `make regression` | Данные и интеграцию с PostgreSQL |
| `make eval CONFIG=baseline` | Два повтора официального набора |
| `make eval CONFIG=candidate SPLIT=custom` | Два повтора собственного набора на candidate |
| `make load CONFIG=baseline CONCURRENCY=4` | 30 запросов после двух прогревочных |
| `make release-check` | Переключение baseline → candidate → baseline с сохранением диалога |

Для `custom-13` нужно запустить Compose с `NIMBUS_TEST_FAULTS=1`. Тогда первое подтверждение можно задержать после записи обращения и проверить повтор с тем же ключом. [Команды запуска этого сценария](docs/DEMO.md#5-повтор-после-потери-ответа).

В candidate поменялось только ранжирование найденных документов. Оно учитывает совпадение слов вопроса с заголовком. Для сдачи оставила baseline: candidate прошёл больше сценариев, но Recall@5 не вырос. [Результаты и разбор ошибок](reports/REPORT.md).

Для обычной остановки используй `make down`. Команда `make clean` удаляет данные PostgreSQL, индексы Qdrant, загруженные модели и старый локальный файл SQLite, если он есть.
