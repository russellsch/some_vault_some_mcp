"""Upload one local image using the caller's configured MCP identity."""
import asyncio
import base64
import os
from pathlib import Path
from urllib.parse import urlsplit

from fastmcp import Client


async def upload_image(args):
    from .shared_images import MAX_UPLOAD_BYTES

    endpoint = os.environ.get("VAULT_UPLOAD_URL", "")
    parsed = urlsplit(endpoint)
    local_http = parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    if not parsed.hostname or parsed.username or parsed.password or not (parsed.scheme == "https" or local_http):
        raise ValueError("Set VAULT_UPLOAD_URL to the HTTPS MCP endpoint (HTTP is allowed on loopback).")
    token = os.environ.get("VAULT_UPLOAD_TOKEN")
    if not token:
        raise ValueError("Set VAULT_UPLOAD_TOKEN to the caller's MCP bearer token.")
    path = Path(args.source)
    if not path.is_file():
        raise ValueError("Select a local image file.")
    with path.open("rb") as stream:
        data = stream.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError("Image exceeds the upload size limit.")
    params = {"data": base64.b64encode(data).decode("ascii")}
    if args.path:
        params["path"] = args.path
    else:
        params.update(filename=path.name, target_note=args.target_note)
    if args.vault:
        params["vault"] = args.vault
    async with Client(endpoint, auth=token) as client:
        result = await client.call_tool(args.tool, params, raise_on_error=False)
    print(result.content[0].text)
    return 1 if result.is_error else 0


def configure_upload(sub):
    parser = sub.add_parser("upload-image", help="Upload a selected local image to a remote vault")
    parser.add_argument("source")
    dest = parser.add_mutually_exclusive_group(required=True)
    dest.add_argument("--path", help="Exact vault-relative destination")
    dest.add_argument("--target-note", help="Apply the target note's Obsidian attachment settings")
    parser.add_argument("--vault", help="MCP vault identifier")
    parser.add_argument("--tool", default="create_image", help="Configured upload tool name")
    parser.set_defaults(func=_run)


def _run(args):
    try:
        code = asyncio.run(upload_image(args))
    except (ValueError, OSError) as exc:
        raise SystemExit(str(exc)) from None
    raise SystemExit(code)
