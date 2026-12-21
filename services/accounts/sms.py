from ipaddress import IPv4Address, IPv6Address

from models.users import User
from services.accounts.errors import AccountError, AccountFailure
from services.sms.verification import SmsContext, SmsFailure, SmsPurpose, SmsReceipt, SmsVerificationError, SmsVerificationService


def sms_context(purpose: SmsPurpose, phone: str, user: User | None = None) -> SmsContext:
    try:
        if user is None:
            return SmsContext(purpose, phone)
        return SmsContext(purpose, phone, user.id, user.phone_binding_version)
    except ValueError:
        raise AccountError(AccountFailure.INVALID_PHONE) from None


async def send_sms(
    sms: SmsVerificationService, context: SmsContext, source: IPv4Address | IPv6Address | None,
) -> SmsReceipt:
    if source is None:
        raise SmsVerificationError(SmsFailure.UNAVAILABLE)
    return await sms.send(context, source=source)
