"""Disposable loopback relay. Optional delay and direction-specific packet sink."""
import asyncio
import sys
from pathlib import Path

delay = float(sys.argv[3]) / 1000 if len(sys.argv) > 3 else 0
sink = Path(sys.argv[4]) if len(sys.argv) > 4 else None


async def handle(reader, writer):
    try:
        upstream, target = await asyncio.open_connection("127.0.0.1", int(sys.argv[2]))
    except OSError:
        writer.close()
        return

    async def copy(source, dest, direction):
        try:
            while data := await source.read(65536):
                if delay:
                    await asyncio.sleep(delay)
                # Model a one-way blackhole until the connection is dropped.
                if sink and sink.exists() and sink.read_text().strip() == direction:
                    while await source.read(65536):
                        pass
                    break
                dest.write(data)
                await dest.drain()
        except OSError:
            pass
        finally:
            dest.close()

    await asyncio.gather(copy(reader, target, "request"), copy(upstream, writer, "reply"))


async def serve():
    server = await asyncio.start_server(handle, "127.0.0.1", int(sys.argv[1]))
    await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(serve())
