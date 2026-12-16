import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
import hashlib
import hmac
import os
from pathlib import Path
from typing import NoReturn
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import insert, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.schema import CreateSchema, DropSchema
from starlette.requests import Request
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from models.users import User
from services.sms_verification import (
    SmsContext,
    SmsFailure,
    SmsPurpose,
    SmsVerificationError,
    SmsVerificationService,
    source_from_request,
)


pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="需要隔离 PostgreSQL",
)

PHONE = "13900000901"
CODE = "062814"
SOURCE = "192.0.2.10"


def request_from(host):
    return Request({
        "type": "http",
        "client": (host, 12345),
        "headers": [(b"x-forwarded-for", b"203.0.113.1")],
    })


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


@pytest.fixture
def sms_database(request, monkeypatch):
    from models.Base import Base
    from models.sms_verification import SmsSendCooldown, SmsVerification

    configure_fake_pnvs(monkeypatch)
    schema = "sms_verification_" + uuid4().hex
    engine_options = {
        "poolclass": NullPool,
        "connect_args": {"server_settings": {"search_path": schema}},
    }
    first = create_async_engine(os.environ["DATABASE_URL"], **engine_options)
    second = create_async_engine(os.environ["DATABASE_URL"], **engine_options)

    async def prepare():
        async with first.begin() as connection:
            await connection.execute(CreateSchema(schema))
            await connection.run_sync(
                Base.metadata.create_all, tables=[Base.metadata.tables[User.__tablename__]], checkfirst=False,
            )
        if getattr(request, "param", "orm") == "migration":
            # An existing schema has no SMS tables. Exercise the shipped upgrade DDL.
            migration = Path(__file__).resolve().parents[1] / "migrations/017_sms_verification.sql"
            async with first.connect() as connection:
                driver = (await connection.get_raw_connection()).driver_connection
                assert driver is not None
                await driver.execute(migration.read_text(encoding="utf-8"))
        else:
            async with first.begin() as connection:
                await connection.run_sync(
                    Base.metadata.create_all,
                    tables=[
                        Base.metadata.tables[model.__tablename__]
                        for model in (SmsSendCooldown, SmsVerification)
                    ],
                    checkfirst=False,
                )

    async def cleanup():
        try:
            async with first.begin() as connection:
                await connection.execute(DropSchema(schema, cascade=True, if_exists=True))
        finally:
            await first.dispose()
            await second.dispose()

    try:
        asyncio.run(prepare())
        yield async_sessionmaker(first), async_sessionmaker(second)
    finally:
        asyncio.run(cleanup())


@pytest.mark.parametrize("sms_database", ["orm", "migration"], indirect=True)
def test_another_instance_verifies_and_consumes_a_sent_code(sms_database):
    async def run():
        pnvs = FakePnvs()
        async with httpx.AsyncClient(transport=httpx.MockTransport(pnvs)) as http:
            first, second = (SmsVerificationService(sessions, http) for sessions in sms_database)
            context = SmsContext(SmsPurpose.REGISTRATION, PHONE)
            sent = await first.send(context, source=source_from_request(request_from(SOURCE)))
            assert sent.masked_phone == "139****0901"
            assert sent.sign == "隔离签名"
            assert (sent.expires_at - sent.retry_at).total_seconds() == 240
            assert CODE not in repr(sent)
            with pytest.raises(SmsVerificationError, match="reapply"):
                await second.verify(replace(context, phone="13900000902"), sent.request_id, CODE)
            reset = SmsContext(SmsPurpose.PASSWORD_RESET, PHONE, account_id=10, binding_version=1)
            with pytest.raises(SmsVerificationError, match="reapply"):
                await second.verify(reset, sent.request_id, CODE)
            result = await second.verify(context, sent.request_id, CODE)
            for unrelated in (reset, replace(context, phone="13900000902")):
                with pytest.raises(SmsVerificationError, match="reapply"):
                    await second.consume(unrelated, sent.request_id, result)
            with pytest.raises(SmsVerificationError, match="reapply"):
                await second.consume(context, uuid4().hex, result)
            await first.consume(context, sent.request_id, result)
        assert pnvs.calls[0][1]["SchemeName"] == ["registration"]
        assert pnvs.calls[1][1]["SchemeName"] == ["registration"]
        assert pnvs.calls[0][1]["ValidTime"] == ["300"]
        assert pnvs.calls[0][1]["Interval"] == ["60"]
        assert pnvs.calls[0][1]["CodeLength"] == ["6"]
        assert pnvs.calls[0][1]["CodeType"] == ["1"]
        assert pnvs.calls[0][1]["DuplicatePolicy"] == ["1"]
        assert pnvs.calls[0][1]["ReturnVerifyCode"] == ["true"]
        assert pnvs.calls[0][1]["SignName"] == ["隔离签名"]
        assert pnvs.calls[0][1]["TemplateCode"] == ["TEST_REGISTRATION"]

    asyncio.run(run())


