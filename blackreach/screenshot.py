"""Write a screenshot only once the page it shows has been judged."""

from pathlib import Path
from typing import Callable, Optional

from blackreach.exceptions import PrivateNetworkError
from blackreach.private_files import write_private


def save_screenshot(path: Optional[str], capture: Callable[[], bytes]) -> None:
    """Write the image ``capture`` returns to ``path``.

    ``capture`` judges the page before and after it takes the image, and
    raises when the page is private. The image is only in memory until then,
    because the gateway serves the file while a run goes on. An older image is
    removed on a refusal, so it does not pass for the page shown now.
    """
    try:
        image = capture()
    except PrivateNetworkError:
        if path:
            Path(path).unlink(missing_ok=True)
        raise
    if path and image:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        write_private(path, image)
