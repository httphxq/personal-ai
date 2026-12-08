"""/stop: отмена конкретной команды владельца. Автоответы контактам (engine) здесь не участвуют."""
import asyncio

KEY = "running_commands"


async def run(context, label: str, coro):
    """Выполняет команду отдельной задачей, чтобы /stop мог отменить только её."""
    running = context.application.bot_data.setdefault(KEY, [])
    task = asyncio.create_task(coro)
    entry = {"label": label, "task": task, "stopped": False}
    running.append(entry)
    try:
        return await task
    except asyncio.CancelledError:
        if not entry["stopped"]:
            task.cancel()
            raise
    finally:
        running.remove(entry)


def stop_last(context) -> str | None:
    """Отменяет последнюю ещё выполняющуюся команду и возвращает её название."""
    for entry in reversed(context.application.bot_data.get(KEY, [])):
        if not entry["stopped"] and not entry["task"].done():
            entry["stopped"] = True
            entry["task"].cancel()
            return entry["label"]
    return None


def wrap(label: str, handler):
    async def wrapped(update, context):
        await run(context, label, handler(update, context))

    return wrapped