def test_reported_retry_time_covers_both_phone_and_source_cooldowns(sms_database):
    async def run():
        pnvs = FakePnvs()
        async with httpx.AsyncClient(transport=httpx.MockTransport(pnvs)) as http:
            service = SmsVerificationService(sms_database[0], http)
            source_a = source_from_request(request_from(SOURCE))
            source_b = source_from_request(request_from("192.0.2.20"))
            context_a = SmsContext(SmsPurpose.REGISTRATION, PHONE)
            context_b = SmsContext(SmsPurpose.REGISTRATION, "13900000902")
            await service.send(context_a, source=source_a)
            async with sms_database[1].begin() as db:
                await db.execute(text("UPDATE sms_send_cooldowns SET retry_at = retry_at - interval '30 seconds'"))
            second = await service.send(context_b, source=source_b)
            with pytest.raises(SmsVerificationError) as rejected:
                await service.send(context_a, source=source_b)
            assert rejected.value.reason is SmsFailure.WAIT
            assert rejected.value.retry_at == second.retry_at
            assert len(pnvs.calls) == 2

    asyncio.run(run())


async def _allow_resends(sessions):
    async with sessions.begin() as db:
        await db.execute(text("UPDATE sms_send_cooldowns SET retry_at = clock_timestamp() - interval '1 second'"))


@pytest.mark.parametrize("shared_scope", ["phone", "source"])
def test_two_connections_compete_for_one_send_and_keep_cooldown_after_restart(sms_database, shared_scope):
    async def run():
        pnvs = FakePnvs()
        async with httpx.AsyncClient(transport=httpx.MockTransport(pnvs)) as http:
            first, second = (SmsVerificationService(sessions, http) for sessions in sms_database)
            context_a = SmsContext(SmsPurpose.REGISTRATION, PHONE)
            if shared_scope == "phone":
                context_b = SmsContext(SmsPurpose.BIND_PHONE, PHONE, account_id=10, binding_version=1)
                source_b = source_from_request(request_from("192.0.2.20"))
            else:
                context_b = SmsContext(SmsPurpose.REGISTRATION, "13900000902")
                spoofed = request_from(SOURCE)
                spoofed.scope["headers"] = [(b"x-forwarded-for", b"203.0.113.2")]
                source_b = source_from_request(spoofed)

            results = await asyncio.gather(
                first.send(context_a, source=source_from_request(request_from(SOURCE))),
                second.send(context_b, source=source_b),
                return_exceptions=True,
            )
            denied, = [result for result in results if isinstance(result, SmsVerificationError)]
            assert denied.reason is SmsFailure.WAIT
            assert len(pnvs.calls) == 1

            restarted = SmsVerificationService(sms_database[1], http)
            with pytest.raises(SmsVerificationError, match="wait") as rejected:
                await restarted.send(context_b, source=source_b)
            assert rejected.value.retry_at == denied.retry_at
            assert len(pnvs.calls) == 1

    asyncio.run(run())


@pytest.mark.parametrize("trusted", [False, True])
def test_source_is_resolved_by_server_trusted_proxy_policy(trusted):
    async def run():
        async def read_source(scope, receive, send):
            received.append(str(source_from_request(Request(scope))))

        async def unexpected_io(*args: object) -> NoReturn:
            raise AssertionError("测试仅检查 ASGI 的请求来源")

        received: list[str] = []
        server = ProxyHeadersMiddleware(read_source, trusted_hosts=["192.0.2.10"] if trusted else [])
        await server(request_from(SOURCE).scope, unexpected_io, unexpected_io)
        assert received == ["203.0.113.1" if trusted else SOURCE]

    asyncio.run(run())


