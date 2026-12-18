"""Показать профиль конкретного запроса без секретов и самоописания модели."""

from __future__ import annotations

import re

from .request_options import MODEL_NAME, REASONING_EFFORTS, validate_options


BACKENDS = frozenset({"api", "codex", "не определён"})
NATIVE_MODES = frozenset({"openai", "direct_openai", "endpoint", "local_user", "sandbox_admin"})
PROFILE_LINE = re.compile(
    r"Модель: `(?:[A-Za-z0-9][A-Za-z0-9_.-]{0,99}|не определена)`"
    r" · режим: `(?:api|codex|не определён) / (?:chat|task|plan|review)`"
    r" · effort: `(?:none|minimal|low|medium|high|xhigh|max|ultra|не определён)`"
)


def make_profile(task: bool, options: dict, metadata: dict) -> dict:
    """Объединить явный выбор треда с проверенными defaults фактического worker.

    Результат содержит только тип маршрута, обработчик и допустимые опции.
    Из metadata читаются три allowlist-поля; неизвестные значения не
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
    return {"task": task, "backend": backend, "options": selected}


def profile_line(profile: dict) -> str:
    """Построить одну короткую строку из сохранённого проверенного профиля.

    При повреждённой схеме вызывает ValueError, не цитируя исходный ввод.
    Отсутствующие сведения обозначаются явно. Режим содержит фактический
    обработчик и тип запроса, включая /plan и /review. Произвольный Markdown,
    URL, endpoint, токен или путь сюда попасть не могут.
    """
    if (not isinstance(profile, dict) or profile.keys() != {"task", "backend", "options"}
            or type(profile["task"]) is not bool or not isinstance(profile["backend"], str)
            or profile["backend"] not in BACKENDS):
        raise ValueError("invalid response profile")
    options = validate_options(profile["options"])
    mode = options.get("mode", "normal")
    route = ("task" if profile["task"] else "chat") if mode == "normal" else mode
    return (
        f"Модель: `{options.get('model', 'не определена')}`"
        f" · режим: `{profile['backend']} / {route}`"
        f" · effort: `{options.get('reasoning_effort', 'не определён')}`"
    )


def strip_profile(text: str) -> str:
    """Убрать только точную служебную подпись с края сообщения при чтении истории.

    Ответы получают подпись перед текстом, статусы — после него. Удаляется
    не более одной строки с каждого края вместе с её разделителем. Внутренний
    текст, код, комментарии и похожие пользовательские строки не изменяются.
    Функция применяется только к сообщениям отвечающего аккаунта.
    """
    first, separator, rest = text.partition("\n\n")
    if separator and PROFILE_LINE.fullmatch(first):
        text = rest
    body, separator, last = text.rpartition("\n")
    if separator and PROFILE_LINE.fullmatch(last):
        text = body
    return text
