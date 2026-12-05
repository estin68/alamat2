"""Run the pinned capture CLI with the same OSM source as the local dashboard."""
from contextlib import contextmanager
from shlex import quote

from alephgeo import __main__ as cli

from capture_roads import CaptureClient

RESUME_COMMAND = "npm run capture:resume --"


@contextmanager
def local_resume_readme():
    original = cli.capture.README
    cli.capture.README = original.replace(b"alephgeo capture resume FOLDER",
                                          (RESUME_COMMAND + ' "FOLDER" (from the alamat project directory)').encode())
    try:
        yield
    finally:
        cli.capture.README = original


def print_capture(*values, **kwargs):
    if values and isinstance(values[0], str):
        message = values[0]
        interrupted = "Stopped. Resume with: alephgeo capture resume "
        if message.startswith(interrupted):
            folder = message[len(interrupted):]
            message = f"Stopped. Resume with: {RESUME_COMMAND} {quote(folder[1:-1])}"
        message = message.replace("'capture resume'", f"'{RESUME_COMMAND} FOLDER'")
        values = (message, *values[1:])
    print(*values, **kwargs)


def main(argv=None):
    # The pinned CLI constructs its client internally for both create and resume.
    original_client = cli.Client
    original_print = getattr(cli, "print", None)
    cli.Client = CaptureClient
    cli.print = print_capture
    try:
        with local_resume_readme():
            return cli.main(argv)
    finally:
        cli.Client = original_client
        if original_print is None:
            del cli.print
        else:
            cli.print = original_print


if __name__ == "__main__":
    raise SystemExit("旧调查入口已退役，请使用 npm run addresses:server 和逐户调查工作台。")
