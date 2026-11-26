import os
import re
import secrets
from hashlib import scrypt, sha256
from hmac import compare_digest

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from psycopg.rows import dict_row
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api")
COOKIE = "ontology_session"
SESSION_SECONDS = 8 * 60 * 60


def database():
    return psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row, connect_timeout=5)


def password_hash(password, salt):
    return scrypt(password.encode("utf-8"), salt=salt, n=2**16, r=8, p=2, maxmem=96 * 1024 * 1024)


def session_hash(request):
    token = request.cookies.get(COOKIE, "")
    if re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        return sha256(token.encode("ascii")).digest()
    return None


def current_user(request: Request):
    digest = session_hash(request)
    if digest:
        with database() as connection:
            user = connection.execute("""
                SELECT u.username, u.display_name AS "displayName", u.role, u.company_id AS "companyId"
                FROM app_sessions s JOIN app_users u ON s.username=u.username
                WHERE s.token_hash=%s AND s.expires_at>now()
            """, (digest,)).fetchone()
        if user:
            return user
    raise HTTPException(401, "请登录工作台")


def allowed_companies(user):
    sql = "SELECT id, name, role FROM companies"
    with database() as connection:
        if user["role"] == "platform_admin":
            return connection.execute(sql + " ORDER BY id").fetchall()
        return connection.execute(sql + " WHERE id=%s", (user["companyId"],)).fetchall()


def require_company(company: str, user=Depends(current_user)):
    if user["role"] == "company_admin":
        if user["companyId"] != company:
            raise HTTPException(403, "当前账号没有此公司的访问权限")
        return
    with database() as connection:
        if not connection.execute("SELECT 1 FROM companies WHERE id=%s", (company,)).fetchone():
            raise HTTPException(404, "公司不存在")


class Credentials(BaseModel):
    username: str = Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_.-]+$")
    password: str = Field(min_length=1, max_length=128)


@router.post("/login")
def login(credentials: Credentials, request: Request, response: Response):
    username = credentials.username.lower()
    user = None
    with database() as connection:
        record = connection.execute("""
            SELECT display_name, role, company_id, password_salt, password_hash, failed_attempts,
                   coalesce(failed_at > now() - interval '1 minute', false) AS recent
            FROM app_users WHERE username=%s FOR UPDATE
        """, (username,)).fetchone()
        if record and record["recent"] and record["failed_attempts"] >= 5:
            raise HTTPException(429, "登录失败次数过多，请一分钟后再试")
        digest = password_hash(credentials.password, record["password_salt"] if record else bytes(16))
        if record and compare_digest(digest, record["password_hash"]):
            token = secrets.token_urlsafe(32)
            connection.execute("DELETE FROM app_sessions WHERE expires_at<=now() OR token_hash=%s",
                               (session_hash(request),))
            connection.execute("""
                INSERT INTO app_sessions(token_hash,username,expires_at)
                VALUES (%s,%s,now() + %s * interval '1 second')
            """, (sha256(token.encode("ascii")).digest(), username, SESSION_SECONDS))
            connection.execute(
                "UPDATE app_users SET failed_attempts=0, failed_at=NULL WHERE username=%s", (username,)
            )
            user = {"username": username, "displayName": record["display_name"],
                    "role": record["role"], "companyId": record["company_id"]}
        elif record:
            failures = record["failed_attempts"] + 1 if record["recent"] else 1
            connection.execute(
                "UPDATE app_users SET failed_attempts=%s, failed_at=now() WHERE username=%s",
                (failures, username),
            )
    if user is None:
        raise HTTPException(401, "用户名或密码错误")
    response.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, httponly=True,
                        secure=request.url.scheme == "https", samesite="strict")
    return session(user)


@router.get("/session")
def session(user=Depends(current_user)):
    return {"user": user, "companies": allowed_companies(user)}


@router.post("/logout")
def logout(request: Request, response: Response):
    digest = session_hash(request)
    if digest:
        with database() as connection:
            connection.execute("DELETE FROM app_sessions WHERE token_hash=%s", (digest,))
    response.delete_cookie(COOKIE, httponly=True, secure=request.url.scheme == "https", samesite="strict")
    return {"ok": True}


@router.get("/companies")
def companies(user=Depends(current_user)):
    return allowed_companies(user)
