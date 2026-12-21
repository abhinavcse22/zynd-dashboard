"""Research downloads are not subscriber lists. Never export contact addresses.

The current consent ledger is person-level and does not bind an opt-in to an
address or a Substack publication. Even a 'subscribed' flag is insufficient to
release an address. A separate verified subscriber integration is required.
"""
import re


EMAIL = re.compile(r'[A-Z0-9._%+\-]+(?:@|%40)[A-Z0-9.\-]+\.[A-Z]{2,}', re.I)


def research_value(value):
    if isinstance(value, str):
        return EMAIL.sub('[contact withheld]', value)
    if isinstance(value, dict):
        return {key: research_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [research_value(item) for item in value]
    return value


def research_rows(rows):
    return [{key: '' if re.search(r'email|e_mail|phone|mobile', str(key), re.I)
             else research_value(value) for key, value in row.items()} for row in rows]
