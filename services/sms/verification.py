from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
import hmac
from ipaddress import IPv4Address, IPv6Address, ip_address
import os
import re
from secrets import token_urlsafe
from uuid import uuid4

import httpx
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.requests import Request

from models.sms_verification import SmsSendCooldown, SmsVerification
from services.sms.pnvs import (
    CODE_PATTERN,
    RETRY_SECONDS,
    VALID_SECONDS,
    PnvsClient,
    PnvsTemplate,
    PnvsUnavailable,
)


_VALID_DURATION = timedelta(seconds=VALID_SECONDS)
_RESEND_DELAY = timedelta(seconds=RETRY_SECONDS)
_MAX_WRONG_ATTEMPTS = 5


class SmsPurpose(StrEnum):
    REGISTRATION = "registration"
    BIND_PHONE = "bind_phone"
    CHANGE_PHONE = "change_phone"
    PASSWORD_RESET = "password_reset"


class SmsFailure(StrEnum):
    WAIT = "wait"
    INCORRECT_CODE = "incorrect_code"
    REAPPLY = "reapply"
    UNAVAILABLE = "unavailable"


class SmsVerificationError(Exception):
    def __init__(self, reason: SmsFailure, *, retry_at: datetime | None = None):
        super().__init__(reason.value)
        self.reason = reason
        self.retry_at = retry_at


@dataclass(frozen=True, slots=True)
class SmsContext:
    """The target and current account binding already resolved by the business entry point."""

    purpose: SmsPurpose
    phone: str
    account_id: int | None = None
    binding_version: int | None = None

    def __post_init__(self) -> None:
        if not re.fullmatch(r"1[3-9][0-9]{9}", self.phone):
            raise ValueError("手机号格式不正确")
        if self.purpose == SmsPurpose.REGISTRATION:
            if self.account_id is not None or self.binding_version is not None:
                raise ValueError("注册验证码不接受既有绑定")
        elif self.is_placeholder and self.binding_version is None:
            # Public recovery requests still get a challenge and the same cooldown when no binding is verified.
            return
        elif self.account_id is None or self.binding_version is None:
            raise ValueError("该用途需要账号和当前号码绑定版本")

    @property
    def is_placeholder(self) -> bool:
        return self.purpose == SmsPurpose.PASSWORD_RESET and self.account_id is None


@dataclass(frozen=True, slots=True)
class SmsReceipt:
    request_id: str
    masked_phone: str
    sign: str
    retry_at: datetime
    expires_at: datetime


def source_from_request(request: Request) -> IPv4Address | IPv6Address:
    """Use the ASGI client address after the server's trusted-proxy handling."""
    client = request.client
    if client is None:
        raise ValueError("缺少请求来源")
    try:
        address = ip_address(client.host)
    except ValueError:
        raise ValueError("请求来源不是 IP 地址") from None
    if isinstance(address, IPv6Address):
        return address.ipv4_mapped or IPv6Address(address.packed)
    return address


