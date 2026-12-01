import io
import av
import numpy as np
from PIL import Image

from dataclasses import dataclass
from typing import Optional

import bot_config as config


@dataclass(frozen=True)
class ScanResult:
    status: str
    reason: Optional[str] = None


def scan_gif(data: bytes) -> ScanResult:
    if not data.startswith((b'GIF87a', b'GIF89a')):
        print('not GIF')
        return ScanResult('could_not_check', 'Downloaded embed media is not GIF data')

    try:
        with Image.open(io.BytesIO(data)) as gif:
            if gif.format != 'GIF':
                return ScanResult('could_not_check', 'Not a GIF')

            frame_count = getattr(gif, 'n_frames', 1)
            if frame_count < 2:
                print('frames less than 2')
                return ScanResult('no_obvious_flash_detected')

            if frame_count > 500:
                return ScanResult('could_not_check', 'Too many frames')

            width, height = gif.size
            if max(width, height) > 4096:
                return ScanResult('could_not_check', 'Image dimensions exceed the scan limit')

            previous_luminance = None
            previous_duration_ms = 100
            elapsed_seconds = 0.0
            recent_changes = []

            for index in range(frame_count):
                gif.seek(index)
                duration_ms = int(gif.info.get('duration') or 100)

                frame = gif.convert('RGB')
                frame.thumbnail((config.SAMPLE_SIZE))

                rgb = np.asarray(frame, dtype=np.float32) / 255.0

                # heuristic luminance estimation
                #       to estimate each pixel's brightness from its RGB values
                #       then flag large areas that rapidly switch bright-to-dark
                #       or dark-to-bright

                linear = np.where(
                    rgb <= 0.04045,
                    rgb / 12.92,
                    ((rgb + 0.055) / 1.055 ** 2.4)
                )
                luminance = (
                    0.2126 * linear[:, :, 0]
                    + 0.7152 * linear[:, :, 1]
                    + 0.0722 * linear[:, :, 2]
                )

                if previous_luminance is not None:
                    elapsed_seconds += previous_duration_ms / 1000.0
                    delta = luminance - previous_luminance

                    changes = [
                        (
                            1,
                            (delta >= config.MIN_LUMINANCE_DELTA)
                            & (previous_luminance < 0.80)
                            & (luminance > 0.10)
                        ),
                        (
                            -1,
                            (delta <= -config.MIN_LUMINANCE_DELTA)
                            & (luminance < 0.80)
                            & (previous_luminance > 0.10)
                        ),
                    ]

                    recent_changes = [
                        event for event in recent_changes
                        if elapsed_seconds - event[0] <= config.REVERSAL_WINDOW_SECONDS
                    ]

                    for direction, mask in changes:
                        if float(mask.mean() < config.MIN_CHANGED_AREA):
                            continue

                        mask_area = int(mask.sum())
                        for old_time, old_direction, old_mask in recent_changes:
                            if direction == old_direction:
                                continue

                            overlap = int(np.count_nonzero(mask & old_mask))
                            smaller_area = min(mask_area, int(old_mask.sum()))

                            if smaller_area and overlap / smaller_area >- config.MIN_REVERSAL_OVERLAP:
                                return ScanResult('possible_flash', 'Large bright/dark reversal detected')

                        recent_changes.append((elapsed_seconds, direction, mask))

                previous_luminance = luminance
                previous_duration_ms = duration_ms

            print('no obvious flash')
            return ScanResult('no_obvious_flash_detected')

    except Exception as error:
        print(error)
        return ScanResult('could_not_check', 'GIF could not be decoded')


def video_to_gif_bytes(data: bytes) -> bytes:
    try:
        images = []
        timestamps = []

        with av.open(io.BytesIO(data)) as container:
            if not container.streams.video:
                return None

            stream = container.streams.video[0]
            fps = float(stream.average_rate) if stream.average_rate else 30.0

            for index, frame in enumerate(container.decode(video=0)):
                if index >= config.MAX_VIDEO_FRAMES:
                    return None

                if max(frame.width, frame.height) > config.MAX_VIDEO_DIMENSION:
                    return None

                if frame.pts is not None and frame.time_base is not None:
                    timestamp = float(frame.pts * frame.time_base)
                else:
                    timestamp = index / fps

                if timestamps and timestamp <= timestamps[-1]:
                    return None
                if timestamps and timestamp - timestamps[0] > config.MAX_VIDEO_SECONDS:
                    return None

                image = frame.to_image().convert('RGB')
                image.thumbnail((frame.width, frame.height))
                images.append(image)
                timestamps.append(timestamp)

        if len(images) < 2:
            return None

        durations = [
            max(10, round((next_time - time) * 100) * 10)
            for time, next_time in zip(timestamps, timestamps[1:])
        ]
        durations.append(durations[-1])

        output = io.BytesIO()
        images[0].save(
            output,
            format='GIF',
            save_all=True,
            append_images=images[1:],
            duration=durations,
            loop=0,
            disposal=2
        )

        if output.tell() > config.MAX_SCAN_BYTES:
            return None

        return output.getvalue()

    except Exception as error:
        print(f'Error: {error}')
        return None
