"""Inside the coding namespace, only the host's metered endpoint is reachable."""

import asyncio
import sys
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from functools import partial


async def bridge(reader, writer, connect):
    other = None
    copies = ()
    try:
        peer, other = await connect()

        async def copy(source, destination):
            while chunk := await source.read(65536):
                destination.write(chunk)
                await destination.drain()
            if destination.can_write_eof():
                destination.write_eof()

        copies = (
            asyncio.create_task(copy(reader, other)),
            asyncio.create_task(copy(peer, writer)),
        )
        await asyncio.gather(*copies)
    except (ConnectionError, OSError):
        pass
    finally:
        for task in copies:
            task.cancel()
        streams = [stream for stream in (writer, other) if stream is not None]
        for stream in streams:
            stream.close()
        await asyncio.gather(*copies, return_exceptions=True)
        for stream in streams:
            with suppress(OSError):
                await stream.wait_closed()


@asynccontextmanager
async def serve_bridge(listen, connect):
    connections = {}
    closing = False

    def accept(reader, writer):
        if closing:
            writer.close()
            return
        task = asyncio.create_task(bridge(reader, writer, connect))
        connections[task] = writer
        task.add_done_callback(connections.pop)

    server = await listen(accept)
    try:
        yield server
    finally:
        closing = True
        server.close()
        active = tuple(connections.items())
        for task, writer in active:
            writer.close()
            task.cancel()
        await asyncio.gather(*(task for task, _ in active), return_exceptions=True)
        await server.wait_closed()


async def main():
    args = list(sys.argv[1:])
    bridges = []
    while len(args) >= 2 and args[0] == "--bridge":
        port_s, sock = args[1].split(":", 1)
        bridges.append((int(port_s), sock))
        args = args[2:]
    bridges.insert(0, (int(args[0]), "/turn/meter.sock"))
    command = args[1:]

    async with AsyncExitStack() as stack:
        for port, sock in bridges:
            await stack.enter_async_context(serve_bridge(
                partial(asyncio.start_server, host="127.0.0.1", port=port),
                partial(asyncio.open_unix_connection, sock),
            ))
        print("ROBORSIBENCH_CODER_READY", flush=True)
        child = await asyncio.create_subprocess_exec(*command)
        return await child.wait()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
