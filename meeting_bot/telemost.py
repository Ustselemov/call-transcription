import base64
import json
import math
import os
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from .audio_backup import check_recording_space, directory_sync, mirror_chunk
from .queue import meeting_url, now


DISPLAY = "CALLREC Assistant (идёт запись)"
SAFE_HOSTS = {"telemost.yandex.ru","telemost.yandex.com","telemost.360.yandex.ru"}
CAPTURE = Path(__file__).with_name("capture.js").read_text(encoding="utf-8")


class MeetingError(RuntimeError):
    """Безопасное сообщение оператору."""


class RecordingIOError(MeetingError):
    """Local bytes could not be durably acknowledged."""


def persist_chunk(audio_dir, part, file, chunk):
    before = file.tell()
    try:
        if file.write(chunk) != len(chunk):
            raise OSError("short write")
        file.flush()
        os.fsync(file.fileno())
    except OSError as exc:
        mirrored = mirror_chunk(audio_dir, part, before, chunk)
        detail = "Блок сохранён в резервной копии." if mirrored else "Запись блока в резервную копию также не подтверждена."
        raise RecordingIOError("Не удалось сохранить звук на диск. " + detail) from exc
    mirror_chunk(audio_dir, part, before, chunk)


def checkpoint_start(audio_dir, start, offsets):
    target = audio_dir/"capture-start.json"
    temporary = target.with_suffix(".tmp")
    with temporary.open("w",encoding="utf-8") as file:
        json.dump({"joined_confirmed":True,"started_at":start.isoformat(),"parts":offsets},file)
        file.flush()
        os.fsync(file.fileno())
    os.replace(temporary,target)
    directory_sync(audio_dir)


class RoomIdle:
    def __init__(self, offset):
        self.last_track = self.last_activity = offset
        self.alone_since = None
        self.uncertain = False

    @property
    def deadline(self):
        # Budget 10 seconds for the last encoder block and browser close,
        # then 5 more for watchdog cleanup and remote participant updates.
        return self.last_activity + 295

    def silence_reason(self):
        return "audio_activity_unconfirmed_300s" if self.uncertain else "silence_limit_300s"

    def check(self, result, current, *, audible_at=None):
        people = result.get("participants")
        if result.get("audible") is True:
            stamp = current if audible_at is None else min(current,audible_at)
            if stamp >= self.deadline:
                return self.silence_reason()
            self.last_activity = max(self.last_activity,stamp)
            self.last_track = current
            self.alone_since = None
            self.uncertain = False
        elif result.get("audible") is not False:
            self.uncertain = True
        if current >= self.deadline:
            return self.silence_reason()
        if result.get("audible") or (people is not None and people > 1):
            self.last_track = current
            self.alone_since = None
            return None
        if people == 1:
            if self.alone_since is None:
                self.alone_since = current
            if current-self.alone_since >= 45:
                return "room_alone"
        else:
            self.alone_since = None
        if result["tracks"]:
            self.last_track = current
        if current-self.last_track >= 90:
            return "no_incoming_audio_90s"
        return None


def silent_recording(path, duration, *, ever_remote):
    """Require a complete, digitally silent recording if the browser produced any bytes."""
    if not path.stat().st_size:
        return not ever_remote
    try:
        import av
        decoded = 0.0
        with av.open(str(path)) as media:
            resampler = av.AudioResampler(format="s16")
            for frame in media.decode(audio=0):
                decoded += frame.samples / frame.sample_rate
                if any(output.to_ndarray().any() for output in resampler.resample(frame)):
                    return False
            if any(output.to_ndarray().any() for output in resampler.resample(None)):
                return False
        return decoded > 0 and decoded >= duration - 2
    except (ImportError, OSError, ValueError, RuntimeError, EOFError, IndexError):
        return False


def button(page, name):
    return page.get_by_role("button", name=re.compile(name,re.I))


def visible(locator):
    return locator.count() == 1 and locator.is_visible()


def media_off(page, noun):
    turn_off = button(page, rf"^(выключить|отключить) {noun}")
    turn_on = button(page, rf"^включить {noun}")
    if visible(turn_off):
        turn_off.click(timeout=3000)
    if not visible(turn_on) and hasattr(turn_on,"wait_for"):
        try:
            turn_on.wait_for(state="visible",timeout=4000)
        except Exception:
            pass
    if not visible(turn_on):
        raise MeetingError("Невозможно подтвердить выключенные камеру и микрофон. Вход отменён.")


