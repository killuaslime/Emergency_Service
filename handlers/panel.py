import asyncio
import logging
from collections import defaultdict
from datetime import datetime

from maxapi import Router, F
from maxapi.exceptions.max import MaxApiError
from maxapi.types import MessageCreated, MessageCallback, CallbackButton
from maxapi.utils.inline_keyboard import InlineKeyboardBuilder


from database.database import (
    get_user,
    get_shop_panels,
    revoke_shop_admin,
    get_latest_outage,
    save_panel,
    switch_power,
    get_pending_group_notifications,
    mark_outage_notification_sent,
    mark_restoration_notification_sent,
)

router = Router()
shop_panel_locks = defaultdict(asyncio.Lock)


def format_datetime(value: str | None) -> str:
    if not value:
        return "—"

    dt = datetime.fromisoformat(value)
    return dt.strftime("%d.%m.%Y в %H:%M:%S")

def format_time(value: str | None) -> str:
    if not value:
        return "—"

    return datetime.fromisoformat(value).strftime("%H:%M")

def calculate_duration(start: str, end: str) -> str:
    start_dt = datetime.fromisoformat(start)
    end_dt = datetime.fromisoformat(end)

    total_seconds = max(
        0,
        int((end_dt - start_dt).total_seconds())
    )

    days, remainder = divmod(total_seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes = remainder // 60

    parts = []

    if days:
        parts.append(f"{days} д.")

    if hours:
        parts.append(f"{hours} ч.")

    parts.append(f"{minutes} мин.")

    return " ".join(parts)


def create_keyboard(is_off: bool, user):
    builder = InlineKeyboardBuilder()

    if is_off:
        builder.row(
            CallbackButton(
                text="🟢 Свет есть",
                payload="power_on"
            )
        )
    else:
        builder.row(
            CallbackButton(
                text="🔴 Свет отключился",
                payload="power_off"
            )
        )

    if user["max_user_id"] == user["primary_user_id"] and user["has_admin"]:
        builder.row(CallbackButton(text="Отключить админа", payload="shop_admin:confirm"))

    return builder.as_markup()


def get_panel_text(user, outage) -> str:
    if outage is None:
        return (
            "⚡ АВАРИЙНОЕ ОПОВЕЩЕНИЕ\n\n"
            f"Магазин: {user['code']}\n"
            f"Адрес: {user['address']}\n\n"
            "🟢 Электроснабжение в норме.\n\n"
            "Нажмите кнопку, если электричество отключится."
        )

    started_at = format_datetime(outage["started_at"])

    # Отключение ещё продолжается
    if outage["ended_at"] is None:
        return (
            "⚠️ АВАРИЙНОЕ ОПОВЕЩЕНИЕ\n\n"
            f"Магазин: {user['code']}\n"
            f"Адрес: {user['address']}\n\n"
            "🔴 ЭЛЕКТРОСНАБЖЕНИЕ ОТКЛЮЧЕНО\n\n"
            f"Время отключения: {started_at}\n\n"
            "Нажмите кнопку, когда электричество появится."
        )

    ended_at = format_datetime(outage["ended_at"])
    duration = calculate_duration(
        outage["started_at"],
        outage["ended_at"]
    )

    return (
        "⚡ АВАРИЙНОЕ ОПОВЕЩЕНИЕ\n\n"
        f"Магазин: {user['code']}\n"
        f"Адрес: {user['address']}\n\n"
        "🟢 ЭЛЕКТРОСНАБЖЕНИЕ В НОРМЕ\n\n"
        f"Время отключения: {started_at}\n"
        f"Время включения: {ended_at}\n"
        f"Продолжительность: {duration}\n\n"
        "Если электричество снова отключится, нажмите кнопку."
    )


async def show_panel(event: MessageCreated):
    user = await event.fetch_from_user()
    if user is None:
        return

    db_user = await get_user(user.user_id)
    if db_user is None:
        return

    shop_id = db_user["shop_id"]
    async with shop_panel_locks[shop_id]:
        db_user = await get_user(user.user_id)
        if db_user is None or db_user["shop_id"] != shop_id:
            return

        outage = await get_latest_outage(shop_id)
        is_off = outage is not None and outage["ended_at"] is None
        if db_user["panel_message_id"]:
            try:
                edited = await event.bot.edit_message(
                    message_id=db_user["panel_message_id"],
                    text=get_panel_text(db_user, outage),
                    attachments=[create_keyboard(is_off, db_user)],
                    notify=False,
                )
                if edited and edited.success:
                    return
            except MaxApiError as error:
                if error.code != 404:
                    raise

        sent = await event.message.answer(
            text=get_panel_text(db_user, outage),
            attachments=[create_keyboard(is_off, db_user)],
        )
        if sent and sent.message and sent.message.body:
            await save_panel(
                shop_id=shop_id,
                max_user_id=user.user_id,
                chat_id=sent.message.recipient.chat_id,
                message_id=sent.message.body.mid,
            )


def is_current_panel(event, db_user):
    return (
        db_user is not None
        and event.message is not None
        and event.message.body is not None
        and event.message.recipient.chat_type == "dialog"
        and event.message.body.mid == db_user["panel_message_id"]
    )


async def acknowledge_panel_callback(event: MessageCallback, notification: str | None = None):
    # event.answer() без вложений может вернуть клавиатуру из исходного callback.
    await event.bot.send_callback(
        callback_id=event.callback.callback_id,
        notification=notification,
    )


@router.message_callback(F.callback.payload.in_(["power_off", "power_on"]))
async def power_callback(event: MessageCallback):
    try:
        user = await event.fetch_from_user()
        db_user = await get_user(user.user_id) if user else None
        if not is_current_panel(event, db_user):
            await acknowledge_panel_callback(event, "Эта панель недоступна. Откройте бота через /start.")
            return

        shop_id = db_user["shop_id"]
        async with shop_panel_locks[shop_id]:
            db_user = await get_user(user.user_id)
            if not is_current_panel(event, db_user) or db_user["shop_id"] != shop_id:
                await acknowledge_panel_callback(event, "У вас больше нет доступа к этой панели.")
                return

            result = await switch_power(shop_id=shop_id, action=event.callback.payload)
            await update_shop_panels(event.bot, shop_id)

        notifications = {
            "off": "Отключение зарегистрировано.",
            "on": "Восстановление зарегистрировано.",
            "already_off": "Отключение уже зарегистрировано.",
            "already_on": "Свет уже отмечен как включённый.",
        }
        await acknowledge_panel_callback(event, notifications[result["status"]])

    except Exception:
        logging.exception("Ошибка при обработке нажатия кнопки")
        await acknowledge_panel_callback(event, "Не удалось завершить операцию. Проверьте статус через /start.")


@router.message_callback(F.callback.payload.in_([
    "shop_admin:invite", "shop_admin:confirm", "shop_admin:revoke", "shop_admin:back",
]))
async def shop_admin_callback(event: MessageCallback):
    user = await event.fetch_from_user()
    db_user = await get_user(user.user_id) if user else None
    if not is_current_panel(event, db_user) or user.user_id != db_user["primary_user_id"]:
        await acknowledge_panel_callback(event, "Доступом управляет основной аккаунт магазина.")
        return

    shop_id = db_user["shop_id"]
    action = event.callback.payload.split(":")[1]
    async with shop_panel_locks[shop_id]:
        db_user = await get_user(user.user_id)
        if not is_current_panel(event, db_user) or user.user_id != db_user["primary_user_id"]:
            await acknowledge_panel_callback(event, "Панель устарела. Откройте бота через /start.")
            return

        if action == "invite":
            await update_shop_panels(event.bot, shop_id)
            await acknowledge_panel_callback(event, "Админ может зарегистрироваться сам, введя номер магазина с буквой А.")
            return

        if action == "back":
            await update_shop_panels(event.bot, shop_id)
            await acknowledge_panel_callback(event)
            return

        if action == "confirm":
            builder = InlineKeyboardBuilder()
            builder.row(CallbackButton(text="Подтвердить отключение", payload="shop_admin:revoke"))
            builder.row(CallbackButton(text="Назад", payload="shop_admin:back"))
            await event.answer(
                new_text="Отозвать доступ админа к панели магазина?",
                attachments=[builder.as_markup()],
            )
            return

        status = await revoke_shop_admin(shop_id, user.user_id)
        await update_shop_panels(event.bot, shop_id)

    notices = {
        "revoked": "Доступ админа отозван.",
        "no_admin": "Подключённого админа нет.",
        "denied": "Доступом управляет основной аккаунт магазина.",
    }
    await acknowledge_panel_callback(event, notices[status])


async def update_shop_panels(bot, shop_id: int):
    """Вызывается под блокировкой панели магазина."""
    outage = await get_latest_outage(shop_id)
    is_off = outage is not None and outage["ended_at"] is None
    for panel in await get_shop_panels(shop_id):
        try:
            edited = await bot.edit_message(
                message_id=panel["panel_message_id"],
                text=get_panel_text(panel, outage),
                attachments=[create_keyboard(is_off, panel)],
                notify=False,
            )
            if not edited or not edited.success:
                logging.warning("MAX не обновил панель магазина %s", panel["code"])
        except Exception:
            logging.exception("Ошибка обновления панели магазина %s", panel["code"])


async def refresh_shop_panel(bot, shop_id: int):
    async with shop_panel_locks[shop_id]:
        await update_shop_panels(bot, shop_id)


async def group_notification_scheduler(bot):
    """Отправляет уведомления об отключениях с задержкой 60 секунд."""

    while True:
        try:
            pending = await get_pending_group_notifications()

            for outage in pending:
                try:
                    notification_sent = (
                        outage["notification_sent_at"] is not None
                    )

                    # Сначала отправляем сообщение об отключении
                    if not notification_sent:
                        off_text = (
                            f"🔴№{outage['code']}\n"
                            f"{outage['address'].strip()}\n"
                            f"Отключение ЭЭ с "
                            f"{format_time(outage['started_at'])}"
                        )

                        await bot.send_message(
                            chat_id=outage["group_chat_id"],
                            text=off_text
                        )

                        await mark_outage_notification_sent(
                            outage["outage_id"]
                        )

                        notification_sent = True

                        logging.info(
                            "Отправлено уведомление об отключении: %s",
                            outage["code"]
                        )

                    # Если электричество уже восстановлено,
                    # отправляем сообщение о восстановлении
                    if (
                        outage["ended_at"] is not None
                        and notification_sent
                        and outage["restoration_sent_at"] is None
                    ):
                        on_text = (
                            f"🟢№{outage['code']}\n"
                            f"{outage['address'].strip()}\n"
                            f"Отключение ЭЭ с "
                            f"{format_time(outage['started_at'])} "
                            f"до {format_time(outage['ended_at'])}"
                        )

                        await bot.send_message(
                            chat_id=outage["group_chat_id"],
                            text=on_text
                        )

                        await mark_restoration_notification_sent(
                            outage["outage_id"]
                        )

                        logging.info(
                            "Отправлено уведомление о восстановлении: %s",
                            outage["code"]
                        )

                except Exception:
                    logging.exception(
                        "Ошибка отправки уведомления для отключения %s",
                        outage["outage_id"]
                    )

        except Exception:
            logging.exception(
                "Ошибка фонового планировщика уведомлений"
            )

        await asyncio.sleep(1)