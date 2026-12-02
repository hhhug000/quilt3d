import argparse
import logging
import os


def main():
    parser = argparse.ArgumentParser(prog="quilt3d", description="Bambu print farm manager")
    parser.add_argument("--host", default=os.environ.get("QUILT_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("QUILT_PORT", "8000")))
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    import uvicorn
    from .app import app

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
