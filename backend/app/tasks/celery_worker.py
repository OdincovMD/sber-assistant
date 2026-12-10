import os
import asyncio
import secrets
import logging
from datetime import date, datetime, timedelta, timezone
from celery import Celery
from celery.schedules import crontab
from sqlalchemy import select

from app.db.models import Transaction, DailyYield, BudgetLimit, TransactionType
from app.db.async_orm import AsyncORM
from app.config import SAVINGS_ACC, get_current_rate, get_settings
from app.services.ollama_client import ollama_client
from app.services.credit_logic import CreditCardService
from app.services.transaction_datetime import parse_transaction_datetime
from app.services.transaction_type import normalize_transaction_type
from app.services.vk_client import VkBotClient
from app.services.analyst_service import FinancialAnalyst
from app.services.failure_alerts import build_transaction_failure_alert
from app.services.automatic_retry import (
    AUTOMATIC_RETRY_BATCH_SIZE,
    schedule_next_automatic_retry,
)
from app.services.failure_classification import (
    FAILURE_LLM_PARSE,
    FAILURE_WORKER,
    mark_transaction_failed,
)
from app.services.processing_health import get_queue_stale_minutes
from app.services.transaction_retry import mark_retry_queue_failure
from app.services.processing_events import record_processing_event
from app.services.processing_slo import (
    PROCESSING_SLO_CHECK_INTERVAL_MINUTES,
    build_processing_slo_message,
    evaluate_processing_slo,
    get_processing_slo_thresholds,
)

logger = logging.getLogger(__name__)

settings = get_settings()

QUEUE_STALE_MINUTES = get_queue_stale_minutes()
QUEUE_RECOVERY_MAX_ATTEMPTS = int(
    os.getenv("QUEUE_RECOVERY_MAX_ATTEMPTS", "3")
)
QUEUE_RECOVERY_BATCH_SIZE = int(
    os.getenv("QUEUE_RECOVERY_BATCH_SIZE", "100")
)
FAILURE_ALERT_BATCH_SIZE = int(
    os.getenv("FAILURE_ALERT_BATCH_SIZE", "20")
)
SLO_ALERT_LOCK_KEY = "sber-assistant:processing-slo-alert-lock"

# Маппинг строки type → enum
TYPE_MAPPING = {
    "purchase": TransactionType.PURCHASE,
    "payment": TransactionType.PAYMENT,
    "transfer": TransactionType.TRANSFER,
    "deposit": TransactionType.DEPOSIT,
    "withdrawal": TransactionType.WITHDRAWAL,
    "fee": TransactionType.FEE,
}

celery_app = Celery(
    "sber_assistant",
    broker=settings.redis_url,
    backend=settings.redis_url,
)

celery_app.conf.beat_schedule = {
    "daily-yield-task": {
        "task": "app.tasks.celery_worker.calculate_and_store_yield",
        "schedule": crontab(minute=55, hour=23),  # 23:55 Moscow time
    },
    "weekly-budget-report": {
        "task": "app.tasks.celery_worker.send_weekly_budget_report",
        "schedule": crontab(minute=0, hour=20, day_of_week=6),  # Sunday 20:00 Moscow time
    },
    "ai-advice-task": {
        "task": "app.tasks.celery_worker.send_ai_advice",
        "schedule": crontab(minute=0, hour=19, day_of_week=5),  # Friday 19:00 Moscow time
    },
    # ─── Инвестиционные задачи ───────────────────────────────────
    "fetch-moex-prices": {
        "task": "app.tasks.celery_worker.fetch_investment_prices",
        "schedule": crontab(minute=5, hour=19),   # 19:05 после закрытия MOEX (18:50)
    },
    "check-ldv-alerts": {
        "task": "app.tasks.celery_worker.check_ldv_alerts",
        "schedule": crontab(minute=0, hour=8),    # 08:00 утром
    },
    "check-grace-deadlines": {
        "task": "app.tasks.celery_worker.check_grace_deadlines",
        "schedule": crontab(minute=0, hour=9),    # 09:00 Moscow time
    },
    "recover-stale-transactions": {
        "task": "app.tasks.celery_worker.recover_stale_transactions",
        "schedule": crontab(minute="*/5"),
    },
    "retry-transient-failures": {
        "task": "app.tasks.celery_worker.retry_transient_failures",
        "schedule": crontab(minute="*"),
    },
    "notify-failed-transactions": {
        "task": "app.tasks.celery_worker.send_failed_transaction_alerts",
        "schedule": crontab(minute="*/5"),
    },
    "monitor-processing-slo": {
        "task": "app.tasks.celery_worker.monitor_processing_slo",
        "schedule": crontab(minute=f"*/{PROCESSING_SLO_CHECK_INTERVAL_MINUTES}"),
    },
}
celery_app.conf.timezone = "Europe/Moscow"

