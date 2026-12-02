"""Dedicated process for durable review jobs."""

import server


if __name__ == "__main__":
    server.load_local_env()
    server.setup()
    server.recover_interrupted_runs()
    server.worker_loop()
