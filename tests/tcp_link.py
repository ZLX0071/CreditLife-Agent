"""Disposable loopback relay for one coordination or replication path."""
import asyncio
import sys


async def handle(reader, writer):
    upstream, target = await asyncio.open_connection("127.0.0.1", int(sys.argv[2]))

    async def copy(source, dest):
        try:
            while data := await source.read(65536):
                dest.write(data)
                await dest.drain()
        finally:
            dest.close()

    await asyncio.gather(copy(reader, target), copy(upstream, writer), return_exceptions=True)


async def serve():
    server = await asyncio.start_server(handle, "127.0.0.1", int(sys.argv[1]))
    await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(serve())