def embedded_form(page):
    candidates = []
    for frame in page.frames:
        if frame == page.main_frame:
            continue
        url = urlsplit(frame.url)
        if url.scheme != "https" or url.netloc not in SAFE_HOSTS:
            continue
        if not visible(button(frame, r"^подключиться(?: к (?:встрече|звонку))?$")):
            continue
        if not all(visible(button(frame, pattern)) for pattern in (
                r"^(?:включить|выключить|отключить) микрофон", r"^(?:включить|выключить|отключить) (?:камеру|видео)")):
            continue
        field = frame.locator('input:not([type]),input[type="text"]').filter(visible=True)
        if field.count() == 1 and field.is_editable() and frame.frame_element().is_visible():
            candidates.append((frame, field))
    if len(candidates) > 1:
        raise MeetingError("Найдено несколько форм подключения к встрече.")
    return candidates[0] if candidates else None


def guest_form(page, should_stop, timeout=30):
    label = re.compile(r"имя|как (?:к )?вам обращаться|как вас зовут|your name|display name", re.I)
    names = (page.get_by_role("textbox", name=label)
             .or_(page.get_by_placeholder(label))
             .or_(page.locator('input[autocomplete="nickname"],input[autocomplete="name"]'))
             .filter(visible=True))
    browser_label = re.compile(r"(?:продолжить|открыть|перейти|остаться|подключиться|войти).{0,24}(?:браузер|веб.верси)|(?:continue|open|join) in (?:the |your )?browser", re.I)
    web = (button(page, browser_label.pattern)
           .or_(page.get_by_role("link", name=browser_label)).filter(visible=True))
    edit = button(page, r"^(?:изменить|редактировать|указать|ввести) (?:сво[её] )?имя(?: на встрече)?$").filter(visible=True)
    fields = page.get_by_role("textbox").filter(visible=True)
    prompt = page.get_by_text(re.compile(r"^(?:ваше имя(?: на встрече)?|как вас зовут)\s*[:?]?$",re.I),exact=False)
    web_clicked = edited = False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if should_stop():
            raise MeetingError("Подключение остановлено до начала записи.")
        embedded = embedded_form(page)
        if embedded:
            return embedded
        if names.count() == 1:
            return page, names
        if fields.count() == 1 and fields.is_editable() and (
                visible(prompt) or fields.evaluate("(el) => ['Гость','Guest'].includes(el.value)")):
            return page, fields
        if not web_clicked and visible(web):
            web.click(timeout=5000)
            web_clicked = True
        elif not edited and visible(edit):
            edit.click(timeout=5000)
            edited = True
        else:
            page.wait_for_timeout(300)
    if page.get_by_text(re.compile(r"доступ (?:только|ограничен).{0,40}(?:организации|сотрудник)|для (?:входа|участия).{0,24}(?:авторизуйтесь|войдите в аккаунт)",re.I)).filter(visible=True).count():
        raise MeetingError("Телемост требует вход через аккаунт. Проверьте, разрешён ли доступ гостям по ссылке.")
    if page.get_by_text(re.compile(r"подтвердите, что вы не робот|я не робот",re.I)).filter(visible=True).count():
        raise MeetingError("Телемост показал проверку «Я не робот». Автоматический вход остановлен.")
    raise MeetingError(f"Форма имени гостя не появилась за {timeout} с. "
                       f"Переход в браузер: {'нажат' if web_clicked else 'не потребовался или не найден'}. "
                       f"Видимых текстовых полей: {fields.count()}.")


def guest_name(page, should_stop, timeout=30):
    return guest_form(page, should_stop, timeout)[1]


def ready_to_join(room, entry):
    from playwright.sync_api import TimeoutError as BrowserTimeout
    hints = room.get_by_role("button", name="Понятно", exact=True).filter(visible=True)
    for dismissed in range(3):
        try:
            entry.click(trial=True, timeout=2500)
            return
        except BrowserTimeout as exc:
            if "intercepts pointer events" not in str(exc):
                raise MeetingError("Кнопка «Подключиться» не стала доступной для нажатия.") from exc
        if dismissed == 2:
            break
        # Two tips can overlap. Let Chromium verify which button can receive a click.
        for index in reversed(range(hints.count())):
            try:
                hints.nth(index).click(timeout=1500)
                break
            except BrowserTimeout:
                continue
        else:
            break
    raise MeetingError("Другое окно Телемоста по-прежнему перекрывает кнопку «Подключиться».")


