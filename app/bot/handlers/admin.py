"""Protected admin commands: /admin, /admin_stats, /admin_providers, /admin_health."""

from __future__ import annotations

import html

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from app.bot.filters.admin import AdminFilter
from app.bot.keyboards.inline import admin_providers_keyboard
from app.bot.localization import tr
from app.bot.middlewares.context import ServiceContainer
from app.bot.states.search import AdminStates

router = Router(name="admin")
router.message.filter(AdminFilter())


@router.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    await message.answer(
        tr(
            "<b>Admin Control Panel</b>\n\n"
            "/admin_stats — Users, searches, downloads, and cache metrics\n"
            "/admin_providers — View provider status, quotas, and toggle enabled state\n"
            "/admin_health — Check PostgreSQL, Redis, providers, and recent errors\n"
            "/admin_broadcast <i>&lt;message&gt;</i> — Broadcast announcement to users",
            "<b>پنل مدیریت</b>\n\n"
            "/admin_stats — آمار کاربران، جست‌وجو و دانلود\n"
            "/admin_providers — وضعیت و سهمیهٔ منابع زیرنویس\n"
            "/admin_health — سلامت سرویس‌ها و خطاهای اخیر\n"
            "/admin_broadcast — ارسال پیام همگانی",
        )
    )


@router.message(Command("admin_stats"))
async def cmd_admin_stats(message: Message, container: ServiceContainer) -> None:
    if message.from_user is None:
        return
    stats = await container.admin_service.get_system_stats(message.from_user.id)
    total_cache = stats.cache_hits + stats.cache_misses
    hit_rate = (stats.cache_hits / total_cache * 100.0) if total_cache > 0 else 0.0
    await message.answer(
        f"<b>{tr('System Statistics', 'آمار سیستم')}</b>\n\n"
        f"• {tr('Total users', 'کل کاربران')}: <b>{stats.total_users}</b>\n"
        f"• {tr('Active users (7d)', 'کاربران فعال در ۷ روز اخیر')}: "
        f"<b>{stats.active_users_7d}</b>\n"
        f"• {tr('Total searches', 'کل جست‌وجوها')}: <b>{stats.total_searches}</b>\n"
        f"• {tr('Total downloads', 'کل دانلودها')}: <b>{stats.total_downloads}</b> "
        f"({tr('Completed', 'موفق')}: <b>{stats.successful_downloads}</b>)\n"
        f"• {tr('Cache hit rate', 'نرخ استفاده از کش')}: <b>{hit_rate:.1f}%</b> "
        f"({stats.cache_hits}/{total_cache})"
    )


@router.message(Command("admin_providers"))
async def cmd_admin_providers(message: Message, container: ServiceContainer) -> None:
    if message.from_user is None:
        return
    statuses, usages = await container.admin_service.get_provider_statuses(message.from_user.id)
    usage_by_name = {prov.name: usage for prov, usage in usages}

    lines = [tr("<b>Subtitle Sources & Today’s Usage</b>\n", "<b>منابع زیرنویس و مصرف امروز</b>\n")]
    for st in statuses:
        state = tr("Enabled", "فعال") if st.enabled else tr("Disabled", "غیرفعال")
        cfg = tr("Configured", "آماده") if st.configured else tr("Missing API key", "بدون کلید API")
        health = tr("Healthy", "سالم") if st.healthy else tr("Unhealthy", "در دسترس نیست")
        u = usage_by_name.get(st.provider)
        quota_str = (
            f"{st.quota_remaining}/{st.quota_limit}"
            if st.quota_remaining is not None and st.quota_limit is not None
            else tr("Unknown", "نامشخص")
        )
        lines.append(
            f"• <b>{html.escape(st.provider)}</b> [{state} | {cfg}]\n"
            f"  {tr('Health', 'سلامت')}: {html.escape(health)} | "
            f"{tr('Circuit', 'وضعیت اتصال')}: <code>{st.circuit_state}</code>\n"
            f"  {tr('Quota remaining', 'سهمیهٔ باقی‌مانده')}: <code>{quota_str}</code>"
        )
        if u is not None:
            lines.append(
                f"  {tr('Today', 'امروز')}: {tr('searches', 'جست‌وجو')}={u.search_requests}، "
                f"{tr('downloads', 'دانلود')}={u.download_requests}، "
                f"{tr('errors', 'خطا')}={u.error_count}"
            )

    await message.answer(
        "\n".join(lines),
        reply_markup=admin_providers_keyboard(statuses),
    )


