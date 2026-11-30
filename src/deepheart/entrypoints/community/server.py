"""Entry point for the community only. The normal DeepHeart console uses its own listener."""

import argparse
import os


def main():
    parser = argparse.ArgumentParser(prog="deepheart-community")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "deepheart.entrypoints.community.settings")
    os.environ.setdefault("DEEPHEART_COMMUNITY_URL", f"http://localhost:{args.port}")
    if args.host not in {"127.0.0.1", "::1", "localhost"} and not os.environ["DEEPHEART_COMMUNITY_URL"].startswith("https://"):
        parser.error("对外服务请先配置 HTTPS 社区地址。")
    from django.core.asgi import get_asgi_application
    from django.core.management import call_command
    import uvicorn

    app = get_asgi_application()
    call_command("migrate", interactive=False, verbosity=0)
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