def test_verification_and_consumption_allow_one_winner_even_when_business_write_rolls_back(sms_database):
    class WriteFailed(Exception):
        pass

    async def run():
        pnvs = FakePnvs()
        context = SmsContext(SmsPurpose.REGISTRATION, PHONE)
        peer = source_from_request(request_from(SOURCE))
        async with httpx.AsyncClient(transport=httpx.MockTransport(pnvs)) as http:
            first, second = (SmsVerificationService(sessions, http) for sessions in sms_database)
            sent = await first.send(context, source=peer)
            verified = await asyncio.gather(
                first.verify(context, sent.request_id, CODE),
                second.verify(context, sent.request_id, CODE),
                return_exceptions=True,
            )
            proof, = [value for value in verified if isinstance(value, str)]
            denied, = [value for value in verified if isinstance(value, SmsVerificationError)]
            assert denied.reason is SmsFailure.REAPPLY
            assert [action for action, _ in pnvs.calls] == ["SendSmsVerifyCode", "CheckSmsVerifyCode"]

            with pytest.raises(SmsVerificationError, match="reapply"):
                await second.consume(context, sent.request_id, "A" * 43)

            async def write_then_fail(service, sessions):
                await service.consume(context, sent.request_id, proof)
                async with sessions.begin() as db:
                    await db.execute(insert(User).values(username="isolated", phone=PHONE, password="test"))
                    raise WriteFailed

            writes = await asyncio.gather(
                write_then_fail(first, sms_database[0]),
                write_then_fail(second, sms_database[1]),
                return_exceptions=True,
            )
            assert sum(isinstance(item, WriteFailed) for item in writes) == 1
            assert sum(isinstance(item, SmsVerificationError) for item in writes) == 1
            assert str(next(item for item in writes if isinstance(item, SmsVerificationError))) == "reapply"

            restarted = SmsVerificationService(sms_database[0], http)
            with pytest.raises(SmsVerificationError, match="reapply"):
                await restarted.consume(context, sent.request_id, proof)
            await _allow_resends(sms_database[1])
            pnvs.code = "194728"
            resent = await second.send(context, source=peer)
            new_proof = await restarted.verify(context, resent.request_id, pnvs.code)
            await second.consume(context, resent.request_id, new_proof)
            # A clean retry can write the same account. The rolled-back attempt left no row behind.
            async with sms_database[1].begin() as db:
                await db.execute(insert(User).values(username="isolated", phone=PHONE, password="test"))

    asyncio.run(run())


@pytest.mark.parametrize("purpose", [SmsPurpose.BIND_PHONE, SmsPurpose.CHANGE_PHONE, SmsPurpose.PASSWORD_RESET])
@pytest.mark.parametrize("already_verified", [False, True], ids=["code", "proof"])
def test_a1_cannot_be_reused_in_a3_even_when_the_number_is_the_same(sms_database, purpose, already_verified):
    async def run():
        pnvs = FakePnvs()
        peer = source_from_request(request_from(SOURCE))
        sessions = sms_database[1]
        async with sessions.begin() as db:
            sample = await db.execute(insert(User).values(
                username="isolated", phone=PHONE, password="test",
            ).returning(User.id))
            user_id = sample.scalar_one()
        target = "13900000903" if purpose is SmsPurpose.CHANGE_PHONE else PHONE

        async def context_on_connection():
            async with sessions() as db:
                account_id, version = (await db.execute(select(
                    User.id, User.phone_binding_version,
                ).where(User.id == user_id))).one()
            return SmsContext(purpose, target, account_id=account_id, binding_version=version)

        async with httpx.AsyncClient(transport=httpx.MockTransport(pnvs)) as http:
            first, second = (SmsVerificationService(factory, http) for factory in sms_database)
            a1 = await context_on_connection()
            sent = await first.send(a1, source=peer)
            unrelated = replace(a1, account_id=user_id + 1)
            with pytest.raises(SmsVerificationError, match="reapply"):
                await second.verify(unrelated, sent.request_id, CODE)
            if already_verified:
                proof = await first.verify(a1, sent.request_id, CODE)
                with pytest.raises(SmsVerificationError, match="reapply"):
                    await second.consume(unrelated, sent.request_id, proof)
            for number in ("13900000902", PHONE):
                async with sessions.begin() as db:
                    await db.execute(update(User).where(User.id == user_id).values(phone=number))
            a3 = await context_on_connection()
            assert a1.binding_version == 1 and a3.binding_version == 3
            assert a1.phone == a3.phone
            before = len(pnvs.calls)
            with pytest.raises(SmsVerificationError, match="reapply"):
                if already_verified:
                    await second.consume(a3, sent.request_id, proof)
                else:
                    await second.verify(a3, sent.request_id, CODE)
            assert len(pnvs.calls) == before
            assert pnvs.calls[0][1]["SchemeName"] == [purpose.value]
            assert pnvs.calls[0][1]["PhoneNumber"] == [target]
            if already_verified:
                assert pnvs.calls[1][1]["SchemeName"] == [purpose.value]
            if purpose is SmsPurpose.CHANGE_PHONE:
                with pytest.raises(SmsVerificationError, match="reapply"):
                    if already_verified:
                        await second.consume(replace(a1, phone=PHONE), sent.request_id, proof)
                    else:
                        await second.verify(replace(a1, phone=PHONE), sent.request_id, CODE)

    asyncio.run(run())


