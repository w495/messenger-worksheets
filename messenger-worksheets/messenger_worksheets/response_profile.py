"""Показать профиль конкретного запроса без секретов и самоописания модели."""

from __future__ import annotations

import re
from pathlib import PurePosixPath
import unicodedata

from .request_options import MODEL_NAME, REASONING_EFFORTS, validate_options


BACKENDS = frozenset({"api", "codex", "не определён"})
NATIVE_MODES = frozenset({"openai", "direct_openai", "endpoint", "local_user", "sandbox_admin"})
PROFILE_LINE = re.compile(
    r"Модель: `(?:[A-Za-z0-9][A-Za-z0-9_.-]{0,99}|не определена)`"
    r" · режим: `(?:api|codex|не определён) / (?:chat|task|plan|review)`"
    r" · effort: `(?:none|minimal|low|medium|high|xhigh|max|ultra|не определён)`"
)
WORKDIR_LINE = re.compile(
    r"Папка: (?:`/[^`\r\n\u2028\u2029]{0,1023}`|не определена|не используется \(API без инструментов\))"
)


def validate_workdir(value: object) -> str | None:
    """Проверить сообщённый worker абсолютный путь только для отображения.

    None означает отсутствие подтверждённого cwd. Допускает канонический
    POSIX-путь до 1024 единиц UTF-16 без ``..``, управляющих/невидимых
    символов и обратной кавычки. Ошибка не цитирует ввод. Функция не открывает
    путь, не создаёт каталоги и не использует его для операций файловой системы.
    """
    if value is None:
        return None
    if (not isinstance(value, str) or not value.startswith("/")
            or sum(2 if ord(char) > 0xFFFF else 1 for char in value) > 1024
            or "`" in value or any(unicodedata.category(char).startswith("C") or char in "\u2028\u2029" for char in value)):
        raise ValueError("invalid displayed workspace")
    path = PurePosixPath(value)
    if ".." in path.parts or str(path) != value or value.startswith("//"):
        raise ValueError("invalid displayed workspace")
    return value


def make_profile(task: bool, options: dict, metadata: dict) -> dict:
    """Объединить явный выбор треда с проверенными defaults фактического worker.

    Результат содержит только тип маршрута, обработчик и допустимые опции.
    Из metadata читаются model, reasoning_effort, mode и workdir;
    неизвестные значения не
    отображаются и не добавляются к запросу. Возвращаемые model/effort
    передаются worker явно, закрепляя показанные параметры за этим UUID.
    Сеть, окружение и пользовательские файлы функция не читает.
    """
    selected = validate_options(options)
    model, effort = metadata.get("model"), metadata.get("reasoning_effort")
    if "model" not in selected and isinstance(model, str) and MODEL_NAME.fullmatch(model):
        selected["model"] = model
    if "reasoning_effort" not in selected and isinstance(effort, str) and effort in REASONING_EFFORTS:
        selected["reasoning_effort"] = effort
    mode = metadata.get("mode")
    backend = "api" if mode == "responses_direct" else "codex" if isinstance(mode, str) and mode in NATIVE_MODES else "не определён"
    try:
        workdir = validate_workdir(metadata.get("workdir")) if backend != "api" else None
    except ValueError:
        workdir = None
    return {"task": task, "backend": backend, "options": selected, "workdir": workdir}


def profile_line(profile: dict) -> str:
    """Построить компактную подпись из сохранённого проверенного профиля.

    При повреждённой схеме вызывает ValueError, не цитируя исходный ввод.
    Отсутствующие сведения обозначаются явно. Режим содержит фактический
    обработчик и тип запроса, включая /plan и /review. Произвольный Markdown,
    URL, endpoint или токен сюда попасть не могут. Дополнительная строка
    содержит только проверенный worker cwd. Старый профиль без поля workdir
    сохраняет прежний однострочный формат для идемпотентной доставки.
    """
    if (not isinstance(profile, dict) or not {"task", "backend", "options"} <= profile.keys()
            or not profile.keys() <= {"task", "backend", "options", "workdir"}
            or type(profile["task"]) is not bool or not isinstance(profile["backend"], str)
            or profile["backend"] not in BACKENDS):
        raise ValueError("invalid response profile")
    options = validate_options(profile["options"])
    mode = options.get("mode", "normal")
    route = ("task" if profile["task"] else "chat") if mode == "normal" else mode
    text = (
        f"Модель: `{options.get('model', 'не определена')}`"
        f" · режим: `{profile['backend']} / {route}`"
        f" · effort: `{options.get('reasoning_effort', 'не определён')}`"
    )
    if "workdir" in profile:
        workdir = validate_workdir(profile["workdir"])
        if profile["backend"] == "api":
            label = "не используется (API без инструментов)"
        else:
            label = f"`{workdir}`" if workdir is not None else "не определена"
        text += "\nПапка: " + label
    return text


def _is_profile_block(text: str) -> bool:
    """Распознать только полный одно- или двухстрочный служебный блок подписи."""
    lines = text.split("\n")
    return (len(lines) in {1, 2} and bool(PROFILE_LINE.fullmatch(lines[0]))
            and (len(lines) == 1 or bool(WORKDIR_LINE.fullmatch(lines[1]))))


def strip_profile(text: str) -> str:
    """Убрать только точную служебную подпись с края сообщения при чтении истории.

    Ответы получают подпись перед текстом, статусы — после него. Удаляется
    один блок с каждого края вместе с его разделителем. Внутренний
    текст, код, комментарии и похожие пользовательские строки не изменяются.
    Функция применяется только к сообщениям отвечающего аккаунта.
    """
    first, separator, rest = text.partition("\n\n")
    if separator and _is_profile_block(first):
        text = rest
    lines = text.rsplit("\n", 2)
    if len(lines) == 3 and _is_profile_block("\n".join(lines[1:])):
        return lines[0]
    body, separator, last = text.rpartition("\n")
    if separator and _is_profile_block(last):
        text = body
    return text
