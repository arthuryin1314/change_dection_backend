import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import hmac
import os
import re
from urllib.parse import urlencode
from uuid import uuid4

import httpx


CODE_LENGTH = 6
CODE_PATTERN = re.compile(r"[0-9]{6}")
VALID_SECONDS = 300
RETRY_SECONDS = 60
_HOST = "dypnsapi.aliyuncs.com"
_ALGORITHM = "ACS3-HMAC-SHA256"
_HTTP_TIMEOUT = 10


class PnvsUnavailable(Exception):
    """The provider did not return a usable result."""


@dataclass(frozen=True, slots=True)
class PnvsTemplate:
    scheme: str
    sign: str
    template_code: str


class PnvsClient:
    def __init__(self, http: httpx.AsyncClient):
        self._http = http
        self._access_key_id = os.getenv("ALIBABA_CLOUD_ACCESS_KEY_ID", "").strip()
        self._access_key_secret = os.getenv("ALIBABA_CLOUD_ACCESS_KEY_SECRET", "").strip()
        self._security_token = os.getenv("ALIBABA_CLOUD_SECURITY_TOKEN", "").strip()

    @property
    def configured(self) -> bool:
        return bool(self._access_key_id and self._access_key_secret)

    async def send(self, phone: str, template: PnvsTemplate, request_id: str) -> str:
        model = await self._call("SendSmsVerifyCode", {
            "CountryCode": "86",
            "PhoneNumber": phone,
            "SchemeName": template.scheme,
            "SignName": template.sign,
            "TemplateCode": template.template_code,
            "TemplateParam": '{"code":"##code##","min":"5"}',
            "OutId": request_id,
            "CodeLength": str(CODE_LENGTH),
            "ValidTime": str(VALID_SECONDS),
            "CodeType": "1",
            "DuplicatePolicy": "1",
            "Interval": str(RETRY_SECONDS),
            "ReturnVerifyCode": "true",
            "AutoRetry": "0",
        })
        code = model.get("VerifyCode")
        if not isinstance(code, str) or not CODE_PATTERN.fullmatch(code):
            raise PnvsUnavailable
        return code

    async def verify(self, phone: str, scheme: str, request_id: str, code: str) -> bool:
        model = await self._call("CheckSmsVerifyCode", {
            "CountryCode": "86",
            "PhoneNumber": phone,
            "SchemeName": scheme,
            "OutId": request_id,
            "VerifyCode": code,
        })
        result = model.get("VerifyResult")
        if result not in ("PASS", "UNKNOWN"):
            raise PnvsUnavailable
        return result == "PASS"

    async def _call(self, action: str, parameters: dict[str, str]) -> dict[str, object]:
        # Alibaba Cloud RPC accepts form-encoded POST bodies for query parameters.
        body = urlencode(parameters).encode("ascii")
        body_hash = sha256(body).hexdigest()
        headers = {
            "content-type": "application/x-www-form-urlencoded",
            "host": _HOST,
            "x-acs-action": action,
            "x-acs-content-sha256": body_hash,
            "x-acs-date": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "x-acs-signature-nonce": uuid4().hex,
            "x-acs-version": "2017-05-25",
        }
        if self._security_token:
            headers["x-acs-security-token"] = self._security_token

        signed_headers = ";".join(sorted(headers))
        canonical_headers = "".join(f"{name}:{headers[name]}\n" for name in sorted(headers))
        canonical_request = "\n".join(("POST", "/", "", canonical_headers, signed_headers, body_hash))
        to_sign = f"{_ALGORITHM}\n{sha256(canonical_request.encode()).hexdigest()}"
        signature = hmac.digest(self._access_key_secret.encode(), to_sign.encode(), "sha256").hex()
        headers["authorization"] = (
            f"{_ALGORITHM} Credential={self._access_key_id},"
            f"SignedHeaders={signed_headers},Signature={signature}"
        )

        try:
            async with asyncio.timeout(_HTTP_TIMEOUT):
                response = await self._http.post(
                    f"https://{_HOST}/", content=body, headers=headers, follow_redirects=False,
                )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, TimeoutError, ValueError):
            # Provider errors and response bodies can contain the submitted data.
            raise PnvsUnavailable from None
        if not isinstance(payload, dict) or payload.get("Success") is not True or payload.get("Code") != "OK":
            raise PnvsUnavailable
        model = payload.get("Model")
        if not isinstance(model, dict):
            raise PnvsUnavailable
        return model
