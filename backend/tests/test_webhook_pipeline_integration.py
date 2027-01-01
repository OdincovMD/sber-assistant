import asyncio
import os
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

RUN_INTEGRATION_TESTS = os.getenv("RUN_INTEGRATION_TESTS") == "1"

if RUN_INTEGRATION_TESTS:
    import asyncpg
    from fastapi.testclient import TestClient

    from app.main import app
    from app.db.async_orm import AsyncORM
    from app.db.models import ProcessingSLOIncident, ProcessingSLOIncidentEvent
    from app.schemas import OllamaParseResult
    from app.services.ollama_client import ollama_client
    from app.tasks.celery_worker import (
        QUEUE_RECOVERY_MAX_ATTEMPTS,
        monitor_processing_slo,
        process_sms_task,
        recover_stale_transactions,
        retry_transient_failures,
        send_failed_transaction_alerts,
        settings,
    )


@unittest.skipUnless(
    RUN_INTEGRATION_TESTS,
    "Set RUN_INTEGRATION_TESTS=1 and provide PostgreSQL to run integration tests",
)
class WebhookPipelineIntegrationTests(unittest.TestCase):
    sms_text = "31.10.2026 23:58 Покупка 1500 руб. TEST SHOP"
    idempotency_key = "integration-purchase-2026-10-31"

    @classmethod
    def setUpClass(cls):
        asyncio.run(cls._truncate_application_tables())

    def setUp(self):
        asyncio.run(self._truncate_application_tables())

    @classmethod
    def tearDownClass(cls):
        asyncio.run(cls._truncate_application_tables())

    @staticmethod
    async def _truncate_application_tables():
        database_url = os.environ["DATABASE_URL"].replace(
            "postgresql+asyncpg://",
            "postgresql://",
        )
        connection = await asyncpg.connect(database_url)
        try:
            await connection.execute(
                """
                TRUNCATE TABLE
                    processing_slo_checks,
                    processing_slo_incident_events,
                    processing_slo_incidents,
                    unallocated_credits,
                    credit_payments,
                    webhook_events,
                    transaction_processing_events,
                    transactions,
                    billing_periods,
                    daily_yields,
                    budget_limits,
                    investment_prices,
                    investment_lots
                RESTART IDENTITY CASCADE
                """
            )
        finally:
            await connection.close()

    @staticmethod
    async def _make_transaction_stale(transaction_id, recovery_attempts):
        database_url = os.environ["DATABASE_URL"].replace(
            "postgresql+asyncpg://",
            "postgresql://",
        )
        connection = await asyncpg.connect(database_url)
        try:
            await connection.execute(
                """
                UPDATE transactions
                SET queued_at = CURRENT_TIMESTAMP - INTERVAL '1 hour',
                    queue_recovery_attempts = $2
                WHERE id = $1
                """,
                transaction_id,
                recovery_attempts,
            )
        finally:
            await connection.close()

    @staticmethod
    async def _make_automatic_retry_due(transaction_id):
        database_url = os.environ["DATABASE_URL"].replace(
            "postgresql+asyncpg://",
            "postgresql://",
        )
        connection = await asyncpg.connect(database_url)
        try:
            await connection.execute(
                """
                UPDATE transactions
                SET next_retry_at = CURRENT_TIMESTAMP - INTERVAL '1 second'
                WHERE id = $1
                """,
                transaction_id,
            )
        finally:
            await connection.close()

    @staticmethod
    def _parsed_purchase():
        return OllamaParseResult(
            card_tail="0000",
            account_type="credit",
            amount=Decimal("1500.00"),
            merchant="TEST SHOP",
            category="Другое",
            is_expense=True,
            balance_after=Decimal("148500.00"),
            type="purchase",
            is_grace_safe=True,
            card="TEST0000",
        )

    @staticmethod
    def _parsed_payment():
        return OllamaParseResult(
            card_tail="0000",
            account_type="credit",
            amount=Decimal("2000.00"),
            merchant="CARD PAYMENT",
            category="Перевод между счетами",
            is_expense=False,
            balance_after=Decimal("152000.00"),
            type="payment",
            is_grace_safe=True,
            card="TEST0000",
        )

    @staticmethod
    def _parsed_purchase_for(amount: str, merchant: str):
        return OllamaParseResult(
            card_tail="0000",
            account_type="credit",
            amount=Decimal(amount),
            merchant=merchant,
            category="Другое",
            is_expense=True,
            balance_after=None,
            type="purchase",
            is_grace_safe=True,
            card="TEST0000",
        )

    def _deliver_and_process(self, sms_text, idempotency_key, parsed_result):
        with patch.object(process_sms_task, "delay") as delay:
            with TestClient(app) as client:
                response = client.post(
                    "/api/sber-webhook",
                    json={"sms_text": sms_text},
                    headers={"Idempotency-Key": idempotency_key},
                )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "queued")
        transaction_id = response.json()["transaction_id"]
        delay.assert_called_once_with(transaction_id)

        parse_sms = AsyncMock(
            return_value=(parsed_result, f'{{"type":"{parsed_result.type}"}}')
        )
        with patch.object(ollama_client, "parse_sms", new=parse_sms):
            process_sms_task.run(transaction_id)
        parse_sms.assert_awaited_once_with(sms_text)

        with TestClient(app) as client:
            status_response = client.get(
                f"/api/transactions/{transaction_id}"
            )
            events_response = client.get(
                f"/api/transactions/{transaction_id}/events"
            )
        self.assertEqual(status_response.status_code, 200)
        self.assertEqual(status_response.json()["status"], "completed")
        self.assertIsNotNone(status_response.json()["processed_at"])
        self.assertEqual(events_response.status_code, 200)
        self.assertEqual(
            [item["event_type"] for item in events_response.json()["items"]],
            ["received", "processing_started", "completed"],
        )
        self.assertNotIn(sms_text, events_response.text)
        return transaction_id

    def _deliver_and_fail(self, sms_text, idempotency_key):
        with patch.object(process_sms_task, "delay") as delay:
            with TestClient(app) as client:
                response = client.post(
                    "/api/sber-webhook",
                    json={"sms_text": sms_text},
                    headers={"Idempotency-Key": idempotency_key},
                )

        self.assertEqual(response.status_code, 200)
        transaction_id = response.json()["transaction_id"]
        delay.assert_called_once_with(transaction_id)

        parse_sms = AsyncMock(return_value=(None, "not-json"))
        with patch.object(ollama_client, "parse_sms", new=parse_sms):
            process_sms_task.run(transaction_id)
        return transaction_id

    def test_api_key_protects_financial_routes_but_not_health(self):
        with patch.dict(
            os.environ,
            {"API_KEY": "integration-api-secret"},
        ):
            with TestClient(app) as client:
                health_response = client.get("/health")
                with (
                    patch(
                        "app.routers.health._redis_health_check",
                        new=AsyncMock(return_value=True),
                    ),
                    patch.object(
                        ollama_client,
                        "is_model_loaded",
                        new=AsyncMock(return_value=True),
                    ),
                ):
                    readiness_response = client.get("/health/ready")

                with (
                    patch(
                        "app.routers.health._redis_health_check",
                        new=AsyncMock(return_value=False),
                    ),
                    patch.object(
                        ollama_client,
                        "is_model_loaded",
                        new=AsyncMock(return_value=True),
                    ),
                ):
                    unavailable_response = client.get("/health/ready")

                missing_key = client.get("/api/transactions")
                missing_analytics_key = client.get(
                    "/api/transactions/slo/incidents/analytics"
                )
                missing_gaps_key = client.get("/api/transactions/slo/coverage/gaps")
                missing_freshness_key = client.get(
                    "/api/transactions/slo/coverage/freshness"
                )
                wrong_key = client.get(
                    "/api/transactions",
                    headers={"X-API-Key": "wrong-secret"},
                )
                authorized = client.get(
                    "/api/transactions",
                    headers={"X-API-Key": "integration-api-secret"},
                )
                openapi = client.get("/openapi.json")

        self.assertEqual(health_response.status_code, 200)
        self.assertEqual(readiness_response.status_code, 200)
        self.assertEqual(readiness_response.json()["status"], "ready")
        self.assertEqual(
            set(readiness_response.json()["checks"]),
            {"postgres", "redis", "ollama_model"},
        )
        self.assertEqual(unavailable_response.status_code, 503)
        self.assertEqual(unavailable_response.json()["status"], "not_ready")
        self.assertEqual(
            unavailable_response.json()["checks"]["redis"]["status"],
            "error",
        )
        self.assertEqual(missing_key.status_code, 401)
        self.assertEqual(missing_analytics_key.status_code, 401)
        self.assertEqual(missing_gaps_key.status_code, 401)
        self.assertEqual(missing_freshness_key.status_code, 401)
        self.assertEqual(wrong_key.status_code, 401)
        self.assertEqual(wrong_key.headers["www-authenticate"], "ApiKey")
        self.assertEqual(authorized.status_code, 200)
        self.assertEqual(authorized.json()["total"], 0)
        self.assertEqual(openapi.status_code, 200)
        self.assertIn(
            "APIKeyHeader",
            openapi.json()["components"]["securitySchemes"],
        )

    def test_unparseable_sms_exposes_failed_status(self):
        sms_text = "19.11.2026 Нераспознанное банковское сообщение"
        with patch.object(process_sms_task, "delay") as delay:
            with TestClient(app) as client:
                response = client.post(
                    "/api/sber-webhook",
                    json={"sms_text": sms_text},
                    headers={
                        "Idempotency-Key": "integration-unparseable-2026-11-19"
                    },
                )

        transaction_id = response.json()["transaction_id"]
        delay.assert_called_once_with(transaction_id)

        parse_sms = AsyncMock(return_value=(None, "not-json"))
        with patch.object(ollama_client, "parse_sms", new=parse_sms):
            process_sms_task.run(transaction_id)

        with TestClient(app) as client:
            status_response = client.get(
                f"/api/transactions/{transaction_id}"
            )
            missing_response = client.get("/api/transactions/999999")
            missing_events = client.get(
                "/api/transactions/999999/events"
            )
            initial_events = client.get(
                f"/api/transactions/{transaction_id}/events"
            ).json()

        self.assertEqual(status_response.status_code, 200)
        status = status_response.json()
        self.assertEqual(status["status"], "failed")
        self.assertEqual(
            status["error"],
            "LLM response could not be parsed",
        )
        self.assertEqual(status["failure_code"], "llm_parse_error")
        self.assertFalse(status["failure_retryable"])
        self.assertIsNotNone(status["processed_at"])
        self.assertEqual(missing_response.status_code, 404)
        self.assertEqual(missing_events.status_code, 404)
        self.assertEqual(
            [item["event_type"] for item in initial_events["items"]],
            ["received", "processing_started", "failed"],
        )

        with patch.object(
            process_sms_task,
            "delay",
            side_effect=RuntimeError("Redis unavailable"),
        ) as unavailable_delay:
            with TestClient(app) as client:
                unavailable_response = client.post(
                    f"/api/transactions/{transaction_id}/retry"
                )
                still_failed = client.get(
                    f"/api/transactions/{transaction_id}"
                ).json()

        unavailable_delay.assert_called_once_with(transaction_id)
        self.assertEqual(unavailable_response.status_code, 503)
        self.assertEqual(still_failed["status"], "failed")
        self.assertEqual(
            still_failed["error"],
            "Background queue unavailable: RuntimeError",
        )
        self.assertEqual(still_failed["failure_code"], "queue_unavailable")
        self.assertTrue(still_failed["failure_retryable"])

        with patch.object(process_sms_task, "delay") as retry_delay:
            with TestClient(app) as client:
                retry_response = client.post(
                    f"/api/transactions/{transaction_id}/retry"
                )
                duplicate_retry = client.post(
                    f"/api/transactions/{transaction_id}/retry"
                )
                queued_status = client.get(
                    f"/api/transactions/{transaction_id}"
                ).json()

        retry_delay.assert_called_once_with(transaction_id)
        self.assertEqual(retry_response.status_code, 202)
        self.assertEqual(
            retry_response.json(),
            {"status": "queued", "transaction_id": transaction_id},
        )
        self.assertEqual(duplicate_retry.status_code, 409)
        self.assertEqual(queued_status["status"], "queued")
        self.assertIsNone(queued_status["error"])
        self.assertIsNone(queued_status["processed_at"])
        self.assertIsNone(queued_status["failure_code"])
        self.assertIsNone(queued_status["failure_retryable"])

        recovered_parse = AsyncMock(
            return_value=(
                self._parsed_purchase_for("250.00", "RECOVERED SHOP"),
                '{"type":"purchase"}',
            )
        )
        with patch.object(ollama_client, "parse_sms", new=recovered_parse):
            process_sms_task.run(transaction_id)

        with TestClient(app) as client:
            recovered = client.get(
                f"/api/transactions/{transaction_id}"
            ).json()
            completed_retry = client.post(
                f"/api/transactions/{transaction_id}/retry"
            )
            final_events = client.get(
                f"/api/transactions/{transaction_id}/events"
            ).json()
            metrics_response = client.get("/api/transactions/metrics")
            slo_response = client.get("/api/transactions/slo")
            invalid_metrics = client.get(
                "/api/transactions/metrics",
                params={"window_hours": 0},
            )
            invalid_slo = client.get(
                "/api/transactions/slo",
                params={"window_hours": 721},
            )

        self.assertEqual(recovered["status"], "completed")
        self.assertEqual(recovered["merchant"], "RECOVERED SHOP")
        self.assertEqual(completed_retry.status_code, 409)
        self.assertEqual(
            [item["event_type"] for item in final_events["items"]],
            [
                "received",
                "processing_started",
                "failed",
                "retry_queued",
                "failed",
                "retry_queued",
                "processing_started",
                "completed",
            ],
        )
        self.assertEqual(final_events["items"][3]["source"], "manual_retry")
        self.assertEqual(
            final_events["items"][4]["failure_code"],
            "queue_unavailable",
        )
        self.assertNotIn(sms_text, str(final_events))
        self.assertEqual(metrics_response.status_code, 200)
        metrics = metrics_response.json()
        self.assertEqual(metrics["window_hours"], 24)
        self.assertEqual(metrics["received_transactions"], 1)
        self.assertEqual(metrics["processed_transactions"], 1)
        self.assertEqual(metrics["completed_transactions"], 1)
        self.assertEqual(metrics["terminal_failed_transactions"], 0)
        self.assertEqual(metrics["failure_events"], 2)
        self.assertEqual(metrics["queue_publish_failures"], 1)
        self.assertEqual(metrics["retry_events"], 2)
        self.assertEqual(metrics["manual_retry_events"], 2)
        self.assertEqual(metrics["recovered_transactions"], 1)
        self.assertEqual(metrics["completion_rate_percent"], 100.0)
        self.assertIsNotNone(metrics["average_processing_seconds"])
        self.assertIsNotNone(metrics["p95_processing_seconds"])
        self.assertEqual(slo_response.status_code, 200)
        slo = slo_response.json()
        self.assertEqual(slo["status"], "critical")
        self.assertEqual(slo["sample_size"], 1)
        self.assertEqual(slo["metrics"]["queue_publish_failures"], 1)
        self.assertIn(
            "queue_publish_failures",
            {item["metric"] for item in slo["violations"]},
        )
        self.assertEqual(invalid_metrics.status_code, 422)
        self.assertEqual(invalid_slo.status_code, 422)

    def test_financial_validation_exposes_rejected_status(self):
        sms_text = "19.11.2026 14:00 Покупка 200000 руб. LARGE SHOP"
        parsed_result = self._parsed_purchase_for(
            "200000.00",
            "LARGE SHOP",
        )
        with patch.object(process_sms_task, "delay") as delay:
            with TestClient(app) as client:
                response = client.post(
                    "/api/sber-webhook",
                    json={"sms_text": sms_text},
                    headers={
                        "Idempotency-Key": "integration-rejected-2026-11-19"
                    },
                )

        transaction_id = response.json()["transaction_id"]
        delay.assert_called_once_with(transaction_id)

        parse_sms = AsyncMock(
            return_value=(parsed_result, '{"type":"purchase"}')
        )
        with patch.object(ollama_client, "parse_sms", new=parse_sms):
            process_sms_task.run(transaction_id)

        with TestClient(app) as client:
            status_response = client.get(
                f"/api/transactions/{transaction_id}"
            )
            periods = client.get("/api/finance/periods").json()

        self.assertEqual(status_response.status_code, 200)
        status = status_response.json()
        self.assertEqual(status["status"], "rejected")
        self.assertIn("Превышение лимита", status["error"])
        self.assertEqual(status["amount"], 200000.0)
        self.assertEqual(periods, [])

    def test_bulk_retry_limits_batch_and_reports_partial_queue_failure(self):
        transaction_ids = [
            self._deliver_and_fail(
                f"28.11.2026 Ошибка обработки {index}",
                f"integration-bulk-retry-{index}-2026-11-28",
            )
            for index in range(3)
        ]
        queue_failure_id = transaction_ids[1]

        with patch.object(process_sms_task, "delay") as safe_default_delay:
            with TestClient(app) as client:
                safe_default = client.post(
                    "/api/transactions/retry-failed",
                    params={"limit": 2},
                )
                initial_summary = client.get(
                    "/api/transactions/summary"
                ).json()

        self.assertEqual(safe_default.status_code, 202)
        self.assertEqual(safe_default.json()["status"], "empty")
        safe_default_delay.assert_not_called()
        self.assertEqual(initial_summary["retryable_failed"], 0)
        self.assertEqual(initial_summary["non_retryable_failed"], 3)

        def publish_with_one_failure(transaction_id):
            if transaction_id == queue_failure_id:
                raise RuntimeError("Redis unavailable")

        with patch.object(
            process_sms_task,
            "delay",
            side_effect=publish_with_one_failure,
        ) as first_bulk_delay:
            with TestClient(app) as client:
                first_response = client.post(
                    "/api/transactions/retry-failed",
                    params={"limit": 2, "include_non_retryable": True},
                )
                first_statuses = {
                    transaction_id: client.get(
                        f"/api/transactions/{transaction_id}"
                    ).json()
                    for transaction_id in transaction_ids
                }

        self.assertEqual(first_response.status_code, 202)
        self.assertEqual(
            first_response.json(),
            {
                "status": "partial",
                "selected_count": 2,
                "queued_count": 1,
                "failed_count": 1,
                "queued_ids": [transaction_ids[0]],
                "failed_ids": [queue_failure_id],
            },
        )
        self.assertEqual(first_bulk_delay.call_count, 2)
        self.assertEqual(
            first_statuses[transaction_ids[0]]["status"],
            "queued",
        )
        self.assertEqual(first_statuses[queue_failure_id]["status"], "failed")
        self.assertEqual(
            first_statuses[queue_failure_id]["error"],
            "Background queue unavailable: RuntimeError",
        )
        self.assertEqual(
            first_statuses[queue_failure_id]["failure_code"],
            "queue_unavailable",
        )
        self.assertTrue(
            first_statuses[queue_failure_id]["failure_retryable"]
        )
        self.assertIsNotNone(
            first_statuses[queue_failure_id]["next_retry_at"]
        )
        self.assertEqual(
            first_statuses[transaction_ids[2]]["status"],
            "failed",
        )

        with patch.object(process_sms_task, "delay") as second_bulk_delay:
            with TestClient(app) as client:
                second_response = client.post(
                    "/api/transactions/retry-failed",
                    params={
                        "limit": 100,
                        "include_non_retryable": True,
                    },
                )
                empty_response = client.post(
                    "/api/transactions/retry-failed",
                    params={"include_non_retryable": True},
                )
                invalid_limit = client.post(
                    "/api/transactions/retry-failed",
                    params={"limit": 0},
                )
                summary = client.get("/api/transactions/summary").json()

        self.assertEqual(second_response.status_code, 202)
        self.assertEqual(second_response.json()["status"], "queued")
        self.assertEqual(second_response.json()["selected_count"], 1)
        self.assertEqual(
            set(second_response.json()["queued_ids"]),
            {transaction_ids[2]},
        )
        self.assertEqual(second_bulk_delay.call_count, 1)
        self.assertEqual(
            empty_response.json(),
            {
                "status": "empty",
                "selected_count": 0,
                "queued_count": 0,
                "failed_count": 0,
                "queued_ids": [],
                "failed_ids": [],
            },
        )
        self.assertEqual(invalid_limit.status_code, 422)
        self.assertEqual(summary["queued"], 2)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["scheduled_retries"], 1)
        self.assertEqual(summary["unnotified_failures"], 0)
        self.assertEqual(summary["health"], "degraded")

    def test_worker_exception_is_persisted_as_failed_status(self):
        sms_text = "19.11.2026 15:00 Сообщение для проверки сбоя"
        with patch.object(process_sms_task, "delay") as delay:
            with TestClient(app) as client:
                response = client.post(
                    "/api/sber-webhook",
                    json={"sms_text": sms_text},
                    headers={
                        "Idempotency-Key": "integration-worker-error-2026-11-19"
                    },
                )

        transaction_id = response.json()["transaction_id"]
        delay.assert_called_once_with(transaction_id)

        parse_sms = AsyncMock(side_effect=RuntimeError("Ollama unavailable"))
        with patch.object(ollama_client, "parse_sms", new=parse_sms):
            with self.assertRaises(RuntimeError):
                process_sms_task.run(transaction_id)

        with TestClient(app) as client:
            status_response = client.get(
                f"/api/transactions/{transaction_id}"
            )

        self.assertEqual(status_response.status_code, 200)
        status = status_response.json()
        self.assertEqual(status["status"], "failed")
        self.assertEqual(
            status["error"],
            "Background processing failed: RuntimeError",
        )
        self.assertEqual(status["failure_code"], "worker_error")
        self.assertTrue(status["failure_retryable"])
        self.assertEqual(status["automatic_retry_attempts"], 0)
        self.assertIsNotNone(status["next_retry_at"])
        self.assertIsNotNone(status["processed_at"])

    def test_due_transient_failure_is_automatically_requeued(self):
        sms_text = "02.12.2026 15:00 Проверка автоматического retry"
        with patch.object(process_sms_task, "delay"):
            with TestClient(app) as client:
                response = client.post(
                    "/api/sber-webhook",
                    json={"sms_text": sms_text},
                    headers={
                        "Idempotency-Key": "integration-auto-retry-2026-12-02"
                    },
                )

        transaction_id = response.json()["transaction_id"]
        parse_sms = AsyncMock(side_effect=RuntimeError("Ollama unavailable"))
        with patch.object(ollama_client, "parse_sms", new=parse_sms):
            with self.assertRaises(RuntimeError):
                process_sms_task.run(transaction_id)

        pending_vk = MagicMock()
        pending_vk.send_message = AsyncMock(return_value={"response": 1})
        pending_vk.close = AsyncMock()
        with (
            patch.object(settings, "vk_bot_token", "integration-token"),
            patch.object(settings, "vk_user_id", 123),
            patch(
                "app.tasks.celery_worker.VkBotClient",
                return_value=pending_vk,
            ),
        ):
            send_failed_transaction_alerts.run()
        pending_vk.send_message.assert_not_awaited()

        asyncio.run(self._make_automatic_retry_due(transaction_id))
        with patch.object(process_sms_task, "delay") as retry_delay:
            retry_transient_failures.run()

        retry_delay.assert_called_once_with(transaction_id)
        with TestClient(app) as client:
            status = client.get(
                f"/api/transactions/{transaction_id}"
            ).json()
            summary = client.get("/api/transactions/summary").json()
            events = client.get(
                f"/api/transactions/{transaction_id}/events"
            ).json()

        self.assertEqual(status["status"], "queued")
        self.assertEqual(status["automatic_retry_attempts"], 1)
        self.assertIsNone(status["next_retry_at"])
        self.assertIsNone(status["failure_code"])
        self.assertEqual(summary["scheduled_retries"], 0)
        self.assertEqual(summary["unnotified_failures"], 0)
        self.assertEqual(events["items"][-1]["event_type"], "retry_queued")
        self.assertEqual(events["items"][-1]["source"], "automatic_retry")
        self.assertEqual(
            events["items"][-1]["context"]["automatic_retry_attempt"],
            1,
        )

    def test_failed_transaction_alert_retries_and_is_sent_once(self):
        sms_text = "26.11.2026 PRIVATE SMS MUST NOT LEAK"
        with patch.object(process_sms_task, "delay"):
            with TestClient(app) as client:
                response = client.post(
                    "/api/sber-webhook",
                    json={"sms_text": sms_text},
                    headers={
                        "Idempotency-Key": "integration-failure-alert-2026-11-26"
                    },
                )

        transaction_id = response.json()["transaction_id"]
        parse_sms = AsyncMock(return_value=(None, "not-json"))
        with patch.object(ollama_client, "parse_sms", new=parse_sms):
            process_sms_task.run(transaction_id)

        failed_vk = MagicMock()
        failed_vk.send_message = AsyncMock(
            side_effect=RuntimeError("VK unavailable")
        )
        failed_vk.close = AsyncMock()
        with (
            patch.object(settings, "vk_bot_token", "integration-token"),
            patch.object(settings, "vk_user_id", 123),
            patch(
                "app.tasks.celery_worker.VkBotClient",
                return_value=failed_vk,
            ),
        ):
            send_failed_transaction_alerts.run()

        with TestClient(app) as client:
            still_pending = client.get(
                f"/api/transactions/{transaction_id}"
            ).json()
        self.assertIsNone(still_pending["failure_notified_at"])
        failed_vk.send_message.assert_awaited_once()
        failed_vk.close.assert_awaited_once()

        successful_vk = MagicMock()
        successful_vk.send_message = AsyncMock(return_value={"response": 1})
        successful_vk.close = AsyncMock()
        with (
            patch.object(settings, "vk_bot_token", "integration-token"),
            patch.object(settings, "vk_user_id", 123),
            patch(
                "app.tasks.celery_worker.VkBotClient",
                return_value=successful_vk,
            ),
        ):
            send_failed_transaction_alerts.run()
            send_failed_transaction_alerts.run()

        successful_vk.send_message.assert_awaited_once()
        alert_message = successful_vk.send_message.await_args.args[0]
        self.assertIn(f"ID: {transaction_id}", alert_message)
        self.assertIn("LLM response could not be parsed", alert_message)
        self.assertIn("Код: llm_parse_error", alert_message)
        self.assertIn("Пакетный retry: только вручную", alert_message)
        self.assertNotIn(sms_text, alert_message)

        with TestClient(app) as client:
            notified = client.get(
                f"/api/transactions/{transaction_id}"
            ).json()
            with patch.object(process_sms_task, "delay") as retry_delay:
                retry_response = client.post(
                    f"/api/transactions/{transaction_id}/retry"
                )
            retried = client.get(
                f"/api/transactions/{transaction_id}"
            ).json()

        self.assertIsNotNone(notified["failure_notified_at"])
        self.assertEqual(retry_response.status_code, 202)
        retry_delay.assert_called_once_with(transaction_id)
        self.assertIsNone(retried["failure_notified_at"])

    def test_stale_queued_transaction_is_recovered_then_failed(self):
        sms_text = "25.11.2026 18:00 Сообщение для проверки очереди"
        with TestClient(app) as client:
            empty_summary = client.get("/api/transactions/summary").json()
        self.assertEqual(empty_summary["health"], "ok")
        self.assertEqual(empty_summary["total"], 0)
        self.assertIsNone(empty_summary["oldest_queued_at"])

        with patch.object(process_sms_task, "delay") as initial_delay:
            with TestClient(app) as client:
                response = client.post(
                    "/api/sber-webhook",
                    json={"sms_text": sms_text},
                    headers={
                        "Idempotency-Key": "integration-stale-queue-2026-11-25"
                    },
                )

        transaction_id = response.json()["transaction_id"]
        initial_delay.assert_called_once_with(transaction_id)

        with TestClient(app) as client:
            initially_queued = client.get(
                f"/api/transactions/{transaction_id}"
            ).json()
            queued_summary = client.get(
                "/api/transactions/summary"
            ).json()
        self.assertEqual(initially_queued["status"], "queued")
        self.assertEqual(initially_queued["queue_recovery_attempts"], 0)
        self.assertIsNotNone(initially_queued["queued_at"])
        self.assertEqual(queued_summary["health"], "degraded")
        self.assertEqual(queued_summary["queued"], 1)
        self.assertEqual(queued_summary["stale_queued"], 0)
        self.assertIsNotNone(queued_summary["oldest_queued_at"])

        asyncio.run(self._make_transaction_stale(transaction_id, 0))
        with TestClient(app) as client:
            stale_summary = client.get(
                "/api/transactions/summary"
            ).json()
        self.assertEqual(stale_summary["health"], "critical")
        self.assertEqual(stale_summary["stale_queued"], 1)

        with patch.object(process_sms_task, "delay") as recovery_delay:
            recover_stale_transactions.run()
        recovery_delay.assert_called_once_with(transaction_id)

        with TestClient(app) as client:
            recovered = client.get(
                f"/api/transactions/{transaction_id}"
            ).json()
        self.assertEqual(recovered["status"], "queued")
        self.assertEqual(recovered["queue_recovery_attempts"], 1)
        self.assertIsNone(recovered["processed_at"])

        asyncio.run(
            self._make_transaction_stale(
                transaction_id,
                QUEUE_RECOVERY_MAX_ATTEMPTS,
            )
        )
        with patch.object(process_sms_task, "delay") as exhausted_delay:
            recover_stale_transactions.run()
        exhausted_delay.assert_not_called()

        with TestClient(app) as client:
            exhausted = client.get(
                f"/api/transactions/{transaction_id}"
            ).json()
            failed_summary = client.get(
                "/api/transactions/summary"
            ).json()
        self.assertEqual(exhausted["status"], "failed")
        self.assertEqual(
            exhausted["error"],
            "Background task was lost after "
            f"{QUEUE_RECOVERY_MAX_ATTEMPTS} automatic recovery attempts",
        )
        self.assertEqual(
            exhausted["failure_code"],
            "queue_recovery_exhausted",
        )
        self.assertTrue(exhausted["failure_retryable"])
        self.assertIsNotNone(exhausted["processed_at"])
        self.assertEqual(failed_summary["health"], "critical")
        self.assertEqual(failed_summary["failed"], 1)
        self.assertEqual(failed_summary["retryable_failed"], 1)
        self.assertEqual(failed_summary["non_retryable_failed"], 0)
        self.assertEqual(failed_summary["unnotified_failures"], 1)

    def test_repayment_preview_is_read_only_and_matches_payment(self):
        self._deliver_and_process(
            self.sms_text, self.idempotency_key, self._parsed_purchase()
        )
        self._deliver_and_process(
            "02.11.2026 12:00 Покупка 1000 руб. SECOND SHOP",
            "preview-purchase-2",
            self._parsed_purchase_for("1000.00", "SECOND SHOP"),
        )
        path = "/api/finance/repayment-preview"
        calendar_path = "/api/finance/repayment-calendar"
        with patch.dict(os.environ, {"API_KEY": "preview-test"}), TestClient(app) as client:
            self.assertEqual(client.post(path, json={"amount": "2000"}).status_code, 401)
            self.assertEqual(client.get(calendar_path).status_code, 401)
            client.headers["X-API-Key"] = "preview-test"
            self.assertEqual(client.post(path, json={"amount": "0.001"}).status_code, 422)
            before = client.get("/api/finance/limit").json()
            response = client.post(path, json={"amount": "2000.00"})
            self.assertEqual(response.status_code, 200)
            preview = response.json()
            self.assertEqual(preview["total_before"], "2500.00")
            self.assertEqual(preview["total_after"], "500.00")
            self.assertEqual(preview["next_deadline"], "2027-02-28")
            self.assertEqual(
                [p["allocated"] for p in preview["periods"]], ["1500.00", "500.00"]
            )
            extra = client.post(path, json={"amount": "2600.01"}).json()
            self.assertEqual(extra["unallocated"], "100.01")
            with patch("app.routers.finance.datetime") as clock:
                clock.now.return_value = datetime(2027, 2, 1)
                calendar = client.get(calendar_path)
                window_path = "/api/finance/reserve-window"
                params = {"reserve": "1700.00", "unavailable_through": "2027-02-01"}
                window = client.post(window_path, json=params)
                self.assertEqual(window.status_code, 200)
                self.assertEqual(window.json()["available_to_place"], "200.00")
                self.assertEqual(window.json()["due_later"], "1000.00")
                past = dict(params, unavailable_through="2027-01-31")
                self.assertEqual(client.post(window_path, json=past).status_code, 422)
                term_path = "/api/finance/reserve-term"
                amounts = {"reserve": "1700.00", "placement_amount": "200.00"}
                term = client.post(term_path, json=amounts)
                self.assertEqual(term.status_code, 200)
                self.assertEqual(term.json()["latest_unavailable_through"], "2027-02-27")
                self.assertEqual(term.json()["amount_to_return"], "200.00")
                self.assertEqual(term.json()["additional_cash_needed"], "800.00")
                self.assertIsNone(term.json()["shortfall_before_return"])
                self.assertIsNone(term.json()["topups_before_return"])
                for available_on, expected_gap in [
                    ("2027-02-01", "0.00"), ("2027-02-28", "0.00"), ("2027-03-01", "1000.00"),
                ]:
                    dated = client.post(term_path, json=dict(amounts, funds_available_on=available_on))
                    self.assertEqual(dated.status_code, 200)
                    self.assertEqual(dated.json()["shortfall_before_return"], expected_gap)
                    expected_topups = (
                        [{"deadline": "2027-02-28", "amount": "1000.00"}]
                        if available_on == "2027-03-01" else []
                    )
                    self.assertEqual(dated.json()["topups_before_return"], expected_topups)
                    self.assertEqual(dated.json()["additional_cash_needed"], "800.00")
                self.assertIsNone(term.json()["with_planned_inflows"])
                inflow = {"amount": "600.01", "available_on": "2027-02-28"}
                scenario = dict(amounts, planned_inflows=[inflow])
                self.assertEqual(client.post(term_path, json=scenario).status_code, 422)
                scenario["funds_available_on"] = "2027-03-01"
                projected = client.post(term_path, json=scenario)
                self.assertEqual(projected.status_code, 200)
                self.assertEqual(projected.json()["with_planned_inflows"], {
                    "first_uncovered_deadline": "2027-02-28",
                    "latest_unavailable_through": "2027-02-27",
                    "amount_to_return": "200.00",
                    "additional_cash_needed": "199.99",
                    "excess_withdrawal": "0.00",
                    "funding_schedule": [{
                        "action_date": "2027-02-28",
                        "amount_from_deposit": "200.00",
                        "additional_cash_needed": "199.99",
                        "deposit_remaining": "0.00",
                    }],
                    "shortfall_before_return": "399.99",
                    "topups_before_return": [{"deadline": "2027-02-28", "amount": "399.99"}],
                })
                for invalid in [dict(inflow, available_on="2027-01-31"), dict(inflow, amount="0")]:
                    payload = dict(scenario, planned_inflows=[invalid])
                    self.assertEqual(client.post(term_path, json=payload).status_code, 422)
                past_return = dict(amounts, funds_available_on="2027-01-31")
                self.assertEqual(client.post(term_path, json=past_return).status_code, 422)
                blocked = client.post(term_path, json=dict(amounts, placement_amount="200.01"))
                self.assertEqual(blocked.json()["status"], "needed_now")
                self.assertEqual(blocked.json()["first_uncovered_deadline"], "2027-01-31")
                self.assertEqual(blocked.json()["amount_to_return"], "0.01")
                self.assertEqual(blocked.json()["additional_cash_needed"], "0.00")
                full = client.post(term_path, json=dict(
                    amounts, placement_amount="200.01", partial_withdrawal_allowed=False
                ))
                self.assertEqual(full.status_code, 200)
                self.assertEqual(full.json()["amount_to_return"], "200.01")
                self.assertEqual(full.json()["excess_withdrawal"], "200.00")
                self.assertEqual(full.json()["additional_cash_needed"], "0.00")
                for invalid in ("0", "1700.01", "0.001"):
                    bad = client.post(term_path, json=dict(amounts, placement_amount=invalid))
                    self.assertEqual(bad.status_code, 422)
            self.assertEqual(calendar.status_code, 200)
            self.assertEqual(calendar.json(), {
                "as_of": "2027-02-01",
                "total_outstanding": "2500.00",
                "overdue_amount": "1500.00",
                "next_deadline": "2027-02-28",
                "months": [{
                    "month": "2027-02",
                    "amount_due": "1000.00",
                    "cumulative_due": "2500.00",
                }],
            })
            self.assertEqual(client.get("/api/finance/limit").json(), before)

        self._deliver_and_process(
            "03.11.2026 09:00 Пополнение кредитной карты 2000 руб.",
            "preview-real-payment",
            self._parsed_payment(),
        )
        with TestClient(app) as client:
            periods = client.get("/api/finance/periods").json()
            remaining = client.post(path, json={"amount": "500"}).json()
            # The portfolio covers the remaining 500, but not the original 1000.
            with (
                patch.object(AsyncORM, "get_active_lots", return_value=[
                    MagicMock(ticker="SBMM", quantity=Decimal("5")),
                    MagicMock(ticker="SBGD", quantity=Decimal("1")),
                    MagicMock(ticker="SBGD", quantity=Decimal("2")),
                ]),
                patch.object(AsyncORM, "get_latest_prices_all", return_value={
                    "SBMM": MagicMock(price=Decimal("100"))
                }),
            ):
                liquidity_response = client.get("/api/investment/liquidation")
                with patch.object(AsyncORM, "get_latest_prices_all", return_value={
                    "SBMM": MagicMock(price=Decimal("98.7999")),
                    "SBGD": MagicMock(price=Decimal("2")),
                }):
                    # The lots total 499.9995 against a debt of 500.
                    fractional = client.get("/api/investment/liquidation").json()
                    self.assertEqual(fractional["shortfall_amount"], 0.01)
                with patch.object(AsyncORM, "get_latest_prices_all", return_value={}):
                    incomplete = client.get("/api/investment/liquidation").json()
            self.assertEqual(incomplete["coverage_status"], "unknown")
            self.assertIsNone(incomplete["shortfall_amount"])
            self.assertEqual(incomplete["missing_price_tickers"], ["SBGD", "SBMM"])
            self.assertFalse(incomplete["can_cover_total"])
            self.assertIn("котировки", incomplete["recommendation"])
            empty_portfolio = client.get("/api/investment/liquidation").json()
            self.assertEqual(empty_portfolio["coverage_status"], "shortfall")
            self.assertEqual(empty_portfolio["shortfall_amount"], 500)
            self.assertEqual(liquidity_response.status_code, 200)
            liquidity = liquidity_response.json()
            self.assertEqual(liquidity["coverage_status"], "covered")
            self.assertEqual(liquidity["shortfall_amount"], 0)
            self.assertEqual(liquidity["missing_price_tickers"], ["SBGD"])
            self.assertEqual(liquidity["grace_needed"], float(preview["total_after"]))
            self.assertEqual(liquidity["grace_deadline"], preview["next_deadline"])
            self.assertTrue(liquidity["can_cover_t1"])
            self.assertTrue(liquidity["can_cover_total"])
            with patch("app.services.investment_service.datetime") as clock:
                for utc_time, expected, days, note in (
                    (datetime(2027, 2, 27, 20, 59), "upcoming", 1, "до дедлайна"),
                    (datetime(2027, 2, 27, 21, 0), "due_today", 0, "сегодня"),
                    (datetime(2027, 2, 28, 21, 0), "overdue", -1, "просрочен на 1 дн."),
                ):
                    with self.subTest(utc_time=utc_time):
                        instant = utc_time.replace(tzinfo=timezone.utc)
                        clock.now.side_effect = instant.astimezone
                        report = client.get("/api/investment/liquidation").json()
                        self.assertEqual(report["deadline_status"], expected)
                        self.assertEqual(report["days_to_deadline"], days)
                        self.assertIn(note, report["recommendation"])
        self.assertEqual(len(periods), 1)
        self.assertEqual(periods[0]["grace_deadline"], preview["next_deadline"])
        self.assertEqual(periods[0]["outstanding"], float(preview["total_after"]))
        self.assertEqual(remaining["total_before"], preview["total_after"])
        self.assertIsNone(remaining["next_deadline"])

    def test_payment_before_purchase_is_carried_forward(self):
        self._deliver_and_process(
            "01.11.2026 09:00 Пополнение кредитной карты 2000 руб.",
            "integration-advance-payment-2026-11-01",
            self._parsed_payment(),
        )

        with TestClient(app) as client:
            advance_limit = client.get("/api/finance/limit").json()
            liquidity = client.get("/api/investment/liquidation").json()

        self.assertEqual(liquidity["grace_needed"], 0)
        self.assertEqual(liquidity["deadline_status"], "no_debt")
        self.assertIsNone(liquidity["grace_deadline"])
        self.assertIsNone(liquidity["days_to_deadline"])
        self.assertEqual(advance_limit["total_unpaid"], 0.0)
        self.assertEqual(advance_limit["unallocated_credit"], 2000.0)
        self.assertEqual(advance_limit["available_limit"], 152000.0)

        self._deliver_and_process(
            "02.11.2026 12:00 Покупка 1500 руб. FIRST SHOP",
            "integration-advance-purchase-1-2026-11-02",
            self._parsed_purchase_for("1500.00", "FIRST SHOP"),
        )

        with TestClient(app) as client:
            partly_used_limit = client.get("/api/finance/limit").json()

        self.assertEqual(partly_used_limit["total_unpaid"], 0.0)
        self.assertEqual(partly_used_limit["unallocated_credit"], 500.0)
        self.assertEqual(partly_used_limit["available_limit"], 150500.0)

        self._deliver_and_process(
            "03.11.2026 18:00 Покупка 1000 руб. SECOND SHOP",
            "integration-advance-purchase-2-2026-11-03",
            self._parsed_purchase_for("1000.00", "SECOND SHOP"),
        )

        with TestClient(app) as client:
            final_limit = client.get("/api/finance/limit").json()
            periods = client.get("/api/finance/periods").json()
            history = client.get("/api/transactions").json()
            expenses = client.get(
                "/api/transactions",
                params={
                    "status": "completed",
                    "account_type": "credit",
                    "is_expense": "true",
                },
            ).json()
            dated = client.get(
                "/api/transactions",
                params={
                    "date_from": "2026-11-02",
                    "date_to": "2026-11-02",
                },
            ).json()
            payment = client.get(
                "/api/transactions",
                params={"transaction_type": "payment"},
            ).json()
            second_page = client.get(
                "/api/transactions",
                params={"limit": 1, "offset": 1},
            ).json()
            invalid_range = client.get(
                "/api/transactions",
                params={
                    "date_from": "2026-11-03",
                    "date_to": "2026-11-02",
                },
            )

        self.assertEqual(final_limit["total_unpaid"], 500.0)
        self.assertEqual(final_limit["unallocated_credit"], 0.0)
        self.assertEqual(final_limit["available_limit"], 149500.0)
        self.assertEqual(len(periods), 1)
        self.assertEqual(periods[0]["month"], "2026-11")
        self.assertEqual(periods[0]["total_spent"], 2500.0)
        self.assertEqual(periods[0]["total_paid"], 2000.0)
        self.assertEqual(periods[0]["outstanding"], 500.0)

        self.assertEqual(history["total"], 3)
        self.assertEqual(history["limit"], 20)
        self.assertEqual(history["offset"], 0)
        self.assertEqual(
            [item["merchant"] for item in history["items"]],
            ["SECOND SHOP", "FIRST SHOP", "CARD PAYMENT"],
        )

        self.assertEqual(expenses["total"], 2)
        self.assertTrue(
            all(item["is_expense"] for item in expenses["items"])
        )
        self.assertEqual(dated["total"], 1)
        self.assertEqual(dated["items"][0]["merchant"], "FIRST SHOP")
        self.assertEqual(payment["total"], 1)
        self.assertEqual(payment["items"][0]["merchant"], "CARD PAYMENT")
        self.assertEqual(second_page["total"], 3)
        self.assertEqual(len(second_page["items"]), 1)
        self.assertEqual(second_page["items"][0]["merchant"], "FIRST SHOP")
        self.assertEqual(invalid_range.status_code, 422)

    def test_processing_slo_incident_lifecycle_is_persisted(self):
        started_at = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
        thresholds = {
            "window_hours": 24,
            "minimum_finalized_transactions": 1,
            "minimum_completion_rate_percent": 95.0,
            "maximum_terminal_failures": 0,
            "maximum_queue_publish_failures": 0,
            "maximum_failure_events": 5,
            "maximum_p95_processing_seconds": 30.0,
            "alert_cooldown_minutes": 60,
        }
        metrics = {"terminal_failed_transactions": 1}
        incident_evaluation = {
            "status": "critical",
            "sample_size": 1,
            "sample_qualified": True,
            "violations": [
                {
                    "metric": "terminal_failed_transactions",
                    "severity": "critical",
                    "observed": 1,
                    "threshold": 0,
                    "comparison": "maximum",
                }
            ],
            "signature": "criticalfailure1",
        }
        healthy_evaluation = {
            "status": "healthy",
            "sample_size": 1,
            "sample_qualified": True,
            "violations": [],
            "signature": "healthysignature",
        }

        async def exercise_lifecycle():
            await AsyncORM.init()
            try:
                async with AsyncORM.get_session()() as session:
                    incident, notify, recovered = (
                        await AsyncORM.observe_processing_slo(
                            session,
                            evaluation=incident_evaluation,
                            metrics=metrics,
                            thresholds=thresholds,
                            window_hours=24,
                            observed_at=started_at,
                            cooldown_minutes=60,
                        )
                    )
                    await session.commit()
                    incident_id = incident.id
                self.assertTrue(notify)
                self.assertFalse(recovered)

                async with AsyncORM.get_session()() as session:
                    await AsyncORM.mark_processing_slo_incident_notified(
                        session,
                        incident_id=incident_id,
                        notified_at=started_at,
                        recovered=False,
                    )
                    await session.commit()

                async with AsyncORM.get_session()() as session:
                    repeated, notify, _ = await AsyncORM.observe_processing_slo(
                        session,
                        evaluation=incident_evaluation,
                        metrics=metrics,
                        thresholds=thresholds,
                        window_hours=24,
                        observed_at=started_at + timedelta(minutes=30),
                        cooldown_minutes=60,
                    )
                    await session.commit()
                self.assertEqual(repeated.id, incident_id)
                self.assertFalse(notify)

                async with AsyncORM.get_session()() as session:
                    _, notify, _ = await AsyncORM.observe_processing_slo(
                        session,
                        evaluation=incident_evaluation,
                        metrics=metrics,
                        thresholds=thresholds,
                        window_hours=24,
                        observed_at=started_at + timedelta(minutes=61),
                        cooldown_minutes=60,
                    )
                    await session.commit()
                self.assertTrue(notify)

                async with AsyncORM.get_session()() as session:
                    await AsyncORM.mark_processing_slo_incident_notified(
                        session,
                        incident_id=incident_id,
                        notified_at=started_at + timedelta(minutes=61),
                        recovered=False,
                    )
                    await session.commit()

                async with AsyncORM.get_session()() as session:
                    resolved, notify, recovered = (
                        await AsyncORM.observe_processing_slo(
                            session,
                            evaluation=healthy_evaluation,
                            metrics={},
                            thresholds=thresholds,
                            window_hours=24,
                            observed_at=started_at + timedelta(minutes=90),
                            cooldown_minutes=60,
                        )
                    )
                    await session.commit()
                self.assertEqual(resolved.id, incident_id)
                self.assertTrue(notify)
                self.assertTrue(recovered)

                async with AsyncORM.get_session()() as session:
                    await AsyncORM.mark_processing_slo_incident_notified(
                        session,
                        incident_id=incident_id,
                        notified_at=started_at + timedelta(minutes=90),
                        recovered=True,
                    )
                    await session.commit()
                return incident_id
            finally:
                await AsyncORM.close()

        incident_id = asyncio.run(exercise_lifecycle())
        with TestClient(app) as client:
            response = client.get(
                "/api/transactions/slo/incidents",
                params={"state": "resolved", "severity": "critical"},
            )
            timeline_response = client.get(
                f"/api/transactions/slo/incidents/{incident_id}/events"
            )
            missing_timeline = client.get(
                "/api/transactions/slo/incidents/999999/events"
            )
            invalid = client.get(
                "/api/transactions/slo/incidents",
                params={"state": "unknown"},
            )

        self.assertEqual(response.status_code, 200)
        history = response.json()
        self.assertEqual(history["total"], 1)
        incident = history["items"][0]
        self.assertEqual(incident["id"], incident_id)
        self.assertEqual(incident["state"], "resolved")
        self.assertEqual(incident["severity"], "critical")
        self.assertEqual(incident["last_status"], "critical")
        self.assertEqual(incident["duration_seconds"], 5400.0)
        self.assertEqual(incident["notification_count"], 3)
        self.assertIsNotNone(incident["recovery_notified_at"])
        self.assertEqual(timeline_response.status_code, 200)
        self.assertEqual(
            [item["event_type"] for item in timeline_response.json()["items"]],
            [
                "opened",
                "notification_sent",
                "notification_sent",
                "resolved",
                "recovery_notified",
            ],
        )
        self.assertEqual(missing_timeline.status_code, 404)
        self.assertEqual(invalid.status_code, 422)

    def test_slo_analytics_clips_intervals_and_counts_distinct_breaches(self):
        now = datetime(2026, 12, 9, 12, tzinfo=timezone.utc)
        endpoint = "/api/transactions/slo/incidents/analytics"

        async def seed_incidents():
            fixtures = [
                (-9, -7, [(-9, ["completion_rate_percent"])]),
                (
                    -8,
                    -6,
                    [
                        (-8, ["queue_publish_failures"]),
                        (-7.5, ["terminal_failed_transactions"]),
                        (
                            -6.5,
                            ["terminal_failed_transactions", "p95_processing_seconds"],
                        ),
                    ],
                ),
                (-2, -1, [(-2, ["terminal_failed_transactions"])]),
                (
                    -1.5,
                    None,
                    [(-1.5, ["failure_events", "terminal_failed_transactions"])],
                ),
                (0, None, [(0, ["queue_publish_failures"])]),
            ]
            await AsyncORM.init()
            try:
                async with AsyncORM.get_session()() as session:
                    for start, end, events in fixtures:
                        started_at = now + timedelta(days=start)
                        resolved_at = (
                            now + timedelta(days=end) if end is not None else None
                        )
                        incident = ProcessingSLOIncident(
                            started_at=started_at,
                            resolved_at=resolved_at,
                            last_observed_at=resolved_at or started_at,
                            current_status="degraded",
                            peak_status="degraded",
                            signature="test",
                            window_hours=24,
                        )
                        session.add(incident)
                        await session.flush()
                        for index, (day, metrics) in enumerate(events):
                            session.add(
                                ProcessingSLOIncidentEvent(
                                    incident_id=incident.id,
                                    event_type="updated" if index else "opened",
                                    occurred_at=now + timedelta(days=day),
                                    event_metadata={
                                        "violations": [
                                            {"metric": metric} for metric in metrics
                                        ]
                                    },
                                )
                            )
                    await session.commit()
            finally:
                await AsyncORM.close()

        with patch("app.routers.transactions.datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            with TestClient(app) as client:
                empty_response = client.get(endpoint)
                invalid_response = client.get(endpoint, params={"window_days": 31})
            asyncio.run(seed_incidents())
            with TestClient(app) as client:
                weekly_response = client.get(endpoint)
                monthly_response = client.get(endpoint, params={"window_days": 30})

        self.assertEqual(empty_response.status_code, 200)
        empty = empty_response.json()
        self.assertEqual(empty["incident_count"], 0)
        self.assertEqual(empty["incident_free_percent"], 100)
        self.assertIsNone(empty["mttr_seconds"])
        self.assertEqual(empty["top_violations"], [])
        self.assertEqual(empty["coverage"]["coverage_percent"], 0)
        self.assertIsNone(empty["coverage"]["last_checked_at"])
        self.assertIsNone(empty["coverage"]["last_check_stale"])
        self.assertIsNone(empty["coverage"]["healthy_percent_of_observed"])
        self.assertEqual(invalid_response.status_code, 422)

        self.assertEqual(weekly_response.status_code, 200)
        weekly = weekly_response.json()
        self.assertEqual(weekly["window_days"], 7)
        self.assertEqual(weekly["incident_count"], 3)
        self.assertEqual(weekly["started_count"], 2)
        self.assertEqual(weekly["resolved_count"], 2)
        self.assertEqual(weekly["open_count"], 1)
        self.assertEqual(weekly["mttr_seconds"], 129600)
        self.assertEqual(weekly["violation_seconds"], 259200)
        self.assertEqual(weekly["incident_free_percent"], 57.14)
        self.assertEqual(
            weekly["top_violations"],
            [
                {"metric": "terminal_failed_transactions", "incident_count": 3},
                {"metric": "failure_events", "incident_count": 1},
                {"metric": "p95_processing_seconds", "incident_count": 1},
            ],
        )

        self.assertEqual(monthly_response.status_code, 200)
        monthly = monthly_response.json()
        self.assertEqual(monthly["window_days"], 30)
        self.assertEqual(monthly["incident_count"], 4)
        self.assertEqual(monthly["started_count"], 4)
        self.assertEqual(monthly["resolved_count"], 3)
        self.assertEqual(monthly["open_count"], 1)
        self.assertEqual(monthly["mttr_seconds"], 144000)
        self.assertEqual(monthly["violation_seconds"], 432000)
        self.assertEqual(monthly["incident_free_percent"], 83.33)
        self.assertIn(
            {"metric": "queue_publish_failures", "incident_count": 1},
            monthly["top_violations"],
        )

    def test_slo_analytics_reports_monitoring_gaps_and_stale_checks(self):
        now = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
        start = now - timedelta(days=1)
        endpoint = "/api/transactions/slo/incidents/analytics"
        gaps_endpoint = "/api/transactions/slo/coverage/gaps"
        freshness_endpoint = "/api/transactions/slo/coverage/freshness"
        with TestClient(app) as client:
            empty_history = client.get(gaps_endpoint, params={"window_days": 1})
            empty_freshness = client.get(freshness_endpoint)
        self.assertEqual(empty_freshness.status_code, 503)
        self.assertEqual(empty_freshness.json()["status"], "no_checks")
        self.assertIsNone(empty_freshness.json()["last_checked_at"])
        self.assertIsNone(empty_freshness.json()["age_seconds"])
        self.assertEqual(empty_history.status_code, 200)
        self.assertEqual(empty_history.json()["total"], 1)
        empty_gap = empty_history.json()["items"][0]
        self.assertEqual(empty_gap["reason"], "no_check_history")
        self.assertIsNone(empty_gap["ended_at"])
        self.assertIsNone(empty_gap["previous_checked_at"])
        self.assertEqual(empty_gap["duration_seconds"], 86400)

        healthy_metrics = {
            "completed_transactions": 1,
            "rejected_transactions": 0,
            "terminal_failed_transactions": 0,
            "queue_publish_failures": 0,
            "failure_events": 0,
            "completion_rate_percent": 100.0,
            "p95_processing_seconds": 1.0,
        }
        critical_metrics = {**healthy_metrics, "queue_publish_failures": 1}
        last_checked_at = now - timedelta(minutes=6)
        checks = [
            (start - timedelta(minutes=5), healthy_metrics),
            (start + timedelta(minutes=5), healthy_metrics),
            (start + timedelta(minutes=10), critical_metrics),
            (start + timedelta(minutes=40), healthy_metrics),
            (last_checked_at, critical_metrics),
        ]
        redis_client = AsyncMock()
        redis_client.set.return_value = True
        redis_client.get.return_value = None

        with (
            patch("redis.asyncio.Redis.from_url", return_value=redis_client),
            patch.object(settings, "vk_user_id", 0),
            patch("app.tasks.celery_worker.datetime", wraps=datetime) as worker_clock,
            patch.object(
                AsyncORM,
                "get_transaction_processing_metrics",
                new_callable=AsyncMock,
            ) as get_metrics,
        ):
            for checked_at, metrics in checks:
                worker_clock.now.return_value = checked_at
                get_metrics.return_value = metrics
                monitor_processing_slo.run()

        with (
            patch("app.routers.transactions.datetime", wraps=datetime) as api_clock,
            TestClient(app) as client,
        ):
            api_clock.now.return_value = now
            response = client.get(endpoint, params={"window_days": 1})
            history = client.get(gaps_endpoint, params={"window_days": 1})
            fresh = client.get(freshness_endpoint)
            page = client.get(
                gaps_endpoint, params={"window_days": 1, "limit": 1, "offset": 1}
            )
            api_clock.now.return_value = last_checked_at + timedelta(minutes=19)
            within_grace = client.get(freshness_endpoint)
            api_clock.now.return_value = last_checked_at + timedelta(minutes=20)
            expired = client.get(freshness_endpoint)
            api_clock.now.return_value = now + timedelta(days=2)
            stale_response = client.get(endpoint, params={"window_days": 1})
            stale_history = client.get(gaps_endpoint, params={"window_days": 1})

        self.assertEqual(response.status_code, 200)
        coverage = response.json()["coverage"]
        self.assertEqual(coverage["check_interval_minutes"], 15)
        self.assertEqual(
            datetime.fromisoformat(coverage["last_checked_at"]),
            last_checked_at,
        )
        self.assertEqual(coverage["last_status"], "critical")
        self.assertFalse(coverage["last_check_stale"])
        self.assertEqual(coverage["observed_seconds"], 46 * 60)
        self.assertEqual(coverage["unknown_seconds"], (24 * 60 - 46) * 60)
        self.assertEqual(coverage["coverage_percent"], 3.19)
        self.assertEqual(coverage["healthy_percent_of_observed"], 54.35)

        self.assertEqual(fresh.status_code, 200)
        self.assertEqual(fresh.headers["cache-control"], "no-store")
        self.assertEqual(fresh.json()["status"], "fresh")
        self.assertEqual(fresh.json()["last_slo_status"], "critical")
        self.assertEqual(fresh.json()["age_seconds"], 360)
        self.assertEqual(
            datetime.fromisoformat(fresh.json()["last_checked_at"]), last_checked_at
        )
        self.assertEqual(within_grace.status_code, 200)
        self.assertEqual(expired.status_code, 503)
        self.assertEqual(expired.headers["cache-control"], "no-store")
        self.assertEqual(expired.json()["status"], "stale")
        self.assertEqual(expired.json()["age_seconds"], 1200)
        self.assertEqual(expired.json()["stale_after_seconds"], 1200)

        self.assertEqual(history.status_code, 200)
        self.assertEqual(history.json()["total"], 2)
        newest, older = history.json()["items"]
        self.assertEqual(datetime.fromisoformat(newest["ended_at"]), last_checked_at)
        self.assertEqual(
            datetime.fromisoformat(older["started_at"]), start + timedelta(minutes=25)
        )
        self.assertEqual(
            datetime.fromisoformat(older["ended_at"]), start + timedelta(minutes=40)
        )
        self.assertEqual(older["reason"], "stale_check")
        self.assertEqual(older["duration_seconds"], 15 * 60)
        self.assertEqual(
            newest["duration_seconds"] + older["duration_seconds"],
            coverage["unknown_seconds"],
        )
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.json()["items"], [older])
        self.assertEqual(page.json()["total"], 2)

        self.assertEqual(stale_response.status_code, 200)
        stale = stale_response.json()["coverage"]
        self.assertEqual(stale["last_checked_at"], coverage["last_checked_at"])
        self.assertTrue(stale["last_check_stale"])
        self.assertEqual(stale["coverage_percent"], 0)
        self.assertEqual(stale["unknown_seconds"], 86400)
        self.assertIsNone(stale["healthy_percent_of_observed"])
        self.assertEqual(stale_history.status_code, 200)
        self.assertEqual(stale_history.json()["total"], 1)
        ongoing = stale_history.json()["items"][0]
        self.assertEqual(
            datetime.fromisoformat(ongoing["started_at"]), now + timedelta(days=1)
        )
        self.assertEqual(
            datetime.fromisoformat(ongoing["previous_checked_at"]), last_checked_at
        )
        self.assertIsNone(ongoing["ended_at"])
        self.assertEqual(ongoing["reason"], "stale_check")
        self.assertEqual(ongoing["duration_seconds"], stale["unknown_seconds"])

    def test_webhook_worker_financial_logic_and_duplicate_delivery(self):
        with patch.object(process_sms_task, "delay") as delay:
            with TestClient(app) as client:
                response = client.post(
                    "/api/sber-webhook",
                    json={"sms_text": self.sms_text},
                    headers={"Idempotency-Key": self.idempotency_key},
                )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "queued")
        transaction_id = response.json()["transaction_id"]
        delay.assert_called_once_with(transaction_id)

        with TestClient(app) as client:
            queued_response = client.get(
                f"/api/transactions/{transaction_id}"
            )
        self.assertEqual(queued_response.status_code, 200)
        self.assertEqual(queued_response.json()["status"], "queued")
        self.assertIsNone(queued_response.json()["processed_at"])

        parse_sms = AsyncMock(
            return_value=(self._parsed_purchase(), '{"type":"purchase"}')
        )
        with patch.object(ollama_client, "parse_sms", new=parse_sms):
            process_sms_task.run(transaction_id)
        parse_sms.assert_awaited_once_with(self.sms_text)

        with TestClient(app) as client:
            completed_response = client.get(
                f"/api/transactions/{transaction_id}"
            )
        self.assertEqual(completed_response.status_code, 200)
        completed = completed_response.json()
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["amount"], 1500.0)
        self.assertEqual(completed["transaction_type"], "purchase")
        self.assertIsNotNone(completed["processed_at"])

        with TestClient(app) as client:
            periods_response = client.get("/api/finance/periods")
            limit_response = client.get("/api/finance/limit")

        self.assertEqual(periods_response.status_code, 200)
        periods = periods_response.json()
        self.assertEqual(len(periods), 1)
        self.assertEqual(periods[0]["month"], "2026-10")
        self.assertEqual(periods[0]["total_spent"], 1500.0)
        self.assertEqual(periods[0]["outstanding"], 1500.0)
        self.assertEqual(periods[0]["grace_deadline"], "2027-01-31")
        self.assertFalse(periods[0]["is_closed"])

        self.assertEqual(limit_response.status_code, 200)
        self.assertEqual(limit_response.json()["total_unpaid"], 1500.0)
        self.assertEqual(limit_response.json()["available_limit"], 148500.0)

        with patch.object(process_sms_task, "delay") as duplicate_delay:
            with TestClient(app) as client:
                duplicate_response = client.post(
                    "/api/sber-webhook",
                    json={"sms_text": self.sms_text},
                    headers={"Idempotency-Key": self.idempotency_key},
                )

        self.assertEqual(duplicate_response.status_code, 200)
        self.assertEqual(duplicate_response.json()["status"], "duplicate")
        self.assertEqual(
            duplicate_response.json()["transaction_id"],
            transaction_id,
        )
        duplicate_delay.assert_called_once_with(transaction_id)

        must_not_parse = AsyncMock(
            side_effect=AssertionError("duplicate task reached Ollama")
        )
        with patch.object(ollama_client, "parse_sms", new=must_not_parse):
            process_sms_task.run(transaction_id)
        must_not_parse.assert_not_awaited()

        with TestClient(app) as client:
            final_periods = client.get("/api/finance/periods").json()

        self.assertEqual(len(final_periods), 1)
        self.assertEqual(final_periods[0]["total_spent"], 1500.0)
        self.assertEqual(final_periods[0]["outstanding"], 1500.0)


if __name__ == "__main__":
    unittest.main()