def join(page, url, waiting_seconds, should_stop):
    response = page.goto(meeting_url(url),wait_until="domcontentloaded",timeout=45000)
    if response and response.status >= 400:
        raise MeetingError(f"Страница встречи недоступна. Телемост ответил HTTP {response.status}.")
    room, name = guest_form(page, should_stop)
    name.fill(DISPLAY)
    if name.input_value() != DISPLAY:
        raise MeetingError("Не подтверждено видимое имя бота с уведомлением о записи.")
    media_off(room,r"микрофон")
    media_off(room,r"(камеру|видео)")
    entry = button(room,r"^подключиться( к (встрече|звонку))?$|^войти( во встречу)?$")
    if not visible(entry):
        raise MeetingError("Кнопка входа недоступна.")
    ready_to_join(room, entry)
    if should_stop():
        raise MeetingError("Подключение остановлено до начала записи.")
    from playwright.sync_api import TimeoutError as BrowserTimeout
    try:
        entry.click(timeout=10000)
    except BrowserTimeout as exc:
        raise MeetingError("Истекло время нажатия кнопки «Подключиться». Вход не подтверждён.") from exc
    leave = button(room,r"покинуть (встречу|звонок)|выйти (из|со)|завершить звонок|отключиться")
    until = time.monotonic() + waiting_seconds
    denied = room.get_by_text(re.compile("отказано в доступе|отклонил[аи]? запрос|не разрешил[аи]? подключиться",re.I))
    while time.monotonic() < until:
        if should_stop():
            raise MeetingError("Подключение остановлено до начала записи.")
        if visible(denied):
            raise MeetingError("Организатор отклонил вход. Запись не выполнялась.")
        if visible(leave):
            return room, leave
        page.wait_for_timeout(500)
    raise MeetingError("Истекло время ожидания допуска. Запись не выполнялась.")


@contextmanager
def room_fence(job, audio_dir, should_stop):
    """Keep live browsers mutually exclusive even if a stalled worker's queue lease expires."""
    room = meeting_url(job["url"]).rsplit("/", 1)[1]
    base = audio_dir.parent.parent
    locks = base / "room-locks"
    locks.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(locks / (room+".sqlite3"), timeout=0.25)) as lock:
        while True:
            if should_stop():
                raise MeetingError("Подключение остановлено до начала записи.")
            try:
                lock.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
        with closing(sqlite3.connect((base/"jobs.sqlite3").resolve().as_uri()+"?mode=ro", uri=True, timeout=5)) as db:
            active = db.execute("SELECT 1 FROM jobs WHERE id=? AND owner=? AND status='running' AND lease>?",
                                (job["id"],job["owner"],now().isoformat())).fetchone()
        if not active:
            raise MeetingError("Работник потерял право на вход во встречу.")
        yield


def record(job, audio_dir, should_stop, *, on_silence_deadline=None):
    if job.get("owner"):
        with room_fence(job, audio_dir, should_stop):
            return _record(job,audio_dir,should_stop,on_silence_deadline=on_silence_deadline)
    return _record(job,audio_dir,should_stop,on_silence_deadline=on_silence_deadline)


