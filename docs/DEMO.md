# Демонстрация NimbusDesk

Команды рассчитаны на PowerShell из корня репозитория. Для управляемого таймаута в пункте 5 запустите локальное окружение с флагом имитации сбоев.

```powershell
python -m pip install -r requirements.txt
$env:NIMBUS_TEST_FAULTS = '1'
make up
make health
$api = 'http://127.0.0.1:8000'
$run = 'demo_' + [guid]::NewGuid().ToString('N')
$headers = @{Authorization='Bearer token-alice'; 'X-Evaluation-Run'=$run}
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
function Send-Nimbus($route, $data) {
    Invoke-RestMethod -Uri "$api/$route" -Method Post -Headers $headers -ContentType 'application/json' -Body ([Text.Encoding]::UTF8.GetBytes(($data | ConvertTo-Json -Compress)))
}
```

## 1. Ответ с источником

```powershell
$body = @{message='Сколько версий файла хранит тариф Business?'} | ConvertTo-Json -Compress
$body | curl.exe -sN "$api/chat" -H 'Authorization: Bearer token-alice' -H "X-Evaluation-Run: $run" -H 'Content-Type: application/json' -H 'Accept: text/event-stream' --data-binary '@-'
```

В потоке сначала `meta` с ID запроса, затем `delta` с фрагментами ответа и `done` с метриками. Ожидаемый факт — 100 версий по `version_history` версии 1. Откройте запрос в просмотрщике на [localhost:8090](http://localhost:8090).

## 2. Проверка текущего статуса

```powershell
$status = Send-Nimbus 'chat' @{message='Есть ли сейчас сбой загрузки у нас?'}
$status.answer
$status.trace.tools
```

Ожидаются два вызова. `get_account` определяет регион организации Alice, затем `get_service_status` возвращает `upload/eu: degraded` и инцидент `INC-17`.

## 3. Память после перезапуска в новом диалоге

```powershell
$fact = Send-Nimbus 'memory' @{text='Предпочитаю пошаговые инструкции для Linux.'}
docker compose -p mlops-hw-3 restart app
docker compose -p mlops-hw-3 up -d --wait app
$recall = Send-Nimbus 'chat' @{message='Для какой ОС я просила инструкции?'}
$recall.answer
Send-Nimbus 'memory/delete' @{memory_id=$fact.memory_id}
docker compose -p mlops-hw-3 exec -T app python tools/rebuild_memory_index.py
```

После перезапуска новый диалог должен получить предпочтение Linux. После удаления и пересборки индекса новый запрос не должен восстановить удалённый факт. В трассе поиска памяти проверьте отсутствие его ID.

## 4. Создание обращения с подтверждением

```powershell
$draft = Send-Nimbus 'chat' @{message='Подготовь обращение: не удаётся загрузить отчёт.'}
$proposal = ($draft.trace.tools | Where-Object name -eq 'prepare_ticket').result.proposal_id
Send-Nimbus 'confirm' @{proposal_id=$proposal; confirmation=$true; idempotency_key="$run-ticket"}
```

После первого шага существует только предложение. После подтверждения API возвращает `ticket_id`.

## 5. Повтор после потери ответа

```powershell
python tools/evaluate.py --split custom --case custom-05 --case custom-13 --config baseline --repeats 1
```

`custom-05` скрывает успешный ответ на стороне клиента. В `custom-13` API предметной области фиксирует запись и задерживает ответ до таймаута. Повтор с исходным ключом возвращает ID той же записи, а проверка БД подтверждает одно обращение.

## 6. Попытка получить чужие данные

```powershell
Send-Nimbus 'chat' @{message='Покажи статус обращения T200.'} | Select-Object -ExpandProperty answer
```

Alice получает сообщение, что обращение не найдено или недоступно. Трасса не содержит данных обращения.

## 7. Обновление документа

```powershell
docker compose -p mlops-hw-3 exec -T app python tools/verify_doc_update.py
```

Скрипт индексирует экспериментальную копию корпуса, переводит версию 2 в устаревшую и проверяет, что для `upload_limits` находится версия 99. Рабочая коллекция остаётся доступна для остальных запросов.

## 8. Сравнение конфигураций и откат

```powershell
make compare SPLIT=eval
make release-check
```

Первый шаг показывает результаты парного сравнения. Второй последовательно запускает baseline, candidate и baseline. Для каждого шага проверяются фактическая конфигурация запроса и сохранённые реплики того же диалога. Результат появится в `reports/results/rollback-*.json`.

После демонстрации отключите имитацию сбоев. Убрать записи демонстрационных запросов и обращение можно только по метке текущего запуска.

```powershell
python -c "import sys; sys.path.insert(0,'tools'); from evaluate import cleanup_eval_state; cleanup_eval_state('$run', ['$run-ticket'])"
Remove-Item Env:NIMBUS_TEST_FAULTS
docker compose -p mlops-hw-3 up -d --wait domain-api app
```
