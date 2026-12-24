#!/usr/bin/env python
"""維運用的 CLI：建資料表、開帳號。"""

from __future__ import annotations

import argparse
import getpass
import subprocess
import sys

from sqlalchemy import select

from app.audit import record_action
from app.auth import hash_password
from app.config import get_settings
from app.db import SessionLocal
from app.models import User
from app.permissions import ADMIN, ROLE_NAMES, ROLE_PERMS
from app.users import MIN_PASSWORD_LENGTH


def cmd_info(_: argparse.Namespace) -> int:
    print(f"資料庫後端: {get_settings().backend_label}")
    return 0


def cmd_init_db(_: argparse.Namespace) -> int:
    # 先報出目標再動手：本機和 Turso 只差 .env 裡兩行，跑錯邊很難發現
    print(f"要套用 migration 的對象: {get_settings().backend_label}")
    return subprocess.call([sys.executable, "-m", "alembic", "upgrade", "head"])


def _prompt_new_password(label: str = "密碼") -> str | None:
    """問兩次新密碼，不合格回 None 並印出原因。

    create-user 與 reset-password 共用：兩邊的密碼規則必須一致，各寫一份的話
    日後調整最低長度只會改到其中一邊。
    """
    password = getpass.getpass(f"{label}：")
    if len(password) < MIN_PASSWORD_LENGTH:
        print(f"密碼至少 {MIN_PASSWORD_LENGTH} 個字元。", file=sys.stderr)
        return None
    if password != getpass.getpass("再輸入一次："):
        print("兩次輸入不一致。", file=sys.stderr)
        return None
    return password


def cmd_create_user(args: argparse.Namespace) -> int:
    with SessionLocal() as session:
        if session.scalar(select(User).where(User.username == args.username)):
            print(f"帳號「{args.username}」已存在。", file=sys.stderr)
            return 1

        password = _prompt_new_password()
        if password is None:
            return 1

        session.add(
            User(
                username=args.username,
                password_hash=hash_password(password),
                display_name=args.display_name or args.username,
                email=args.email or None,
                role=args.role,
            )
        )
        session.commit()
    print(f"已建立帳號「{args.username}」。")
    return 0


def cmd_reset_password(args: argparse.Namespace) -> int:
    with SessionLocal() as session:
        user = session.scalar(select(User).where(User.username == args.username))
        if user is None:
            print(f"找不到帳號「{args.username}」。", file=sys.stderr)
            return 1

        password = _prompt_new_password("新密碼")
        if password is None:
            return 1

        user.password_hash = hash_password(password)
        # 重設密碼是會被拿來質疑的動作，一定要留痕：日後若有人問「誰把密碼改了」，
        # 這是唯一答得出來的地方
        record_action(
            session,
            actor="cli",
            action="auth.password_reset",
            object_type="user",
            object_id=str(user.id),
            detail={"username": user.username},
        )
        session.commit()
    print(f"已重設「{args.username}」的密碼。")
    return 0


def cmd_list_users(_: argparse.Namespace) -> int:
    with SessionLocal() as session:
        users = session.scalars(select(User).order_by(User.username)).all()
    if not users:
        print("還沒有任何帳號，用 create-user 建一個。")
        return 0
    for u in users:
        role = ROLE_NAMES.get(u.role, u.role)
        print(
            f"{u.username:20} {u.display_name:20} {u.email or '(未填 email)':28} "
            f"{role:8} {'啟用' if u.is_active else '停用'}"
            f"{' · 待改密碼' if u.must_change_password else ''}"
        )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Finance List 維運指令")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-db", help="建立／更新資料表").set_defaults(func=cmd_init_db)

    p = sub.add_parser("create-user", help="新增登入帳號")
    p.add_argument("username")
    p.add_argument("--display-name", default="")
    # 沒填也能建，但這個帳號就收不到重設密碼的連結 —— 補得越早越好
    p.add_argument("--email", default="")
    # 預設 admin：這個指令只在本機用，用途就是開出第一個管得動系統的帳號。
    # 之後的人請用網頁上的帳號管理開，Render 免費方案沒有 Shell
    p.add_argument("--role", default=ADMIN, choices=sorted(ROLE_PERMS))
    p.set_defaults(func=cmd_create_user)

    p = sub.add_parser("reset-password", help="重設既有帳號的密碼")
    p.add_argument("username")
    p.set_defaults(func=cmd_reset_password)

    sub.add_parser("list-users", help="列出帳號").set_defaults(func=cmd_list_users)

    sub.add_parser("info", help="顯示目前連的是哪個資料庫").set_defaults(func=cmd_info)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
