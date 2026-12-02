"""Server-side administration until the dedicated admin UI is built."""

import argparse
import re
import time

import access
import server


def main():
    parser = argparse.ArgumentParser(description="Управление доступом Design Review")
    commands = parser.add_subparsers(dest="command", required=True)
    project = commands.add_parser("create-project", help="Создать проект")
    project.add_argument("id", help="Короткий ID латиницей")
    project.add_argument("name", help="Название проекта")
    project.add_argument("--retention-days", type=int, default=30, help="Срок хранения снимков")
    issue = commands.add_parser("issue-code", help="Выдать разработчику новую кодовую фразу")
    issue.add_argument("name", help="Имя разработчика")
    issue.add_argument("--project", default="default", help="ID проекта")
    grant = commands.add_parser("grant", help="Добавить разработчика в проект")
    grant.add_argument("user_id")
    grant.add_argument("project_id")
    disable = commands.add_parser("disable-user", help="Отключить код и сеансы")
    disable.add_argument("user_id")
    commands.add_parser("list", help="Показать пользователей и проекты без кодовых фраз")
    args = parser.parse_args()
    server.load_local_env()
    server.setup()
    with server.connect() as db:
        if args.command == "create-project":
            if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,40}", args.id):
                parser.error("ID проекта: 2–41 символ, латиница, цифры, _ или -")
            if not 1 <= args.retention_days <= 3650:
                parser.error("Срок хранения должен быть от 1 до 3650 дней")
            db.execute("INSERT INTO projects (id, name, created_at, retention_days) VALUES (?, ?, ?, ?)",
                       (args.id, args.name, time.time(), args.retention_days))
            print("Проект создан:", args.id)
        elif args.command == "issue-code":
            user_id, code = access.issue_code(db, access.auth_key(server.DATA), args.name, args.project)
            print("ID пользователя:", user_id)
            print("Кодовая фраза (показана один раз):", code)
        elif args.command == "grant":
            if not db.execute("SELECT 1 FROM users WHERE id=?", (args.user_id,)).fetchone():
                parser.error("Пользователь не найден")
            if not db.execute("SELECT 1 FROM projects WHERE id=?", (args.project_id,)).fetchone():
                parser.error("Проект не найден")
            db.execute("INSERT OR REPLACE INTO memberships VALUES (?, ?, ?)",
                       (args.project_id, args.user_id, "member"))
            print("Доступ добавлен")
        elif args.command == "disable-user":
            db.execute("UPDATE users SET active=0 WHERE id=?", (args.user_id,))
            db.execute("DELETE FROM sessions WHERE user_id=?", (args.user_id,))
            print("Пользователь отключён")
        elif args.command == "list":
            for row in db.execute("""SELECT users.id, users.name, users.active, group_concat(projects.name, ', ') AS projects
                FROM users LEFT JOIN memberships ON memberships.user_id=users.id
                LEFT JOIN projects ON projects.id=memberships.project_id GROUP BY users.id ORDER BY users.name"""):
                print(row["id"], row["name"], "активен" if row["active"] else "отключён", row["projects"] or "")


if __name__ == "__main__":
    main()
