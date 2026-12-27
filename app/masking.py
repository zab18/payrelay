import re

# Bangladeshi mobile numbers, e.g. 01712345678 -> 017****5678
_MSISDN = re.compile(r"(?<!\d)(01[3-9])(\d{4})(\d{4})(?!\d)")


def mask_msisdn(msisdn: str) -> str:
    if len(msisdn) < 8:
        return "*" * len(msisdn)
    return msisdn[:3] + "*" * (len(msisdn) - 7) + msisdn[-4:]


def mask_account(account: str) -> str:
    """Bank account numbers: only the last 4 digits are shown, e.g. ********1234."""
    return "*" * max(len(account) - 4, 4) + account[-4:]


def mask_text(text: str) -> str:
    """Mask every wallet number found inside free text (log lines, provider error bodies)."""
    return _MSISDN.sub(lambda m: f"{m.group(1)}****{m.group(3)}", text)