@celery_app.task(name="app.tasks.celery_worker.calculate_and_store_yield")
def calculate_and_store_yield():
    async def _inner():
        await AsyncORM.init()
        try:
            async with AsyncORM.get_session()() as session:
                stmt = (
                    select(Transaction)
                    .where(Transaction.account_type == "savings")
                    .order_by(Transaction.created_at.desc())
                    .limit(1)
                )
                result = await session.execute(stmt)
                tx = result.scalar_one_or_none()
                if not tx or tx.balance_after is None:
                    return

                balance = tx.balance_after
                rate = get_current_rate()
                earned = DailyYield.calculate_daily_yield(balance)

                today = date.today()
                existing = await session.get(DailyYield, today)
                if existing:
                    existing.end_of_day_balance = balance
                    existing.applied_rate = rate
                    existing.earned_amount = earned
                else:
                    session.add(
                        DailyYield(
                            date=today,
                            account_tail=SAVINGS_ACC,
                            end_of_day_balance=balance,
                            applied_rate=rate,
                            earned_amount=earned,
                        )
                    )
                await session.commit()

                if settings.vk_bot_token and settings.vk_bot_token != "YOUR_VK_BOT_TOKEN" and settings.vk_user_id:
                    from app.services.vk_client import VkBotClient
                    import logging
                    msg = (
                        f"ФИНАНСОВЫЙ ДАЙДЖЕСТ: НАКОПИТЕЛЬНЫЙ СЧЕТ\n"
                        f"Счет: *{SAVINGS_ACC}\n"
                        f"Примененная ставка: {rate}% годовых\n\n"
                        f"Доход за сегодня: +{earned} руб.\n"
                        f"Текущий баланс: {balance} руб."
                    )
                    vk = VkBotClient(settings.vk_bot_token, settings.vk_user_id, settings.vk_api_version)
                    try:
                        await vk.send_message(msg)
                    except Exception as e:
                        logging.getLogger(__name__).error(f"VK Celery Error: {e}")
                    finally:
                        await vk.close()
        finally:
            await AsyncORM.close()

    asyncio.run(_inner())


@celery_app.task(name="app.tasks.celery_worker.send_weekly_budget_report")
def send_weekly_budget_report():
    """Weekly digest of budget limits and spending by category."""
    async def _inner():
        await AsyncORM.init()
        try:
            async with AsyncORM.get_session()() as session:
                # Get all active budgets
                from sqlalchemy import select

                stmt = select(BudgetLimit).where(BudgetLimit.is_active == True)
                result = await session.execute(stmt)
                budgets = result.scalars().all()

                if not budgets:
                    return

                # Build report
                today = date.today()
                current_month = today.replace(day=1)

                lines = [
                    "BUDGET REPORT (CURRENT MONTH)",
                    ""
                ]

                for budget in budgets:
                    spent = await AsyncORM.get_month_category_expenses(session, budget.category, current_month)
                    spent_float = float(spent) if spent else 0.0
                    remaining = float(budget.monthly_limit) - spent_float

                    lines.append(f"Category: {budget.category}")
                    lines.append(f"Limit: {int(budget.monthly_limit)} RUB")
                    lines.append(f"Spent: {int(spent_float)} RUB")
                    lines.append(f"Remaining: {int(remaining)} RUB")
                    lines.append("-----------------------------------")

                msg = "\n".join(lines)

                if settings.vk_bot_token and settings.vk_bot_token != "YOUR_VK_BOT_TOKEN" and settings.vk_user_id:
                    vk = VkBotClient(settings.vk_bot_token, settings.vk_user_id, settings.vk_api_version)
                    try:
                        await vk.send_message(msg)
                    except Exception as e:
                        logger.error(f"VK Budget Report Error: {e}")
                    finally:
                        await vk.close()
        finally:
            await AsyncORM.close()

    asyncio.run(_inner())


