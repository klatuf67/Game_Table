import asyncio
import html
import os

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

import database as db
from recommend import Recommender

BOT_TOKEN = os.environ.get("BOT_TOKEN", "8949589636:AAH4K3mxJx8mS0C4KgByORTigrGkaOkWZFg")
if not BOT_TOKEN:
    raise RuntimeError(
        "BOT_TOKEN не задан. Установите переменную окружения: export BOT_TOKEN=ваш_токен "
        "(получить токен можно у @BotFather). Никогда не храните токен прямо в коде."
    )

REC_BATCH_SIZE = 10
SEARCH_PAGE_SIZE = 8
TOP_GAMES_LIMIT = 10    
CAPTION_LIMIT = 1024

router = Router()
recommender: Recommender | None = None

rec_sessions: dict[int, dict] = {}

search_sessions: dict[int, dict] = {}

add_counts: dict[int, int] = {}

MAIN_KB = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🔍 Поиск игры"), KeyboardButton(text="🎮 Рекомендации")],
        [KeyboardButton(text="📃 Мои игры"), KeyboardButton(text="🏆 Топ игр")],
    ],
    resize_keyboard=True,
)


class SearchState(StatesGroup):
    waiting_for_query = State()


def get_rec_session(user_id: int) -> dict:
    return rec_sessions.setdefault(user_id, {"queue": [], "shown": set()})


def build_caption(game: dict) -> str:
    name = html.escape(str(game.get("name", "Неизвестно")))
    rating = game.get("rating", 0) or 0
    metacritic = game.get("metacritic")
    genres = html.escape(str(game.get("genres", "")).replace("|", ", ") or "—")
    developers = html.escape(str(game.get("developers", "")).replace("|", ", ") or "—")
    released = game.get("released", "") or "—"

    meta_line = f"⭐ {rating:.1f}/5"
    if metacritic and not pd_isna(metacritic):
        meta_line += f"   🅼 {int(metacritic)}/100"

    header = (
        f"<b>{name}</b>\n"
        f"{meta_line}\n"
        f"🗓 {released}\n"
        f"🎮 {genres}\n"
        f"🛠 {developers}\n\n"
    )

    description = str(game.get("description_raw", "") or "").strip()
    budget = CAPTION_LIMIT - len(header) - 10
    if budget > 0 and len(description) > budget:
        description = description[:budget].rsplit(" ", 1)[0] + "…"
    elif budget <= 0:
        description = ""

    return header + html.escape(description)


def pd_isna(value) -> bool:
    try:
        return value != value
    except Exception:
        return False


def game_buttons(appid: int, show_next: bool = False) -> InlineKeyboardMarkup:
    row = [InlineKeyboardButton(text="➕ Добавить в мои игры", callback_data=f"add:{appid}")]
    kb = [row]
    if show_next:
        kb.append([InlineKeyboardButton(text="➡️ Далее", callback_data="rec:next")])
    return InlineKeyboardMarkup(inline_keyboard=kb)


def remove_button(appid: int) -> InlineKeyboardMarkup:
    kb = [[InlineKeyboardButton(text="🗑 Удалить", callback_data=f"remove:{appid}")]]
    return InlineKeyboardMarkup(inline_keyboard=kb)


def search_result_button(game: dict) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=str(game["name"]), callback_data=f"view:{int(game['appid'])}")


async def send_game_page(target, game: dict, show_next: bool = False):
    caption = build_caption(game)
    markup = game_buttons(int(game["appid"]), show_next=show_next)
    image = game.get("background_image")

    if isinstance(image, str) and image.strip():
        await target.answer_photo(photo=image, caption=caption, parse_mode="HTML", reply_markup=markup)
    else:
        await target.answer(caption, parse_mode="HTML", reply_markup=markup)