@router.message(Command("admin_health"))
async def cmd_admin_health(message: Message, container: ServiceContainer) -> None:
    if message.from_user is None:
        return
    infra = await container.admin_service.check_infrastructure_health(message.from_user.id)
    prov_statuses, _ = await container.admin_service.get_provider_statuses(message.from_user.id)
    errors = await container.admin_service.get_recent_errors(message.from_user.id, limit=5)

    lines = [
        tr("<b>Infrastructure Health</b>\n", "<b>سلامت سرویس‌ها</b>\n"),
        f"• {'SQLite' if container.settings.cpanel_mode else 'PostgreSQL'}: "
        f"<b>{_health_label(infra['postgres'])}</b>",
        f"• {tr('Local cache', 'کش محلی') if container.settings.cpanel_mode else 'Redis'}: "
        f"<b>{_health_label(infra['redis'])}</b>",
        f"• {tr('Bot process', 'پردازهٔ ربات')}: <b>{_health_label(infra['bot'])}</b>",
        tr("\n<b>Sources</b>", "\n<b>منابع</b>"),
    ]
    for st in prov_statuses:
        lat = (
            f"{st.latency_ms} {tr('ms', 'میلی‌ثانیه')}"
            if st.latency_ms is not None
            else tr("Unknown", "نامشخص")
        )
        lines.append(
            f"• {html.escape(st.provider)}: "
            f"<b>{_health_label(st.healthy)}</b> ({lat}, "
            f"{tr('circuit', 'اتصال')}={st.circuit_state})"
        )

    lines.append(tr("\n<b>Recent Errors</b>", "\n<b>خطاهای اخیر</b>"))
    if errors:
        for err in errors:
            ts = err.created_at.strftime("%m-%d %H:%M")
            lines.append(
                f"• [{ts}] <code>{html.escape(err.category)}</code> "
                f"({html.escape(err.provider_name or '-')}) — {html.escape(err.message[:90])}"
            )
    else:
        lines.append(tr("• None recorded.", "• خطایی ثبت نشده."))

    await message.answer("\n".join(lines))


@router.message(Command("admin_broadcast"))
async def cmd_admin_broadcast(
    message: Message,
    command: CommandObject,
    state: FSMContext,
    container: ServiceContainer,
) -> None:
    if message.from_user is None:
        return
    text = (command.args or "").strip()
    if not text:
        await state.set_state(AdminStates.waiting_for_broadcast)
        await message.answer(
            tr(
                "Send the announcement text, or use /cancel.",
                "متن پیام همگانی رو بفرست یا برای لغو /cancel بزن.",
            )
        )
        return

    await _run_broadcast(message, text, container)


@router.message(StateFilter(AdminStates.waiting_for_broadcast), F.text)
async def handle_broadcast_text(
    message: Message, state: FSMContext, container: ServiceContainer
) -> None:
    await state.clear()
    if message.text and not message.text.startswith("/"):
        await _run_broadcast(message, message.text, container)


async def _run_broadcast(message: Message, text: str, container: ServiceContainer) -> None:
    if message.from_user is None or message.bot is None:
        return
    progress = await message.answer(tr("Sending the announcement…", "در حال ارسال پیام همگانی…"))
    result = await container.admin_service.broadcast_message(
        message.from_user.id,
        bot=message.bot,
        text=text,
    )
    await progress.edit_text(
        f"<b>{tr('Broadcast Completed', 'ارسال همگانی تمام شد')}</b>\n\n"
        f"• {tr('Recipients', 'گیرنده‌ها')}: {result.total_targets}\n"
        f"• {tr('Sent', 'ارسال‌شده')}: {result.sent}\n"
        f"• {tr('Blocked', 'مسدود')}: {result.blocked}\n"
        f"• {tr('Failed', 'ناموفق')}: {result.failed}"
    )


def _health_label(healthy: bool) -> str:
    return tr("OK", "سالم") if healthy else tr("Failed", "ناموفق")
