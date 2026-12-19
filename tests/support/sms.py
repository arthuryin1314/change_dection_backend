"""Fake SMS provider shared by account and SMS verification tests."""

import asyncio
from collections.abc import Awaitable, Callable
import hashlib
import hmac
from urllib.parse import parse_qs

import httpx


CODE = "062814"


class FakePnvs:
    def __init__(self):
        self.calls = []
        self.code = CODE
        self.send_replies: asyncio.Queue[Callable[[httpx.Request], Awaitable[httpx.Response]]] = asyncio.Queue()
        self.verify_replies: asyncio.Queue[Callable[[httpx.Request], Awaitable[httpx.Response]]] = asyncio.Queue()

    async def __call__(self, request):
        action = request.headers["x-acs-action"]
        body = await request.aread()
        form = parse_qs(body.decode(), strict_parsing=True)
        assert request.method == "POST"
        assert str(request.url) == "https://dypnsapi.aliyuncs.com/"
        assert not request.url.query
        assert request.headers["content-type"] == "application/x-www-form-urlencoded"
        payload_hash = hashlib.sha256(body).hexdigest()
        assert request.headers["x-acs-content-sha256"] == payload_hash
        # Verify the documented ACS3 signature against the actual request bytes and signed headers.
        authorization = request.headers["authorization"]
        assert authorization.startswith("ACS3-HMAC-SHA256 Credential=isolated-test-id,")
        signed, signature = authorization.split(",SignedHeaders=")[1].split(",Signature=")
        assert signed == (
            "content-type;host;x-acs-action;x-acs-content-sha256;x-acs-date;"
            "x-acs-signature-nonce;x-acs-version"
        )
        canonical_headers = "\n".join(f"{name}:{request.headers[name]}" for name in signed.split(";"))
        canonical = f"POST\n/\n\n{canonical_headers}\n\n{signed}\n{payload_hash}".encode()
        message = b"ACS3-HMAC-SHA256\n" + hashlib.sha256(canonical).hexdigest().encode()
        assert signature == hmac.new(b"isolated-test-secret", message, hashlib.sha256).hexdigest()
        self.calls.append((action, form))
        if action == "SendSmsVerifyCode":
            if not self.send_replies.empty():
                return await self.send_replies.get_nowait()(request)
            model = {"VerifyCode": self.code, "BizId": "send-1"}
        else:
            if not self.verify_replies.empty():
                return await self.verify_replies.get_nowait()(request)
            model = {"VerifyResult": "PASS" if form["VerifyCode"] == [self.code] else "UNKNOWN"}
        return httpx.Response(200, json={"Success": True, "Code": "OK", "Model": model})


def configure_fake_pnvs(monkeypatch):
    monkeypatch.setenv("ALIBABA_CLOUD_ACCESS_KEY_ID", "isolated-test-id")
    monkeypatch.setenv("ALIBABA_CLOUD_ACCESS_KEY_SECRET", "isolated-test-secret")
    monkeypatch.delenv("ALIBABA_CLOUD_SECURITY_TOKEN", raising=False)
    monkeypatch.setenv("SMS_VERIFICATION_HMAC_KEY", "42" * 32)
    for purpose in ("REGISTRATION", "BIND_PHONE", "CHANGE_PHONE", "PASSWORD_RESET"):
        monkeypatch.setenv(f"SMS_{purpose}_SCHEME", purpose.lower())
        monkeypatch.setenv(f"SMS_{purpose}_SIGN", "隔离签名")
        monkeypatch.setenv(f"SMS_{purpose}_TEMPLATE", f"TEST_{purpose}")