def build_search_page_markup(results: list[dict], offset: int) -> tuple[InlineKeyboardMarkup, str]:
    page = results[offset: offset + SEARCH_PAGE_SIZE]
    buttons = [[search_result_button(g)] for g in page]

    nav_row = []
    if offset > 0:
        nav_row.append(InlineKeyboardButton(text="⬅️ Назад", callback_data="search:back"))
    if offset + SEARCH_PAGE_SIZE < len(results):
        nav_row.append(InlineKeyboardButton(text="➡️ Далее", callback_data="search:next"))
    if nav_row:
        buttons.append(nav_row)

    total = len(results)
    total_pages = max(1, (total + SEARCH_PAGE_SIZE - 1) // SEARCH_PAGE_SIZE)
    current_page = offset // SEARCH_PAGE_SIZE + 1
    text = f"Найдено игр: {total} (страница {current_page} из {total_pages}). Нажмите на игру, чтобы открыть её страницу:"

    return InlineKeyboardMarkup(inline_keyboard=buttons), text


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "Привет! Я рекомендую PC-игры с помощью нейросети, обученной на датасете RAWG "
        "(жанры, разработчики, рейтинг, оценка Metacritic, дата выхода).\n\n"
        "• 🔍 Поиск игры — найти игру и открыть её страницу\n"
        "• 🎮 Рекомендации — персональная подборка на основе ваших игр\n"
        "• 📃 Мои игры — посмотреть / отредактировать список\n"
        "• 🏆 Топ игр — топ-10 самых добавляемых игр среди всех пользователей",
        reply_markup=MAIN_KB,
    )


@router.message(F.text == "🔍 Поиск игры")
async def start_search(message: Message, state: FSMContext):
    await state.set_state(SearchState.waiting_for_query)
    await message.answer("Введите часть названия игры:")


@router.message(SearchState.waiting_for_query)
async def do_search(message: Message, state: FSMContext):
    query = message.text or ""
    results = recommender.search_games(query, limit=10000)
    await state.clear()

    if not results:
        await message.answer("Игры не найдены. Попробуйте другое название.", reply_markup=MAIN_KB)
        return

    search_sessions[message.from_user.id] = {"results": results, "offset": 0}
    markup, text = build_search_page_markup(results, offset=0)
    await message.answer(text, reply_markup=markup)


@router.callback_query(F.data == "search:next")
async def search_next(callback: CallbackQuery):
    await callback.answer()
    session = search_sessions.get(callback.from_user.id)
    if not session:
        await callback.message.answer("Начните поиск заново — 🔍 Поиск игры.")
        return

    session["offset"] += SEARCH_PAGE_SIZE
    markup, text = build_search_page_markup(session["results"], session["offset"])
    await callback.message.edit_text(text, reply_markup=markup)


@router.callback_query(F.data == "search:back")
async def search_back(callback: CallbackQuery):
    await callback.answer()
    session = search_sessions.get(callback.from_user.id)
    if not session:
        await callback.message.answer("Начните поиск заново — 🔍 Поиск игры.")
        return

    session["offset"] = max(0, session["offset"] - SEARCH_PAGE_SIZE)
    markup, text = build_search_page_markup(session["results"], session["offset"])
    await callback.message.edit_text(text, reply_markup=markup)


@router.callback_query(F.data.startswith("view:"))
async def view_game(callback: CallbackQuery):
    appid = int(callback.data.split(":", 1)[1])
    game = recommender.get_game(appid)
    await callback.answer()
    if not game:
        await callback.message.answer("Игра не найдена.")
        return
    await send_game_page(callback.message, game)


@router.callback_query(F.data.startswith("add:"))
async def add_game(callback: CallbackQuery):
    appid = int(callback.data.split(":", 1)[1])
    user_id = callback.from_user.id

    already_liked = appid in db.get_liked_games(user_id)
    db.add_liked_game(user_id, appid)
    if not already_liked:
        add_counts[appid] = add_counts.get(appid, 0) + 1

    game = recommender.get_game(appid)
    name = game["name"] if game else appid
    if already_liked:
        await callback.answer(f"Уже в вашем списке: {name}")
    else:
        await callback.answer(f"Добавлено: {name} ✅")