@celery_app.task(name="app.tasks.celery_worker.process_sms_task")
def process_sms_task(transaction_id: int):
    """
    Background SMS processing task: parse SMS, update transaction, process financial logic, send VK notification.
    """
    async def _inner():
        await AsyncORM.init()
        try:
            async with AsyncORM.get_session()() as session:
                # 1. Lock the transaction so duplicate Celery deliveries cannot
                # apply the same financial operation concurrently.
                transaction = await AsyncORM.get_transaction_by_id_for_update(
                    session,
                    transaction_id,
                )
                if not transaction:
                    logger.warning(f"Transaction {transaction_id} not found")
                    return

                if transaction.is_parsed:
                    logger.info(
                        f"Transaction {transaction_id} already processed — skipping duplicate task"
                    )
                    record_processing_event(
                        session,
                        transaction_id=transaction.id,
                        event_type="duplicate_skipped",
                        source="worker",
                        from_status=transaction.processing_status,
                        to_status=transaction.processing_status,
                    )
                    await session.commit()
                    return

                logger.info(f"Processing SMS for transaction {transaction_id}")
                record_processing_event(
                    session,
                    transaction_id=transaction.id,
                    event_type="processing_started",
                    source="worker",
                    from_status=transaction.processing_status,
                    to_status=transaction.processing_status,
                    context={
                        "automatic_retry_attempt": (
                            transaction.automatic_retry_attempts
                        ),
                        "queue_recovery_attempt": (
                            transaction.queue_recovery_attempts
                        ),
                    },
                )

                # 2. Parse via Ollama
                parsed_result, raw_response = await ollama_client.parse_sms(transaction.sms_text)

                # 3. Update DB with parse results
                if parsed_result:
                    operation_datetime = parse_transaction_datetime(
                        transaction.sms_text,
                        transaction.created_at,
                    )
                    transaction.created_at = operation_datetime

                    normalized_type = normalize_transaction_type(
                        explicit_type=parsed_result.type,
                        account_type=parsed_result.account_type,
                        category=parsed_result.category,
                        is_expense=parsed_result.is_expense,
                    )

                    # Determine grace safety
                    is_grace_safe = True
                    if parsed_result.account_type == "credit":
                        if parsed_result.category in ["Снятие наличных", "Перевод между счетами", "Комиссия"]:
                            is_grace_safe = False

                    await AsyncORM.update_transaction_parsed(
                        session,
                        transaction,
                        card_tail=parsed_result.card_tail,
                        account_type=parsed_result.account_type,
                        amount=parsed_result.amount,
                        transaction_type=TYPE_MAPPING.get(normalized_type, TransactionType.UNKNOWN),
                        merchant=parsed_result.merchant,
                        category=parsed_result.category,
                        is_grace_safe=is_grace_safe,
                        is_expense=parsed_result.is_expense,
                        balance_after=parsed_result.balance_after,
                        card=parsed_result.card,
                        raw_llm_response=raw_response,
                        is_parsed=True,
                    )

                    expense_label = "EXPENSE" if parsed_result.is_expense else "INCOME"
                    logger.info(
                        f"[{expense_label}] Парсинг OK: {parsed_result.amount}₽ | "
                        f"карта={parsed_result.card_tail} ({parsed_result.account_type}) | "
                        f"тип={parsed_result.type} | мерчант={parsed_result.merchant} | "
                        f"категория={parsed_result.category} | "
                        f"расход={parsed_result.is_expense} | грейс={is_grace_safe} | "
                        f"баланс={parsed_result.balance_after}"
                    )

                    # 4. Financial logic
                    process_result = await CreditCardService.process_transaction(
                        session,
                        transaction_id=transaction.id,
                        amount=parsed_result.amount,
                        is_expense=parsed_result.is_expense,
                        is_grace_safe=is_grace_safe,
                        merchant=parsed_result.merchant,
                        transaction_type=normalized_type,
                        transaction_date=operation_datetime.date(),
                    )

                    if process_result.get("errors"):
                        for error in process_result["errors"]:
                            logger.error(f"Ошибка обработки: {error}")

                    if process_result.get("warnings"):
                        for warning in process_result["warnings"]:
                            logger.warning(f"Предупреждение: {warning}")

                    processing_errors = process_result.get("errors") or []
                    transaction.processing_status = (
                        "rejected" if processing_errors else "completed"
                    )
                    transaction.processing_error = (
                        "; ".join(processing_errors)
                        if processing_errors
                        else None
                    )
                    transaction.processed_at = datetime.now(timezone.utc)
                    record_processing_event(
                        session,
                        transaction_id=transaction.id,
                        event_type=(
                            "rejected" if processing_errors else "completed"
                        ),
                        source="worker",
                        from_status="queued",
                        to_status=transaction.processing_status,
                        detail=transaction.processing_error,
                        occurred_at=transaction.processed_at,
                    )

                    # Сохраняем все изменения в БД до отправки уведомлений
                    await session.commit()

                    # 5. VK notification (strict banking-style, no emojis)
                    try:
                        if settings.vk_bot_token and settings.vk_bot_token != "YOUR_VK_BOT_TOKEN" and settings.vk_user_id:
                            acc_type_str = str(parsed_result.account_type).split(".")[-1].lower() if parsed_result.account_type else "unknown"
                            acc_names = {"credit": "credit", "debit": "debit", "savings": "savings"}
                            acc_en = acc_names.get(acc_type_str, "account")

                            stats = await CreditCardService.get_spending_statistics(session=session, account_type=acc_type_str if acc_type_str != "unknown" else None)
                            bonus = await CreditCardService.get_bonus_target_status(session=session)

                            pct = float(bonus['progress_percent'])
                            remaining = bonus.get('remaining', 0.0)
                            available_limit = await CreditCardService.get_available_limit(session=session)

                            def fmt_amt(val):
                                val = abs(float(val)) if val is not None else 0.0
                                return f"{int(val)}" if val % 1 == 0 else f"{val:.2f}"

                            amt_str = fmt_amt(parsed_result.amount)
                            merch_str = parsed_result.merchant if parsed_result.merchant else "Не указан"

                            if is_grace_safe is False and parsed_result.is_expense:
                                msg_lines = [
                                    "[ КРИТИЧЕСКОЕ ПРЕДУПРЕЖДЕНИЕ ]",
                                    f"Счет: {parsed_result.card_tail} ({acc_en})",
                                    f"Сумма: {amt_str} руб.",
                                    f"Детали: {merch_str} ({parsed_result.category})",
                                    "",
                                    "ВНИМАНИЕ: Зафиксирована операция (снятие/перевод), нарушающая льготный период! Проценты по карте могут быть начислены."
                                ]
                            else:
                                msg_lines = [
                                    "ОПЕРАЦИЯ ПО СЧЕТУ",
                                    f"Счет: {parsed_result.card_tail} ({acc_en})",
                                    f"Сумма: {amt_str} руб.",
                                    f"Детали: {merch_str} ({parsed_result.category})",
                                    "-----------------------------------",
                                    f"Доступный лимит: {fmt_amt(available_limit)} руб.",
                                    f"ЦЕЛЬ 100К: {pct}% (остаток: {fmt_amt(remaining)} руб.)",
                                    "",
                                    "РАСХОДЫ (без переводов):",
                                    f"День: {fmt_amt(stats['daily'])} руб.",
                                    f"Неделя: {fmt_amt(stats['weekly'])} руб.",
                                    f"Месяц: {fmt_amt(stats['monthly'])} руб."
                                ]

                                if process_result.get("warnings") or process_result.get("errors"):
                                    msg_lines.append("")
                                    msg_lines.append("[ SYSTEM NOTIFICATIONS ]")

                                    if process_result.get("warnings"):
                                        for warning in process_result["warnings"]:
                                            msg_lines.append(f"- {warning}")

                                    if process_result.get("errors"):
                                        for error in process_result["errors"]:
                                            msg_lines.append(f"- {error}")

                            vk = VkBotClient(settings.vk_bot_token, settings.vk_user_id, settings.vk_api_version)
                            try:
                                await vk.send_message("\n".join(msg_lines))
                            except Exception as e:
                                logger.error(f"VK Send Error: {e}")
                            finally:
                                await vk.close()
                    except Exception as e:
                        logger.error(f"Ошибка формирования уведомления для VK: {e}")

                else:
                    await AsyncORM.update_transaction_parsed(
                        session,
                        transaction,
                        raw_llm_response=raw_response,
                        is_parsed=False,
                    )
                    mark_transaction_failed(
                        transaction,
                        code=FAILURE_LLM_PARSE,
                        retryable=False,
                        error="LLM response could not be parsed",
                        failed_at=datetime.now(timezone.utc),
                    )
                    record_processing_event(
                        session,
                        transaction_id=transaction.id,
                        event_type="failed",
                        source="worker",
                        from_status="queued",
                        to_status="failed",
                        failure_code=transaction.failure_code,
                        detail=transaction.processing_error,
                        occurred_at=transaction.processed_at,
                    )
                    await session.commit()
                    logger.warning(f"Парсинг FAILED для транзакции {transaction_id} — не удалось извлечь данные из ответа LLM")

        except Exception as exc:
            logger.exception(
                "Background processing failed for transaction %s",
                transaction_id,
            )
            try:
                async with AsyncORM.get_session()() as failure_session:
                    failed_transaction = (
                        await AsyncORM.get_transaction_by_id_for_update(
                            failure_session,
                            transaction_id,
                        )
                    )
                    if failed_transaction and not failed_transaction.is_parsed:
                        mark_transaction_failed(
                            failed_transaction,
                            code=FAILURE_WORKER,
                            retryable=True,
                            error=(
                                "Background processing failed: "
                                f"{type(exc).__name__}"
                            ),
                            failed_at=datetime.now(timezone.utc),
                        )
                        schedule_next_automatic_retry(
                            failed_transaction,
                            failed_at=failed_transaction.processed_at,
                        )
                        record_processing_event(
                            failure_session,
                            transaction_id=failed_transaction.id,
                            event_type="failed",
                            source="worker",
                            from_status="queued",
                            to_status="failed",
                            failure_code=failed_transaction.failure_code,
                            detail=failed_transaction.processing_error,
                            context={
                                "next_retry_at": (
                                    failed_transaction.next_retry_at
                                ),
                                "automatic_retry_attempt": (
                                    failed_transaction.automatic_retry_attempts
                                ),
                            },
                            occurred_at=failed_transaction.processed_at,
                        )
                        await failure_session.commit()
            except Exception:
                logger.exception(
                    "Could not persist failure status for transaction %s",
                    transaction_id,
                )
            raise
        finally:
            await AsyncORM.close()

    asyncio.run(_inner())


