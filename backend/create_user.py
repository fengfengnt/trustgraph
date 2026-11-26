import argparse
import getpass
import re
import secrets

from psycopg.errors import ForeignKeyViolation, UniqueViolation

from auth import database, password_hash


def create_user(username, display_name, company, password):
    username = username.lower()
    if not re.fullmatch(r"[a-z0-9_.-]{1,64}", username):
        raise ValueError("用户名只允许 ASCII 字母、数字、点、下划线和连字符")
    if not 12 <= len(password) <= 128:
        raise ValueError("密码必须为 12 至 128 个字符")
    if not display_name.strip():
        raise ValueError("请输入账号显示名")
    salt = secrets.token_bytes(16)
    role = "company_admin" if company else "platform_admin"
    with database() as connection:
        connection.execute("""
            INSERT INTO app_users (username,display_name,role,company_id,password_salt,password_hash)
            VALUES (%s,%s,%s,%s,%s,%s)
        """, (username, display_name.strip(), role, company, salt, password_hash(password, salt)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="创建企业本体工作台管理员")
    parser.add_argument("username")
    parser.add_argument("display_name")
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--company")
    scope.add_argument("--platform-admin", action="store_true")
    args = parser.parse_args()
    password = getpass.getpass("密码：")
    if password != getpass.getpass("确认密码："):
        parser.error("两次输入的密码不一致")
    try:
        create_user(args.username, args.display_name, args.company, password)
    except ValueError as error:
        parser.error(str(error))
    except UniqueViolation:
        parser.error("该用户名已存在")
    except ForeignKeyViolation:
        parser.error("该公司不存在")
    print("账号已创建。")