def test_wrong_codes_accumulate_across_instances_and_expiry_requires_a_new_request(sms_database):
    async def run():
        pnvs = FakePnvs()
        context = SmsContext(SmsPurpose.REGISTRATION, PHONE)
        peer = source_from_request(request_from(SOURCE))
        async with httpx.AsyncClient(transport=httpx.MockTransport(pnvs)) as http:
            services = [SmsVerificationService(sessions, http) for sessions in sms_database]
            issued = await services[0].send(context, source=peer)
            guesses = ("072814", "０１２３４５", "12345", "072814", "abc123")
            for index, guess in enumerate(guesses):
                reason = "incorrect_code" if index < 4 else "reapply"
                with pytest.raises(SmsVerificationError, match=reason):
                    await services[index % 2].verify(context, issued.request_id, guess)
            restarted = SmsVerificationService(sms_database[1], http)
            with pytest.raises(SmsVerificationError, match="reapply"):
                await restarted.verify(context, issued.request_id, CODE)
            assert len(pnvs.calls) == 3

            await _allow_resends(sms_database[1])
            pnvs.code = "194788"
            resent = await restarted.send(context, source=peer)
            async with sms_database[1].begin() as db:
                await db.execute(text("UPDATE sms_verifications SET expires_at = clock_timestamp() - interval '1 second'"))
            with pytest.raises(SmsVerificationError, match="reapply"):
                await services[0].verify(context, resent.request_id, pnvs.code)
            assert len(pnvs.calls) == 4

    asyncio.run(run())


def _provider_reply(model):
    return httpx.Response(200, json={"Success": True, "Code": "OK", "Model": model})


def test_delayed_send_cannot_revive_a_replaced_request_or_code(sms_database):
    async def run():
        pnvs = FakePnvs()
        context = SmsContext(SmsPurpose.REGISTRATION, PHONE)
        peer = source_from_request(request_from(SOURCE))
        provider_received = asyncio.Event()
        release_response = asyncio.Event()

        async def delayed(_request):
            provider_received.set()
            await release_response.wait()
            return _provider_reply({"VerifyCode": CODE, "BizId": "old-send"})

        async def misleading_pass(_request):
            return _provider_reply({"VerifyResult": "PASS"})

        pnvs.send_replies.put_nowait(delayed)
        async with httpx.AsyncClient(transport=httpx.MockTransport(pnvs)) as http:
            first, second = (SmsVerificationService(sessions, http) for sessions in sms_database)
            late_send = asyncio.create_task(first.send(context, source=peer))
            await provider_received.wait()
            old_id, = pnvs.calls[0][1]["OutId"]
            with pytest.raises(SmsVerificationError, match="wait"):
                await second.verify(context, old_id, CODE)

            await _allow_resends(sms_database[1])
            pnvs.code = "135910"
            newest = await second.send(context, source=peer)
            release_response.set()
            with pytest.raises(SmsVerificationError, match="reapply"):
                await late_send
            with pytest.raises(SmsVerificationError, match="reapply"):
                await second.verify(context, old_id, CODE)

            pnvs.verify_replies.put_nowait(misleading_pass)
            with pytest.raises(SmsVerificationError, match="incorrect_code"):
                await first.verify(context, newest.request_id, CODE)
            proof = await first.verify(context, newest.request_id, pnvs.code)
            await _allow_resends(sms_database[1])
            pnvs.code = "458009"
            third = await second.send(context, source=peer)
            with pytest.raises(SmsVerificationError, match="reapply"):
                await first.consume(context, newest.request_id, proof)
            third_proof = await first.verify(context, third.request_id, pnvs.code)
            await second.consume(context, third.request_id, third_proof)

    asyncio.run(asyncio.wait_for(run(), timeout=15))