@celery_app.task(name="app.tasks.celery_worker.retry_transient_failures")
def retry_transient_failures():
    """Publish due transient failures after bounded exponential backoff."""
    async def _inner():
        await AsyncORM.init()
        try:
            now = datetime.now(timezone.utc)
            async with AsyncORM.get_session()() as session:
                transaction_ids = await AsyncORM.claim_due_automatic_retries(
                    session,
                    due_at=now,
                    limit=AUTOMATIC_RETRY_BATCH_SIZE,
                )
                # Persist queued state before publishing; watchdog covers a
                # process crash between commit and the broker call.
                await session.commit()

            queued_count = 0
            for transaction_id in transaction_ids:
                try:
                    process_sms_task.delay(transaction_id)
                    queued_count += 1
                except Exception as exc:
                    logger.exception(
                        "Could not publish automatic retry for transaction %s",
                        transaction_id,
                    )
                    async with AsyncORM.get_session()() as failure_session:
                        transaction = (
                            await AsyncORM.get_transaction_by_id_for_update(
                                failure_session,
                                transaction_id,
                            )
                        )
                        if (
                            transaction
                            and transaction.processing_status == "queued"
                            and not transaction.is_parsed
                        ):
                            mark_retry_queue_failure(
                                transaction,
                                failed_at=datetime.now(timezone.utc),
                                error_type=type(exc).__name__,
                            )
                            record_processing_event(
                                failure_session,
                                transaction_id=transaction.id,
                                event_type="failed",
                                source="automatic_retry",
                                from_status="queued",
                                to_status="failed",
                                failure_code=transaction.failure_code,
                                detail=transaction.processing_error,
                                context={
                                    "next_retry_at": transaction.next_retry_at,
                                    "automatic_retry_attempt": (
                                        transaction.automatic_retry_attempts
                                    ),
                                },
                                occurred_at=transaction.processed_at,
                            )
                            await failure_session.commit()

            if transaction_ids:
                logger.warning(
                    "Automatic retries finished: selected=%s queued=%s",
                    len(transaction_ids),
                    queued_count,
                )
        finally:
            await AsyncORM.close()

    asyncio.run(_inner())


