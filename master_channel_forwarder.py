import asyncio
from contextlib import nullcontext
import hashlib
import json
import mimetypes
import os
import tempfile
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

CHANNELS = {
    'MarketSummary': 'خلاصه بازار', 'rahavard365': 'ره‌آورد ۳۶۵',
    'rasadkhoneh': 'رصدخونه', 'parsistahlil': 'پارسیس تحلیل',
    'pouyanbrokerage': 'پویان کارگزاری', 'dndir': 'دی ان دی',
    'trade_fundd': 'ترید فاند', 'donya_e_eqtesad': 'دنیای اقتصاد',
    'shirazneowave': 'شیراز نئوویو', 'pishrobroker': 'پیشرو بروکر',
    'DataTechnical': 'Data Technical', 'MomeniMohsen': 'محسن مومنی',
    'MetaWave': 'متا ویو', 'NoavaranAmin': 'نوآوران امین',
    'ebi_hajiahmadi_Official': 'ابی حاجی احمدی', 'StockArk': 'StockArk',
    'OptionBaaz': 'OptionBaaz', 'AgahMoshaver': 'آگاه مشاور',
    'betasahm1': 'بتاسهم', 'NAVSTOCK': 'NAVSTOCK',
}
PROFILE = 'navidkhodaei.official'
STATE = Path('channels_state.json')
LIMIT = 50_000_000
TZ = ZoneInfo('Asia/Tehran')


def save(state):
    tmp = STATE.with_suffix('.tmp')
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf8')
    tmp.replace(STATE)


def destinations():
    result = {}
    for name, prefix, url in [('telegram', '', 'https://api.telegram.org/bot'),
                              ('bale', 'BALE_', 'https://tapi.bale.ai/bot')]:
        token = os.getenv(prefix + 'BOT_TOKEN', '').strip()
        chat = os.getenv(prefix + 'CHANNEL_ID', '').strip()
        if bool(token) != bool(chat):
            raise ValueError('Incomplete destination: ' + name)
        if token:
            result[name + ':' + chat] = (url + token, chat)
    if not result:
        raise ValueError('No destination configured')
    return result


def fingerprint(text, path):
    if path:
        with path.open('rb') as f:
            return 'file:' + hashlib.file_digest(f, 'sha256').hexdigest()
    norm = unicodedata.normalize('NFKC', text).translate(str.maketrans({'ي':'ی','ك':'ک','\u200c':' '}))
    return 'text:' + hashlib.sha256(' '.join(norm.casefold().split()).encode()).hexdigest()


def deliver(state, targets, text, source, path=None, kind=None):
    key = fingerprint(text, path)
    if path and path.stat().st_size > LIMIT:
        raise ValueError('Attachment exceeds upload limit')
    # Bot APIs have no idempotency key. Reserve before POST, never retry an ambiguous upload blindly.
    for target, (endpoint, chat) in targets.items():
        ledger = state.setdefault('receipts', {}).setdefault(target, {})
        if ledger.get(key) == 'sent':
            continue
        if key in ledger:
            raise RuntimeError(f'Unconfirmed delivery: {target} {key}')
        suffix = '\n\n📎 ' + source
        n = (1024 if path else 4096) - len(suffix.encode('utf-16-le')) // 2
        body = text.encode('utf-16-le')[:2*n].decode('utf-16-le', 'ignore') + suffix
        ledger[key] = 'pending'
        save(state)
        method = 'send' + kind.title() if path else 'sendMessage'
        data = {'chat_id': chat, ('caption' if path else 'text'): body.strip()}
        with (path.open('rb') if path else nullcontext()) as stream:
            resp = requests.post(endpoint + '/' + method, data=data,
                                 files={kind: (path.name, stream, mimetypes.guess_type(path.name)[0] or 'application/octet-stream')} if path else None,
                                 timeout=(20, 180))
        payload = resp.json()
        if payload.get('ok') is False and resp.status_code < 500:
            del ledger[key]
            save(state)
            raise RuntimeError(f'{target}: upload rejected ({payload.get("error_code")})')
        if not resp.ok or payload.get('ok') is not True:
            raise RuntimeError('Unconfirmed upload')
        ledger[key] = 'sent'
        save(state)
        time.sleep(1.2)


