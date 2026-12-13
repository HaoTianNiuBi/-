"""Confirmed opportunity conditions and their source references."""

import hashlib
import hmac
import json
import secrets
from datetime import datetime, timedelta, timezone


CHINA_TIME = timezone(timedelta(hours=8))
LABELS = {
    'online_only': '只看线上', 'onsite_only': '只看线下',
    'weekend_only': '只看周末', 'weekday_only': '只看工作日',
}
SCHEMA = '''
CREATE TABLE IF NOT EXISTS opportunity_conditions(
    owner TEXT NOT NULL,bid TEXT NOT NULL,id TEXT NOT NULL,kind TEXT NOT NULL,value TEXT NOT NULL,
    source TEXT NOT NULL,quote_start INTEGER NOT NULL,quote_end INTEGER NOT NULL,
    effective_from TEXT NOT NULL,effective_until TEXT,superseded_from TEXT,confirmed INTEGER NOT NULL,
    PRIMARY KEY(owner,bid,id),FOREIGN KEY(owner,source) REFERENCES messages(owner,id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS opportunity_condition_source ON opportunity_conditions(owner,source);
'''

# One pending client confirmation can be verified without storing its contents.
_candidate_key = secrets.token_bytes(32)


def source_day(stamp):
    return datetime.fromtimestamp(stamp / 1000, CHINA_TIME).date()


def sources(c, who, bid, source_id=None):
    params = (who, bid)
    clause = ''
    if source_id is not None:
        clause = 'AND m.id=?'
        params += (source_id,)
    return c.execute(f'''SELECT m.id,m.cid,m.text,m.created FROM messages m
        LEFT JOIN turns t ON t.owner=m.owner AND t.id=m.id
        WHERE m.owner=? AND m.bid=? {clause}
        AND json_extract(t.result,'$.extraction') IS NOT 'search_only'
        AND NOT EXISTS (SELECT 1 FROM deleted_conversations d WHERE d.owner=m.owner AND d.cid=m.cid)
        AND NOT EXISTS (SELECT 1 FROM blocked_memory_sources b WHERE b.owner=m.owner AND b.source=m.id)
        AND NOT EXISTS (SELECT 1 FROM memories r WHERE r.owner=m.owner AND r.source=m.id
            AND (r.version>1 OR r.status IN ('rejected','superseded')))
        ORDER BY m.created DESC,m.rowid DESC''', params)


def records(c, who, bid):
    return c.execute('''SELECT r.*,m.text,m.cid,m.created AS source_created FROM opportunity_conditions r
        JOIN messages m ON m.owner=r.owner AND m.id=r.source AND m.bid=r.bid
        WHERE r.owner=? AND r.bid=? ORDER BY r.confirmed,r.id''', (who, bid)).fetchall()


def present(row):
    return {
        'id': row['id'], 'kind': row['kind'], 'value': row['value'], 'label': LABELS[row['value']],
        'quote': row['text'][row['quote_start']:row['quote_end']],
        'sourceId': row['source'], 'conversation': row['cid'],
        'date': source_day(row['source_created']).isoformat(),
        'confirmedAt': datetime.fromtimestamp(row['confirmed'] / 1000, CHINA_TIME).isoformat(),
        'effectiveFrom': row['effective_from'], 'effectiveUntil': row['effective_until'],
        'supersededFrom': row['superseded_from'],
    }


def _sign(scope, candidate, expires):
    message = json.dumps([scope, candidate, expires], ensure_ascii=False, sort_keys=True)
    return hmac.new(_candidate_key, message.encode(), hashlib.sha256).hexdigest()


def issue(scope, candidate, stamp):
    expires = stamp + 20 * 60 * 1000
    return f'{expires}.{_sign(scope, candidate, expires)}'


def verify(scope, candidate, token, stamp):
    expiry, _, signature = token.partition('.')
    if not expiry.isascii() or not expiry.isdecimal() or len(expiry) > 15:
        return False
    if int(expiry) < stamp or len(signature) != 64 or not signature.isascii():
        return False
    return hmac.compare_digest(signature, _sign(scope, candidate, int(expiry)))