@celery_app.task(name="app.tasks.celery_worker.recover_stale_transactions")
def recover_stale_transactions():
    """Повторно поставить потерянные queued-задачи или завершить их ошибкой."""
    async def _inner():
        await AsyncORM.init()
        try:
            stale_before = datetime.now(timezone.utc) - timedelta(
                minutes=QUEUE_STALE_MINUTES
            )
            async with AsyncORM.get_session()() as session:
                requeue_ids, failed_ids = (
                    await AsyncORM.claim_stale_queued_transactions(
                        session,
                        stale_before=stale_before,
                        max_recovery_attempts=QUEUE_RECOVERY_MAX_ATTEMPTS,
                        limit=QUEUE_RECOVERY_BATCH_SIZE,
                    )
                )
                # Освобождаем блокировки до публикации новых задач в Redis.
                await session.commit()

            for transaction_id in requeue_ids:
                try:
                    process_sms_task.delay(transaction_id)
                except Exception:
                    # queued_at уже сдвинут: следующий beat-проход попробует
                    # снова после полного stale-интервала.
                    logger.exception(
                        "Could not recover queued transaction %s",
                        transaction_id,
                    )

            if requeue_ids or failed_ids:
                logger.warning(
                    "Queue recovery finished: requeued=%s failed=%s",
                    len(requeue_ids),
                    len(failed_ids),
                )
        finally:
            await AsyncORM.close()

    asyncio.run(_inner())


