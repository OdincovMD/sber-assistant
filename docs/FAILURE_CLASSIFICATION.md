# Классификация ошибок обработки

Для транзакций со статусом `failed` сохраняются два машинно-читаемых поля:

- `failure_code` — стабильный код причины;
- `failure_retryable` — можно ли безопасно включать запись в пакетный retry.

| Код | Retryable | Сценарий |
|---|---:|---|
| `llm_parse_error` | нет | Ответ LLM не удалось разобрать |
| `worker_error` | да | Временный сбой фоновой обработки |
| `queue_unavailable` | да | Задачу не удалось опубликовать в Redis/Celery |
| `queue_recovery_exhausted` | да | Watchdog исчерпал попытки восстановления |
| `unknown_failure` | нет | Старая или неизвестная ошибка |

`GET /api/transactions/{id}` возвращает оба поля, а
`GET /api/transactions/summary` отдельно показывает `retryable_failed` и
`non_retryable_failed`.

Миграция классифицирует существующие `failed`-записи по сохранённому тексту
ошибки. Неизвестные ошибки получают безопасное значение `unknown_failure` и
не попадают в пакетный retry без явного `include_non_retryable=true`.
