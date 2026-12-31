"""The image model the commercial detector describes pictures with: OpenAI's CLIP ViT-B/32, picture
half, in int8 (MIT; NOTICE.md beside this file). At 89 MB it is not in the image or the repository.
It is downloaded when finding commercials is switched on, and kept."""
import hashlib
import logging
import os
import threading
from typing import Callable, Optional

import requests

from ..config import resolve_app_path
from ..fmt_utils import fmt_bytes
from ..url_utils import fetch_failure_sentence

log = logging.getLogger(__name__)

NAME = 'clip-vit-b32-int8.onnx'
#: The exact file every score was measured with. Another build of the same model gives other
#: numbers, so nothing else is accepted.
SHA256 = '583fd1110a514667812fee7d684952aaf82a99b959760c8d7dca7e0ab9839299'
SIZE = 89_117_001
#: ChannelBin's own copy, so it cannot change or go away under an install.
URL = f'https://github.com/TheForgetfulDev/channelbin/releases/download/commercial-detector-1/{NAME}'
#: Under instance/, which a container keeps on /config.
FOLDER = 'instance/models'

NOT_HERE = "The commercial detector's image model has not been downloaded."
NOT_IT = 'The file that came is not the image model the commercial detector needs.'

_downloading = threading.Lock()


def path() -> str:
    return os.path.join(resolve_app_path(FOLDER), NAME)


def problem() -> Optional[str]:
    """Why the model cannot be used, None when it can. Its size alone: download() checked the rest
    before the file got its name."""
    try:
        return None if os.path.getsize(path()) == SIZE else NOT_HERE
    except OSError:
        return NOT_HERE


def download(on_progress: Optional[Callable] = None) -> Optional[str]:
    """Fetch the model unless it is here. None when it is in place, else why not, as a sentence.
    `on_progress(bytes so far, bytes in all)` as it comes. Two callers never fetch it twice."""
    with _downloading:
        if problem() is None:
            return None
        target = path()
        part = target + '.part'
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            seen, got = hashlib.sha256(), 0
            with requests.get(URL, stream=True, timeout=(10, 60)) as answer:
                answer.raise_for_status()
                with open(part, 'wb') as out:
                    for chunk in answer.iter_content(1 << 20):
                        got += len(chunk)
                        if got > SIZE:
                            break
                        seen.update(chunk)
                        out.write(chunk)
                        if on_progress:
                            on_progress(got, SIZE)
            if got != SIZE or seen.hexdigest() != SHA256:
                log.error('Image model from %s: %s bytes, sha256 %s', URL, got, seen.hexdigest())
                return NOT_IT
            os.replace(part, target)
            log.info('Image model for the commercial detector downloaded (%s)', fmt_bytes(SIZE))
            return None
        except requests.RequestException as exc:
            log.warning('Image model could not be downloaded: %s', exc)
            return fetch_failure_sentence(exc, URL)
        except OSError as exc:
            log.warning('Image model could not be saved: %s', exc)
            return f'The image model could not be saved: {exc.strerror or exc}.'
        finally:
            try:
                os.unlink(part)
            except OSError:
                pass  # it became the model, or was never written
