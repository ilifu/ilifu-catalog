"""Render roff man page source to sanitised HTML.

A pure module: it knows nothing about ingest, models, or the database. Given
roff source text it runs it through `mandoc -T html` (an external process,
installed in the runtime image — see `docker/django.Dockerfile`) and
sanitises the result with `nh3` before returning it.

This is a security boundary, not a formatting nicety: roff sources come from
man pages on shared cluster storage, which this application does not control
the contents of. `nh3.clean()` is called with its default allowlist, which
already excludes `<script>`/`<style>` (dropped tag *and* content), event
handler attributes (nothing starting `on*` appears in the default attribute
allowlist for any tag), `<iframe>`, and `javascript:` URLs (not in
`nh3.ALLOWED_URL_SCHEMES`). We deliberately do not widen that allowlist:
mandoc's own presentational classes/ids (`class="Sh"`, `id="NAME"`, mandoc's
`<style>` block) are lost in the process, but the structural heading text
(NAME, SYNOPSIS, DESCRIPTION, OPTIONS, SEE ALSO) survives as plain `<h1>`
elements in document order, which is what the design's man page reader keys
its section styling on.

mandoc emits a full HTML document (`<html><head>...</head><body>...</body>
</html>`); `_extract_body` pulls out just the `<body>` content before
sanitising, per the ingest pipeline's contract with the renderer.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass

import nh3

# NOTE: `subprocess.CompletedProcess[str]` is parameterised on the stream
# type (`text=True` gives `str`, not `bytes`), matching what
# `_run_mandoc_subprocess` actually returns.
MandocRunner = Callable[[str, float], 'subprocess.CompletedProcess[str]']

_MANDOC_COMMAND: tuple[str, ...] = ('mandoc', '-T', 'html')
_DEFAULT_TIMEOUT_SECONDS = 10.0

_BODY_START_TAG = re.compile(r'<body[^>]*>', re.IGNORECASE)
_BODY_END_TAG = '</body>'


@dataclass(frozen=True)
class ManpageRenderResult:
    """The outcome of rendering one roff source through mandoc and nh3.

    Exactly one of `html`/`error` is set. Modelled as a plain result object
    rather than a raised exception so a failed render (mandoc missing,
    non-zero exit, empty output, timeout) is something the ingest pipeline
    can record on the affected man page row instead of a transaction-aborting
    exception it has to catch.
    """

    html: str | None
    error: str | None

    @property
    def ok(self) -> bool:
        return self.error is None


def render_manpage(
    roff_source: str,
    *,
    run_mandoc: MandocRunner | None = None,
    timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
) -> ManpageRenderResult:
    """Render `roff_source` to sanitised HTML.

    `run_mandoc` is injectable so tests can exercise every outcome (success,
    non-zero exit, empty output, timeout, missing executable) without
    shelling out on every case; it defaults to actually invoking `mandoc`.
    """
    runner = run_mandoc if run_mandoc is not None else _run_mandoc_subprocess

    try:
        completed = runner(roff_source, timeout_seconds)
    except subprocess.TimeoutExpired:
        return ManpageRenderResult(html=None, error=f'mandoc timed out after {timeout_seconds}s')
    except OSError as error:
        return ManpageRenderResult(html=None, error=f'mandoc could not be executed: {error}')

    if completed.returncode != 0:
        return ManpageRenderResult(
            html=None,
            error=f'mandoc exited with status {completed.returncode}: {completed.stderr.strip()}',
        )

    if not completed.stdout.strip():
        return ManpageRenderResult(html=None, error='mandoc produced empty output')

    sanitised_html = nh3.clean(_extract_body(completed.stdout))
    if not sanitised_html.strip():
        return ManpageRenderResult(html=None, error='sanitised output was empty')

    return ManpageRenderResult(html=sanitised_html, error=None)


def _run_mandoc_subprocess(
    roff_source: str, timeout_seconds: float
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        _MANDOC_COMMAND,
        input=roff_source,
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
        check=False,
    )


def _extract_body(mandoc_html_document: str) -> str:
    """Return just the `<body>` content of a full mandoc HTML document.

    Falls back to the whole document when no (well-formed) `<body>` tag is
    found, rather than raising — mandoc always emits one in practice, but a
    renderer that raises on an unexpected document shape defeats the point
    of returning failures instead of exceptions.
    """
    body_start_tag = _BODY_START_TAG.search(mandoc_html_document)
    if body_start_tag is None:
        return mandoc_html_document

    content_start = body_start_tag.end()
    content_end = mandoc_html_document.rfind(_BODY_END_TAG)
    if content_end == -1 or content_end < content_start:
        return mandoc_html_document[content_start:]

    return mandoc_html_document[content_start:content_end]