@pytest.mark.parametrize("failure", ["rejected", "timeout", "incomplete", "unexpected_result"])
def test_provider_failure_cannot_send_or_verify_and_keeps_recovery_available(sms_database, failure, caplog):
    def broken_reply(valid_model):
        async def reply(request):
            if failure == "rejected":
                return httpx.Response(200, json={
                    "Success": False, "Code": "OK", "Model": valid_model,
                })
            if failure == "timeout":
                raise httpx.ReadTimeout(f"raw-provider-error:{CODE}", request=request)
            if failure == "incomplete":
                return _provider_reply({})
            return _provider_reply({"VerifyCode": "malformed", "VerifyResult": "PENDING"})

        return reply

    async def run():
        pnvs = FakePnvs()
        context = SmsContext(SmsPurpose.REGISTRATION, PHONE)
        peer = source_from_request(request_from(SOURCE))
        pnvs.send_replies.put_nowait(broken_reply({"VerifyCode": CODE}))
        async with httpx.AsyncClient(transport=httpx.MockTransport(pnvs)) as http:
            first, second = (SmsVerificationService(sessions, http) for sessions in sms_database)
            with pytest.raises(SmsVerificationError, match="unavailable") as failed_send:
                await first.send(context, source=peer)
            failed_id, = pnvs.calls[0][1]["OutId"]
            with pytest.raises(SmsVerificationError, match="reapply"):
                await second.verify(context, failed_id, CODE)
            with pytest.raises(SmsVerificationError, match="wait") as cooldown:
                await second.send(context, source=peer)
            assert failed_send.value.retry_at == cooldown.value.retry_at

            await _allow_resends(sms_database[1])
            sent = await second.send(context, source=peer)
            pnvs.verify_replies.put_nowait(broken_reply({"VerifyResult": "PASS"}))
            with pytest.raises(SmsVerificationError, match="unavailable"):
                await first.verify(context, sent.request_id, CODE)
            proof = await first.verify(context, sent.request_id, CODE)
            await second.consume(context, sent.request_id, proof)

    asyncio.run(run())
    assert CODE not in caplog.text


def test_missing_provider_configuration_fails_closed_and_signature_follows_deployment(sms_database, monkeypatch):
    async def run():
        pnvs = FakePnvs()
        context = SmsContext(SmsPurpose.REGISTRATION, PHONE)
        peer = source_from_request(request_from(SOURCE))
        async with httpx.AsyncClient(transport=httpx.MockTransport(pnvs)) as http:
            def service():
                return SmsVerificationService(sms_database[0], http)

            with monkeypatch.context() as bad:
                bad.delenv("ALIBABA_CLOUD_ACCESS_KEY_SECRET")
                with pytest.raises(SmsVerificationError, match="unavailable"):
                    await service().send(context, source=peer)
            with monkeypatch.context() as bad:
                bad.setenv("SMS_PASSWORD_RESET_SCHEME", "registration")
                with pytest.raises(SmsVerificationError, match="unavailable"):
                    await service().send(context, source=peer)
            with monkeypatch.context() as bad:
                bad.delenv("SMS_VERIFICATION_HMAC_KEY")
                with pytest.raises(SmsVerificationError, match="unavailable"):
                    await service().send(context, source=peer)
            assert not pnvs.calls

            monkeypatch.setenv("SMS_REGISTRATION_SIGN", "交付签名")
            sent = await service().send(context, source=peer)
            assert sent.sign == "交付签名"
            assert pnvs.calls[0][1]["SignName"] == ["交付签名"]

            async def unknown_result(_request):
                return _provider_reply({"VerifyResult": "UNKNOWN"})

            pnvs.verify_replies.put_nowait(unknown_result)
            with pytest.raises(SmsVerificationError, match="incorrect_code"):
                await service().verify(context, sent.request_id, CODE)
            proof = await service().verify(context, sent.request_id, CODE)
            await service().consume(context, sent.request_id, proof)

    asyncio.run(run())