@router.callback_query(F.data.startswith("remove:"))
async def remove_game(callback: CallbackQuery):
    appid = int(callback.data.split(":", 1)[1])
    db.remove_liked_game(callback.from_user.id, appid)
    await callback.answer("Удалено ✅")
    await callback.message.edit_reply_markup(reply_markup=None)


@router.message(F.text == "📃 Мои игры")
async def my_games(message: Message):
    user_id = message.from_user.id
    appids = db.get_liked_games(user_id)
    if not appids:
        await message.answer("Вы ещё не добавили ни одной игры. Используйте 🔍 Поиск игры.")
        return

    valid = []
    stale = []
    for appid in appids:
        game = recommender.get_game(appid)
        if game:
            valid.append((appid, game))
        else:
            stale.append(appid)

    for appid in stale:
        db.remove_liked_game(user_id, appid)

    if not valid:
        await message.answer(
            "Вы ещё не добавили ни одной игры. Используйте 🔍 Поиск игры."
            + (f"\n\n(Удалено {len(stale)} устаревших записей из вашего списка.)" if stale else "")
        )
        return

    await message.answer(f"Ваши игры ({len(valid)}):")
    for appid, game in valid:
        await message.answer(f"{game['name']}", reply_markup=remove_button(appid))

    if stale:
        await message.answer(f"(Также удалено {len(stale)} устаревших записей, которых больше нет в текущем датасете.)")


@router.message(F.text == "🏆 Топ игр")
async def top_games(message: Message):
    if not add_counts:
        await message.answer(
            "Пока никто не добавил ни одной игры. Станьте первым — 🔍 Поиск игры!"
        )
        return

    top = sorted(add_counts.items(), key=lambda item: item[1], reverse=True)[:TOP_GAMES_LIMIT]

    buttons = []
    for rank, (appid, count) in enumerate(top, start=1):
        game = recommender.get_game(appid)
        name = game["name"] if game else f"ID {appid}"
        label = f"{rank}. {name} — {count} ➕"
        buttons.append([InlineKeyboardButton(text=label, callback_data=f"view:{appid}")])

    await message.answer(
        f"🏆 Топ-{len(top)} самых добавляемых игр (среди всех пользователей бота):",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


async def advance_recommendations(target, user_id: int):
    session = get_rec_session(user_id)

    if not session["queue"]:
        liked = db.get_liked_games(user_id)
        if not liked:
            await target.answer(
                "Сначала добавьте несколько игр (🔍 Поиск игры), и я смогу порекомендовать похожие.",
                reply_markup=MAIN_KB,
            )
            return

        candidates = recommender.recommend_for_user(liked, k=REC_BATCH_SIZE, exclude=session["shown"])
        if not candidates:
            await target.answer(
                "Вы уже посмотрели все рекомендации, которые я могу составить по вашему списку — "
                "добавьте ещё пару игр, чтобы получить новые!",
                reply_markup=MAIN_KB,
            )
            return
        session["queue"] = [int(g["appid"]) for g in candidates]

    appid = session["queue"].pop(0)
    session["shown"].add(appid)
    game = recommender.get_game(appid)
    if game is None:
        await advance_recommendations(target, user_id)
        return

    await send_game_page(target, game, show_next=True)

    if not session["queue"]:
        await target.answer(
            "Это была текущая подборка! Нажмите «Далее», чтобы сгенерировать новую подборку рекомендаций.",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="➡️ Далее", callback_data="rec:next")]]
            ),
        )


@router.message(F.text == "🎮 Рекомендации")
async def recommend_start(message: Message):
    await advance_recommendations(message, message.from_user.id)


@router.callback_query(F.data == "rec:next")
async def recommend_next(callback: CallbackQuery):
    await callback.answer()
    await advance_recommendations(callback.message, callback.from_user.id)


async def main():
    global recommender
    recommender = Recommender()

    db.init_db()

    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    print("Бот запущен...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