@celery_app.task(name="app.tasks.celery_worker.send_failed_transaction_alerts")
def send_failed_transaction_alerts():
    """Уведомить через VK о новых окончательно упавших транзакциях."""
    if (
        not settings.vk_bot_token
        or settings.vk_bot_token == "YOUR_VK_BOT_TOKEN"
        or not settings.vk_user_id
    ):
        logger.info("Failed transaction alerts are disabled: VK is not configured")
        return

    async def _inner():
        await AsyncORM.init()
        vk = None
        try:
            vk = VkBotClient(
                settings.vk_bot_token,
                settings.vk_user_id,
                settings.vk_api_version,
            )
            async with AsyncORM.get_session()() as lookup_session:
                transaction_ids = (
                    await AsyncORM.get_unnotified_failed_transaction_ids(
                        lookup_session,
                        limit=FAILURE_ALERT_BATCH_SIZE,
                    )
                )

            for transaction_id in transaction_ids:
                async with AsyncORM.get_session()() as session:
                    transaction = (
                        await AsyncORM.claim_failed_transaction_for_notification(
                            session,
                            transaction_id,
                        )
                    )
                    if transaction is None:
                        continue

                    message = build_transaction_failure_alert(
                        transaction_id=transaction.id,
                        created_at=transaction.created_at,
                        error=transaction.processing_error,
                        failure_code=transaction.failure_code,
                        retryable=transaction.failure_retryable,
                        recovery_attempts=transaction.queue_recovery_attempts,
                        automatic_retry_attempts=(
                            transaction.automatic_retry_attempts
                        ),
                    )
                    try:
                        await vk.send_message(message)
                    except Exception:
                        await session.rollback()
                        logger.exception(
                            "Could not send failure alert for transaction %s",
                            transaction_id,
                        )
                        continue

                    transaction.failure_notified_at = datetime.now(timezone.utc)
                    record_processing_event(
                        session,
                        transaction_id=transaction.id,
                        event_type="failure_notified",
                        source="notifier",
                        from_status="failed",
                        to_status="failed",
                        failure_code=transaction.failure_code,
                        occurred_at=transaction.failure_notified_at,
                    )
                    await session.commit()
                    logger.warning(
                        "Failure alert sent for transaction %s",
                        transaction_id,
                    )
        finally:
            try:
                if vk is not None:
                    await vk.close()
            finally:
                await AsyncORM.close()

    asyncio.run(_inner())