class SmsVerificationService:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], http: httpx.AsyncClient):
        self._sessions = sessions
        self._provider = PnvsClient(http)
        key = os.getenv("SMS_VERIFICATION_HMAC_KEY", "")
        self._hmac_key = bytes.fromhex(key) if re.fullmatch(r"[a-fA-F0-9]{64}", key) else b""
        self._templates: dict[SmsPurpose, PnvsTemplate] = {}
        if not self._provider.configured or not self._hmac_key:
            return

        templates = {
            purpose: PnvsTemplate(
                scheme=os.getenv(f"SMS_{purpose.name}_SCHEME", "").strip(),
                sign=os.getenv(f"SMS_{purpose.name}_SIGN", "").strip(),
                template_code=os.getenv(f"SMS_{purpose.name}_TEMPLATE", "").strip(),
            )
            for purpose in SmsPurpose
        }
        scheme_counts = Counter(template.scheme for template in templates.values())
        self._templates = {
            purpose: template
            for purpose, template in templates.items()
            if 1 <= len(template.scheme) <= 20
            and template.sign
            and template.template_code
            and scheme_counts[template.scheme] == 1
        }

    def _template(self, purpose: SmsPurpose) -> PnvsTemplate:
        template = self._templates.get(purpose)
        if template is None:
            raise SmsVerificationError(SmsFailure.UNAVAILABLE)
        return template

    def _digest(self, label: str, value: str) -> str:
        return hmac.digest(self._hmac_key, f"{label}:{value}".encode(), "sha256").hex()

    async def send(self, context: SmsContext, *, source: IPv4Address | IPv6Address) -> SmsReceipt:
        template = self._template(context.purpose)
        phone_key = self._digest("phone", context.phone)
        source_key = self._digest("source", str(source))
        request_id = uuid4().hex
        async with self._sessions.begin() as db:
            now = await _database_now(db)
            # Claim both cooldowns in the same transaction, always in this order.
            blocked_until = now
            for scope_key in (phone_key, source_key):
                claim = insert(SmsSendCooldown).values(scope_key=scope_key, retry_at=now)
                granted = await db.scalar(claim.on_conflict_do_update(
                    index_elements=[SmsSendCooldown.scope_key],
                    set_={"retry_at": now},
                    where=SmsSendCooldown.retry_at <= now,
                ).returning(SmsSendCooldown.scope_key))
                if granted is None:
                    wait_until = await db.get_one(SmsSendCooldown, scope_key)
                    blocked_until = max(blocked_until, wait_until.retry_at)
            if blocked_until > now:
                raise SmsVerificationError(SmsFailure.WAIT, retry_at=blocked_until)

            fields = {
                "request_id": request_id,
                "account_id": context.account_id,
                "binding_version": context.binding_version,
                "scheme": template.scheme,
                "expires_at": func.clock_timestamp() + _VALID_DURATION,
                "status": "pending" if context.is_placeholder else "sending",
                "wrong_attempts": 0,
                "code_digest": None,
                "result_digest": None,
            }
            reservation = insert(SmsVerification).values(
                phone_key=phone_key, purpose=context.purpose, **fields,
            )
            # Reserve the generation before talking to PNVS. A timeout may still replace the cloud code.
            reserved = await db.execute(reservation.on_conflict_do_update(
                index_elements=[SmsVerification.phone_key, SmsVerification.purpose], set_=fields,
            ).returning(SmsVerification.expires_at))
            # A verifier can hold the challenge row until PNVS replies. Start timing after that wait.
            expires_at = reserved.scalar_one()
            retry_at = expires_at - _VALID_DURATION + _RESEND_DELAY
            await db.execute(update(SmsSendCooldown).where(
                SmsSendCooldown.scope_key.in_((phone_key, source_key)),
            ).values(retry_at=retry_at))

        receipt = SmsReceipt(
            request_id, f"{context.phone[:3]}****{context.phone[-4:]}", template.sign, retry_at, expires_at,
        )
        if context.is_placeholder:
            return receipt

        try:
            code = await self._provider.send(context.phone, template, request_id)
        except PnvsUnavailable:
            async with self._sessions.begin() as db:
                await db.execute(update(SmsVerification).where(
                    SmsVerification.phone_key == phone_key,
                    SmsVerification.purpose == context.purpose,
                    SmsVerification.request_id == request_id,
                ).values(status="invalid"))
            raise SmsVerificationError(SmsFailure.UNAVAILABLE, retry_at=retry_at) from None

        async with self._sessions.begin() as db:
            saved = await db.scalar(update(SmsVerification).where(
                SmsVerification.phone_key == phone_key,
                SmsVerification.purpose == context.purpose,
                SmsVerification.request_id == request_id,
                SmsVerification.status == "sending",
                SmsVerification.expires_at > func.clock_timestamp(),
            ).values(
                status="pending", code_digest=self._digest(f"code:{request_id}", code),
            ).returning(SmsVerification.request_id))
            if saved is None:
                raise SmsVerificationError(SmsFailure.REAPPLY)

        return receipt

    async def verify(self, context: SmsContext, request_id: str, code: str) -> str:
        template = self._template(context.purpose)
        async with self._sessions.begin() as db:
            challenge = await self._locked_live_request(db, context, request_id, template)
            if challenge.status == "sending":
                retry_at = challenge.expires_at - _VALID_DURATION + _RESEND_DELAY
                if await _database_now(db) < retry_at:
                    raise SmsVerificationError(SmsFailure.WAIT, retry_at=retry_at)
            if challenge.status != "pending":
                raise SmsVerificationError(SmsFailure.REAPPLY)
            if CODE_PATTERN.fullmatch(code) and challenge.code_digest is not None:
                # Always call PNVS for well-formed inputs. The digest alone is not proof of verification.
                try:
                    passed = await self._provider.verify(context.phone, challenge.scheme, request_id, code)
                except PnvsUnavailable:
                    raise SmsVerificationError(SmsFailure.UNAVAILABLE) from None
                if await _database_now(db) >= challenge.expires_at:
                    raise SmsVerificationError(SmsFailure.REAPPLY)
                matches = hmac.compare_digest(challenge.code_digest, self._digest(f"code:{request_id}", code))
                if passed and matches:
                    result = token_urlsafe(32)
                    challenge.status = "verified"
                    challenge.code_digest = None
                    challenge.result_digest = self._digest(f"result:{request_id}", result)
                    return result

            challenge.wrong_attempts += 1
            exhausted = challenge.wrong_attempts >= _MAX_WRONG_ATTEMPTS
            if exhausted:
                challenge.status = "invalid"
                challenge.code_digest = None
        # The failure count has to commit before returning an incorrect-code error.
        raise SmsVerificationError(SmsFailure.REAPPLY if exhausted else SmsFailure.INCORRECT_CODE)

    async def consume(self, context: SmsContext, request_id: str, result: str) -> None:
        """Commit consumption in its own transaction before starting the business write."""
        template = self._template(context.purpose)
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", result):
            raise SmsVerificationError(SmsFailure.REAPPLY)
        async with self._sessions.begin() as db:
            challenge = await self._locked_live_request(db, context, request_id, template)
            if (
                challenge.status != "verified"
                or challenge.result_digest is None
                or not hmac.compare_digest(challenge.result_digest, self._digest(f"result:{request_id}", result))
            ):
                raise SmsVerificationError(SmsFailure.REAPPLY)
            challenge.status = "consumed"
            challenge.result_digest = None

    async def lock_consumed_request(self, db: AsyncSession, context: SmsContext, request_id: str) -> None:
        """Fence business writes against resends without using the original code expiry."""
        challenge = await self._locked_request(db, context, request_id)
        if challenge.status != "consumed":
            raise SmsVerificationError(SmsFailure.REAPPLY)

    async def _locked_live_request(
        self, db: AsyncSession, context: SmsContext, request_id: str, template: PnvsTemplate,
    ) -> SmsVerification:
        challenge = await self._locked_request(db, context, request_id)
        if challenge.scheme != template.scheme or challenge.expires_at <= await _database_now(db):
            raise SmsVerificationError(SmsFailure.REAPPLY)
        return challenge

    async def _locked_request(self, db: AsyncSession, context: SmsContext, request_id: str) -> SmsVerification:
        challenge = await db.scalar(select(SmsVerification).where(
            SmsVerification.phone_key == self._digest("phone", context.phone),
            SmsVerification.purpose == context.purpose,
        ).with_for_update())
        if (
            challenge is None
            or challenge.request_id != request_id
            or challenge.account_id != context.account_id
            or challenge.binding_version != context.binding_version
        ):
            raise SmsVerificationError(SmsFailure.REAPPLY)
        return challenge


async def _database_now(db: AsyncSession) -> datetime:
    result = await db.execute(select(func.clock_timestamp()))
    return result.scalar_one()
