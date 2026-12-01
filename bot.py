import asyncio
import aiohttp
import os
import io
import uuid
from urllib.parse import urlsplit

import discord
from dotenv import load_dotenv

from scan_gif import ScanResult, scan_gif, video_to_gif_bytes
import bot_config as config

load_dotenv()



token = os.getenv('DISCORD_TOKEN')
if not token:
    raise RuntimeError('DISCORD_TOKEN is missing from your .env file.')

intents = discord.Intents.default()
intents.message_content = True

client = discord.Client(intents=intents)


@client.event
async def on_ready():
    print(f'SeizeGuard is online as {client.user}')


@client.event
async def on_message(message) -> None:
    if message.author.bot:
        return None

    for attachment in message.attachments:
        data = None 

        if not attachment.filename.lower().endswith('.gif'):
            continue

        if attachment.size > config.MAX_SCAN_BYTES:
            result = ScanResult('could_not_check', 'File is over the scan size limit')
        else:
            try:
                data = await attachment.read()
                result = await asyncio.to_thread(scan_gif, data)
            except discord.HTTPException:
                result = ScanResult('could_not_check', 'Could not download the attachment')

        print(result)
        print(f'GIF scan for {attachment.filename}:')
        print(f'{result.status}; reason={result.reason}')

        if result.status == 'possible_flash':
            await warn_and_spoiler(message, attachment, data, result.status)
            return None

        if result.status == 'could_not_check':
            if data is not None:
                await warn_and_spoiler(message, attachment, data, result.status)
            else:
                print('Warning: Message could not be checked!')
            return None

    # for number, embed in enumerate(message.embeds, start=1):
    #     provider = getattr(embed.provider, 'name', None)
    #     print(f'Embed {number}: type={embed.type!r}, provider={provider!r}')

    #     for label in ('image', 'thumbnail', 'video'):
    #         media = getattr(embed, label, None)
    #         url = getattr(media, 'url', None) if media else None

    #         if url:
    #             host = urlsplit(url).hostname
    #             width = getattr(media, 'width', None)
    #             height = getattr(media, 'height', None)
    #             print(f'{label}: host={host}, size={width}x{height}')

    await scan_message_embeds(message)


async def download_embedded_media(session, url) -> None:
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return None

    host = (parsed.hostname or '').lower()

    # or host not in ALLOWED_EMBED_HOSTS
    if (
        parsed.scheme != 'https'
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
    ):
        return None

    try:
        async with session.get(url, allow_redirects=False) as response:
            if response.status != 200:
                return None

            if (
                response.content_length is not None
                and response.content_length > config.MAX_SCAN_BYTES
            ):
                return None

            print(
                f'Embed response: {response.headers.get("Content-Type", "unknown")} '
                f'({response.content_length} bytes)'
            )

            chunks = []
            total_bytes = 0

            async for chunk in response.content.iter_chunked(64 * 1024):
                total_bytes += len(chunk)
                if total_bytes > config.MAX_SCAN_BYTES:
                    return None
                chunks.append(chunk)

            return b''.join(chunks)

    except (aiohttp.ClientError, asyncio.TimeoutError):
        return None


async def scan_message_embeds(message) -> None:
    targets = []
    seen_urls = set()

    for embed in message.embeds:
        for kind in ('image', 'video'):
            media = getattr(embed, kind, None)
            url = getattr(media, 'url', None) if media else None

            if url and url not in seen_urls:
                targets.append((kind, url))
                seen_urls.add(url)

    if not targets:
        return None

    timeout = aiohttp.ClientTimeout(total=8, connect=3, sock_read=4)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        for kind, url in targets:
            data = await download_embedded_media(session, url)

            if data is None:
                print(f'Embed {kind}: not fetched (host, size, or request limit)')
                continue

            if kind == 'video':
                scan_data = await asyncio.to_thread(video_to_gif_bytes, data)

                if scan_data is None:
                    print('Embedded video: could_not_check (unsupported or over limits)')
                    continue
            else:
                scan_data = data

            result = await asyncio.to_thread(scan_gif, scan_data)
            host = urlsplit(url).hostname

            print(result)
            print(f'GIF scan - embedded {kind} from {host}:')
            print(f'{result.status}; reason={result.reason}')

            if result.status == 'possible_flash':
                await warn_and_spoiler(message, None, scan_data, result.status, message_type='embed')
                return None

            if result.status == 'could_not_check':
                if data is not None:
                    await warn_and_spoiler(message, None, scan_data, result.status, message_type='embed')
                else:
                    print('Warning: Message could not be checked!')
                return None

        print('test')
    

async def warn_and_spoiler(message, attachment, data, status, message_type='attachment') -> None:
    if message_type == 'attachment' and len(message.attachments) != 1:
        print('Warning: Message contains too many attachments!')
        return None

    if status == 'possible_flash':
        warning = (
            "⚠️ This GIF may contain flashing images. "
            "It has been spoilered as a precaution."
        )
    if status == 'could_not_check':
        warning = (
            "⚠️ This GIF could not be checked. It may contain flashing images. "
            "It has been spoilered as a precaution."
        )
    if status == 'no_obvious_flash_detected':
        print('No obvious flash was detected')

    repost_text = (
        f'{warning}\n'
        f'Reposted by SeizeGuard; original poster: {message.author.mention}'
    )

    if message.content and len(message.content) <= 1500:
        repost_text += f'\nOriginal text:\n{message.content}'

    if attachment is not None:
        filename = attachment.filename
    else:
        filename = f'gif_{uuid.uuid4().hex}.gif'

    spoiler_file = discord.File(
        io.BytesIO(data),
        filename=filename,
        spoiler=True
    )

    try:
        await message.delete()
    except discord.Forbidden:
        await message.reply(
            '⚠️ This GIF may contain flashing images, but I could not remove '
            'the original post. It has not been spoilered; please ask a '
            'moderator to remove or replace it.',
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none()
        )
        return None

    try:
        await message.channel.send(
            content=repost_text,
            file=spoiler_file,
            allowed_mentions=discord.AllowedMentions.none(),
            suppress_embeds=True
        )
    except discord.HTTPException as error:
        print(f'Could not repost spoilered GIF: {error}')
        try:
            await message.channel.send(
                '⚠️ The original GIF was removed, but i couldnt repost it. '
                'A moderator should check the message.'
            )
        except discord.HTTPException:
            pass


client.run(token)
