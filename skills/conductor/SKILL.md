---
name: conductor
description: Советчик флота — что сейчас главное, почему issue/пункт не закрыт, кто кого ждёт. Использовать при вопросах «почему не закрыт X», «что дальше», «кто чего ждёт».
---

# conductor — советчик (срез 0)

> **FROZEN (owner ruling 2026-12-07).** conductor is not run: `make conductor`
> is gone and its group is not installed by default. Do not use this skill
> unless the owner unfreezes conductor; the commands below are for that case.

Ничего не пишет во флот. Команды — из devtools:

- `uv run --frozen --group conductor python -m conductor status --root <workspace>` — фокусы, очередь с `why`, «нужны решения»,
  циклы, ожидания, вопросы владельцу.
- `… python -m conductor why <node> --root <workspace>` — цепочка от узла до листьев с
  `need/actor`; `<node>` — `todo://<repo>/<id>`, `<repo>#<N>` или `<repo>!<N>`.
- `… python -m conductor plan --level 3 --root <workspace>` — что conductor сделал бы на уровне 3
  (`launch?` — authority-root ещё не проверяется).
- `… python -m conductor record out/conductor/replays/<дата> --root <workspace>` — сохранить входы;
  `python -m conductor status --replay <dir>/inputs.json` — разбор без сети.

Отвечая пользователю, цитируй строку `why` и называй `partial`, если граф
неполон: «блокеров нет» на неполном графе не утверждается.
