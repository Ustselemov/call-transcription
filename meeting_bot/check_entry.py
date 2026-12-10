"""Локальная проверка экрана гостя в Chromium из образа записи."""

from playwright.sync_api import sync_playwright

from .telemost import DISPLAY, MeetingError, guest_name, join


def main():
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page()
            page.set_content("""<a hidden href="#" onclick="
                this.hidden = true; setTimeout(() => field.hidden = false, 150); return false">
                Продолжить в браузере</a>
                <input hidden id="field" aria-label="Ваше имя">
                <script>setTimeout(() => document.querySelector('a').hidden = false, 150)</script>""")
            guest_name(page, lambda: False, 5).fill(DISPLAY)
            if page.locator("#field").input_value() != DISPLAY:
                raise RuntimeError("Не заполнено имя после перехода в браузер.")
            page.set_content('<label>Ваше имя на встрече</label><input value="Гость">')
            guest_name(page, lambda: False, 3).fill(DISPLAY)
            page.set_content('<input type="email" placeholder="Электронная почта">')
            try:
                guest_name(page, lambda: False, 1)
            except MeetingError:
                pass
            else:
                raise RuntimeError("Поле авторизации ошибочно выбрано для имени гостя.")
            # Ответы подставляются локально: и оболочка, и форма принадлежат одному тесту.
            shell = '<button>Завершить звонок</button><iframe src="/fixture"></iframe>'
            form = """<input><button>Включить камеру</button><button>Включить микрофон</button>
                <button onclick="this.textContent='Завершить звонок'">Подключиться</button>
                <div style="position:fixed;inset:0;background:white"><button onclick="this.parentNode.remove()">Понятно</button></div>
                <div style="position:fixed;inset:0;background:white"><button onclick="this.parentNode.remove()">Понятно</button></div>"""
            page.route("https://telemost.yandex.ru/**", lambda route: route.fulfill(
                content_type="text/html; charset=utf-8",
                body=form if route.request.url.endswith("/fixture") else shell))
            room, leave = join(page, "https://telemost.yandex.ru/j/123456789", 3, lambda: False)
            if room.url.split("/")[-1] != "fixture" or room.locator("input").input_value() != DISPLAY or not leave.is_visible():
                raise RuntimeError("Не подтверждён вход через вложенную форму Телемоста.")
        finally:
            browser.close()
    print("Проверены четыре локальных экрана входа, включая вложенную форму Телемоста.")


if __name__ == "__main__":
    main()