@celery_app.task(name="app.tasks.celery_worker.monitor_processing_slo")
def monitor_processing_slo():
    """Evaluate processing SLO and send deduplicated VK incident alerts."""
    vk_enabled = bool(
        settings.vk_bot_token
        and settings.vk_bot_token != "YOUR_VK_BOT_TOKEN"
        and settings.vk_user_id
    )

    async def _inner():
        from redis.asyncio import Redis

        thresholds = get_processing_slo_thresholds()
        redis_client = Redis.from_url(settings.redis_url, decode_responses=True)
        lock_token = secrets.token_hex(16)
        vk = None
        await AsyncORM.init()
        try:
            acquired = await redis_client.set(
                SLO_ALERT_LOCK_KEY,
                lock_token,
                nx=True,
                ex=300,
            )
            if not acquired:
                logger.info("Processing SLO monitor is already running")
                return

            generated_at = datetime.now(timezone.utc)
            window_started_at = generated_at - timedelta(
                hours=thresholds.window_hours
            )
            async with AsyncORM.get_session()() as session:
                metrics = await AsyncORM.get_transaction_processing_metrics(
                    session,
                    window_started_at=window_started_at,
                    generated_at=generated_at,
                )
            evaluation = evaluate_processing_slo(metrics, thresholds)
            async with AsyncORM.get_session()() as session:
                incident, should_notify, recovered = (
                    await AsyncORM.observe_processing_slo(
                        session,
                        evaluation=evaluation,
                        metrics=metrics,
                        thresholds=thresholds.to_dict(),
                        window_hours=thresholds.window_hours,
                        observed_at=generated_at,
                        cooldown_minutes=thresholds.alert_cooldown_minutes,
                    )
                )
                await session.commit()

            if should_notify and incident is not None and vk_enabled:
                vk = VkBotClient(
                    settings.vk_bot_token,
                    settings.vk_user_id,
                    settings.vk_api_version,
                )
                message = build_processing_slo_message(
                    evaluation,
                    window_hours=thresholds.window_hours,
                    recovered=recovered,
                )
                await vk.send_message(message)
                async with AsyncORM.get_session()() as session:
                    await AsyncORM.mark_processing_slo_incident_notified(
                        session,
                        incident_id=incident.id,
                        notified_at=datetime.now(timezone.utc),
                        recovered=recovered,
                    )
                    await session.commit()
                logger.warning(
                    "Processing SLO notification sent: incident=%s "
                    "status=%s recovered=%s",
                    incident.id,
                    evaluation["status"],
                    recovered,
                )
            elif should_notify and incident is not None:
                logger.info(
                    "Processing SLO incident %s persisted; VK is not configured",
                    incident.id,
                )
        except Exception:
            logger.exception("Processing SLO monitor failed")
        finally:
            try:
                try:
                    current_token = await redis_client.get(SLO_ALERT_LOCK_KEY)
                    if current_token == lock_token:
                        await redis_client.delete(SLO_ALERT_LOCK_KEY)
                except Exception:
                    logger.exception("Could not release processing SLO lock")
            finally:
                if vk is not None:
                    await vk.close()
                await redis_client.aclose()
                await AsyncORM.close()

    asyncio.run(_inner())


@celery_app.task(name="app.tasks.celery_worker.fetch_investment_prices")
def fetch_investment_prices():
    """
    Ежедневно в 19:05 — забирает цены биржевых БПИФ с MOEX ISS и сохраняет в БД.
    Запускается после закрытия основной торговой сессии MOEX (18:50 МСК).
    ПИФ_НАК — обновляется вручную через POST /api/investment/price.
    """
    async def _inner():
        from app.services.moex_client import MOEXClient, MOEX_TICKERS

        await AsyncORM.init()
        try:
            prices = await MOEXClient.get_prices_bulk(MOEX_TICKERS)
            today  = date.today()
            updated = []
            failed  = []

            async with AsyncORM.get_session()() as session:
                for ticker, price in prices.items():
                    if price is not None:
                        await AsyncORM.upsert_investment_price(
                            session, ticker=ticker, price_date=today,
                            price=price, source="moex",
                        )
                        updated.append(f"{ticker}={price}")
                    else:
                        failed.append(ticker)
                await session.commit()

            if updated:
                logger.info(f"MOEX prices updated: {', '.join(updated)}")
            if failed:
                logger.warning(f"MOEX prices failed: {', '.join(failed)}")

        except Exception as e:
            logger.error(f"fetch_investment_prices error: {e}")
        finally:
            await AsyncORM.close()

    asyncio.run(_inner())


