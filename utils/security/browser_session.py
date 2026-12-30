from secrets import token_urlsafe

from starlette.responses import Response


BROWSER_COOKIE = "auth_browser_session"


def rotate_browser_session(response: Response, *, secure: bool) -> None:
    response.set_cookie(BROWSER_COOKIE, token_urlsafe(32), path="/api",
                        httponly=True, samesite="strict", secure=secure)