async def channel(client, state, targets, user, label):
    old = state['channels'].get(user, 0)
    cursor = old if isinstance(old, int) else old['last_id']
    args = {'min_id': cursor} if cursor else {'offset_date': datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)}
    async for m in client.iter_messages(user, reverse=True, **args):
        text = m.raw_text or ''
        with tempfile.TemporaryDirectory() as folder:
            path = kind = None
            if m.photo or m.document:
                if m.file.size and m.file.size > LIMIT:
                    raise ValueError(f'{user}/{m.id}: attachment exceeds limit')
                kind = ('photo' if m.photo else 'voice' if m.voice else 'audio' if m.audio else
                        'video' if m.video and not m.gif else 'document')
                filename = Path(m.file.name or ('media' + (m.file.ext or '.bin'))).name
                downloaded = await client.download_media(m, file=str(Path(folder) / filename))
                if not downloaded or not Path(downloaded).is_file():
                    raise RuntimeError('Attachment download failed')
                path = Path(downloaded)
            if text or path:
                deliver(state, targets, text, f'@{user} ({label})', path, kind)
        state['channels'][user] = {'last_id': m.id}
        save(state)


def instagram(state, targets):
    import instaloader
    loader = instaloader.Instaloader(max_connection_attempts=2)
    cookie = os.getenv('IG_SESSIONID', '').strip()
    if cookie:
        loader.context._session.cookies.set('sessionid', cookie, domain='.instagram.com')
        loader.context.username = loader.test_login()
        if not loader.context.username:
            raise ValueError('Invalid Instagram session')
    profile = instaloader.Profile.from_username(loader.context, PROFILE)
    failed = []
    for feed, iterator in [('reels', profile.get_reels), ('posts', profile.get_posts)]:
        try:
            instagram_feed(state, targets, feed, iterator)
        except Exception as exc:
            failed.append((feed, type(exc).__name__))
    if failed:
        print('Instagram:', failed)
        raise RuntimeError('Instagram feed incomplete')


def instagram_feed(state, targets, feed, iterator):
    ig = state.setdefault('instagram', {}).setdefault(feed, {})
    if 'since' not in ig:
        ig['since'] = int(datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        save(state)
    posts = []
    for index, post in enumerate(iterator()):
        stamp = int(post.date_utc.replace(tzinfo=timezone.utc).timestamp())
        if stamp < ig['since']:
            if index >= 3:  # pinned posts can precede the chronological feed
                break
            continue
        if post.shortcode not in ig.get('done', []):
            posts.append((stamp, post))
    for stamp, post in sorted(posts, key=lambda p:p[0]):
        urls = ([node.video_url for node in post.get_sidecar_nodes() if node.is_video]
                if post.typename == 'GraphSidecar' else [post.video_url] if post.is_video else [])
        for url in urls:
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / (post.shortcode + '.mp4')
                with requests.get(url, stream=True, timeout=(20, 90)) as r:
                    r.raise_for_status()
                    if r.headers.get('Content-Type', '').startswith('text/'):
                        raise ValueError('Expected video, received text')
                    with path.open('wb') as f:
                        for block in r.iter_content(256*1024):
                            f.write(block)
                            if f.tell() > LIMIT:
                                raise ValueError('Instagram video exceeds limit')
                if not path.stat().st_size:
                    raise ValueError('Empty Instagram video')
                deliver(state, targets, post.caption or '', 'https://www.instagram.com/p/' + post.shortcode + '/', path, 'video')
        if stamp > ig['since']:
            ig.update(since=stamp, done=[])
        ig.setdefault('done', []).append(post.shortcode)
        save(state)


async def main():
    from telethon import TelegramClient
    from telethon.sessions import StringSession
    state = json.loads(STATE.read_text(encoding='utf8')) if STATE.exists() else {'channels': {}}
    targets = destinations()
    errors = []
    try:
        client = TelegramClient(StringSession(os.environ['TG_SESSION']), int(os.environ['TG_API_ID']), os.environ['TG_API_HASH'])
        await client.connect()
        try:
            if not await client.is_user_authorized():
                raise ValueError('Invalid Telegram session')
            for user, label in CHANNELS.items():
                try:
                    await channel(client, state, targets, user, label)
                except Exception as exc:
                    errors.append((user, type(exc).__name__))
                    if isinstance(exc, (RuntimeError, ValueError)):
                        print(user, str(exc) if type(exc) in (RuntimeError, ValueError) else type(exc).__name__)
        finally:
            await client.disconnect()
    except Exception as exc:
        errors.append(('Telegram setup', type(exc).__name__))
    try:
        instagram(state, targets)
    except Exception as exc:
        errors.append(('Instagram', type(exc).__name__))
    if errors:
        raise SystemExit(f'Sources requiring attention: {errors}')


if __name__ == '__main__':
    asyncio.run(main())