@celery_app.task(name="app.tasks.celery_worker.check_ldv_alerts")
def check_ldv_alerts():
    """
    Ежедневно в 08:00 — проверяет приближающиеся даты ЛДВ и отправляет VK-алерт.

    Алерт отправляется при:
    - 90 дней до ЛДВ (первое предупреждение)
    - 30 дней до ЛДВ (срочное)
    - В день наступления ЛДВ (льгота доступна)
    """
    async def _inner():
        from app.services.investment_service import InvestmentService, LDV_WARN_DAYS, LDV_CRITICAL_DAYS

        await AsyncORM.init()
        try:
            async with AsyncORM.get_session()() as session:
                calendar = await InvestmentService.get_ldv_calendar(session)

            # Фильтруем только лоты, требующие уведомления сегодня
            alerts = []
            for entry in calendar:
                days = entry["days_to_ldv"]
                if days in (0, LDV_CRITICAL_DAYS, LDV_WARN_DAYS):
                    alerts.append(entry)

            if not alerts:
                return

            lines = ["[ ЛДВ УВЕДОМЛЕНИЕ ]", ""]
            for a in alerts:
                lines.append(a["message"])

            msg = "\n".join(lines)
            logger.info(f"ЛДВ алерт: {len(alerts)} лотов")

            if settings.vk_bot_token and settings.vk_bot_token != "YOUR_VK_BOT_TOKEN" and settings.vk_user_id:
                vk = VkBotClient(settings.vk_bot_token, settings.vk_user_id, settings.vk_api_version)
                try:
                    await vk.send_message(msg)
                except Exception as e:
                    logger.error(f"VK LDV alert error: {e}")
                finally:
                    await vk.close()

        except Exception as e:
            logger.error(f"check_ldv_alerts error: {e}")
        finally:
            await AsyncORM.close()

    asyncio.run(_inner())


@celery_app.task(name="app.tasks.celery_worker.check_grace_deadlines")
def check_grace_deadlines():
    """Send repayment reminders at 7, 3, 1 and 0 days, then daily overdue."""
    async def _inner():
        await AsyncORM.init()
        try:
            async with AsyncORM.get_session()() as session:
                alerts = await CreditCardService.get_grace_deadline_alerts(
                    session
                )

            notifications = [
                alert for alert in alerts if alert["should_notify"]
            ]
            if not notifications:
                return

            lines = ["[ КРЕДИТНАЯ КАРТА: СРОК ПОГАШЕНИЯ ]", ""]
            lines.extend(alert["message"] for alert in notifications)
            message = "\n".join(lines)

            logger.info(
                "Grace deadline alerts ready: %s",
                len(notifications),
            )

            if (
                settings.vk_bot_token
                and settings.vk_bot_token != "YOUR_VK_BOT_TOKEN"
                and settings.vk_user_id
            ):
                vk = VkBotClient(
                    settings.vk_bot_token,
                    settings.vk_user_id,
                    settings.vk_api_version,
                )
                try:
                    await vk.send_message(message)
                except Exception as exc:
                    logger.error("VK grace deadline alert error: %s", exc)
                finally:
                    await vk.close()
        except Exception as exc:
            logger.error("check_grace_deadlines error: %s", exc)
        finally:
            await AsyncORM.close()

    asyncio.run(_inner())


@celery_app.task(name="app.tasks.celery_worker.send_ai_advice")
def send_ai_advice():
    """
    Генерирует AI-совет на основе текущей финансовой сводки и отправляет через VK.
    Запускается по расписанию: каждую пятницу в 19:00 Moscow time.
    """
    async def _inner():
        await AsyncORM.init()
        try:
            async with AsyncORM.get_session()() as session:
                # 1. Get financial summary
                summary = await CreditCardService.get_financial_summary(session)

                # 2. Generate advice using AI analyst
                analyst = FinancialAnalyst()
                advice_text = await analyst.generate_advice(summary)

                # 3. Prepend header
                full_message = "[ СОВЕТ ОТ ИИ-АНАЛИТИКА ]\n\n" + advice_text

                # 4. Send via VK if configured
                if settings.vk_bot_token and settings.vk_bot_token != "YOUR_VK_BOT_TOKEN" and settings.vk_user_id:
                    vk = VkBotClient(settings.vk_bot_token, settings.vk_user_id, settings.vk_api_version)
                    try:
                        await vk.send_message(full_message)
                        logger.info("AI advice sent successfully to VK")
                    except Exception as e:
                        logger.error(f"VK Send Error (AI Advice): {e}")
                    finally:
                        await vk.close()
                else:
                    logger.info("VK not configured, AI advice not sent")
        except Exception as e:
            logger.error(f"Error in send_ai_advice task: {e}")
        finally:
            await AsyncORM.close()

    asyncio.run(_inner())