def _record(job, audio_dir, should_stop, *, on_silence_deadline=None):
    from playwright.sync_api import sync_playwright
    start = now()
    epoch = time.monotonic()
    elapsed = lambda: round(time.monotonic()-epoch,3)
    parts, gaps, observations = [], [], []
    journal_gaps = 0
    journal_ok = True
    offsets = {}
    reason = None
    idle = None
    def stop_or_expired():
        return should_stop() or (idle is not None and elapsed() >= idle.deadline)
    waiting = int(os.environ.get("CALLREC_MEETING_LOBBY_SECONDS","180"))
    maximum = int(os.environ.get("CALLREC_MEETING_LIMIT_SECONDS","7200"))
    selector = os.environ.get("CALLREC_ACTIVE_SPEAKER_SELECTOR","")
    audio_dir.mkdir(parents=True,exist_ok=True)
    directory_sync(audio_dir.parent)
    with sync_playwright() as pw:
        kw = {"args":["--use-fake-device-for-media-stream","--autoplay-policy=no-user-gesture-required"]}
        if os.environ.get("CALLREC_CHROMIUM_PATH"):
            kw["executable_path"] = os.environ["CALLREC_CHROMIUM_PATH"]
        browser = pw.chromium.launch(**kw)
        context = browser.new_context(locale="ru-RU",accept_downloads=False)
        context.add_init_script(path=str(Path(__file__).with_name("receivers.js")))
        # Isolated synthetic inputs only. Never pass physical microphones/cameras to this browser.
        context.grant_permissions(["microphone","camera"],origin="https://"+urlsplit(job["url"]).hostname)
        def restrict_navigation(route):
            req = route.request
            if req.is_navigation_request() and req.frame.parent_frame is None:
                loc = urlsplit(req.url)
                if loc.scheme != "https" or loc.hostname not in SAFE_HOSTS or loc.username or loc.port not in (443,None):
                    route.abort()
                    return
            route.continue_()
        context.route("**/*",restrict_navigation)
        page = context.new_page()
        last_end = 0.0
        try:
            for attempt in range(2):
                if stop_or_expired():
                    reason = "stop_requested" if should_stop() else idle.silence_reason()
                    break
                try:
                    room, leave = join(page,job["url"],waiting,stop_or_expired)
                except Exception:
                    if idle is not None and elapsed() >= idle.deadline:
                        reason = idle.silence_reason()
                        break
                    if not parts:
                        raise
                    reason = "stop_requested" if should_stop() else "reconnect_failed"
                    gaps.append({"start":last_end,"end":elapsed(),"reason":"Повторный вход не состоялся. Сохранена доступная часть."})
                    break
                offset = elapsed()
                if idle is None:
                    idle = RoomIdle(offset)
                    if on_silence_deadline:
                        on_silence_deadline(epoch + idle.deadline)
                else:
                    idle.alone_since = None
                    idle.last_track = offset
                part = audio_dir/f"part-{attempt:02}.webm"
                if part.exists():
                    raise RecordingIOError("Уже есть часть записи. Требуется восстановление сохранённого звука.")
                try:
                    room.evaluate(CAPTURE,{"action":"start","activeSelector":selector})
                except Exception as exc:
                    if "Аудиоконтекст не запустился" in str(exc):
                        raise MeetingError("Браузер не смог запустить аудиоконтекст за 6,5 с. Запись не началась.") from exc
                    raise MeetingError("Не удалось включить регистратор звука в браузере.") from exc
                offset = elapsed()
                offsets[part.name] = offset
                checkpoint_start(audio_dir,start,offsets)
                if offset > last_end:
                    gaps.append({"start":last_end,"end":offset,"reason":"Вход или восстановление связи"})
                solo = True
                ever_remote = False
                next_space_check = offset
                last_bytes = last_flushed = offset
                last_without_tracks = offset
                lost = False
                no_media_start = offset
                disconnected_since = None
                def flush(payload,file):
                    nonlocal last_bytes, solo, ever_remote, journal_gaps, journal_ok
                    if not payload:
                        return False
                    while payload:
                        solo = (solo and payload.get("solo_observed") is True
                                and payload.get("participants") == 1 and payload.get("audible") is False
                                and not payload.get("encoder_error"))
                        ever_remote = ever_remote or payload.get("ever_remote") is not False or bool(payload["tracks"])
                        chunk = base64.b64decode(payload["chunk"],validate=True)
                        if chunk:
                            persist_chunk(audio_dir,part,file,chunk)
                            last_bytes = elapsed()
                        for observation in payload["observations"]:
                            observation["t"] = round(offset+observation["t"],3)
                            observations.append(observation)
                        if journal_ok and (payload["observations"] or journal_gaps < len(gaps)):
                            # The audio always has priority. A truncated last line
                            # after a crash does not invalidate earlier evidence.
                            try:
                                with (audio_dir/"capture-events.jsonl").open("a",encoding="utf-8") as journal:
                                    journal.write(json.dumps({"observations":payload["observations"],
                                        "gaps":gaps[journal_gaps:]})+"\n")
                                    journal.flush()
                                    os.fsync(journal.fileno())
                                journal_gaps = len(gaps)
                            except OSError:
                                journal_ok = False
                                print("Журнал имён недоступен. Запись звука продолжается.",flush=True)
                        if not payload.get("remaining"):
                            break
                        payload = room.evaluate(CAPTURE,{"action":"drain"})
                    return True
                with part.open("xb",buffering=0) as file:
                    directory_sync(audio_dir)
                    storage_failed = False
                    try:
                        while elapsed() < maximum:
                            if should_stop():
                                reason = "stop_requested"
                                break
                            # Leave time for the final encoder block and closing the room before
                            # the independent process watchdog cuts a wedged browser off.
                            remaining = idle.deadline - 10 - elapsed()
                            if remaining <= 0:
                                reason = idle.silence_reason()
                                break
                            page.wait_for_timeout(max(1,min(1000,int(remaining*1000))))
                            pull_started = elapsed()
                            result = room.evaluate(CAPTURE,{"action":"pull"})
                            if result:
                                observed = elapsed()
                                age = result.get("last_audible_age")
                                audible_at = pull_started-age if type(age) in (float,int) and math.isfinite(age) and age>=0 else None
                                before = idle.deadline
                                idle_reason = idle.check(result,observed,audible_at=audible_at)
                                if on_silence_deadline and idle.deadline != before:
                                    on_silence_deadline(epoch + idle.deadline)
                            if not flush(result,file):
                                lost = True
                                break
                            if result.get("interrupted") and disconnected_since is None:
                                disconnected_since = last_flushed
                            last_flushed = elapsed()
                            if disconnected_since is not None:
                                if not result.get("interrupted"):
                                    gaps.append({"start":disconnected_since,"end":last_flushed,"reason":"Прерывалась связь с участниками"})
                                    disconnected_since = None
                                elif not result["tracks"] and last_flushed-disconnected_since >= 15:
                                    lost = True
                                    break
                            if last_flushed >= next_space_check:
                                check_recording_space(audio_dir)
                                next_space_check = last_flushed + 30
                            if result["tracks"]:
                                if no_media_start is not None and last_flushed-no_media_start >= 1:
                                    gaps.append({"start":no_media_start,"end":last_flushed,"reason":"Аудиопотоки участников не наблюдались"})
                                no_media_start = None
                            elif no_media_start is None:
                                no_media_start = last_flushed
                            if not result["tracks"]:
                                last_without_tracks = last_flushed
                            if not visible(leave):
                                if visible(room.get_by_text(re.compile("встреча завершена|звонок заверш[её]н",re.I))):
                                    reason = "meeting_ended"
                                elif visible(room.get_by_text(re.compile("вы вышли",re.I))):
                                    reason = "guest_left"
                                else:
                                    lost = True
                                break
                            if result.get("encoder_error") or last_flushed-max(last_bytes,last_without_tracks) >= 15:
                                lost = True
                                gaps.append({"start":last_bytes,"end":last_flushed,"reason":"Регистратор перестал сохранять звук"})
                                break
                            if idle_reason:
                                reason = idle_reason
                                break
                        else:
                            reason = "time_limit"
                    except RecordingIOError:
                        storage_failed = True
                        raise
                    except Exception:
                        lost = True
                    finally:
                        if not storage_failed:
                            try:
                                tail_saved = flush(room.evaluate(CAPTURE,{"action":"stop"}),file)
                            except RecordingIOError:
                                raise
                            except Exception:
                                tail_saved = False
                            if tail_saved:
                                last_flushed = elapsed()
                            else:
                                lost = True
                                gaps.append({"start":last_bytes,"end":elapsed(),"reason":"Сохранение последнего блока звука не подтверждено"})
                                if reason:
                                    reason = "capture_tail_unconfirmed"
                if disconnected_since is not None:
                    gaps.append({"start":disconnected_since,"end":last_flushed,"reason":"Прерывалась связь с участниками"})
                if no_media_start is not None and last_flushed>no_media_start:
                    gaps.append({"start":no_media_start,"end":last_flushed,"reason":"Аудиопотоки участников не наблюдались"})
                if part.stat().st_size:
                    parts.append((part,offset))
                if (reason == "room_alone" and attempt == 0 and not lost and solo
                        and silent_recording(part,last_flushed-offset,ever_remote=ever_remote)):
                    reason = "empty_room_verified"
                last_end = last_flushed
                if reason or not lost:
                    break
                idle.uncertain = True
                if attempt == 1:
                    reason = "reconnect_exhausted"
                    gaps.append({"start":last_end,"end":elapsed(),"reason":"Связь прервана, дальнейшая запись недоступна"})
                page.close()
                page = context.new_page()
        finally:
            try:
                context.close()
            finally:
                browser.close()
                if on_silence_deadline:
                    on_silence_deadline(None)
    return parts,start,gaps,observations,reason
