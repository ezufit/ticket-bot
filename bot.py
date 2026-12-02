import asyncio
import gc
import logging
import os
import re
import subprocess
import time
from datetime import datetime
from zoneinfo import ZoneInfo
from aiogram import Bot, Dispatcher, types, F
from aiogram.exceptions import TelegramRetryAfter
from aiogram.filters import Command
from aiogram.types import ReplyKeyboardMarkup, KeyboardButton
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By

BOT_TOKEN = os.getenv("BOT_TOKEN", "ВСТАВЬ_СЮДА_СВОЙ_ТОКЕН")
TARGET_URL = "https://topbilet.kz/ru/event/platina-v-almaty-2"
DISCOUNT_PERCENT = 40
EARLY_ENTRY_MARKUP = 3000  # «Ранний вход» = итоговая цена Танцпола + 3000 ₸
VIP_FALLBACK_PRICE = 30000  # VIP, если на сайте его нет
ALMATY_TZ = ZoneInfo("Asia/Almaty")
SCRAPE_BUDGET = 60   # сколько секунд максимум даём браузеру на сайт
SCRAPE_TIMEOUT = 90  # жёсткий предел на одну попытку (с запасом на запуск Chrome)
RECLICK_EVERY = 5    # через сколько секунд снова жать «Купить билет», если цен нет

price_data = {"tickets": [], "updated_at": "Еще не обновлялось"}
logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
parse_lock = asyncio.Lock()

main_keyboard = ReplyKeyboardMarkup(
    keyboard=[[
        KeyboardButton(text="🎟 Актуальные цены"),
        KeyboardButton(text="🔄 Обновить цены")
    ]],
    resize_keyboard=True,
    input_field_placeholder="Выберите действие ниже"
)


def cleanup_chrome():
    for proc_name in ("chrome", "google-chrome", "chromium", "chromedriver"):
        try:
            subprocess.run(["pkill", "-9", "-x", proc_name], stderr=subprocess.DEVNULL)
        except Exception:
            pass
    gc.collect()


def first_existing(*paths):
    for path in paths:
        if path and os.path.exists(path):
            return path
    return None


def scrape_sync() -> str:
    options = Options()
    # Браузер: из переменной CHROME_BIN, Google Chrome или Chromium (Debian).
    # Если ничего не нашлось (например, на Mac), Selenium найдёт браузер сам.
    chrome_bin = first_existing(os.getenv("CHROME_BIN"), "/usr/bin/google-chrome", "/usr/bin/chromium")
    if chrome_bin:
        options.binary_location = chrome_bin
    for arg in (
        "--headless=new", "--no-sandbox", "--disable-dev-shm-usage",
        "--disable-gpu", "--disable-extensions", "--disable-background-networking",
        "--disable-software-rasterizer", "--no-zygote", "--renderer-process-limit=1",
        "--window-size=1024,768", "--js-flags=--max-old-space-size=96"
    ):
        options.add_argument(arg)
    options.page_load_strategy = "eager"
    options.add_experimental_option("prefs", {
        "profile.managed_default_content_settings.images": 2,
        "profile.managed_default_content_settings.fonts": 2,
        "profile.managed_default_content_settings.stylesheets": 2,
    })

    driver_path = first_existing(os.getenv("CHROMEDRIVER_PATH"), "/usr/local/bin/chromedriver", "/usr/bin/chromedriver")
    service = Service(driver_path) if driver_path else Service()
    driver = None
    started = time.monotonic()
    # Общий лимит на весь парсинг: должен быть меньше SCRAPE_TIMEOUT,
    # иначе внешний таймаут сработает раньше и Chrome продолжит работать в фоне.
    deadline = started + SCRAPE_BUDGET
    try:
        driver = webdriver.Chrome(service=service, options=options)
        driver.set_page_load_timeout(40)
        driver.get(TARGET_URL)
        # Без неявного ожидания: иначе каждый поиск элементов в цикле ниже
        # тормозит на несколько секунд и парсинг не укладывается в таймаут.
        driver.implicitly_wait(0)
        logging.info(f"Страница открыта за {time.monotonic() - started:.1f} сек")

        main_window = driver.current_window_handle

        def click_buy_button() -> bool:
            driver.switch_to.window(main_window)
            driver.switch_to.default_content()
            for btn in driver.find_elements(By.XPATH, "//*[contains(text(), 'Купить билет')]"):
                if btn.is_displayed():
                    driver.execute_script("arguments[0].click();", btn)
                    return True
            return False

        # Страница грузится в режиме "eager", поэтому первый клик иногда
        # срабатывает раньше, чем скрипты сайта повесили обработчик на кнопку,
        # и виджет с ценами не открывается. Поэтому жмём повторно каждые
        # RECLICK_EVERY секунд, пока цены не появятся.
        last_click = 0.0
        clicks = 0
        full_text = ""
        while time.monotonic() < deadline:
            try:
                if time.monotonic() - last_click >= RECLICK_EVERY:
                    if click_buy_button():
                        clicks += 1
                        last_click = time.monotonic()
            except Exception as e:
                logging.warning(f"Не удалось нажать кнопку: {e}")
            time.sleep(1)
            texts = []
            for handle in driver.window_handles:
                # Сайт может открыть и сразу закрыть вкладку: не падаем, а пропускаем её.
                try:
                    driver.switch_to.window(handle)
                    texts.append(driver.find_element(By.TAG_NAME, "body").text)
                    frames = driver.find_elements(By.TAG_NAME, "iframe")
                except Exception:
                    continue
                for frame in frames:
                    try:
                        driver.switch_to.frame(frame)
                        texts.append(driver.find_element(By.TAG_NAME, "body").text)
                    except Exception:
                        pass
                    finally:
                        try:
                            driver.switch_to.default_content()
                        except Exception:
                            pass

            full_text = "\n".join(texts)
            if "танцпол" in full_text.lower() and "₸" in full_text:
                logging.info(f"Цены получены за {time.monotonic() - started:.1f} сек (кликов: {clicks})")
                break
        else:
            logging.warning(f"Виджет с ценами не появился за {SCRAPE_BUDGET} сек (кликов: {clicks})")
        return full_text
    finally:
        if driver:
            try:
                driver.quit()
            except Exception:
                pass
        cleanup_chrome()


