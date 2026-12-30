from secrets import token_urlsafe

from starlette.responses import Response


BROWSER_COOKIE = "vector_download_session"


def set_browser_session(response: Response, secure: bool, session: str | None = None) -> None:
    response.set_cookie(BROWSER_COOKIE, session or token_urlsafe(32), path="/api",
                        httponly=True, samesite="strict", secure=secure)