def parse_lines(full_text: str) -> tuple[list[dict], bool]:
    lines = [line.strip() for line in full_text.splitlines() if line.strip()]
    categories = [("Танцпол", "танцпол"), ("Ранний Вход", "ранний вход"), ("VIP", "vip")]
    result, found_any = [], False

    for name, prefix in categories:
        found_price = None
        for idx, line in enumerate(lines):
            if line.lower().startswith(prefix):
                match = re.search(r"(\d{1,3}(?:[\s\u00A0]\d{3})+|\d{4,6})\s*₸", " ".join(lines[idx:idx + 4]))
                if match:
                    num = int(re.sub(r"[\s\u00A0]+", "", match.group(1)))
                    if 3000 <= num <= 500000:
                        found_price = num
                        break
        if found_price is not None:
            found_any = True
            result.append({"name": name, "price": round(found_price * (1 - DISCOUNT_PERCENT / 100))})
        else:
            result.append({"name": name, "price": None})

    # Если отдельной категории «Ранний вход» на сайте нет, считаем её
    # как цену Танцпола (уже со скидкой) + EARLY_ENTRY_MARKUP.
    prices = {item["name"]: item for item in result}
    if prices["Ранний Вход"]["price"] is None and prices["Танцпол"]["price"] is not None:
        prices["Ранний Вход"]["price"] = prices["Танцпол"]["price"] + EARLY_ENTRY_MARKUP
    # Если VIP на сайте пропал (продажи остановлены), показываем фиксированную цену.
    if prices["VIP"]["price"] is None:
        prices["VIP"]["price"] = VIP_FALLBACK_PRICE
    return result, found_any


async def fetch_topbilet_prices(retry: bool = True) -> bool:
    if parse_lock.locked():
        return False
    async with parse_lock:
        logging.info("Запускаю парсинг Topbilet...")
        loop = asyncio.get_running_loop()
        for attempt in range(3 if retry else 1):
            try:
                text = await asyncio.wait_for(loop.run_in_executor(None, scrape_sync), timeout=SCRAPE_TIMEOUT)
                result, found_any = parse_lines(text)
                if found_any or not price_data["tickets"]:
                    price_data["tickets"] = result
                    price_data["updated_at"] = datetime.now(ALMATY_TZ).strftime("%d.%m.%Y %H:%M")
                    logging.info(f"Цены обновлены в {price_data['updated_at']}: {result}")
                if found_any:
                    return True
                if attempt < 2 and retry:
                    await asyncio.sleep(10)
            except Exception as e:
                logging.error(f"Ошибка парсинга (попытка {attempt + 1}): {e}")
                cleanup_chrome()
                if attempt < 2 and retry:
                    await asyncio.sleep(10)
        return False


async def send_prices(message: types.Message):
    if not price_data["tickets"]:
        await message.answer("⏳ Цены еще загружаются. Подождите 10 секунд.", reply_markup=main_keyboard)
        return

    lines = [
        "🎤 **Платина в Алматы (Motor Club)**",
        "📅 13.12.2026, 20:00\n",
        "🎟 **Актуальная стоимость билетов:**\n"
    ]
    for item in price_data["tickets"]:
        price_str = f"`{item['price']:,}".replace(",", " ") + " ₸`" if item["price"] else "Нет в наличии"
        lines.append(f"• **{item['name']}:** {price_str}")
    lines.append(f"\n🕒 _Обновлено: {price_data['updated_at']}_")
    await message.answer("\n".join(lines), parse_mode="Markdown", reply_markup=main_keyboard)


@dp.message(Command("start", "price"))
@dp.message(F.text == "🎟 Актуальные цены")
async def cmd_price(message: types.Message):
    await send_prices(message)


@dp.message(Command("force_update"))
@dp.message(F.text == "🔄 Обновить цены")
async def cmd_force_update(message: types.Message):
    if parse_lock.locked():
        await message.answer("⏳ Цены уже обновляются, подождите 10 секунд...", reply_markup=main_keyboard)
        return
    await message.answer("🔄 Запрашиваю свежие цены с сайта...", reply_markup=main_keyboard)
    ok = await fetch_topbilet_prices(retry=False)
    if not ok:
        await message.answer("⚠️ Сайт не успел отдать виджет билетов, показываю последние сохраненные данные:", reply_markup=main_keyboard)
    await send_prices(message)


async def main():
    asyncio.create_task(fetch_topbilet_prices())
    scheduler = AsyncIOScheduler(timezone=ALMATY_TZ)
    scheduler.add_job(fetch_topbilet_prices, "cron", minute=0, misfire_grace_time=300)
    scheduler.start()

    while True:
        try:
            await dp.start_polling(bot)
            break
        except TelegramRetryAfter as e:
            logging.warning(f"Флуд-контроль Telegram, жду {e.retry_after + 2} сек...")
            await asyncio.sleep(e.retry_after + 2)
        except Exception as e:
            logging.error(f"Ошибка polling: {e}, перезапуск через 5 сек...")
            await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())
